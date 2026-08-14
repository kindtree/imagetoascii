/* =====================================================================
   Image → ASCII  ·  homepage tool
   - Self-contained client-side ASCII engine (Rec.601 luma + auto-levels
     + character-ramp mapping, the same approach the reference tool uses).
   - Two sources: upload an image, or generate one with AI via /api/generate.
   ===================================================================== */
(function () {
  'use strict';

  /* Every ramp runs DENSEST -> SPARSEST, ending in a space.
     The engine maps a bright pixel to index 0, so on this black canvas the
     brightest areas get the most ink. Reverse a ramp and it renders inverted. */
  const CHARSETS = {
    // --- classic ramps ---
    standard: '@#S08Xx+=-;:,. ',
    detailed: "$@B%8&WM#*oahkbdpqwmZO0QLCJUYXzcvunxrjft|()1{}[]?-_+~<>i!lI;:,\"^`'. ",
    blocks: '█▓▒░ ',
    minimal: '@+. ',
    classic10: '@%#*+=-:. ',
    compact: '#@%=+*:-. ',
    dense: "MWNXK0Okxdolc:;,'. ",
    terminal: '█▓▒░:. ',

    // --- blocks & shades ---
    halfBlocks: '█▉▊▋▌▍▎▏ ',
    quadrants: '█▛▜▙▟▘▝▖▗ ',
    fade: '██▓▓▒▒░░  ',
    vertical: '█▇▆▅▄▃▂▁ ',
    horizontal: '█▊▋▌▍▎▏ ',

    // --- braille ---
    // Measured: braille glyphs render 8.20px where the mono ramp is 7.22px,
    // because no monospace face on macOS carries U+28xx and it falls back.
    // Safe here only because renderToCanvas() paints every glyph at a fixed
    // x * cw grid position — nothing reflows, so the 1px overhang never
    // accumulates. If this ever becomes flow layout, these three break first.
    braille: '⣿⣻⣷⣯⡿⢿⠿⠟⠏⠇⠃⠁ ',
    brailleLite: '⣿⣶⣤⣀ ',
    dots: '⣿⠿⠛⠉ ',

    // --- geometric ---
    circles: '●◉◎○◌· ',
    squares: '■▣▪▫□ ',
    triangles: '▲▼△▽ ',
    diamonds: '◆◈◇◊· ',
    stars: '★✦✧✩☆· ',
    geoMix: '●■▲◆○□△◇· ',

    // --- lines ---
    box: '╬╫╪┼╋┿╂┽├┬─ ',
    slashes: '█▓/\\|—-. ',
    dashes: '━─–—-· ',
    pipes: '║╫┼┤├│¦. ',

    // --- numbers & symbols ---
    binary: '10 ',
    digits: '9876543210 ',
    hex: 'FEDCBA9876543210 ',
    math: '∎∑√∫≈≠±×÷+-· ',
    currency: '$§€£¥¢· ',
    punct: '@&%$#!?*+=~-:,. ',

    // --- letters ---
    upper: 'MWQBNHKRXDPGZAEFTLIJ:. ',
    lower: 'mwqbnhkrxdpgzaeftlij:. ',
    greek: 'ΞΨΩΦΘΣΠΛΔΓ· ',
    cyrillic: 'ЖШЩЦЫБЮЭЯЧ· ',

    // --- developer ---
    code: '#{}[]()<>/\\|;:., ',
    regex: '$^*+?{}[]().|\\ ',
    markdown: '#*_~>-. ',
    comment: '/*#@=-:. ',
  };

  // ---- core engine: image -> {text, lines, colorRows, cols, rows} ----
  function imageToAscii(img, opts) {
    const cols = Math.max(20, opts.columns | 0);
    const charAspect = 0.5; // monospace glyph is ~0.5 as wide as tall
    const rows = Math.max(1, Math.round(cols * (img.naturalHeight || img.height) /
      (img.naturalWidth || img.width) * charAspect));

    const off = document.createElement('canvas');
    off.width = cols; off.height = rows;
    const octx = off.getContext('2d', { willReadFrequently: true });
    octx.drawImage(img, 0, 0, cols, rows);
    const px = octx.getImageData(0, 0, cols, rows).data;

    // auto-levels: sample the true luminance range so dim images still pop
    let mn = 255, mx = 0;
    for (let i = 0; i < px.length; i += 4) {
      const l = 0.299 * px[i] + 0.587 * px[i + 1] + 0.114 * px[i + 2];
      if (l < mn) mn = l; if (l > mx) mx = l;
    }
    const range = (mx - mn) || 1;
    const pool = opts.charset || CHARSETS.standard;

    const lines = [], colorRows = [];
    for (let y = 0; y < rows; y++) {
      let line = ''; const crow = [];
      for (let x = 0; x < cols; x++) {
        const i = (y * cols + x) * 4;
        let n = (0.299 * px[i] + 0.587 * px[i + 1] + 0.114 * px[i + 2] - mn) / range;
        if (opts.invert) n = 1 - n;
        line += pool[Math.min(pool.length - 1, Math.floor((1 - n) * (pool.length - 1)))];
        crow.push(opts.color ? [px[i], px[i + 1], px[i + 2]] : null);
      }
      lines.push(line); colorRows.push(crow);
    }
    return { text: lines.join('\n'), lines, colorRows, cols, rows };
  }

  // ---- render ascii to a canvas (for a crisp PNG export / preview) ----
  function renderToCanvas(result, canvas, opts) {
    const fs = opts.fontSize || 12;
    const cw = fs * 0.6, ch = fs;
    canvas.width = Math.round(result.cols * cw);
    canvas.height = Math.round(result.rows * ch);
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = opts.bg || '#040406';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.font = fs + 'px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.textBaseline = 'top';
    for (let y = 0; y < result.rows; y++) {
      const row = result.lines[y];
      for (let x = 0; x < result.cols; x++) {
        const chr = row[x];
        if (chr === ' ') continue;
        const c = result.colorRows[y][x];
        ctx.fillStyle = c ? 'rgb(' + c[0] + ',' + c[1] + ',' + c[2] + ')' : (opts.fg || '#e8fff4');
        ctx.fillText(chr, x * cw, y * ch);
      }
    }
  }

  // ---- analytics ----
  // Fire-and-forget: gtag may be blocked or still loading, and a missing
  // metric must never break the tool.
  function track(name, params) {
    try { if (window.gtag) window.gtag('event', name, params || {}); } catch (e) { /* noop */ }
  }

  // ---- daily allowance + human check ----
  // Both are only needed once the visitor opens the AI panel, so nothing here
  // runs on the landing page — the Turnstile script never touches first paint.
  const TURNSTILE_SRC =
    'https://challenges.cloudflare.com/turnstile/v0/api.js?onload=iaTurnstileReady&render=explicit';
  let quotaInfo = null;      // {remaining, limit, resets_in, turnstile_sitekey}
  let tsWidgetId = null;
  let tsToken = '';
  let aiPanelPrepared = false;

  function renderQuota() {
    const el = document.getElementById('tool-quota');
    if (!el || !quotaInfo) return;
    const left = quotaInfo.remaining;
    el.hidden = false;
    el.classList.toggle('tool__quota--out', left <= 0);
    if (left > 0) {
      el.textContent = left + ' of ' + quotaInfo.limit + ' free AI images left today';
    } else {
      const hrs = Math.max(1, Math.ceil((quotaInfo.resets_in || 0) / 3600));
      el.textContent = 'Daily free AI images used up — resets in ' + hrs + 'h. Uploading your own image is still unlimited.';
    }
  }

  async function refreshQuota() {
    try {
      const r = await fetch('/api/quota');
      if (!r.ok) return null;
      quotaInfo = await r.json();
      renderQuota();
      return quotaInfo;
    } catch (e) { return null; }
  }

  function mountTurnstile(sitekey) {
    const box = document.getElementById('tool-turnstile');
    if (!box || !sitekey || tsWidgetId !== null) return;
    if (!window.turnstile) return;
    tsWidgetId = window.turnstile.render(box, {
      sitekey: sitekey,
      theme: 'dark',
      // Must stay 'normal'. With size:'flexible' the widget mounts, fires its
      // /new request and inserts the hidden input, but never produces a token —
      // verified in a real browser, where a side-by-side widget on the same
      // page and sitekey solved in 8s on 'normal' while 'flexible' sat empty
      // for 32s. Every visitor would hit "could not verify you are human".
      size: 'normal',
      // The challenge finishes asynchronously — grab the token when it lands
      // instead of hoping getResponse() is already populated at submit time.
      callback: function (token) { tsToken = token || ''; },
      'error-callback': function () { tsToken = ''; },
      'expired-callback': function () { tsToken = ''; },
    });
  }

  // Called by the Turnstile script once it finishes loading.
  window.iaTurnstileReady = function () {
    if (quotaInfo && quotaInfo.turnstile_sitekey) mountTurnstile(quotaInfo.turnstile_sitekey);
  };

  async function prepareAiPanel() {
    if (aiPanelPrepared) { refreshQuota(); return; }
    aiPanelPrepared = true;
    const info = await refreshQuota();
    if (!info || !info.turnstile_sitekey) return;   // no sitekey configured -> skip
    if (window.turnstile) { mountTurnstile(info.turnstile_sitekey); return; }
    if (document.querySelector('script[data-turnstile]')) return;
    const s = document.createElement('script');
    s.src = TURNSTILE_SRC;
    s.async = true;
    s.defer = true;
    s.setAttribute('data-turnstile', '1');
    document.head.appendChild(s);
  }

  function turnstileToken() {
    if (tsToken) return tsToken;
    try {
      return (window.turnstile && tsWidgetId !== null) ? (window.turnstile.getResponse(tsWidgetId) || '') : '';
    } catch (e) { return ''; }
  }

  /* The widget usually solves itself in well under a second, but a cold load
     on a slow connection can take longer. Wait briefly rather than firing off
     an empty token that the server is bound to reject. */
  async function awaitTurnstileToken(timeoutMs) {
    if (tsWidgetId === null) return '';   // never mounted (no sitekey configured)
    const deadline = Date.now() + timeoutMs;
    for (;;) {
      const t = turnstileToken();
      if (t) return t;
      if (Date.now() >= deadline) return '';
      await sleep(200);
    }
  }

  function turnstileReset() {
    tsToken = '';
    try { if (window.turnstile && tsWidgetId !== null) window.turnstile.reset(tsWidgetId); } catch (e) { /* noop */ }
  }

  /* ---- suggest settings from the image itself ----
     Deliberately local. Sending the picture to a vision model would read the
     image better, but the whole promise of this page is that the file never
     leaves the device, and picking a ramp is a statistics problem anyway:
     what matters is the brightness distribution and how much fine detail
     there is, both of which are cheap to measure here. */
  function analyseImage(img) {
    const W = 96;
    const H = Math.max(1, Math.round(W * (img.naturalHeight || img.height) / (img.naturalWidth || img.width)));
    const c = document.createElement('canvas');
    c.width = W; c.height = H;
    const ctx = c.getContext('2d', { willReadFrequently: true });
    ctx.drawImage(img, 0, 0, W, H);
    const px = ctx.getImageData(0, 0, W, H).data;

    const lum = new Float32Array(W * H);
    let sum = 0;
    for (let i = 0, p = 0; i < px.length; i += 4, p++) {
      const l = (0.299 * px[i] + 0.587 * px[i + 1] + 0.114 * px[i + 2]) / 255;
      lum[p] = l; sum += l;
    }
    const mean = sum / lum.length;

    let varSum = 0;
    for (let p = 0; p < lum.length; p++) { const d = lum[p] - mean; varSum += d * d; }
    const contrast = Math.sqrt(varSum / lum.length);

    // Mean absolute gradient: a proxy for how much fine detail is present.
    let edge = 0, n = 0;
    for (let y = 0; y < H - 1; y++) {
      for (let x = 0; x < W - 1; x++) {
        const p = y * W + x;
        edge += Math.abs(lum[p] - lum[p + 1]) + Math.abs(lum[p] - lum[p + W]);
        n += 2;
      }
    }
    const detail = n ? edge / n : 0;

    return { mean, contrast, detail };
  }

  function suggestSettings(stats) {
    const { mean, contrast, detail } = stats;
    const why = [];

    // The canvas is dark with light glyphs, so a mostly-dark photo maps to
    // mostly blank space. Inverting puts the ink where the subject is.
    const invert = mean < 0.38;
    if (invert) why.push('mostly dark, so inverting puts the ink on the subject');

    let charset;
    if (contrast < 0.14) { charset = 'detailed'; why.push('low contrast needs a long ramp to separate tones'); }
    else if (contrast > 0.30) { charset = 'blocks'; why.push('strong contrast reads well as solid blocks'); }
    else { charset = 'standard'; why.push('balanced contrast suits the standard ramp'); }

    // Fine detail needs columns to survive; flat images just get noisy.
    let columns;
    if (detail > 0.08) { columns = 220; why.push('lots of fine detail, so more columns'); }
    else if (detail < 0.03) { columns = 110; why.push('smooth image, fewer columns keeps it clean'); }
    else { columns = 160; }

    return { charset, invert, columns, why };
  }

  function applySuggestion(img) {
    let s;
    try { s = suggestSettings(analyseImage(img)); }
    catch (e) { return; }               // tainted canvas or similar — just skip
    els.charset.value = s.charset;
    els.invert.checked = s.invert;
    els.res.value = String(s.columns);
    track('auto_tune', { charset: s.charset, invert: s.invert, columns: s.columns });
    setStatus('Auto-tuned: ' + s.why[0] + '. Adjust anything below.');
    return s;
  }

  // ---- state + DOM ----
  const $ = (id) => document.getElementById(id);
  const els = {};
  let currentImage = null; // the loaded HTMLImageElement (source)
  let lastResult = null;

  function opts() {
    return {
      columns: +els.res.value,
      charset: CHARSETS[els.charset.value] || CHARSETS.standard,
      invert: els.invert.checked,
      color: els.color.checked,
      fontSize: 12,
      bg: '#040406',
      fg: '#e8fff4',
    };
  }

  function rerender() {
    if (!currentImage) return;
    lastResult = imageToAscii(currentImage, opts());
    renderToCanvas(lastResult, els.canvas, opts());
    els.result.hidden = false;
  }

  function loadFromSrc(src) {
    const img = new Image();
    img.crossOrigin = 'anonymous';
    img.onload = function () {
      currentImage = img;
      // Pick sensible controls before the first render, so what the visitor
      // sees is already the good version rather than a muddy default they
      // have to rescue by hand.
      const tuned = applySuggestion(img);
      rerender();
      if (!tuned) setStatus('');
      els.result.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    };
    img.onerror = function () { setStatus('Could not load that image.', true); };
    img.src = src;
  }

  function setStatus(msg, isErr) {
    els.status.textContent = msg || '';
    els.status.classList.toggle('tool__status--err', !!isErr);
  }

  // ---- AI generate (async: submit → poll, so every request is short) ----
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const SPIN = ['\u280b','\u2819','\u2839','\u2838','\u283c','\u2834','\u2826','\u2827','\u2807','\u280f'];
  let _spinTimer = null;
  function showLoading(on, startedAt) {
    const box = document.getElementById('tool-loading');
    if (!box) return;
    const spin = document.getElementById('tool-loading-spin');
    const secsEl = document.getElementById('tool-loading-secs');
    if (on) {
      box.hidden = false;
      let i = 0;
      if (spin) spin.textContent = SPIN[0];
      if (secsEl) secsEl.textContent = '0s';
      _spinTimer = setInterval(() => {
        if (spin) spin.textContent = SPIN[++i % SPIN.length];
        if (secsEl && startedAt) secsEl.textContent = Math.round((Date.now() - startedAt) / 1000) + 's';
      }, 90);
    } else {
      box.hidden = true;
      if (_spinTimer) { clearInterval(_spinTimer); _spinTimer = null; }
    }
  }

  async function generate() {
    const prompt = els.prompt.value.trim();
    if (!prompt) { setStatus('Type a description first.', true); return; }
    els.generate.disabled = true;
    setStatus('');
    const started = Date.now();
    showLoading(true, started);
    track('ai_generate_start', { size: els.size.value });
    try {
      const token = await awaitTurnstileToken(6000);

      // 1) submit -> task_id (fast, short request)
      const r = await fetch('/api/generate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          prompt: prompt,
          size: els.size.value,
          turnstile_token: token,
        }),
      });
      const sub = await r.json().catch(() => ({}));

      // A used token cannot be replayed, so hand the widget a fresh one either way.
      turnstileReset();

      if (r.status === 429) {
        // The single clearest signal of willingness to pay — do not lose it.
        track('quota_blocked', { size: els.size.value });
        await refreshQuota();
        showLoading(false);
        setStatus(sub.detail || 'Daily free limit reached.', true);
        return;
      }
      if (r.status === 403) {
        showLoading(false);
        setStatus('Could not verify you are human — reload the page and try again.', true);
        track('turnstile_blocked', {});
        return;
      }
      if (!r.ok || !sub.task_id) throw new Error(sub.detail || ('Server error ' + r.status));
      if (typeof sub.remaining === 'number' && quotaInfo) {
        quotaInfo.remaining = sub.remaining;
        renderQuota();
      }

      // 2) poll status every 3s (each poll is short -> never hits the proxy timeout)
      for (;;) {
        await sleep(3000);
        const secs = Math.round((Date.now() - started) / 1000);
        let sd;
        try {
          const st = await fetch('/api/status/' + encodeURIComponent(sub.task_id));
          sd = await st.json().catch(() => ({}));
          if (!st.ok) throw new Error(sd.detail || ('Server error ' + st.status));
        } catch (e) {
          if (secs > 180) throw new Error('timed out');
          continue; // transient network blip while polling -> keep trying
        }
        if (sd.status === 'completed') {
          showLoading(false);
          setStatus('Converting to ASCII…');
          track('ai_generate_done', { seconds: secs, size: els.size.value });
          loadFromSrc(sd.image);
          break;
        }
        if (sd.status === 'failed') throw new Error(sd.error || 'generation failed');
        if (secs > 180) throw new Error('timed out after 180s');
      }
    } catch (e) {
      track('ai_generate_fail', { reason: String(e && e.message || e).slice(0, 100) });
      setStatus('Generation failed: ' + (e.message || e), true);
    } finally {
      showLoading(false);
      els.generate.disabled = false;
    }
  }

  /* ---- minimal ZIP writer ----
     Store mode, no compression: the payloads are PNGs, which are already
     deflated, so compressing again costs CPU and saves nothing. Hand-rolled
     because pulling in JSZip would break this file's zero-dependency rule for
     roughly 90 lines of well-specified format. */
  const CRC_TABLE = (function () {
    const t = new Uint32Array(256);
    for (let i = 0; i < 256; i++) {
      let c = i;
      for (let k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
      t[i] = c >>> 0;
    }
    return t;
  })();

  function crc32(bytes) {
    let c = 0xFFFFFFFF;
    for (let i = 0; i < bytes.length; i++) c = CRC_TABLE[(c ^ bytes[i]) & 0xFF] ^ (c >>> 8);
    return (c ^ 0xFFFFFFFF) >>> 0;
  }

  function makeZip(entries) {
    const enc = new TextEncoder();
    const chunks = [];
    const central = [];
    let offset = 0;

    const u16 = (n) => [n & 0xFF, (n >>> 8) & 0xFF];
    const u32 = (n) => [n & 0xFF, (n >>> 8) & 0xFF, (n >>> 16) & 0xFF, (n >>> 24) & 0xFF];

    // MS-DOS packed date/time, written into both headers (they must agree).
    // Leaving it zero is legal but lists as 1980-00-00, which reads like a
    // corrupt archive to anyone who looks at it.
    const now = new Date();
    const dosTime = (now.getHours() << 11) | (now.getMinutes() << 5) | (now.getSeconds() >> 1);
    const dosDate = ((now.getFullYear() - 1980) << 9) | ((now.getMonth() + 1) << 5) | now.getDate();

    for (const e of entries) {
      const name = enc.encode(e.name);
      const crc = crc32(e.data);
      // Local file header. Version 20, no flags, method 0 (stored).
      const local = [].concat(
        u32(0x04034B50), u16(20), u16(0), u16(0), u16(dosTime), u16(dosDate),
        u32(crc), u32(e.data.length), u32(e.data.length),
        u16(name.length), u16(0)
      );
      chunks.push(new Uint8Array(local), name, e.data);

      central.push([].concat(
        u32(0x02014B50), u16(20), u16(20), u16(0), u16(0), u16(dosTime), u16(dosDate),
        u32(crc), u32(e.data.length), u32(e.data.length),
        u16(name.length), u16(0), u16(0), u16(0), u16(0), u32(0), u32(offset)
      ).concat(Array.from(name)));

      offset += local.length + name.length + e.data.length;
    }

    const dirBytes = central.reduce((a, c) => a.concat(c), []);
    const end = [].concat(
      u32(0x06054B50), u16(0), u16(0),
      u16(entries.length), u16(entries.length),
      u32(dirBytes.length), u32(offset), u16(0)
    );
    chunks.push(new Uint8Array(dirBytes), new Uint8Array(end));
    return new Blob(chunks, { type: 'application/zip' });
  }

  function loadImage(file) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      const url = URL.createObjectURL(file);
      img.onload = () => { URL.revokeObjectURL(url); resolve(img); };
      img.onerror = () => { URL.revokeObjectURL(url); reject(new Error('decode failed')); };
      img.src = url;
    });
  }

  function canvasBytes(canvas) {
    return new Promise((resolve) => {
      canvas.toBlob((b) => b.arrayBuffer().then((a) => resolve(new Uint8Array(a))));
    });
  }

  async function batchConvert(files) {
    const total = files.length;
    const max = ((account && account.costs) || {}).batch_max || 50;
    if (total > max) {
      setStatus(`Batch export takes up to ${max} images at a time — you dropped ${total}.`, true);
      return;
    }
    // Checked before any work happens, then charged for what was actually
    // produced: an unreadable file should not cost anything.
    if (!(await passesGate('batch', total))) return;

    const entries = [];
    const used = new Set();
    let failed = 0;

    for (let i = 0; i < total; i++) {
      const file = files[i];
      setStatus(`Converting ${i + 1} of ${total}…`);
      try {
        const img = await loadImage(file);
        // Each image gets its own tuned settings — a batch is rarely uniform,
        // and one global setting would ruin half of them.
        const s = suggestSettings(analyseImage(img));
        const result = imageToAscii(img, {
          columns: s.columns, charset: CHARSETS[s.charset], invert: s.invert,
          color: els.color.checked,
        });
        const canvas = document.createElement('canvas');
        renderToCanvas(result, canvas, { fontSize: 12, bg: '#040406', fg: '#e8fff4', color: els.color.checked });

        const stem = (file.name || ('image-' + (i + 1))).replace(/\.[^.]+$/, '').replace(/[^\w\-. ]+/g, '_');
        // Two files can share a name once the extension is stripped (a.png and
        // a.webp), and a ZIP with duplicate entries opens to fewer files than
        // it claims. Counting alone isn't enough: the "a-2" we invent could
        // itself be a real filename in the same batch, so keep bumping until
        // the name is actually free.
        let base = stem, n = 1;
        while (used.has(base)) base = stem + '-' + (++n);
        used.add(base);

        entries.push({ name: base + '.png', data: await canvasBytes(canvas) });
        entries.push({ name: base + '.txt', data: new TextEncoder().encode(result.text) });
      } catch (e) {
        failed++;
      }
    }

    if (!entries.length) {
      setStatus('None of those files could be converted — nothing was charged.', true);
      return;
    }
    // Bill for delivered images only, and only hand over the ZIP once the
    // server confirms the debit.
    const billed = total - failed;
    if (account && account.paywall) {
      setStatus(`Charging ${priceHint(costOf('batch', billed))}…`);
      if (!(await charge('batch', billed))) return;
    }

    track('batch_export', { files: total, failed: failed });
    saveBlob(makeZip(entries), 'ascii-batch.zip');
    setStatus(
      failed
        ? `Done — ${billed} converted, ${failed} skipped (unreadable, not charged).`
        : `Done — ${total} images, PNG and text for each.`
    );
  }

  /* ---- extended export formats ----
     These are the paid tier in the plan (export quality/format/scale), but
     until checkout exists they ship free. They are the reason to sign in. */
  function saveBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = filename; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function exportSvg() {
    if (!lastResult) return;
    const fs = 12, cw = fs * 0.6, lh = fs;
    const w = Math.ceil(lastResult.cols * cw);
    const h = Math.ceil(lastResult.rows * lh);
    const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    const rows = lastResult.lines.map((line, y) =>
      `<text x="0" y="${(y * lh + fs * 0.8).toFixed(1)}" xml:space="preserve">${esc(line)}</text>`
    ).join('\n');
    // Vector output: unlike the PNG this stays sharp at any size, which is the
    // point for posters and print.
    const svg =
      `<svg xmlns="http://www.w3.org/2000/svg" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}">\n` +
      `<rect width="100%" height="100%" fill="#040406"/>\n` +
      `<g font-family="ui-monospace, SFMono-Regular, Menlo, monospace" font-size="${fs}" fill="#e8fff4">\n` +
      rows + `\n</g>\n</svg>\n`;
    track('export_svg', { charset: els.charset.value, columns: lastResult.cols });
    saveBlob(new Blob([svg], { type: 'image/svg+xml' }), 'ascii-art.svg');
  }

  function exportAnsi() {
    if (!lastResult) return;
    const colour = els.color.checked;
    const out = lastResult.lines.map((line, y) => {
      if (!colour) return line;
      let s = '';
      for (let x = 0; x < line.length; x++) {
        const c = lastResult.colorRows[y][x];
        s += c ? `\x1b[38;2;${c[0]};${c[1]};${c[2]}m${line[x]}` : line[x];
      }
      return s + '\x1b[0m';        // reset per line or the colour bleeds on
    }).join('\n');
    track('export_ansi', { colour: colour });
    saveBlob(new Blob([out + '\n'], { type: 'text/plain;charset=utf-8' }), 'ascii-art.ans');
  }

  function exportHtml() {
    if (!lastResult) return;
    const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    const body = els.color.checked
      ? lastResult.lines.map((line, y) => {
          let s = '';
          for (let x = 0; x < line.length; x++) {
            const c = lastResult.colorRows[y][x];
            s += c ? `<span style="color:rgb(${c[0]},${c[1]},${c[2]})">${esc(line[x])}</span>` : esc(line[x]);
          }
          return s;
        }).join('\n')
      : esc(lastResult.text);
    const html =
      '<pre style="background:#040406;color:#e8fff4;font:12px/1 ui-monospace,Menlo,monospace;' +
      'padding:16px;overflow:auto">' + body + '</pre>\n';
    track('export_html', { colour: els.color.checked });
    saveBlob(new Blob([html], { type: 'text/html;charset=utf-8' }), 'ascii-art.html');
  }

  async function exportHiRes() {
    if (!lastResult) return;
    if (!(await passesGate('hires', 1))) return;
    if (account && account.paywall && !(await charge('hires', 1))) return;
    // Re-render at 4x the glyph size rather than upscaling the canvas, so the
    // characters stay crisp instead of turning into blurry pixels.
    const big = document.createElement('canvas');
    renderToCanvas(lastResult, big, Object.assign(opts(), { fontSize: 48 }));
    track('export_hires', { width: big.width, height: big.height });
    big.toBlob((b) => saveBlob(b, 'ascii-art-4x.png'));
    setStatus('4x PNG exported.');
  }

  // ---- exports ----
  function downloadPng() {
    if (!lastResult) return;
    track('download_png', { charset: els.charset.value, columns: +els.res.value });
    const a = document.createElement('a');
    a.download = 'ascii-art.png';
    a.href = els.canvas.toDataURL('image/png');
    a.click();
  }
  async function copyText() {
    if (!lastResult) return;
    track('copy_text', { charset: els.charset.value });
    try { await navigator.clipboard.writeText(lastResult.text); setStatus('ASCII text copied to clipboard.'); }
    catch (e) { setStatus('Copy failed — your browser blocked clipboard access.', true); }
  }

  /* ---- account + credits ----
     Rendered only when the server says Google sign-in is actually configured,
     so a half-configured deploy shows nothing rather than a button that 503s. */
  let account = null;   // last /api/me response

  async function refreshAccount() {
    try { account = await (await fetch('/api/me')).json(); }
    catch (e) { account = null; }
    return account;
  }

  function costOf(kind, count) {
    const c = (account && account.costs) || {};
    return kind === 'batch' ? (c.batch_per_image || 1) * (count || 1) : (c.hires || 1);
  }

  /* Advisory only — the server is what actually decides. This exists so we can
     refuse before the browser spends thirty seconds converting a folder the
     visitor cannot pay for. */
  function affordable(cost) {
    return !!(account && account.signed_in && (account.credits || 0) >= cost);
  }

  function priceHint(cost) {
    return cost + (cost === 1 ? ' credit' : ' credits');
  }

  /* Charges for a scale export. Returns true only when the server confirms the
     debit, so a refused payment can never hand over the file. */
  async function charge(kind, count) {
    let r, body;
    try {
      r = await fetch('/api/export/authorize', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind: kind, count: count || 1 }),
      });
      body = await r.json().catch(() => ({}));
    } catch (e) {
      setStatus('Network error — nothing was charged.', true);
      return false;
    }
    if (r.ok) {
      if (account) account.credits = body.credits;
      renderAccount();
      track('export_charged', { kind: kind, spent: body.spent });
      return true;
    }
    setStatus(body.detail || 'Could not authorise this export.', true);
    if (r.status === 401) track('export_gate_signin', { kind: kind });
    if (r.status === 402) { track('export_gate_credits', { kind: kind }); openPacks(); }
    return false;
  }

  /* Gate shared by batch and 4x: signed out -> point at sign-in, short on
     credits -> open the pack menu. Both messages name the price, because
     "sign in to continue" with no number attached reads like a dark pattern. */
  async function passesGate(kind, count) {
    // A drop can beat initAccount()'s /api/me to the punch. Without this the
    // gate would see a null account, read it as "billing not configured" and
    // hand the export over free to whoever is fast with a mouse.
    if (!account) await refreshAccount();
    const cost = costOf(kind, count);
    const what = kind === 'batch' ? 'Batch export' : '4x export';
    // Paywall off, unconfigured, or /api/me unreachable: the feature ships
    // free rather than becoming unusable.
    if (!account || !account.google_configured || !account.paywall) return true;
    if (!account.signed_in) {
      setStatus(`${what} costs ${priceHint(cost)} — sign in to use it. Single exports stay free.`, true);
      track('export_gate_signin', { kind: kind });
      return false;
    }
    if (!affordable(cost)) {
      setStatus(`${what} costs ${priceHint(cost)}, you have ${account.credits || 0}.`, true);
      track('export_gate_credits', { kind: kind });
      openPacks();
      return false;
    }
    return true;
  }

  function openPacks() {
    const menu = document.getElementById('ia-packs');
    if (menu) menu.hidden = false;
  }

  async function buyPack(priceId) {
    setStatus('Opening checkout…');
    try {
      const r = await fetch('/api/checkout/credits', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ price_id: priceId }),
      });
      const body = await r.json().catch(() => ({}));
      if (!r.ok || !body.url) { setStatus(body.detail || 'Checkout is unavailable right now.', true); return; }
      track('checkout_start', { price_id: priceId });
      location.href = body.url;
    } catch (e) { setStatus('Could not reach checkout.', true); }
  }

  function renderAccount() {
    const host = document.getElementById('ia-account');
    if (!host || !account || !account.google_configured) return;

    if (account.signed_in && account.user) {
      const who = account.user.name || account.user.email || 'Signed in';
      const packs = account.packs || [];
      host.innerHTML =
        '<span class="ia-account-who"></span>' +
        '<span class="ia-account-credits" id="ia-credits"></span>' +
        (packs.length ? '<button type="button" class="ia-account-btn" id="ia-buy">buy credits</button>' : '') +
        '<button type="button" class="ia-account-btn" id="ia-signout">sign out</button>' +
        (packs.length ? '<span class="ia-packs" id="ia-packs" hidden></span>' : '');
      host.querySelector('.ia-account-who').textContent = who;
      document.getElementById('ia-credits').textContent =
        (account.credits || 0) + ' credits';

      if (packs.length) {
        const menu = document.getElementById('ia-packs');
        packs.forEach((p) => {
          const b = document.createElement('button');
          b.type = 'button';
          b.className = 'ia-account-btn';
          b.textContent = p.credits + ' credits';
          b.addEventListener('click', () => buyPack(p.price_id));
          menu.appendChild(b);
        });
        document.getElementById('ia-buy').addEventListener('click', () => {
          menu.hidden = !menu.hidden;
        });
      }
      document.getElementById('ia-signout').addEventListener('click', async () => {
        track('sign_out', {});
        try { await fetch('/api/auth/logout', { method: 'POST' }); } catch (e) { /* noop */ }
        location.reload();
      });
    } else {
      host.innerHTML = '<a class="ia-account-btn" href="/api/auth/google">sign in with Google</a>';
      host.querySelector('a').addEventListener('click', () => track('sign_in_start', {}));
    }
    host.hidden = false;
  }

  async function initAccount() {
    if (!document.getElementById('ia-account')) return;
    await refreshAccount();
    renderAccount();
    labelPaidButtons();

    // Coming back from Stripe: the webhook may land either side of the
    // redirect, so re-read the balance instead of trusting the query string.
    const q = new URLSearchParams(location.search).get('purchase');
    if (q === 'success') {
      setStatus('Payment received — credits are being added.');
      track('purchase_return', { result: 'success' });
      setTimeout(async () => { await refreshAccount(); renderAccount(); }, 2500);
    } else if (q === 'cancelled') {
      setStatus('Checkout cancelled — nothing was charged.');
      track('purchase_return', { result: 'cancelled' });
    }
  }

  /* Price the paid buttons from the server's numbers so they never drift from
     what the visitor is actually charged. */
  function labelPaidButtons() {
    if (!account || !account.google_configured || !account.paywall) return;
    const hires = document.getElementById('tool-hires');
    if (hires) hires.title = '4x hi-res PNG — ' + priceHint(costOf('hires'));
    const hint = document.getElementById('tool-batch-hint');
    if (hint) {
      const per = (account.costs || {}).batch_per_image || 1;
      hint.textContent =
        'Drop several images at once for a ZIP — ' + priceHint(per) + ' per image.';
      hint.hidden = false;
    }
  }

  // ---- init ----
  function init() {
    [
      'tool-file', 'tool-drop', 'tool-prompt', 'tool-size', 'tool-generate',
      'tool-status', 'tool-canvas', 'tool-result', 'tool-res', 'tool-charset',
      'tool-invert', 'tool-color', 'tool-download', 'tool-copy',
    ].forEach((id) => { els[id.replace('tool-', '')] = $(id); });
    els.file = $('tool-file');
    if (!els.canvas) return; // tool not on this page

    // mode tabs
    document.querySelectorAll('.tool__mode').forEach((btn) => {
      btn.addEventListener('click', () => {
        document.querySelectorAll('.tool__mode').forEach((b) => b.classList.toggle('tool__mode--active', b === btn));
        document.querySelectorAll('.tool__panel').forEach((p) => { p.hidden = p.dataset.panel !== btn.dataset.mode; });
        // Only pay for the quota call and the Turnstile script when the AI
        // panel is actually opened.
        if (btn.dataset.mode === 'ai') prepareAiPanel();
      });
    });

    // upload
    els.drop.addEventListener('click', () => els.file.click());
    els.file.addEventListener('change', (e) => {
      const list = e.target.files;
      if (!list || !list.length) return;
      if (list.length > 1) { batchConvert(Array.from(list)); return; }
      track('upload_image', { source: 'browse' });
      loadFromSrc(URL.createObjectURL(list[0]));
    });
    ['dragover', 'dragenter'].forEach((ev) => els.drop.addEventListener(ev, (e) => { e.preventDefault(); els.drop.classList.add('tool__drop--over'); }));
    ['dragleave', 'drop'].forEach((ev) => els.drop.addEventListener(ev, (e) => { e.preventDefault(); els.drop.classList.remove('tool__drop--over'); }));
    els.drop.addEventListener('drop', (e) => {
      const imgs = Array.from(e.dataTransfer.files || []).filter((f) => f.type.startsWith('image/'));
      if (!imgs.length) return;
      if (imgs.length > 1) { batchConvert(imgs); return; }
      track('upload_image', { source: 'drop' });
      loadFromSrc(URL.createObjectURL(imgs[0]));
    });

    // ai
    els.generate.addEventListener('click', generate);

    // controls
    ['res', 'charset', 'invert', 'color'].forEach((k) => {
      els[k].addEventListener('input', rerender);
      els[k].addEventListener('change', rerender);
    });
    // Which of the 40 ramps people actually pick decides what we build next.
    els.charset.addEventListener('change', () => track('charset_change', { charset: els.charset.value }));
    initAccount();

    els.download.addEventListener('click', downloadPng);
    const bind = (id, fn) => { const el = document.getElementById(id); if (el) el.addEventListener('click', fn); };
    bind('tool-hires', exportHiRes);
    bind('tool-svg', exportSvg);
    bind('tool-html', exportHtml);
    bind('tool-ansi', exportAnsi);
    els.copy.addEventListener('click', copyText);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
