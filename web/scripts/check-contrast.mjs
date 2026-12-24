// Colour contrast check (8b-3 review, item 2). Reads the theme tokens from src/styles.css and
// fails if any text colour is under 4.5:1 on the surfaces it sits on, or a chart mark under 3:1
// (WCAG 2.1 AA). Prints every ratio, for ADR-017. Run: node scripts/check-contrast.mjs
import { readFileSync } from 'node:fs';

const css = readFileSync(new URL('../src/styles.css', import.meta.url), 'utf8');

function tokens(selector) {
  const start = css.indexOf(selector);
  const body = css.slice(css.indexOf('{', start) + 1, css.indexOf('}', start));
  return Object.fromEntries(
    [...body.matchAll(/--([a-z0-9-]+):\s*(#[0-9a-f]{6})/gi)].map(([, k, v]) => [k, v]),
  );
}

function luminance(hex) {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255);
  const f = (c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
}

function ratio(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

/** Alpha blend of fg over bg, for the shaded band above the threshold (opacity 0.55). */
function blend(fg, bg, alpha) {
  const ch = (hex, i) => parseInt(hex.slice(i, i + 2), 16);
  return (
    '#' +
    [1, 3, 5]
      .map((i) => Math.round(ch(fg, i) * alpha + ch(bg, i) * (1 - alpha)))
      .map((v) => v.toString(16).padStart(2, '0'))
      .join('')
  );
}

const TEXT = 4.5;
const MARK = 3;
// [foreground, background, minimum]: every pairing the page uses.
const PAIRS = [
  ...['text', 'text-2'].flatMap((fg) =>
    ['bg', 'surface', 'surface-2', 'alert-row', 'alert-soft', 'warn-soft', 'info-soft'].map(
      (bg) => [fg, bg, TEXT],
    ),
  ),
  ...['accent', 'alert', 'warn', 'ok', 'info'].flatMap((fg) =>
    ['bg', 'surface', 'surface-2'].map((bg) => [fg, bg, TEXT]),
  ),
  ['alert', 'alert-soft', TEXT],
  ['accent', 'accent-soft', TEXT],
  ['warn', 'warn-soft', TEXT],
  ['ok', 'ok-soft', TEXT],
  ['info', 'info-soft', TEXT],
  ['surface', 'accent', TEXT],
  ['dot', 'surface', MARK],
  ['alert', 'surface', MARK],
  ['dot', 'band', MARK],
  ['alert', 'band', MARK],
];

let failed = 0;
for (const [name, selector] of [
  ['light', ':root {'],
  ['dark', ":root[data-theme='dark']"],
]) {
  const t = tokens(selector);
  t.band = blend(t['alert-soft'], t.surface, 0.55);
  console.log(`${name} theme`);
  for (const [fg, bg, min] of PAIRS) {
    const r = ratio(t[fg], t[bg]);
    const ok = r >= min;
    failed += ok ? 0 : 1;
    console.log(`  ${ok ? 'ok  ' : 'FAIL'} ${fg} on ${bg}: ${r.toFixed(2)} (min ${min})`);
  }
}

// The dark tokens are written twice (the switch, and the system setting); they must match.
const dark = tokens(":root[data-theme='dark']");
const system = tokens(":root:not([data-theme='light'])");
const drift = Object.keys(dark).filter((k) => dark[k] !== system[k]);
if (drift.length > 0) {
  console.log(`FAIL dark tokens differ between the switch and the system setting: ${drift}`);
  failed += 1;
}

console.log(failed === 0 ? '\nall contrast checks passed' : `\n${failed} contrast checks failed`);
process.exit(failed === 0 ? 0 : 1);
