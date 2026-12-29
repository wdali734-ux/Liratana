const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('index.html', 'utf8');

const roundStart = html.indexOf('function roundTo(value, decimals)');
const normalizationStart = html.indexOf('/* ===== Data normalization');
const formattingSource = html.slice(roundStart, normalizationStart);
const formatDisplayMatch = html.match(/function formatDisplayPrice\(value\) \{[\s\S]*?\n\}/);

assert.ok(formatDisplayMatch, 'formatDisplayPrice must exist');

const context = vm.createContext({});
vm.runInContext(
  'function validPositive(value) { return typeof value === "number" && Number.isFinite(value) && value > 0; }\n' +
  formattingSource + '\n' + formatDisplayMatch[0],
  context
);

assert.equal(context.formatDisplayPrice(142.5), '١٤٢٫٥');
assert.equal(context.formatDisplayPrice(141.75), '١٤١٫٧٥');
assert.equal(context.formatDisplayPrice(143), '١٤٣');
assert.equal(context.formatDisplayPrice(0), '—');
