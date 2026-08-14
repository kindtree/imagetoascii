# 会员 · 积分 · 订阅系统实施计划

> 创建 2026-08-14 · 上游依据：[`2026-08-13-monetization-ai-roadmap.html`](../docs/plans/2026-08-13-monetization-ai-roadmap.html) 第 7–8 周
> 参照对象：MkSaaS 模板（`~/Downloads/mksaas/mksaas-template.tar.gz`）与 MkImage（`mkfast-app.tar.gz`）的实际源码
> 技术栈保持不变：**Python FastAPI + 原生 JS**，不引入 Node / Next.js

## 完成判定（验收标准）

| # | 能力 | 判定标准 |
|---|---|---|
| A | Google 登录 | 点登录 → Google 授权 → 回到首页显示已登录；刷新不掉登录；退出可清除 |
| B | 积分账本 | 余额与流水可查；并发请求不会双花；AI 调用失败自动退还 |
| C | 一次性积分包 | 走支付页付款 → webhook 到账 → 余额增加；重复回调不重复加分 |
| D | 订阅 | 订阅成功按周期发放积分；到期/取消后停止发放；年付按月发 |
| E | 与现有配额共存 | 未登录用户仍走 IP 每日配额；登录用户走积分 |

---

## 一、从 MkSaaS 源码里学到的（先说结论）

读了 `src/credits/credits.ts`、`src/db/app.schema.ts`、`src/credits/distribute.ts` 和两个 webhook 路由之后：

### 三点直接抄

**1. `payment` 表用 `invoice_id` 唯一约束做幂等。**
支付商会重发 webhook（Stripe 最长重试 3 天，代码注释里自己写了这点）。它不靠应用层判重，而是让数据库唯一索引兜底 —— 重复插入直接冲突，天然幂等。**这是整套设计里最值得抄的一条。**

**2. `credit_transaction.remaining_amount` 做 FIFO。**
每笔充值单独记录「这笔还剩多少」，消费时按 `expiration_date, created_at` 升序逐笔扣减。好处是积分可以带过期时间，且先过期的先花掉。

**3. 积分过期 + 定时发放分离。**
订阅积分不是「充一次管一年」，而是 cron 按月发放（`distributeCreditsToAllUsers`），发放前先处理过期。年付用户尤其需要 —— 否则一次性发一年的积分，用户囤着不续费。

### 一点必须避开

**MkSaaS 的 `consumeCredits` 有双花漏洞，不要照抄。**

它的流程是：

```
hasEnoughCredits()          // 读：余额够吗
  → 逐条 UPDATE 明细        // 写
  → SELECT 当前余额          // 读
  → UPDATE 余额 = 读到的值 - amount   // 写（read-modify-write）
```

全程没有事务、没有锁、没有原子操作。两个并发请求会同时通过余额检查，最后一次写覆盖前一次，**用户花 1 份积分办 2 件事**。

**MkImage（同作者的新版）已经修好了**，用的是原子条件扣减：

```
UPDATE user_credit
   SET current_credits = current_credits - :amount
 WHERE user_id = :uid AND current_credits >= :amount
-- 影响行数为 0 → 余额不足，直接失败
```

明细分配不足时再把余额加回去。**按 MkImage 的版本实现，不按 MkSaaS 的。**

> 这和我们 8-13 给 AI 生图配额写的是同一个模式（单条 `INSERT ... ON CONFLICT ... WHERE n < ?` + 检查 `rowcount`），当时用 40 线程并发实测精确放行 3 个。同一套思路直接平移。

---

## 二、动工前必须定的三件事

### 1. 数据库：SQLite 必须挂 volume，或直接上 Postgres

现在配额用的 SQLite 写在容器内 `data/quota.db`，**容器重建就没了**。配额丢了无所谓（最坏重置一次），**积分丢了等于吞用户的钱**。

两个选项：

| | 成本 | 适用 |
|---|---|---|
| SQLite + Coolify volume 挂 `/app/data` | 10 分钟 | 单实例，用户量 < 数万 |
| Postgres（Coolify 一键起） | 半天（迁移 + 连接池） | 要多副本 / 要备份 / 要长久 |

**建议先 SQLite + volume**，把钱的部分跑通再说。但 volume 必须在写入任何真实积分之前挂好，否则第一次重新部署就是事故。

### 2. 支付商：走 MoR，不直连 Stripe

需要收美元并处理各国税务，选记录商户（Merchant of Record）由对方代扣代缴：

- **[Creem](https://www.creem.io/)** — 建议首选。MkSaaS 官方就集成了它（`src/payment/provider/creem.ts`），说明对独立开发者这条路是通的
- [Lemon Squeezy](https://www.lemonsqueezy.com/) / [Paddle](https://www.paddle.com/) — 备选

费率与开户资格按主体情况实测，不在本计划范围。

### 3. 登录：只做 Google，不做密码

只做 Google OAuth 可以省掉密码存储、重置流程、邮箱验证、撞库防护 —— 这些才是 auth 的真正复杂度。后续要加 GitHub 登录时，同一套回调骨架复用即可。

---

## 三、数据模型

参照 MkSaaS 的表结构，砍掉用不上的字段（组织、试用、多币种）。SQLite 方言：

```sql
-- 用户：Google 是唯一身份来源，不存密码
CREATE TABLE app_user (
  id            TEXT PRIMARY KEY,          -- uuid4
  email         TEXT NOT NULL UNIQUE,
  google_sub    TEXT NOT NULL UNIQUE,      -- Google 的稳定用户 ID，不要用 email 当主键
  name          TEXT,
  image         TEXT,
  created_at    TEXT NOT NULL,
  last_login_at TEXT
);

-- 余额：一人一行，扣减靠这张表的条件更新保证原子
CREATE TABLE user_credit (
  user_id         TEXT PRIMARY KEY REFERENCES app_user(id) ON DELETE CASCADE,
  current_credits INTEGER NOT NULL DEFAULT 0,
  updated_at      TEXT NOT NULL
);

-- 流水：充值记 remaining_amount 供 FIFO 扣减；消费记负数
CREATE TABLE credit_transaction (
  id               TEXT PRIMARY KEY,
  user_id          TEXT NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
  type             TEXT NOT NULL,      -- REGISTER_GIFT|PURCHASE|SUBSCRIPTION_RENEWAL|USAGE|REFUND|EXPIRE
  amount           INTEGER NOT NULL,   -- 正=入账，负=消费
  remaining_amount INTEGER,            -- 仅入账行有值，FIFO 扣减它
  description      TEXT,
  invoice_id       TEXT,               -- 关联支付
  expiration_date  TEXT,               -- NULL = 永不过期
  created_at       TEXT NOT NULL
);
CREATE INDEX idx_ct_user_fifo ON credit_transaction(user_id, expiration_date, created_at);

-- 支付：invoice_id 唯一 —— 幂等的地基
CREATE TABLE payment (
  id                   TEXT PRIMARY KEY,
  user_id              TEXT NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
  scene                TEXT NOT NULL,   -- 'credit' | 'subscription'
  provider             TEXT NOT NULL,   -- 'creem'
  price_id             TEXT NOT NULL,
  customer_id          TEXT,
  subscription_id      TEXT,
  invoice_id           TEXT UNIQUE,     -- ← 重复 webhook 靠它挡住
  status               TEXT NOT NULL,
  paid                 INTEGER NOT NULL DEFAULT 0,
  period_start         TEXT,
  period_end           TEXT,
  cancel_at_period_end INTEGER,
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL
);

-- webhook 事件去重（第二道保险，防止同一事件并发到达）
CREATE TABLE webhook_event (
  event_id     TEXT PRIMARY KEY,
  provider     TEXT NOT NULL,
  processed_at TEXT NOT NULL
);
```

---

## 四、分阶段任务

顺序是有依赖的，**每一阶段结束都是可上线状态**。

### P0 · Google 登录（不碰钱，1–1.5 天）

- [ ] Google Cloud Console 建 OAuth Client，回调填 `https://imagetoascii.app/api/auth/google/callback`
- [ ] `GET /api/auth/google` → 302 到 Google 授权页（带 `state` 防 CSRF）
- [ ] `GET /api/auth/google/callback` → 校验 state → 换 token → 拿 userinfo → upsert `app_user`
- [ ] session：签名 cookie（`itsdangerous` 或标准库 hmac 自签），`HttpOnly` + `Secure` + `SameSite=Lax`
- [ ] `GET /api/me` 返回当前用户；`POST /api/auth/logout` 清 cookie
- [ ] 首页右上角加登录/头像入口，风格沿用终端美学

> 保持零新依赖的话，OAuth 流程可以全用标准库 `urllib` 实现（`server.py` 现在所有 HTTP 调用都是这么写的）。

**验收**：登录后刷新页面仍是登录态；`state` 不匹配时拒绝；退出后 `/api/me` 返回未登录。

### P1 · 积分账本 + 与现有配额融合（1–1.5 天）

- [ ] 建表 + `ensure_user_credit(user_id)`
- [ ] `credits_add()` / `credits_consume()` / `credits_refund()` / `credits_balance()`
- [ ] **`credits_consume` 按 MkImage 的原子模式实现**（见下方骨架）
- [ ] 注册赠送：新用户首次登录送 N 积分（`REGISTER_GIFT`）
- [ ] 改造 `/api/generate`：登录用户扣积分，未登录用户走现有 IP 配额
- [ ] 沿用现有的失败退还逻辑：APIMart 抛错 → `credits_refund`
- [ ] 并发测试：40 线程抢 3 个积分，必须精确放行 3 个

**验收**：并发不双花；上游失败不扣分；未登录用户行为完全不变。

### P2 · 一次性积分包（1–1.5 天）

- [ ] Creem 后台建两个产品：$4.9 / 50 credits，$14.9 / 200 credits
- [ ] `POST /api/checkout/credits` → 创建 checkout session（metadata 带 `user_id`、`price_id`）→ 返回跳转 URL
- [ ] `POST /api/webhooks/creem`：
  - [ ] **先验签**（拒绝无效签名，这是唯一「写错就直接损失钱」的地方）
  - [ ] `INSERT INTO webhook_event(event_id)` 冲突即跳过
  - [ ] 写 `payment` 行（`invoice_id` 唯一约束兜底）
  - [ ] `credits_add(type=PURCHASE)`
- [ ] 定价页 + 购买按钮 + 余额展示

**验收**：付款到账；**同一个 webhook 重放 3 次只加一次分**；伪造签名被拒。

### P3 · 订阅（2–3 天，最复杂，可延后）

- [ ] Creem 建订阅产品：Pro $6/月
- [ ] `POST /api/checkout/subscription`
- [ ] webhook 处理订阅生命周期：`created` / `renewed` / `canceled` / `payment_failed`
- [ ] 续费时 `credits_add(type=SUBSCRIPTION_RENEWAL)`，带 `expiration_date`
- [ ] **定时任务**：年付用户按月发放（MkSaaS 用 cron 做，我们可以用 Coolify 的 scheduled task 或应用内定时器）
- [ ] 发放前先处理过期积分（`EXPIRE` 类型流水，余额同步扣减）
- [ ] 订阅状态查询接口 + 用户可取消（跳转 Creem 的 customer portal，不自己实现）

**验收**：订阅后按周期到账；取消后不再发放；积分按期过期；同一周期不重复发放。

> **订阅是这套系统里最容易出错的部分**（状态机 + 定时任务 + 过期），且路线图里 Pro 是「$29 一次性买断 或 $6/月」。**如果先只上买断，P3 可以整个跳过**，工作量立刻少 2–3 天。建议先跑 P2，看真实付费数据再决定要不要做订阅。

---

## 五、关键实现骨架

### 原子扣减（照 MkImage，不照 MkSaaS）

```python
def credits_consume(user_id: str, amount: int, description: str) -> bool:
    """Atomic debit. Returns False when the balance is short.

    The check and the debit are one statement on purpose: a SELECT followed by
    an UPDATE lets two concurrent requests both see "enough" and both spend it.
    MkSaaS's consumeCredits has exactly that bug; MkImage fixed it this way.
    """
    with _lock, closing(_db()) as conn, conn:
        cur = conn.execute(
            "UPDATE user_credit SET current_credits = current_credits - ?, updated_at = ? "
            "WHERE user_id = ? AND current_credits >= ?",
            (amount, _now(), user_id, amount),
        )
        if cur.rowcount == 0:
            return False                      # insufficient balance

        # Allocate against the oldest unexpired lots (FIFO)
        rows = conn.execute(
            "SELECT id, remaining_amount FROM credit_transaction "
            " WHERE user_id = ? AND remaining_amount > 0 "
            "   AND (expiration_date IS NULL OR expiration_date > ?) "
            " ORDER BY expiration_date IS NULL, expiration_date, created_at",
            (user_id, _now()),
        ).fetchall()

        left = amount
        for tx_id, remaining in rows:
            if left <= 0:
                break
            take = min(remaining, left)
            conn.execute(
                "UPDATE credit_transaction SET remaining_amount = remaining_amount - ? WHERE id = ?",
                (take, tx_id),
            )
            left -= take

        if left > 0:
            # Ledger disagrees with the balance row — put the money back and bail
            # rather than silently handing out credits that no lot backs.
            conn.execute(
                "UPDATE user_credit SET current_credits = current_credits + ? WHERE user_id = ?",
                (amount, user_id),
            )
            raise RuntimeError("credit ledger inconsistent")

        conn.execute(
            "INSERT INTO credit_transaction (id, user_id, type, amount, description, created_at) "
            "VALUES (?, ?, 'USAGE', ?, ?, ?)",
            (uuid4().hex, user_id, -amount, description, _now()),
        )
    return True
```

### webhook 双保险

```python
@app.post("/api/webhooks/creem")
async def creem_webhook(request: Request):
    raw = await request.body()
    if not verify_creem_signature(raw, request.headers.get("creem-signature", "")):
        raise HTTPException(401, "bad signature")     # 第一道：验签

    event = json.loads(raw)
    with closing(_db()) as conn, conn:
        try:
            conn.execute(
                "INSERT INTO webhook_event (event_id, provider, processed_at) VALUES (?, 'creem', ?)",
                (event["id"], _now()),
            )
        except sqlite3.IntegrityError:
            return {"ok": True, "duplicate": True}    # 第二道：事件去重

    # 第三道：payment.invoice_id UNIQUE —— 即便前两道都被绕过也不会重复加分
    ...
```

三道保险看着冗余，但支付商重发 webhook 是常态而不是异常（MkSaaS 的代码注释里专门写了 Stripe 最长重试 3 天），**重复加分等于免费送钱**。

---

## 六、风险与回滚

| 风险 | 影响 | 应对 / 回滚 |
|---|---|---|
| **积分数据丢失** | 直接吞用户的钱，且无法自证 | 写入任何真实积分**之前**先挂好 volume；每日备份 db 文件；`credit_transaction` 只追加不删除，余额可从流水重算 |
| **并发双花** | 用户花 1 份用 2 次 | 用上面的原子扣减；上线前跑 40 线程并发测试，和 8-13 配额那次一样 |
| **webhook 重复到账** | 免费送积分 | 三道保险（验签 + event 去重 + invoice 唯一） |
| **webhook 伪造** | 任意充值 | 必须验签；secret 走环境变量，绝不进仓库 |
| **登录后配额逻辑冲突** | 老用户体验变差 | 未登录路径一行不改；登录用户才走积分。可用环境变量一键关掉积分回退到纯配额 |
| **订阅状态与支付商不同步** | 已取消仍发积分／已付费不发 | 以 webhook 为准 + 定时对账；发放前查 `payment.period_end` |
| Google OAuth 配置错误 | 登录全挂 | 回调 URL 必须精确匹配；先在本地 `localhost` 跑通再上生产 |

---

## 七、本阶段明确不做

- ❌ 密码登录 / 邮箱验证 / 找回密码（只做 Google）
- ❌ 团队 / 组织 / 多人协作
- ❌ 发票、退款自助（先人工处理）
- ❌ 兑换码系统（MkSaaS 有，但我们现在没有分发场景）
- ❌ 管理后台（先用 SQL 直查）
- ❌ 迁移到 Next.js / 引入 MkSaaS 模板本体

---

## 八、工作量汇总

| 阶段 | 工作量 | 可独立上线 |
|---|---|---|
| P0 Google 登录 | 1–1.5 天 | ✅ 登录送积分即可跑留存 |
| P1 积分账本 | 1–1.5 天 | ✅ |
| P2 一次性积分包 | 1–1.5 天 | ✅ **到这里就能收钱了** |
| P3 订阅 | 2–3 天 | 可延后或直接砍掉 |
| **合计** | **4–7.5 天** | |

**P0+P1+P2 = 约 4 天就能开始收钱**，订阅按真实数据再决定。

---

## 八点五、AI 重绘已被实验否决（2026-08-14 更新）

路线图把「AI 语义重绘」定为唯一能撑起付费的差异化，并要求先验证效果再写代码。**验证做了，结论是否定的。**

### 实验一：LLM 重绘

同一张人脸图，要求 72 字符宽、按真实轮廓落笔：

| 模型 | 结果 |
|---|---|
| `anthropic/claude-sonnet-4.5` | 37 行，宽度合规，但画出来是一个抽象椭圆轮廓，**不是那张照片** |
| `openai/gpt-4o-2024-11-20` | 27 行，画了个更简单的几何形状，同样不是那张照片 |

两个模型都画的是「通用人像模板」。根因是结构性的：LLM 输出 token 序列，不擅长精确的二维空间布局，而 ASCII art 恰恰需要逐格的空间控制。**这不是提示词能修的。**

对照：现算法（纯亮度映射）的输出能清楚看出五官、发丝和明暗。

### 实验二：边缘感知算法（不用 LLM）

Sobel 求梯度，强边缘处按方向填 `/ \ | -`，平坦区保留亮度坡道。代码在 `scratchpad/edge-ascii.py`。

结果：轮廓处确实更有结构，但**同时把渐变区域误判成线条引入噪点**。是小幅改善，需要调参，**不是质变**。

### 结论与影响

**没有任何一条路能让「重绘」成为付费理由。** 付费策略必须改。

改成 ASCIICraft 已验证过的那条路——按**成品的质量、规模、格式、速度**收费：4K / SVG / ANSI 导出、批量 + ZIP、队列插队、视频分级。这些对我们几乎零服务器成本，且不碰 `schema.org` 里的 free forever 承诺（判据是「今天还不存在的能力」，不是「有没有成本」）。

这也印证了 ASCIICraft 拆解里那条最重要的发现：**它的边际成本约等于零，照样靠 9 个维度的分级卖到 $9.99/月。** 付费墙从来不需要建立在「AI 突破」之上。

---

## 九、和路线图的关系（重要）

这套系统在 [变现路线图](../docs/plans/2026-08-13-monetization-ai-roadmap.html) 里属于**第 7–8 周**。前面还有两步没做：

1. **第 2–4 周：流量** — 现在 GSC 一个月 27 次点击，收银台建好也是空的
2. **第 5–6 周：AI 重绘** — 这是**付费理由**，收银台只是收钱的管子

**管子和水必须一起有。** 建议这份计划和 AI 重绘并行推进，或者至少在 AI 重绘验证出效果之后再启动 P2。单独把收银台建好，不会带来任何收入。
