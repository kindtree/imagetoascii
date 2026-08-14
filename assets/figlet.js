// minifiglet.js — minimal FIGfont v2 renderer, horizontal axis only, LTR.
// Spec: FIGfont Version 2 FIGfont and FIGdriver Standard (Cowan/Burton, 1996-97)
// Smush algorithm ported from figlet.c (smushem/smushamt/addchar), BSD-3.
const SM_EQUAL = 1, SM_LOWLINE = 2, SM_HIERARCHY = 4, SM_PAIR = 8,
      SM_BIGX = 16, SM_HARDBLANK = 32, SM_KERN = 64, SM_SMUSH = 128;

const REQUIRED = (() => {
  const a = [];
  for (let c = 32; c <= 126; c++) a.push(c);
  return a.concat([196, 214, 220, 228, 246, 252, 223]);
})();

function stripEndmark(line) {
  // "eliminate the last block of consecutive equal characters from each line"
  if (!line.length) return line;
  const last = line[line.length - 1];
  let end = line.length;
  while (end > 0 && line[end - 1] === last) end--;
  return line.slice(0, end);
}

export function parseFont(data) {
  const lines = data.split('\n');
  const head = lines[0].split(/\s+/);
  if (head[0].slice(0, 5) !== 'flf2a') throw new Error('not a FIGfont v2 file');
  const f = {
    hardBlank: head[0][5],
    height: +head[1],
    baseline: +head[2],
    maxLength: +head[3],
    oldLayout: +head[4],
    commentLines: +head[5],
    printDirection: head.length > 6 ? +head[6] : 0,
    fullLayout: head.length > 7 ? +head[7] : null,
    chars: {},
  };
  // Derive layout mask when Full_Layout is absent (older fonts).
  f.layout = f.fullLayout !== null && !isNaN(f.fullLayout)
    ? f.fullLayout
    // NB: figlet.c uses & 31, dropping SM_HARDBLANK (32) — see loadfontchar()
    : (f.oldLayout === 0 ? SM_KERN : f.oldLayout < 0 ? 0 : (f.oldLayout & 31) | SM_SMUSH);

  let i = 1 + f.commentLines;
  const take = (code) => {
    const glyph = [];
    for (let r = 0; r < f.height; r++) glyph.push(stripEndmark(lines[i + r].replace(/\r$/, '')));
    i += f.height;
    f.chars[code] = glyph;
  };
  for (const code of REQUIRED) { if (i + f.height > lines.length) break; take(code); }
  // Code-tagged characters: "<code> [comment]" line, then Height lines.
  while (i + f.height < lines.length + 1) {
    const tag = lines[i];
    if (tag === undefined || !tag.trim()) break;
    const m = /^\s*(-?0[xX][0-9a-fA-F]+|-?0[0-7]+|-?\d+)/.exec(tag);
    if (!m) break;
    i++;
    take(parseInt(m[1], m[1].replace('-', '').startsWith('0x') || m[1].replace('-', '').startsWith('0X')
      ? 16 : (/^-?0[0-7]/.test(m[1]) ? 8 : 10)));
  }
  return f;
}

function smushem(l, r, f, prevW, currW) {
  if (l === ' ') return r;
  if (r === ' ') return l;
  if (prevW < 2 || currW < 2) return null;      // no overlap onto 1-wide glyphs
  if ((f.layout & SM_SMUSH) === 0) return null; // kerning only
  if ((f.layout & 63) === 0) {                  // universal smushing
    if (l === f.hardBlank) return r;
    if (r === f.hardBlank) return l;
    return r;                                   // latter char wins (LTR)
  }
  if (f.layout & SM_HARDBLANK) { if (l === f.hardBlank && r === f.hardBlank) return l; }
  if (l === f.hardBlank || r === f.hardBlank) return null;
  if (f.layout & SM_EQUAL) { if (l === r) return l; }
  if (f.layout & SM_LOWLINE) {
    if (l === '_' && '|/\\[]{}()<>'.includes(r)) return r;
    if (r === '_' && '|/\\[]{}()<>'.includes(l)) return l;
  }
  if (f.layout & SM_HIERARCHY) {
    const cls = ['|', '/\\', '[]', '{}', '()', '<>'];
    const ci = (c) => cls.findIndex((s) => s.includes(c));
    const a = ci(l), b = ci(r);
    if (a >= 0 && b >= 0 && a !== b) return a < b ? r : l;
  }
  if (f.layout & SM_PAIR) {
    for (const [x, y] of [['[', ']'], ['{', '}'], ['(', ')']]) {
      if ((l === x && r === y) || (l === y && r === x)) return '|';
    }
  }
  if (f.layout & SM_BIGX) {
    if (l === '/' && r === '\\') return '|';
    if (l === '\\' && r === '/') return 'Y';
    if (l === '>' && r === '<') return 'X';
  }
  return null;
}

function smushAmount(out, glyph, f, prevW, currW) {
  if ((f.layout & (SM_SMUSH | SM_KERN)) === 0) return 0;
  const outLen = out[0].length;
  let maxSmush = currW;
  for (let row = 0; row < f.height; row++) {
    const line = out[row];
    let linebd = line.length;
    let ch1 = '';
    while (linebd > 0) { ch1 = line[linebd - 1]; if (ch1 !== ' ') { linebd--; break; } linebd--; ch1 = ''; }
    let charbd = 0, ch2 = '';
    while (charbd < glyph[row].length && glyph[row][charbd] === ' ') charbd++;
    ch2 = glyph[row][charbd] || '';
    let amt = charbd + outLen - 1 - linebd;
    if (!ch1 || ch1 === ' ') amt++;
    else if (ch2 && smushem(ch1, ch2, f, prevW, currW) !== null) amt++;
    if (amt < maxSmush) maxSmush = amt;
  }
  return maxSmush < 0 ? 0 : maxSmush;
}

// layoutOverride: pass a FIGfont layout mask to override the font's own.
//   0   full width      64  fitted (kerning only)     128 universal smushing
//   (f.layout & 63) | 128  controlled smushing
// Omit it to use whatever the font declares.
export function render(text, font, layoutOverride) {
  const f = layoutOverride == null ? font : { ...font, layout: layoutOverride };
  const out = new Array(f.height).fill('');
  let prevW = 0;
  for (const ch of text) {
    const glyph = f.chars[ch.codePointAt(0)] || f.chars[0];
    if (!glyph) continue;
    const currW = glyph[0].length;
    const n = smushAmount(out, glyph, f, prevW, currW);
    for (let row = 0; row < f.height; row++) {
      let line = out[row];
      for (let k = 0; k < n; k++) {
        let col = line.length - n + k;
        if (col < 0) col = 0;
        if (col >= line.length) continue; // nothing there yet (leading trim of 1st glyph)
        const s = smushem(line[col], glyph[row][k], f, prevW, currW);
        line = line.slice(0, col) + (s === null ? line[col] : s) + line.slice(col + 1);
      }
      out[row] = line + glyph[row].slice(n);
    }
    prevW = currW;
  }
  return out.map((l) => l.split(f.hardBlank).join(' ')).join('\n');
}
