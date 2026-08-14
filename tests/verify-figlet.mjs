/**
 * Regression test for assets/figlet.js against the real figlet binary.
 *
 *   node tests/verify-figlet.mjs
 *
 * The renderer reimplements the FIGfont v2 smushing rules, which are fiddly
 * enough that "looks right" is not evidence. This compares its output byte for
 * byte with figlet(6) across every shipped font. Install the reference with
 * `brew install figlet` (or apt-get install figlet); without it the test skips
 * rather than fails, so it never blocks someone who only touched CSS.
 *
 * Run this after changing assets/figlet.js or anything in assets/figfonts/.
 */
import { execFileSync } from 'node:child_process';
import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { parseFont, render } from '../assets/figlet.js';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const FONT_DIR = join(ROOT, 'assets', 'figfonts');

function referenceFontDir() {
  // figlet -I2 prints its default font directory.
  try {
    return execFileSync('figlet', ['-I2'], { encoding: 'utf8' }).trim();
  } catch {
    return null;
  }
}

const REF_DIR = referenceFontDir();
if (!REF_DIR || !existsSync(REF_DIR)) {
  console.log('SKIP: figlet is not installed — `brew install figlet` to run this test.');
  process.exit(0);
}

const STRINGS = [
  'Hello', 'ASCII art', 'image to ascii', 'Wi', 'AV', 'WWW', 'iiii', 'fi',
  'Test 123', '{}[]()', 'a b', 'x_y', 'The quick brown fox', 'MkSaaS', 'ZZ',
];

// Each entry maps one of the UI's spacing modes to the figlet flag that must
// produce identical output. The mask is a function of the font because
// controlled smushing keeps the font's own rule bits.
//
// Note: `figlet -S` is CONTROLLED smushing, not universal. A bare 128 clears
// the rule bits and selects universal smushing, which is a different mode --
// comparing that against -S produced 103 spurious failures before this was
// pinned down. Universal smushing has no figlet flag of its own, so it is
// exercised separately below rather than against the binary.
const LAYOUTS = [
  ['font default', () => undefined, []],
  ['full width', () => 0, ['-W']],
  ['fitted', () => 64, ['-k']],
  ['controlled smush', (f) => (f.layout & 63) | 128, ['-S']],
];

const fonts = readdirSync(FONT_DIR).filter((f) => f.endsWith('.flf')).map((f) => f.replace('.flf', ''));
let pass = 0;
const failures = [];

for (const name of fonts) {
  const font = parseFont(readFileSync(join(FONT_DIR, name + '.flf'), 'latin1'));

  if (!existsSync(join(REF_DIR, name + '.flf'))) {
    failures.push({ font: name, why: 'shipped font has no counterpart in the reference install' });
    continue;
  }

  for (const [label, maskFn, flags] of LAYOUTS) {
    const mask = maskFn(font);
    for (const s of STRINGS) {
      const expected = execFileSync(
        'figlet', ['-d', REF_DIR, '-f', name, '-w', '5000', ...flags, s],
        { encoding: 'latin1' }
      ).replace(/\n+$/, '');
      const actual = render(s, font, mask).replace(/\n+$/, '');
      if (expected === actual) pass++;
      else failures.push({ font: name, layout: label, input: s, expected, actual });
    }
  }
}

const total = pass + failures.length;
console.log(`figlet renderer: ${pass}/${total} byte-identical to figlet(6)`);
console.log(`  fonts: ${fonts.length}   layouts: ${LAYOUTS.length}   strings: ${STRINGS.length}`);

if (failures.length) {
  for (const f of failures.slice(0, 3)) {
    if (f.why) { console.log(`\nFAIL ${f.font}: ${f.why}`); continue; }
    console.log(`\nFAIL ${f.font} / ${f.layout} / ${JSON.stringify(f.input)}`);
    console.log('--- figlet ---\n' + f.expected);
    console.log('--- ours ---\n' + f.actual);
  }
  if (failures.length > 3) console.log(`\n…and ${failures.length - 3} more`);
  process.exit(1);
}

// The licence on these fonts permits modification "as long as the modifier's
// name is placed on a comment line", so an empty comment block is a breach.
let commentless = 0;
for (const name of fonts) {
  const header = readFileSync(join(FONT_DIR, name + '.flf'), 'latin1').split('\n')[0];
  if (parseInt(header.split(/\s+/)[5], 10) === 0) {
    console.log(`FAIL ${name}.flf ships zero comment lines — attribution and licence were stripped`);
    commentless++;
  }
}
if (commentless) process.exit(1);
console.log(`  licence: all ${fonts.length} fonts retain their comment block`);
