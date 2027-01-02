const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');

function loadFunctions(names, overrides = {}) {
  const declarations = names.map(name => {
    const match = html.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}`));
    assert.ok(match, `Expected ${name} to be declared in index.html`);
    return match[0];
  });
  const {forceFallback, ...globals} = overrides;
  const context = vm.createContext({...globals});
  if (forceFallback) {
    vm.runInContext('Number.prototype.toLocaleString = function () { throw new Error("forced fallback"); };', context);
  }
  vm.runInContext(`${declarations.join('\n')}\nthis.result = {${names.join(',')}};`, context);
  return context.result;
}

test('formatNumber groups thousands in Arabic digits', () => {
  const {formatNumber} = loadFunctions(['roundTo', 'formatNumber']);
  assert.equal(formatNumber(14250, 0), '١٤٬٢٥٠');
});

test('formatNumber fallback preserves integer zeros', () => {
  const {formatNumber} = loadFunctions(['roundTo', 'formatNumber'], {forceFallback: true});
  assert.equal(formatNumber(14250, 0), '14250');
});

test('scheduled update is stale after yesterday evening run was missed', () => {
  const {isScheduledUpdateStale} = loadFunctions(
    ['isScheduledUpdateStale'],
    {STALE_AFTER_MS: 60 * 60 * 1000}
  );
  const now = Date.parse('2026-04-15T07:30:00Z'); // 10:30 in Damascus
  const updatedAt = Date.parse('2026-04-14T15:10:00Z'); // before yesterday's 18:11 run
  assert.equal(isScheduledUpdateStale(updatedAt, now), true);
});
