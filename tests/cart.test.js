const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');

function loadFunctions(names) {
  const declarations = names.map(name => {
    const match = html.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}`));
    assert.ok(match, `Expected ${name} to be declared in index.html`);
    return match[0];
  });
  const context = vm.createContext({});
  vm.runInContext('const CART_MAX_QTY = 999;', context);
  vm.runInContext(`${declarations.join('\n')}\nthis.result = {${names.join(',')}};`, context);
  return context.result;
}

test('calculateCartTotal multiplies quantity by price and ignores invalid entries', () => {
  const {calculateCartTotal} = loadFunctions([
    'normalizeCartQuantity',
    'toFiniteNumber',
    'validPositive',
    'roundTo',
    'calculateCartLineTotal',
    'calculateCartTotal'
  ]);

  const items = [
    {id: 'item-potato', price: 6500, qty: 2},
    {id: 'item-bread', price: 4000, qty: 3},
    {id: 'item-bad-price', price: null, qty: 2},
    {id: 'item-bad-qty', price: 9000, qty: 0}
  ];

  assert.equal(calculateCartTotal(items), 25000);
  assert.equal(calculateCartTotal([]), 0);
  assert.equal(calculateCartTotal(null), 0);
});

test('cart quantity controls increment, decrement, clamp and remove items without mutating input', () => {
  const {changeCartQuantity, setCartQuantity} = loadFunctions([
    'normalizeCartQuantity',
    'changeCartQuantity',
    'setCartQuantity'
  ]);

  const original = [
    {id: 'item-potato', key: 'خضار وفواكه::البطاطا', qty: 1, price: 6500},
    {id: 'item-bread', key: 'مخابز::ربطة الخبز التمويني', qty: 2, price: 4000}
  ];

  const increased = changeCartQuantity(original, 'item-potato', 1);
  assert.equal(increased.find(item => item.id === 'item-potato').qty, 2);
  assert.equal(original.find(item => item.id === 'item-potato').qty, 1);

  const decreased = changeCartQuantity(increased, 'item-potato', -1);
  assert.equal(decreased.find(item => item.id === 'item-potato').qty, 1);

  const removed = changeCartQuantity(original, 'item-potato', -1);
  assert.equal(removed.length, 1);
  assert.equal(removed[0].id, 'item-bread');

  const clamped = setCartQuantity(original, 'item-bread', 5000);
  assert.equal(clamped.find(item => item.id === 'item-bread').qty, 999);

  const cleared = setCartQuantity(original, 'item-bread', 0);
  assert.equal(cleared.length, 1);
  assert.equal(cleared[0].id, 'item-potato');
});

test('price refresh reconciles cart and calculates the total difference', () => {
  const {calculateCartTotal, calculateCartTotalChange, reconcileCartItems} = loadFunctions([
    'normalizeCartQuantity',
    'toFiniteNumber',
    'validPositive',
    'roundTo',
    'calculateCartLineTotal',
    'calculateCartTotal',
    'calculateCartTotalChange',
    'itemKey',
    'cartItemIdentity',
    'findLiveCartItem',
    'reconcileCartItems'
  ]);

  const savedCart = [
    {id: 'item-potato', key: 'خضار وفواكه::البطاطا', n: 'البطاطا', c: 'خضار وفواكه', unit: 'k.g', city: null, price: 6500, qty: 2, missing: false},
    {id: 'item-old', key: 'مواد غذائية::سلعة قديمة', n: 'سلعة قديمة', c: 'مواد غذائية', unit: 'قطعة', city: null, price: 1500, qty: 1, missing: false}
  ];
  const previousTotal = calculateCartTotal(savedCart);
  assert.equal(previousTotal, 14500);

  const liveItems = [
    {id: 'item-potato', n: 'البطاطا', c: 'خضار وفواكه', p: 7000, unit: 'k.g', city: null}
  ];
  const reconciled = reconcileCartItems(savedCart, liveItems);
  assert.equal(reconciled[0].price, 7000);
  assert.equal(reconciled[0].missing, false);
  assert.equal(reconciled[1].missing, true);
  assert.equal(reconciled[1].price, 1500);
  assert.equal(reconciled[1].n, 'سلعة قديمة');

  const currentTotal = calculateCartTotal(reconciled);
  assert.equal(currentTotal, 15500);

  const change = calculateCartTotalChange(currentTotal, previousTotal);
  assert.equal(change.direction, 'up');
  assert.equal(change.diff, 1000);
  assert.equal(change.absDiff, 1000);
  assert.equal(change.percentage, 6.9);

  const down = calculateCartTotalChange(9000, 10000);
  assert.equal(down.direction, 'down');
  assert.equal(down.absDiff, 1000);

  const same = calculateCartTotalChange(14500, 14500);
  assert.equal(same.direction, 'same');
  assert.equal(same.diff, 0);
});

test('buildCartSummaryText lists item name, quantity, unit price and final total', () => {
  const {buildCartSummaryText} = loadFunctions([
    'normalizeCartQuantity',
    'toFiniteNumber',
    'validPositive',
    'roundTo',
    'buildCartSummaryText'
  ]);

  const text = buildCartSummaryText(
    [
      {n: 'البطاطا', unit: 'k.g', price: 6500, qty: 2, missing: false},
      {n: 'الخبز', unit: 'ربطة', price: 4000, qty: 1, missing: true}
    ],
    17000,
    {
      formatPrice: value => `${value} ل.س`,
      formatQty: value => String(value)
    }
  );

  assert.match(text, /البطاطا/);
  assert.match(text, /2 × 6500 ل\.س = 13000 ل\.س/);
  assert.match(text, /الخبز/);
  assert.match(text, /آخر سعر معروف/);
  assert.match(text, /الإجمالي: 17000 ل\.س/);
  assert.match(text, /عدد المواد: 2/);
});
