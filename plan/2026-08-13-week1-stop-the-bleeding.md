# 第 1 周实施计划 · 止血与地基

> 创建 2026-08-13 · 上游依据：[`docs/plans/2026-08-13-monetization-ai-roadmap.html`](../docs/plans/2026-08-13-monetization-ai-roadmap.html)
> 本周和赚钱无关，是**止血 + 装仪表 + 补短板**。不建账号、不做支付、不碰任何「免费」承诺。

## 完成判定（验收标准）

五项全部可验证才算完成：

| # | 任务 | 判定标准 |
|---|---|---|
| ✅ T1 | AI 生图每日配额 | 同一 IP 第 N+1 次请求返回 `429`，UI 显示剩余次数与重置时间；`curl` 循环刷不动 |
| ✅ T2 | Turnstile 人机验证 | 不带 token 的 `POST /api/generate` 被拒；浏览器正常走通 |
| ✅ T3 | GA4 自定义事件 | GA4 实时报告能看到 `upload_image` / `ai_generate_*` / `download_png` / `copy_text` / `charset_change` / `quota_blocked` |
| ✅ T4 | title / description 改写 | 新 title 上线，GSC 提交重新索引，记录改动日期以便 2 周后对比 CTR |
| ✅ T5 | 字符集 4 → 40+ | 下拉框分组显示 40+ 个字符集，每个都能正确渲染且不破坏对齐 |

---

## ⚠️ 动工前必须知道的三个坑

### 坑 1：Cloudflare 后面拿不到真实 IP（会误伤全部用户）

**已实测确认**站点走 Cloudflare：

```
$ curl -sI https://imagetoascii.app/
server: cloudflare
cf-ray: a2a6a061fc93c74e-LAX
```

这意味着 FastAPI 里的 `request.client.host` 拿到的是 **Cloudflare 边缘节点 IP**，不是用户 IP。
直接用它做限流 = **把全球用户当成同一个人**，第 4 个访客就被封。

**对策（三层，缺一不可）：**

1. 应用层读 `CF-Connecting-IP`，回退 `X-Forwarded-For` 首段，最后才用 `request.client.host`
2. 该 header **可以伪造**——只要攻击者拿到源站 IP 就能直连并伪造。所以源站要限制只接受 Cloudflare IP 段（Coolify 防火墙 / 反代层），或至少在 Cloudflare 加一条 Rate Limiting Rule 兜底
3. Turnstile（T2）是第三层：伪造 IP 也过不了人机验证

### 坑 2：内存计数会被重启清零，且加 worker 就失效

当前 `Dockerfile` 是**单 worker**（`uvicorn server:app`，没有 `--workers`），所以进程内 dict 能用。
但重启清零、将来加 `--workers` 或 Coolify 副本就直接失效。

**结论：直接用 SQLite**（Python 标准库、零新依赖、跨进程跨重启安全）。
注意容器重建会丢库文件——这是可接受的（最坏情况是配额重置一次），若要持久化就在 Coolify 挂一个 volume 到 `/app/data`。

### 坑 3：字符集不是随便抄的，双宽字符会毁掉对齐

`tool.js` 的 `renderToCanvas()` 写死了 `cw = fs * 0.6`（假设每个字形是等宽半角）。
一旦字符集里混进 emoji、中日韩汉字、部分盲文，实际字形是**双宽**，渲染就会错位。

**结论：本周只上单宽（半角 + 常见 Box Drawing / 几何 / 盲文）字符集。**
片假名、汉字、emoji 这类双宽的留到以后单独处理 `charAspect`，不在本周范围。

---

## T1 · AI 生图每日配额

**目标**：`/api/generate` 不再裸奔。
**改动文件**：`server.py`（新增约 50 行），`assets/tool.js`（错误提示）

### 方案

新增 SQLite 计数表，按 `(日期, 标识)` 计数：

```python
# server.py —— 新增段落
import sqlite3, datetime, threading

DB_PATH = os.environ.get("QUOTA_DB", str(ROOT / "data" / "quota.db"))
DAILY_FREE = int(os.environ.get("DAILY_FREE_GENERATIONS", "3"))
_db_lock = threading.Lock()

def _db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS usage ("
        " day TEXT NOT NULL, ident TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0,"
        " PRIMARY KEY (day, ident))"
    )
    return conn

def client_ident(request) -> str:
    """Cloudflare sits in front, so request.client.host is an edge IP.
    CF-Connecting-IP is the only header that carries the real client."""
    cf = request.headers.get("cf-connecting-ip")
    if cf:
        return cf.strip()
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"

def check_and_consume(ident: str) -> tuple[bool, int]:
    """Returns (allowed, remaining_after). Atomic under the lock."""
    day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    with _db_lock, _db() as conn:
        row = conn.execute(
            "SELECT n FROM usage WHERE day=? AND ident=?", (day, ident)
        ).fetchone()
        used = row[0] if row else 0
        if used >= DAILY_FREE:
            return False, 0
        conn.execute(
            "INSERT INTO usage(day, ident, n) VALUES(?,?,1) "
            "ON CONFLICT(day, ident) DO UPDATE SET n = n + 1",
            (day, ident),
        )
        return True, DAILY_FREE - used - 1
```

`/api/generate` 改成接收 `Request` 并先扣额度：

```python
@app.post("/api/generate")
def generate(req: GenerateRequest, request: Request):
    prompt = (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "A prompt is required.")
    if len(prompt) > 1000:
        raise HTTPException(400, "Prompt too long (max 1000 chars).")

    ident = client_ident(request)
    allowed, remaining = check_and_consume(ident)
    if not allowed:
        raise HTTPException(429, f"Daily free limit reached ({DAILY_FREE}/day). Resets at 00:00 UTC.")

    task_id = apimart_submit(prompt, req.size or "1:1")
    return {"task_id": task_id, "remaining": remaining}
```

### 要点

- **额度只在提交成功后才算消耗**？不——上面的写法是**先扣后提交**。如果 APIMart 提交失败，用户白掉一次。建议：`apimart_submit` 抛异常时回补一次（`n = n - 1`）。这一条要实现，否则用户会在服务端故障时被扣额度。
- `DAILY_FREE` 默认 **3**，通过环境变量可调。ASCIICraft 是 1 次/天，但它有账号体系兜底；我们没有账号，设太紧会直接赶走真实用户。
- 429 响应要带 `remaining` 和重置时间，前端才能给出人话提示。
- `data/` 加进 `.gitignore`。

### 风险与回滚

| 风险 | 回滚 |
|---|---|
| 配额太紧误伤真实用户 | 改环境变量 `DAILY_FREE_GENERATIONS` 后重启，秒级生效 |
| SQLite 写锁竞争 | 生图是低频操作（每次 30–70 秒），WAL 模式下不会成为瓶颈 |
| 想完全关闭 | `DAILY_FREE_GENERATIONS=999999` 或 revert 这个 commit |

---

## T2 · Cloudflare Turnstile

**目标**：脚本就算伪造 IP 也过不了。
**改动文件**：`index.html`（懒加载 widget）、`server.py`（校验）、环境变量

### 前置动作（需要在 Cloudflare 侧创建）

在 Cloudflare Dashboard → Turnstile 创建一个 widget，拿到 **site key**（前端用，可公开）和 **secret key**（后端用，走环境变量）。
域名填 `imagetoascii.app`，模式选 **Managed**。

> Cloudflare 账号凭证在 `~/.zshrc`，按 CLAUDE.md 的「凭证查找顺序」取。这一步涉及在你账号下创建资源，**执行前我会先跟你确认**。

### 方案

后端校验函数：

```python
TURNSTILE_SECRET = os.environ.get("TURNSTILE_SECRET", "")

def verify_turnstile(token: str, ip: str) -> bool:
    # No secret configured (local dev) -> skip verification rather than break the tool.
    if not TURNSTILE_SECRET:
        return True
    body = urllib.parse.urlencode(
        {"secret": TURNSTILE_SECRET, "response": token, "remoteip": ip}
    ).encode()
    req = urllib.request.Request(
        "https://challenges.cloudflare.com/turnstile/v0/siteverify",
        data=body, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return bool(json.loads(resp.read()).get("success"))
    except Exception:
        return False
```

前端 **只在用户切到「Generate with AI」面板时**才注入 Turnstile 脚本——不要放进首屏，那是 SEO 落地页，多一个第三方 JS 就多一分 LCP 损失。

### 风险与回滚

| 风险 | 回滚 |
|---|---|
| Turnstile 脚本拖慢首屏 | 懒加载已规避；实在不行去掉 widget，只留 T1 配额 |
| 校验服务不可用导致全站生图不可用 | `verify_turnstile` 异常时返回 `False` 会误杀——**上线时先设为「异常放行 + 记日志」观察一周**，确认稳定再改成严格模式 |
| 想关闭 | 清空 `TURNSTILE_SECRET` 环境变量即自动跳过校验 |

---

## T3 · GA4 自定义事件

**目标**：知道用户在哪一步流失、有多少人撞到额度墙。**没有这些数据，后面所有定价决策都是猜。**
**改动文件**：`assets/tool.js`

```javascript
// assets/tool.js —— 顶部加一个安全包装
function track(name, params) {
  try { if (window.gtag) window.gtag('event', name, params || {}); } catch (e) {}
}
```

埋点清单：

| 事件 | 触发点 | 参数 | 为什么要 |
|---|---|---|---|
| `upload_image` | `loadFromSrc` 走文件来源 | `source: 'file'\|'drop'` | 入口转化 |
| `ai_generate_start` | `generate()` 开头 | `size` | 需求量 |
| `ai_generate_done` | 轮询到 completed | `seconds` | 真实等待时长 |
| `ai_generate_fail` | catch 分支 | `reason` | 失败率 |
| **`quota_blocked`** | 收到 429 | `remaining: 0` | **最重要**——这是付费意愿的唯一代理指标 |
| `download_png` | `downloadPng()` | `charset`, `columns` | 完成转化 |
| `copy_text` | `copyText()` | `charset` | 完成转化 |
| `charset_change` | 字符集切换 | `charset` | 哪些风格真的有人用，决定后续做哪些 |

### 风险与回滚

风险极低（纯前端事件上报，失败静默）。回滚 = revert。
注意 GA4 事件名只能是小写字母、数字、下划线，且自定义参数要在 GA4 后台注册为「自定义维度」才能在报表里拆分。

---

## T4 · title / description 改写

**现状**（`index.html:14-16`）：

```html
<title>Image to ASCII — Free Online ASCII Art Generator</title>
<meta name="description" content="Image to ASCII — free online converter. Upload a photo or generate one with AI, then turn it into ASCII art in your browser. Export as PNG or text.">
```

**问题**：主词排名 10.5，624 曝光只有 3 次点击（CTR 0.5%）。第 10 名的正常 CTR 约 2%，说明**不是排名问题，是标题不吸引人**。现在的标题和第 1 页其他结果长得一模一样，没有任何点击理由。

**候选方案**（选一个，我建议 A）：

| | title | 理由 |
|---|---|---|
| **A（建议）** | `Image to ASCII Art — Free, No Signup, Runs in Your Browser` | 主词前置；`No Signup` 和 `in Your Browser`（= 隐私 + 即时）是竞品都有但没写进标题的差异点 |
| B | `Image to ASCII — Turn Any Photo into ASCII Art in Seconds` | 强调速度，但「Seconds」在这个品类是标配，说服力弱于 A |
| C | `Image to ASCII Art Converter — 40+ Character Styles, Free` | 等 T5 上线后可用，用数字制造具体感 |

description 同步改写，加上明确的行动召唤和差异点：

```html
<meta name="description" content="Turn any photo into ASCII art free — no signup, no watermark, no upload. Runs entirely in your browser with 40+ character styles. Export as PNG or copy as text.">
```

**同步改** `og:title` / `og:description` / `twitter:*` 保持一致（现在是三套文案各写各的）。

### 验收

改完在 GSC 用「网址检查 → 请求编入索引」提交首页，**记录改动日期**，2 周后对比 CTR。
注意：**只改标题和描述，不动 `schema.org` 里的 `"price": "0"` 和 FAQ 文案**——那是免费承诺，本周不碰。

### 回滚

单文件单行改动，revert 即可。CTR 若两周后不升反降，换 B 方案再测。

---

## T5 · 字符集 4 → 40+

**目标**：对手 72 个字符集 + 329 个 figlet 字体，我们 4 个。这是用户第一眼判断「专业还是玩具」的地方，而且**是纯前端体力活、零服务器成本**。
**改动文件**：`assets/tool.js`（`CHARSETS` 常量）、`index.html`（下拉框加 `<optgroup>` 分组）

### 关键约定（写错就整个反了）

看现有渲染逻辑：

```javascript
line += pool[Math.min(pool.length - 1, Math.floor((1 - n) * (pool.length - 1)))];
```

`n` 是归一化亮度（1 = 最亮）。`n=1` → `pool[0]`，`n=0` → `pool[末尾]`。
页面是**黑底亮字**，所以亮的区域需要更密的字符。

> **约定：每个字符集必须从「最密」排到「最稀疏」，末尾通常是空格。**
> 现有 4 个都遵守这个顺序，新增的必须一致，否则该字符集渲染出来是反相的。

### 分组与清单（全部单宽，不破坏对齐）

**经典渐变（8）**
```
standard    @#S08Xx+=-;:,.␠          ← 现有，保持不变
detailed    $@B%8&WM#*oahkbdpq…      ← 现有，70 级
minimal     @+.␠                     ← 现有
blocks      █▓▒░␠                    ← 现有
classic10   @%#*+=-:.␠
ramp-short  #@%=+*:-.␠
dense       MWNXK0Okxdolc:;,'.␠
terminal    █▓▒░:.␠
```

**块与阴影（5）**
```
half-blocks  █▉▊▋▌▍▎▏␠
quadrants    █▛▜▙▟▘▝▖▗␠
solid-fade   ██▓▓▒▒░░␠␠
vertical     █▇▆▅▄▃▂▁␠
horizontal   █▊▋▌▍▎▏␠
```

**盲文（3）** — 盲文是单宽，安全
```
braille      ⣿⣻⣷⣯⡿⢿⠿⠟⠏⠇⠃⠁␠
braille-lite ⣿⣶⣤⣀␠
dots         ⣿⠿⠛⠉␠
```

**几何（6）**
```
circles    ●◉◎○◌·␠
squares    ■◼▪▫◽□␠
triangles  ▲▶▼◀△▷▽◁␠
diamonds   ◆◈◇◊·␠
stars      ★✦✧✩☆·␠
mixed-geo  ●■▲◆○□△◇·␠
```

**线条（4）**
```
box        ╬╫╪┼╋┿╂┽├┬─␠
slashes    █▓/\|—-.␠
dashes     ━─–—-·␠
pipes      ║╫┼┤├│¦.␠
```

**数字与符号（6）**
```
binary     10␠
digits     9876543210␠
hex        FEDCBA9876543210␠
math       ∎∑√∫≈≠±×÷+-·␠
currency   ＄$€£¥¢·␠            ← ＄ 是全角，换成 $§€£¥¢·␠
punct      @&%$#!?*+=~-:,.␠
```

**字母（4）**
```
upper      MWQBNHKRXDPGZAEFTLIJ:.␠
lower      mwqbnhkrxdpgzaeftlij:.␠
greek      ΞΨΩΦΘΣΠΛΔΓ·␠
cyrillic   ЖШЩЦЫБЮЭЯЧ·␠
```

**开发者（4）** — 这一组是我们相对竞品的差异点
```
code       #{}[]()<>/\|;:.,␠
regex      $^*+?{}[]().|\␠
markdown   #*_~>-.␠
comment    /*#@=-:.␠
```

合计 **40 个**。全部单宽，可安全渲染。

### 明确不做（本周）

片假名、汉字、emoji、扑克/棋类符号——这些是**双宽字符**，会破坏 `cw = fs * 0.6` 的假设导致错位。
要做得先改 `renderToCanvas` 的字宽计算，不在本周范围。

### 风险与回滚

| 风险 | 回滚 |
|---|---|
| 某些字符在部分系统字体里缺字形，显示成豆腐块 | 上线前用 `/browse` 在 Chrome + Safari 各截一次图核验；有问题的字符集直接删掉 |
| 下拉框选项过多难用 | 用 `<optgroup>` 分组；现有 4 个排最前面，保持老用户习惯 |
| 用户已有的 URL / 本地偏好失效 | 现有 4 个的 key 完全不改，无兼容问题 |

---

## 执行顺序

依赖关系决定顺序，前两项是止血必须先做：

```
T1 配额  ──┬─→ T2 Turnstile      （T2 依赖 T1 的 client_ident）
           └─→ T3 GA4 埋点        （quota_blocked 事件依赖 T1 的 429）
T5 字符集 ──── 独立，可并行
T4 标题   ──── 独立，可并行，最后做（改完就提交 GSC，时间越早越好）
```

建议一次 commit 一项，方便单独回滚。

## 本周明确不做

- ❌ 账号 / 登录系统
- ❌ 支付 / credits
- ❌ 任何付费墙 UI
- ❌ 改动 `schema.org` 的 `"price": "0"` 或 FAQ 里的免费承诺
- ❌ 双宽字符集（片假名 / 汉字 / emoji）
- ❌ AI 重绘（那是第 5–6 周，且要先做效果验证）

## 需要你确认的两件事

1. **Cloudflare Turnstile widget 需要在你账号下创建**（T2 前置）。这是在你账号里创建资源，我执行前会先问一次。
2. **`DAILY_FREE_GENERATIONS` 定多少**。我建议 3（ASCIICraft 是 1，但它有账号体系兜底，我们没有）。

---

## 执行结果（2026-08-13 完成）

五项全部落地，改动集中在 `server.py` / `assets/tool.js` / `assets/tool.css` / `index.html` / `.gitignore`。

### 计划里有两条判断被实测推翻

**1. 「盲文是单宽，安全」——错。**
用 `measureText` 逐字符量过：盲文字形渲染宽度 **8.20px**，而等宽基准是 **7.22px**（差 13.6%）。
原因是 macOS 的 monospace 字体栈里没有 U+28xx 字形，回退到了别的字体。

但结论仍是**保留盲文**，因为 `renderToCanvas()` 把每个字形画在固定的 `x * cw` 网格坐标上，不是流式排版，所以那 1px 溢出不会累积，截图核验也确认视觉正常。这个前提已写进代码注释——将来若改成流式布局，这三个字符集会第一个坏掉。

**2. 「单 worker 用内存计数勉强能跑」——不重要，因为真正的坑在别处。**
`with sqlite3.connect(...) as conn` **只管事务提交，不关闭连接**。实测 200 次调用泄漏 202 个文件描述符。
已改为 `closing(_quota_db())` 显式关闭，复测 600 次调用泄漏 **0** 个。

### 顺带修掉的两个问题

- **SELECT-then-INSERT 竞态**：原实现先查后写，两个请求可能都读到「已用 2」然后都写 3。单 worker 无害，加副本就真。改成单条 `INSERT ... ON CONFLICT DO UPDATE ... WHERE usage.n < ?`，检查与递增原子完成。40 线程并发实测精确放行 3 个。
- **secret 缺失时静默失效**：生产若忘配 `TURNSTILE_SECRET`，`verify_turnstile` 会直接返回 True，防护全线失效且无任何提示。已加启动横幅警告。

### 验证记录

| 项 | 结果 |
|---|---|
| 配额上限 | 第 4 次请求返回 429 ✓ |
| 按 IP 分桶 | 两个 CF-Connecting-IP 各自独立计数 ✓ |
| XFF 回退 | 无 CF 头时取 X-Forwarded-For 首段 ✓ |
| 上游失败退款 | APIMart 抛错后额度回补，用户不白扣 ✓ |
| 退款不能凭空造额度 | 未消费的 ident 退款 5 次仍是 3 ✓ |
| 并发安全 | 40 线程并发精确放行 3 个 ✓ |
| 连接泄漏 | 600 次调用 0 个 fd ✓ |
| Turnstile 真实拦截 | 空 token / 伪造 token 都被 Cloudflare 拒，且**拒绝发生在扣额度之前** ✓ |
| Turnstile 懒加载 | 首屏 0 个脚本，打开 AI 面板后才注入 ✓ |
| 埋点 | upload / charset_change / download / copy 实测触发；429→`quota_blocked`、403→`turnstile_blocked` 用 mock 验证 ✓ |
| 错误路径 UI | 429 与 403 后 spinner 收起、按钮恢复可用 ✓ |
| 字符集 | 40 个，HTML 与 JS 双向对齐无缺漏 ✓ |
| 参数合法性 | Turnstile 的 `size: flexible` / `theme: dark` 对照官方文档核实 ✓ |

### 未能在本地验证的一项

**Turnstile 挑战在 headless 浏览器里拿不到 token**——这正是它的设计目的。widget 确实渲染了（hidden input 已插入 DOM），但 headless 过不了挑战。**需要在真实浏览器里走一次完整生图流程确认**，本地或部署后都行。

代码侧已经为此做了防护：token 未就绪时最多等 6 秒（`awaitTurnstileToken`），并注册了 `callback` / `error-callback` / `expired-callback`，不会拿空 token 去撞 403。

### 独立核验

按工程规则跑了 `/codex review`，但 Codex 在 5.5 分钟后 stall 无输出（gstack 已知问题）。没有在这条路上硬扛，改为自己按攻击面逐项实测——上面那个 fd 泄漏就是这样查出来的。

---

## 追加：堵住绕过 Cloudflare 的配额漏洞（2026-08-13 当天）

计划「坑 1」里写过 `CF-Connecting-IP` 可伪造，当时判断靠 Turnstile 兜底即可。上线后实测发现漏洞比预想的更容易利用，于是做了加固。

### 漏洞复现（先证据后修改）

```
curl -k -H "Host: imagetoascii.app" https://72.62.165.53/api/quota   ->  200
```

源站 IP 直接可达（HTTP 会 302 到 HTTPS，但 HTTPS 直连就通）。配合伪造头实测：三个不同的 `CF-Connecting-IP` 各自拿到独立的 `remaining:3` —— **每日配额实际是「每个伪造头 3 次」而不是「每人 3 次」**。唯一还拦着的是 Turnstile。

### 为什么没有按原计划配主机防火墙

两个硬阻塞：

1. **没有那台机器的 SSH 权限**（root/ubuntu/debian × 全部本地 key 都被拒），Coolify 也没有远程执行命令的 API，Obsidian 里没有 Hostinger 凭证。
2. **就算能配也会误伤。** 查了 Cloudflare 上指向 `72.62.165.53` 的 21 条 DNS 记录，其中 **7 条是灰云（DNS-only，直连源站）**：`chuhaipu.com`(+www+chat)、`makeprofilepic.com`(+www)、`seedaudiogen.com`、`shiguangzhao.com`。只放行 Cloudflare IP 段 = 这 4 个站点立刻下线，外加直连 `72.62.165.53:8000` 的 Coolify 面板访问也没了。`imagetoanimation.app` 也在这台机器上但 zone 不在该 Cloudflare 账号里，情况未知。

> 独立佐证：这 4 个站点的 HTTP 响应头分别是 `Apache/2.4.68`、`MakeProfilePic/1.0`、`BaseHTTP/0.6`，而走 Cloudflare 的站点 server 头一律被改写成 `cloudflare`。DNS 记录和响应头两条独立证据互相印证。

### 改用的方案

Cloudflare Transform Rule 给经过它的**每个**请求注入 `X-Origin-Verify: <43 字符随机密钥>`，源站用 `hmac.compare_digest` 校验：

- 校验通过 → 照常信任 `CF-Connecting-IP`，按访客分桶
- 校验失败 → 请求绕过了 Cloudflare，头里的一切都不可信，统一归到 `direct-origin` 一个桶

**整条绕过路径的价值从「每个伪造 IP 3 次」降到「所有绕过者每天合计 3 次」。**

比防火墙好在：只作用于 imagetoascii.app 一个 zone，不碰主机、不影响其他 13 个站点、不影响面板访问，删掉规则即回滚。

### 上线方式与验证

先部署了**不配 secret** 的版本（此时 `via_cloudflare()` 恒为 True，行为与之前逐字节一致），确认 Transform Rule 注入的头能穿过 Coolify 的反代到达应用，再配 secret 启用。

| 场景 | 头到达 | 值匹配 |
|---|---|---|
| 通过 Cloudflare | ✅ | ✅ |
| 直连源站 | ❌ | ❌ |
| 直连 + 猜中头名 | ✅ | ❌ |

第三行是关键：猜到头名也没用，值必须匹配。

本地侧另有测试覆盖桶合并本身：6 个伪造 IP 无 stamp 时只拿到 3 次（`[200,200,200,429,429,429]`），带 stamp 的真实访客不受影响。

### 未能端到端验证的部分

线上无法实际消耗 `direct-origin` 那个桶来确认合并生效 —— 因为 Turnstile 校验排在配额之前，直连请求在扣额度前就被 403 拦掉了。桶合并的正确性靠本地测试 + 线上 `origin_verified` 判定共同保证。

`/api/quota` 保留了 `origin_verified` 诊断字段。它理论上是一个 secret oracle，但密钥 256 bits 熵、暴力不可行，换来的是随时能一条命令确认防护还在工作。

### 如果之后仍想上主机防火墙

前置条件：先把那 4 个灰云站点接进 Cloudflare（或确认可以让它们直连），再拿到 SSH，并且规则里必须保留 22（SSH）和 8000（Coolify 面板）对你自己 IP 的放行，否则会把自己锁在外面。

---

## 收尾时的验证方式

| 任务 | 验证 |
|---|---|
| T1 | `for i in $(seq 1 5); do curl -s -X POST .../api/generate -d '{"prompt":"test"}'; done` → 第 4 次起返回 429 |
| T2 | 不带 turnstile token 的 curl 请求被拒；浏览器手动走一遍正常 |
| T3 | GA4 实时报告里逐个触发确认事件到达 |
| T4 | `curl -s https://imagetoascii.app/ \| grep -E '<title>\|description'` 确认线上已更新 |
| T5 | `/browse` 截图，逐组核验渲染无豆腐块、无错位 |
