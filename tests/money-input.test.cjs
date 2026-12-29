const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function setup() {
  const handlers = {};
  const field = {
    matches: selector => selector === 'input[data-money]',
    setSelectionRange(start, end, direction) {
      this.selectionStart = start;
      this.selectionEnd = end;
      this.selectionDirection = direction;
    },
  };
  const document = {
    activeElement: field,
    querySelectorAll: () => [field],
    addEventListener(type, handler) { handlers[type] = handler; },
  };
  const source = fs.readFileSync(path.join(__dirname, '../app/static/money-input.js'), 'utf8');
  vm.runInNewContext(source, { window: {}, document, setInterval() {}, setTimeout() {} });

  function edit(value, start, inputType = 'insertText', end = start) {
    field.value = value;
    field.setSelectionRange(start, end, end === start ? 'none' : 'backward');
    handlers.input({ target: field, inputType });
    return [field.value, field.selectionStart, field.selectionEnd];
  }
  return { field, handlers, edit };
}

test('caret follows digits when grouping changes in the middle of an amount', () => {
  const { edit } = setup();
  assert.deepEqual(edit('192 345,67', 2), ['192 345,67', 2, 2]);
  assert.deepEqual(edit('1982 345,67', 3), ['1 982 345,67', 4, 4]);
  assert.deepEqual(edit(' 982 345,67', 0, 'deleteContentBackward'), ['982 345,67', 0, 0]);
  assert.deepEqual(edit('0001234', 5), ['1 234', 3, 3]);
});

test('Backspace and Delete can cross a grouping space without getting stuck', () => {
  const { edit } = setup();
  assert.deepEqual(edit('12345,67', 2, 'deleteContentBackward'), ['12 345,67', 2, 2]);
  assert.deepEqual(edit('12345,67', 2, 'deleteContentForward'), ['12 345,67', 3, 3]);
});

test('cut, paste and decimal edits keep the insertion point', () => {
  const { edit } = setup();
  assert.deepEqual(edit('1 45,67', 1, 'deleteByCut'), ['145,67', 1, 1]);
  assert.deepEqual(edit('198 765 ₽45,67', 8, 'insertFromPaste'), ['19 876 545,67', 8, 8]);
  assert.deepEqual(edit('12\u00a0345.67 ₽', 11, 'insertFromPaste'), ['12 345,67', 9, 9]);
  assert.deepEqual(edit('.7', 1), ['0,7', 2, 2]);
  assert.deepEqual(edit('12 345,987', 8), ['12 345,98', 8, 8]);
});

test('formatting preserves both ends and direction of a selection', () => {
  const { field, edit } = setup();
  assert.deepEqual(edit('1234567.89', 2, 'insertReplacementText', 9), ['1 234 567,89', 3, 11]);
  assert.equal(field.selectionDirection, 'backward');
});

test('mobile keyboard composition is left alone until committed', () => {
  const { field, handlers } = setup();
  field.value = '1234.5';
  field.setSelectionRange(5, 5, 'none');
  handlers.input({ target: field, isComposing: true });
  assert.equal(field.value, '1234.5');
  handlers.compositionend({ target: field });
  assert.equal(field.value, '1 234,5');
  assert.equal(field.selectionStart, 6);
  handlers.blur({ target: field });
  assert.equal(field.value, '1\u00a0234,50');
});
