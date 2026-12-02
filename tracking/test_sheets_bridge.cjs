// SPDX-FileCopyrightText: 2026 System Rich contributors
// SPDX-License-Identifier: AGPL-3.0-only

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, 'sheets-bridge.gs'), 'utf8');
const token = 'a'.repeat(64);
const id = 'test-sheet';

function fixture(bound, readValues = [['verified']], titles = ['Входящие', 'События']) {
  const calls = [];
  const values = {
    get(...args) {
      calls.push(['read', ...args]);
      return {values: Array.isArray(readValues) ? readValues : readValues[args[1]]};
    },
    batchGet(book, options) {
      calls.push(['batchGet', book, options]);
      return {valueRanges: options.ranges.map(range => ({values: readValues[range] || []}))};
    },
    append(...args) {
      calls.push(['append', ...args]);
      return {updates: {updatedRows: 1}};
    },
    update(...args) {
      calls.push(['update', ...args]);
      const manifest = /^('(?:Манифест|Правило)'!)A([0-9]+):C[0-9]+$/.exec(args[2]);
      if (manifest && !Array.isArray(readValues)) {
        readValues[manifest[1] + 'A7:D50'][Number(manifest[2]) - 7] = args[0].values[0];
      }
    },
  };
  const properties = {RX_BRIDGE_TOKEN: token, RX_SPREADSHEET_ID: id, RX_BOUND_SPREADSHEET_IDS: bound};
  const context = vm.createContext({
    Sheets: {Spreadsheets: {
      Values: values,
      get: () => ({sheets: titles.map((title, sheetId) => ({properties: {title, sheetId}}))}),
      batchUpdate: (...args) => calls.push(['batch', ...args]),
    }},
    LockService: {getScriptLock: () => ({waitLock() {}, releaseLock() {}})},
    PropertiesService: {getScriptProperties: () => ({getProperty: name => properties[name]})},
    ContentService: {
      MimeType: {JSON: 'json'},
      createTextOutput: text => ({setMimeType: () => text}),
    },
  });
  vm.runInContext(source, context);
  const post = body => JSON.parse(context.doPost({postData: {contents: JSON.stringify({
    token, spreadsheet_id: id, operation: 'read', range: "'Входящие'!A1:H1", ...body,
  })}}));
  return {post, calls};
}

test('permits scoped reads and rejects an invalid key, different file, and other ranges', () => {
  const {post, calls} = fixture();
  assert.deepEqual(post(), {values: [['verified']]});
  assert.equal(calls[0][1], id);
  assert.equal(calls[0][3].valueRenderOption, 'UNFORMATTED_VALUE');
  assert.deepEqual(post({token: 'b'.repeat(64)}), {error: 'denied'});
  assert.deepEqual(post({spreadsheet_id: 'other-sheet'}), {error: 'denied'});
  assert.deepEqual(post({range: "'Входящие'!A1:Z500"}), {error: 'unsupported operation'});
  assert.equal(calls.length, 1);
});

test('serves the exact additional spreadsheet only with the existing bridge token', () => {
  const {post, calls} = fixture('["private-control"]');
  assert.deepEqual(post({spreadsheet_id: 'private-control'}), {values: [['verified']]});
  assert.equal(calls[0][1], 'private-control');
  assert.deepEqual(post({spreadsheet_id: 'private-control-other'}), {error: 'denied'});
  assert.deepEqual(post({spreadsheet_id: 'private-control', token: 'b'.repeat(64)}), {error: 'denied'});
  assert.deepEqual(post({spreadsheet_id: 'private-control', range: "'Faces'!A1:Z500"}), {error: 'unsupported operation'});
  assert.equal(calls.length, 1);
});

test('writes as literal data and rejects a write to the header', () => {
  const {post, calls} = fixture();
  const rows = [['tg-fixture', 46700, 'test', '=1+1', '', '', '', '']];
  assert.deepEqual(post({operation: 'append', range: "'Входящие'!A:H", rows}), {updated_rows: 1});
  assert.equal(calls[0][1].values[0][3], '=1+1');
  assert.equal(calls[0][4].valueInputOption, 'RAW');
  assert.deepEqual(post({operation: 'update', range: "'Входящие'!F1", rows: [['bad']]}),
                   {error: 'unsupported operation'});
  assert.deepEqual(post({operation: 'update', range: "'Входящие'!F2", rows: [['transcript']]}),
                   {updated_rows: 1});
  assert.equal(calls[1][4].valueInputOption, 'RAW');
});

test('appends event rows from column A without table inference or formula interpretation', () => {
  const {post, calls} = fixture();
  const rows = [
    ['02.12.2026', '09:00:00', '=literal', 'Приобретение', 3, 'шт', '', '', 'tg-test-1', '', '',
      'tg-test-1-e1', 'Покупки', '', ''],
    ['02.12.2026', '09:00:00', 'Счёт', 'Оплата', -60, 'RUB', '', '', 'tg-test-1', '', '',
      'tg-test-1-e1', 'Деньги', '', ''],
  ];
  assert.deepEqual(post({operation: 'append', range: "'События'!A:O", rows}), {updated_rows: 2});
  assert.equal(calls.length, 1);
  const [operation, {requests}, spreadsheet] = calls[0];
  assert.equal(operation, 'batch');
  assert.equal(spreadsheet, id);
  const [{appendCells}] = requests;
  assert.equal(appendCells.sheetId, 1);
  assert.equal(appendCells.rows[0].values[0].userEnteredValue.stringValue, '02.12.2026');
  assert.equal(appendCells.rows[0].values[2].userEnteredValue.stringValue, '=literal');
  assert.equal(appendCells.rows[1].values[4].userEnteredValue.numberValue, -60);
  assert.equal(appendCells.rows[1].values[8].userEnteredValue.stringValue, 'tg-test-1');
  assert.equal(appendCells.rows[1].values.length, 15);
});

test('adds one Manifest rule, verifies it, and stays idempotent on a repeat', () => {
  const range = "'Манифест'!A7:D50";
  const values = {[range]: [['Existing', 'keep'], [], ['', '', '', '=1+1']]};
  const {post, calls} = fixture(undefined, values, ['Манифест', 'Входящие', 'События']);
  const rows = [['New', '=literal rule', 'rich-feedback-' + 'b'.repeat(32)]];
  const request = {operation: 'append_manifest_rule', range, rows};
  assert.deepEqual(post(request), {row: 10});
  assert.deepEqual(post(request), {row: 10});
  assert.equal(calls.filter(call => call[0] === 'update').length, 1);
  const write = calls.find(call => call[0] === 'update');
  assert.equal(write[3], "'Манифест'!A10:C10");
  assert.equal(write[4].valueInputOption, 'RAW');
  assert.deepEqual(values[range][0], ['Existing', 'keep']);
  assert.deepEqual(post({...request, rows: [['New', 'different', rows[0][2]]]}), {error: 'conflict'});
  assert.deepEqual(post({...request, range: "'Манифест'!A1:C1"}), {error: 'unsupported operation'});
});

test('capture is idempotent on a repeated or previously unconfirmed inbox write', () => {
  const row = ['tg-7-8', 46700, 'Telegram', '=1+1', '', '', '', ''];
  let checks = 0;
  const data = {
    get ["'Входящие'!A2:A"]() {
      checks += 1;
      return checks === 1 ? [['another']] : [['another'], [row[0]]];
    },
  };
  const {post, calls} = fixture(undefined, data);
  const request = {operation: 'capture_inbox', range: "'Входящие'!A:H", rows: [row]};
  assert.deepEqual(post(request), {row: 3});
  assert.deepEqual(post(request), {row: 3});
  assert.deepEqual(post({...request, spreadsheet_id: 'another'}), {error: 'denied'});
  assert.deepEqual(post({...request, rows: [['unspecified', ...row.slice(1)]]}), {error: 'bad request'});
  assert.equal(calls.filter(call => call[0] === 'append').length, 1);
  const duplicated = fixture(undefined, {"'Входящие'!A2:A": [[row[0]], [row[0]]]});
  assert.deepEqual(duplicated.post(request), {error: 'conflict'});
  assert.equal(duplicated.calls.filter(call => call[0] === 'append').length, 0);
});


test('reads typed practice decisions without exposing ordinary personal input', () => {
  const practice = [['rich-practice-' + 'b'.repeat(32), 45601, 'Rich · практика v1', '{}']];
  const range = "'Входящие'!A12:D12";
  assert.deepEqual(fixture(undefined, practice).post({range}), {values: practice});
  assert.deepEqual(fixture(undefined, [['tg-7-8', 45601, 'Telegram', 'test']]).post({range}),
                   {error: 'unsupported operation'});
  assert.deepEqual(fixture(undefined, practice).post({range: "'Входящие'!A12:D16"}),
                   {error: 'unsupported operation'});
});


test('reads only the bounded manifest range when the tab exists', () => {
  const range = "'Манифест'!A1:D50";
  const request = {operation: 'manifest', range};
  const {post, calls} = fixture(undefined, {[range]: [['Один пункт']]}, ['Манифест']);
  assert.deepEqual(post(request), {values: [['Один пункт']]});
  assert.equal(calls[0][2], range);
  assert.deepEqual(post({...request, range: "'Манифест'!A1:D51"}), {error: 'unsupported operation'});
  assert.deepEqual(fixture().post(request), {values: []});
});

test('reads rule metadata and personal entries under both manifest names before and after a rename', () => {
  for (const suffix of ['A3:B5', 'A7:D50']) {
    for (const name of ['Манифест', 'Правило']) {
      const current = "'" + name + "'!" + suffix;
      const {post, calls} = fixture(undefined, {[current]: [['Те же пункты']]}, [name]);
      assert.deepEqual(post({range: "'Манифест'!" + suffix}), {values: [['Те же пункты']]});
      assert.deepEqual(post({range: "'Правило'!" + suffix}), {values: [['Те же пункты']]});
      assert.deepEqual(calls.map(call => call[2]), [current, current]);
      assert.deepEqual(post({range: "'" + name + "'!A51:D100"}), {error: 'unsupported operation'});
    }
  }
});

test('repairs only the witnessed private source atomically and preserves unrelated rows', () => {
  const origin = 'tg-7-41';
  const event = (id, quantity, source = origin) => [
    '', '', '=1+1', 'Отжимание', quantity, 'раз', '', '', source, '', '', source + '-e' + id, '', '', '',
  ];
  const before = [event(1, 10)];
  const after = [event(1, 15), event(2, 1)];
  const range = "'События'!A:O";
  const operation = 'replace_diary_events';
  const request = {operation, range, rows: {origin, before, after, fallback: 'уточнено'}};
  const data = {"'Входящие'!A2:A": [['tg-7-40'], [origin]],
                "'События'!A2:O": [event(1, 3, 'tg-7-40'), ...before, event(1, 9, 'tg-7-42')]};
  const {post, calls} = fixture(undefined, data);
  assert.deepEqual(post(request), {updated_rows: 2});
  const requests = calls.find(call => call[0] === 'batch')[1].requests;
  assert.equal(requests.length, 3);
  assert.equal(requests[0].updateCells.start.rowIndex, 2);
  assert.equal(requests[0].updateCells.rows[0].values[2].userEnteredValue.stringValue, '=1+1');
  assert.equal(requests[0].updateCells.rows[0].values[4].userEnteredValue.numberValue, 15);
  assert.equal(requests[1].appendCells.rows.length, 1);
  assert.equal(requests[2].updateCells.start.columnIndex, 6);
  assert.equal(requests[2].updateCells.start.rowIndex, 2);
  assert.deepEqual(post({...request, rows: {...request.rows, before: [event(1, 14)]}}), {error: 'conflict'});
  assert.deepEqual(post({...request, rows: {...request.rows, after: [event(1, 1, 'tg-7-40')]}}), {error: 'bad request'});
  assert.equal(calls.filter(call => call[0] === 'batch').length, 1);
  data["'События'!A2:O"] = [...after];
  assert.deepEqual(post(request), {updated_rows: 2});
  assert.equal(calls.filter(call => call[0] === 'batch').length, 1);
  const remove = {...request, rows: {...request.rows, before: after, after: []}};
  assert.deepEqual(post(remove), {updated_rows: 0});
  assert.equal(calls.filter(call => call[0] === 'batch').length, 2);
});

test('preserves the prior diary version and rejects a conflicting or repeated revision', () => {
  const before = ['', '', 'Приседание', 'Приседание', 10, 'повт.', '', '', 'tg-7-40', '', '', 'tg-7-40-e1', '', '', ''];
  const after = [...before];
  after[4] = 15;
  after[8] = 'tg-7-41';
  const data = {"'Входящие'!A2:A": [[before[8]], [after[8]]], "'События'!A2:O": [before]};
  const {post, calls} = fixture(undefined, data);
  const request = {operation: 'revise_diary_event', range: "'События'!A:O",
                   rows: {rows: [before, after], messageTime: true}};
  assert.deepEqual(post(request), {updated_rows: 1});
  const writes = calls.filter(call => call[0] === 'batch');
  assert.equal(writes.length, 1);
  const [append, mark] = writes[0][1].requests;
  assert.equal(append.appendCells.rows[0].values[4].userEnteredValue.numberValue, 15);
  assert.equal(mark.updateCells.start.rowIndex, 2);
  assert.equal(mark.updateCells.rows[0].values[0].userEnteredValue.stringValue, '|tg-7-40-e1|');
  assert.equal(before[4], 10);
  const bad = [...after];
  bad[8] = 'tg-8-42';
  assert.deepEqual(post({...request, rows: {rows: [before, bad], messageTime: false}}), {error: 'bad request'});
  data["'События'!A2:O"] = [before, after];
  assert.deepEqual(post(request), {updated_rows: 1});
  const newer = [...after];
  newer[8] = 'tg-7-42';
  data["'События'!A2:O"].push(newer);
  assert.deepEqual(post(request), {error: 'conflict'});
  assert.equal(calls.filter(call => call[0] === 'batch').length, 1);
});

test('revises purchase and payment together and rejects incomplete or inconsistent state', () => {
  const purchase = ['', '', 'Кружки · итог 60 RUB', 'Приобретение', 2, 'шт.', 1, '', 'tg-7-40', '', '', 'tg-7-40-e1', 'Кружки', 'Дом', ''];
  const payment = ['', '', 'Оплата покупки', 'Оплата', -60, 'RUB', 1, '', 'tg-7-40', '', '', 'tg-7-40-e1', 'Деньги', 'Карта', ''];
  const revised = [purchase, payment].map(row => [...row]);
  revised[0][2] = 'Кружки · итог 125.5 RUB';
  revised[1][4] = -125.5;
  for (const row of revised) row[8] = 'tg-7-41';
  const data = {"'Входящие'!A2:A": [['tg-7-40'], ['tg-7-41']], "'События'!A2:O": [payment, purchase]};
  const {post, calls} = fixture(undefined, data);
  const request = {operation: 'revise_diary_event', range: "'События'!A:O",
                   rows: {rows: [purchase, payment, ...revised], messageTime: false}};
  assert.deepEqual(post(request), {updated_rows: 2});
  const write = calls.find(call => call[0] === 'batch')[1].requests;
  assert.equal(write[0].appendCells.rows.length, 2);
  assert.equal(write[1].updateCells.start.columnIndex, 6);
  data["'События'!A2:O"].push(...revised);
  assert.deepEqual(post(request), {updated_rows: 2});
  data["'События'!A2:O"].pop();
  assert.deepEqual(post(request), {error: 'conflict'});
  const bad = [...revised[0]];
  bad[2] = 'Кружки · итог 125.4 RUB';
  assert.deepEqual(post({...request, rows: {rows: [purchase, payment, bad, revised[1]], messageTime: false}}),
                   {error: 'bad request'});
  assert.equal(calls.filter(call => call[0] === 'batch').length, 1);
});

test('private diary operations limit the workbook, fields and source names', () => {
  const values = {
    "'Входящие'!A2:D": [['first', 45001, 'test', 'hello'], ['second']],
    "'Входящие'!F2:F": [[], ['transcript']],
    "'Входящие'!A2:A": [['first'], ['second']],
    "'Входящие'!G2:H": [['|first-e1|']],
    "'Правило'!A1:D": [['one rule']],
  };
  const {post, calls} = fixture(undefined, values, ['Правило']);
  const operation = 'owner_diary_read';
  assert.deepEqual(post({operation, range: 'manifest'}), {sheet: 'Правило', values: [['one rule']]});
  assert.deepEqual(post({operation, range: 'inbox'}), {sheet: 'Входящие', values: [
    ['first', 45001, 'test', 'hello'], ['second', '', '', '', 'transcript'],
  ]});
  assert.deepEqual(post({operation, range: 'time_basis'}), {sheet: 'Входящие', values: [
    ['first', '|first-e1|'], ['second'],
  ]});
  assert.deepEqual(post({operation, range: "'Faces'!A2:Z"}), {error: 'unsupported operation'});
  assert.deepEqual(post({operation, range: 'inbox', spreadsheet_id: 'another'}), {error: 'denied'});
  assert.equal(calls.length, 3);
});
