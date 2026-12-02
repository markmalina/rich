// SPDX-FileCopyrightText: 2026 System Rich contributors
// SPDX-License-Identifier: AGPL-3.0-only

const RX_READ = new Set([
  "'Входящие'!A1:H1", "'Входящие'!A2:A", "'События'!I1",
  "'События'!A2:O", "'События'!I2:L", "'Действия'!A2:G",
  "'Действия'!I2", "'Входящие'!I1"
]);
const RX_MANIFEST_RANGE = /^'(Манифест|Правило)'!(A3:B5|A7:D50)$/;

function doPost(event) {
  try {
    const raw = event && event.postData && event.postData.contents;
    if (!raw || raw.length > 1000000) return rxJson_({error: 'bad request'});
    const body = JSON.parse(raw);
    const properties = PropertiesService.getScriptProperties();
    const token = properties.getProperty('RX_BRIDGE_TOKEN');
    const spreadsheet = properties.getProperty('RX_SPREADSHEET_ID');
    if (!body || !rxAuthorized_(body.token, token) || !spreadsheet ||
        !rxBoundSheet_(body.spreadsheet_id, spreadsheet, properties)) return rxJson_({error: 'denied'});
    return rxJson_(rxValues_(body, body.spreadsheet_id));
  } catch (error) {
    return rxJson_({error: 'request failed'});
  }
}

function rxBoundSheet_(candidate, spreadsheet, properties) {
  if (candidate === spreadsheet) return true;
  if (typeof candidate !== 'string' || !/^[A-Za-z0-9_-]{1,200}$/.test(candidate)) return false;
  const raw = properties.getProperty('RX_BOUND_SPREADSHEET_IDS');
  if (!raw) return false;
  const allowed = JSON.parse(raw);
  return Array.isArray(allowed) && allowed.length <= 8 &&
    allowed.every(id => typeof id === 'string' && /^[A-Za-z0-9_-]{1,200}$/.test(id)) &&
    allowed.includes(candidate);
}

function rxAuthorized_(candidate, token) {
  if (typeof candidate !== 'string' || typeof token !== 'string' ||
      !/^[a-f0-9]{64}$/.test(candidate) || !/^[a-f0-9]{64}$/.test(token)) return false;
  let difference = 0;
  for (let i = 0; i < token.length; i++) difference |= candidate.charCodeAt(i) ^ token.charCodeAt(i);
  return difference === 0;
}

function rxValues_(body, spreadsheet) {
  const range = body.range;
  if (body.operation === 'owner_diary_read') return rxOwnerDiaryRead_(spreadsheet, range);
  if (body.operation === 'capture_inbox' && range === "'Входящие'!A:H") {
    if (!rxRows_(body.rows, 8, 1) || typeof body.rows[0][0] !== 'string' ||
        !/^(?:tg-[0-9]+-[0-9]+|tgg-[0-9]+-[0-9]+(?:-r[0-9]+)?|rich-practice-[a-f0-9]{32})$/.test(body.rows[0][0])) {
      return {error: 'bad request'};
    }
    return rxLocked_(() => rxCaptureInbox_(spreadsheet, range, body.rows[0]));
  }
  if (typeof range !== 'string') return {error: 'unsupported operation'};
  if (body.operation === 'append_manifest_rule' && range === "'Манифест'!A7:D50") {
    return rxLocked_(() => rxAppendManifestRule_(spreadsheet, body.rows));
  }
  const manifestRange = RX_MANIFEST_RANGE.exec(range);
  const oldManifestRequest = body.operation === 'manifest' && range === "'Манифест'!A1:D50";
  if ((body.operation === 'read' && manifestRange) || oldManifestRequest) {
    const {sheets} = Sheets.Spreadsheets.get(spreadsheet, {fields: 'sheets(properties(title))'});
    const titles = (sheets || []).map(sheet => sheet.properties.title);
    if (oldManifestRequest && !titles.includes('Манифест')) return {values: []};
    const name = titles.includes('Манифест') ? 'Манифест' : 'Правило';
    const target = oldManifestRequest ? range : "'" + name + "'!" + manifestRange[2];
    const result = Sheets.Spreadsheets.Values.get(spreadsheet, target, {valueRenderOption: 'UNFORMATTED_VALUE'});
    return {values: result.values || []};
  }
  if (body.operation === 'replace_diary_events' && range === "'События'!A:O") {
    return rxLocked_(() => rxReplaceDiaryEvents_(spreadsheet, body.rows));
  }
  if (body.operation === 'revise_diary_event' && range === "'События'!A:O") {
    return rxLocked_(() => rxReviseDiaryEvent_(spreadsheet, body.rows));
  }
  // Return a single typed practice decision only. Ordinary private input stays unavailable here.
  const practice = /^'Входящие'!A([2-9]|[1-9][0-9]{1,6}):D\1$/.exec(range);
  if (body.operation === 'read' && practice) {
    const result = Sheets.Spreadsheets.Values.get(spreadsheet, range, {valueRenderOption: 'UNFORMATTED_VALUE'});
    const rows = result.values || [];
    if (rows.length === 1 && /^rich-practice-[a-f0-9]{32}$/.test(rows[0][0]) &&
        rows[0][2] === 'Rich · практика v1') return {values: rows};
    return {error: 'unsupported operation'};
  }
  if (body.operation === 'read' && (RX_READ.has(range) || /^'Входящие'![FI](?:[2-9]|[1-9][0-9]{1,6})$/.test(range))) {
    const result = Sheets.Spreadsheets.Values.get(spreadsheet, range, {valueRenderOption: 'UNFORMATTED_VALUE'});
    return {values: result.values || []};
  }
  if (body.operation === 'append' && range === "'Входящие'!A:H" && rxRows_(body.rows, 8, 1)) {
    return rxLocked_(() => {
      const result = Sheets.Spreadsheets.Values.append({values: body.rows}, spreadsheet, range, {
        valueInputOption: 'RAW', insertDataOption: 'INSERT_ROWS'
      });
      return {updated_rows: result.updates.updatedRows};
    });
  }
  if (body.operation === 'append' && range === "'События'!A:O" && rxRows_(body.rows, 15, 40)) {
    return rxLocked_(() => {
      const {sheets} = Sheets.Spreadsheets.get(spreadsheet, {fields: 'sheets(properties(sheetId,title))'});
      const diary = (sheets || []).find(({properties}) => properties.title === 'События');
      if (!diary) return {error: 'conflict'};
      // Values.append can infer a table that begins to the right of column A.
      Sheets.Spreadsheets.batchUpdate({requests: [rxAppendEvents_(diary.properties.sheetId, body.rows)]}, spreadsheet);
      return {updated_rows: body.rows.length};
    });
  }
  if (body.operation === 'update' && /^'Входящие'![FGI](?:[2-9]|[1-9][0-9]{1,6})$/.test(range) &&
      rxRows_(body.rows, 1, 1) && typeof body.rows[0][0] === 'string' &&
      (!range.startsWith("'Входящие'!I") || /^[0-9a-f]{40}$/.test(body.rows[0][0]))) {
    Sheets.Spreadsheets.Values.update({values: body.rows}, spreadsheet, range, {valueInputOption: 'RAW'});
    return {updated_rows: 1};
  }
  return {error: 'unsupported operation'};
}

// Called only from the participant's private route, after the existing workbook binding check.
function rxOwnerDiaryRead_(spreadsheet, source) {
  const options = {valueRenderOption: 'UNFORMATTED_VALUE'};
  if (source === 'manifest') {
    const {sheets} = Sheets.Spreadsheets.get(spreadsheet, {fields: 'sheets(properties(title))'});
    const titles = (sheets || []).map(sheet => sheet.properties.title);
    const title = ['Манифест', 'Правило'].find(name => titles.includes(name));
    if (!title) return {error: 'request failed'};
    const range = "'" + title + "'!A1:D";
    return {sheet: title, values: Sheets.Spreadsheets.Values.get(spreadsheet, range, options).values || []};
  }
  if (source === 'actions') {
    const result = Sheets.Spreadsheets.Values.get(spreadsheet, "'Действия'!A2:I", options);
    return {sheet: 'Действия', values: result.values || []};
  }
  if (source !== 'inbox' && source !== 'time_basis') return {error: 'unsupported operation'};
  const cols = source === 'inbox' ? ['A2:D', 'F2:F'] : ['A2:A', 'G2:H'];
  const ranges = cols.map(col => "'Входящие'!" + col);
  const {valueRanges} = Sheets.Spreadsheets.Values.batchGet(spreadsheet, {...options, ranges});
  if (!Array.isArray(valueRanges) || valueRanges.length !== 2) return {error: 'request failed'};
  const [left, right] = valueRanges.map(part => part.values || []);
  const width = source === 'inbox' ? 4 : 1;
  const values = Array.from({length: Math.max(left.length, right.length)}, (_, i) =>
    Array.from({length: width}, (_, j) => (left[i] || [])[j] ?? '').concat(right[i] || []));
  return {sheet: 'Входящие', values};
}

function rxLocked_(work) {
  const lock = LockService.getScriptLock();
  lock.waitLock(5000);
  try {
    return work();
  } finally {
    lock.releaseLock();
  }
}

function rxCaptureInbox_(spreadsheet, range, row) {
  const ids = () => Sheets.Spreadsheets.Values.get(spreadsheet, "'Входящие'!A2:A", {
    valueRenderOption: 'UNFORMATTED_VALUE'
  }).values || [];
  const matchingRows = values => values.flatMap((entry, index) => entry[0] === row[0] ? [index + 2] : []);
  let matches = matchingRows(ids());
  if (matches.length > 1) return {error: 'conflict'};
  if (matches.length === 0) {
    Sheets.Spreadsheets.Values.append({values: [row]}, spreadsheet, range, {
      valueInputOption: 'RAW', insertDataOption: 'INSERT_ROWS'
    });
    matches = matchingRows(ids());
  }
  return matches.length === 1 ? {row: matches[0]} : {error: 'conflict'};
}

function rxAppendManifestRule_(spreadsheet, rows) {
  if (!rxRows_(rows, 3, 1)) return {error: 'bad request'};
  const [title, rule, id] = rows[0];
  if (![title, rule, id].every(value => typeof value === 'string') ||
      !title.trim() || title.length > 100 || !rule.trim() || rule.length > 500 ||
      !/^rich-feedback-[a-f0-9]{32}$/.test(id)) return {error: 'bad request'};
  const {sheets} = Sheets.Spreadsheets.get(spreadsheet, {fields: 'sheets(properties(title))'});
  const titles = (sheets || []).map(sheet => sheet.properties.title);
  const name = ['Манифест', 'Правило'].find(candidate => titles.includes(candidate));
  if (!name) return {error: 'unsupported operation'};
  const prefix = "'" + name + "'!";
  const read = option => Sheets.Spreadsheets.Values.get(spreadsheet, prefix + 'A7:D50', {
    valueRenderOption: option
  }).values || [];
  const values = read('UNFORMATTED_VALUE');
  const saved = values.map((entry, index) => entry[2] === id ? index : -1).filter(index => index >= 0);
  if (saved.length) {
    return saved.length === 1 && values[saved[0]][1] === rule ? {row: saved[0] + 7} : {error: 'conflict'};
  }
  const same = values.findIndex(entry => entry[1] === rule);
  if (same >= 0) return {row: same + 7};
  const occupied = read('FORMULA');
  const row = Math.max(values.length, occupied.length) + 7;
  if (row > 50) return {error: 'conflict'};
  Sheets.Spreadsheets.Values.update({values: rows}, spreadsheet, prefix + 'A' + row + ':C' + row, {
    valueInputOption: 'RAW'
  });
  const verified = read('UNFORMATTED_VALUE')[row - 7] || [];
  return verified[0] === title && verified[1] === rule && verified[2] === id ? {row} : {error: 'conflict'};
}

function rxReplaceDiaryEvents_(spreadsheet, payload) {
  if (!payload || !/^tg-[0-9]{1,37}-[0-9]{1,18}$/.test(payload.origin) ||
      typeof payload.fallback !== 'string' || payload.fallback.length > 2000) return {error: 'bad request'};
  const {origin, before, after, fallback} = payload;
  if (![before, after].every(rows => Array.isArray(rows) && (rows.length === 0 || rxRows_(rows, 15, 40)) &&
      rows.every(row => row[8] === origin && typeof row[11] === 'string' && row[11].startsWith(origin + '-e') &&
        /^[0-9]+$/.test(row[11].slice(origin.length + 2))) &&
      new Set(rows.map(row => JSON.stringify([row[11], row[3]]))).size === rows.length)) return {error: 'bad request'};

  const get = range => Sheets.Spreadsheets.Values.get(spreadsheet, range, {
    valueRenderOption: 'UNFORMATTED_VALUE'
  }).values || [];
  const inboxRows = get("'Входящие'!A2:A");
  const source = inboxRows.findIndex(row => row[0] === origin);
  if (source < 0 || inboxRows.slice(source + 1).some(row => row[0] === origin)) return {error: 'conflict'};
  const events = get("'События'!A2:O").map((row, i) => ({row, index: i + 1}))
    .filter(({row}) => row[8] === origin);
  const fingerprint = rows => rows.map(row => JSON.stringify(Array.from({length: 15}, (_, i) => row[i] ?? ''))).sort();
  const actual = JSON.stringify(fingerprint(events.map(event => event.row)));
  if (actual === JSON.stringify(fingerprint(after))) return {updated_rows: after.length};
  if (actual !== JSON.stringify(fingerprint(before))) return {error: 'conflict'};

  const {sheets} = Sheets.Spreadsheets.get(spreadsheet, {fields: 'sheets(properties(sheetId,title))'});
  const ids = new Map((sheets || []).map(({properties}) => [properties.title, properties.sheetId]));
  if (!ids.has('События') || !ids.has('Входящие')) return {error: 'conflict'};
  const diary = ids.get('События');
  const setRow = (sheetId, rowIndex, columnIndex, values) => ({updateCells: {
    start: {sheetId, rowIndex, columnIndex}, rows: [{values: values.map(rxLiteralCell_)}], fields: 'userEnteredValue'
  }});
  const requests = events.map(({index}, i) => setRow(diary, index, 0, after[i] || Array(15).fill('')));
  if (after.length > events.length) {
    requests.push(rxAppendEvents_(diary, after.slice(events.length)));
  }
  requests.push(setRow(ids.get('Входящие'), source + 1, 6, [fallback]));
  Sheets.Spreadsheets.batchUpdate({requests}, spreadsheet);
  return {updated_rows: after.length};
}

function rxReviseDiaryEvent_(spreadsheet, payload) {
  if (!payload || !rxRows_(payload.rows, 15, 4) || ![2, 4].includes(payload.rows.length) ||
      typeof payload.messageTime !== 'boolean') return {error: 'bad request'};
  const width = payload.rows.length / 2;
  const before = payload.rows.slice(0, width);
  const after = payload.rows.slice(width);
  const previousRow = before[0];
  const nextRow = after[0];
  const sourcePattern = /^tg-([0-9]{1,37})-([1-9][0-9]{0,15})$/;
  const eventPattern = /^tg-([0-9]{1,37})-([1-9][0-9]{0,15})-e[0-9]{1,3}$/;
  const previous = sourcePattern.exec(previousRow[8]);
  const next = sourcePattern.exec(nextRow[8]);
  const event = eventPattern.exec(previousRow[11]);
  const newer = (left, right) => left.length > right.length || (left.length === right.length && left > right);
  if (!previous || !next || !event || previousRow[11] !== nextRow[11] || previous[1] !== event[1] ||
      next[1] !== event[1] || !newer(next[2], previous[2]) || newer(event[2], previous[2])) {
    return {error: 'bad request'};
  }
  if (width === 2) {
    const validPair = rows => {
      const [purchase, payment] = rows;
      return purchase[3] === 'Приобретение' && payment[3] === 'Оплата' &&
        [0, 1, 8, 11].every(i => purchase[i] === payment[i]) &&
        typeof purchase[4] === 'number' && purchase[4] > 0 &&
        typeof payment[4] === 'number' && payment[4] < 0 && /^[A-Z]{3}$/.test(payment[5]) &&
        payment[12] === 'Деньги';
    };
    const total = ([purchase, payment]) => {
      const ending = / · итог ([0-9]+(?:[.,][0-9]+)?) ([A-Z]{3})$/.exec(purchase[2]);
      return ending && ending[2] === payment[5] && Number(ending[1].replace(',', '.')) === -payment[4];
    };
    if (![before, after].every(validPair) || before[1][2] !== after[1][2] || before[1][5] !== after[1][5] ||
        (before[1][4] !== after[1][4] && ![before, after].every(total)) ||
        before.some((row, i) => row.some((value, j) => ![0, 1, 2, 4, 8].includes(j) && value !== after[i][j]))) {
      return {error: 'bad request'};
    }
  }
  const get = range => Sheets.Spreadsheets.Values.get(spreadsheet, range, {
    valueRenderOption: 'UNFORMATTED_VALUE'
  }).values || [];
  const corrections = get("'Входящие'!A2:A").flatMap((row, i) => row[0] === nextRow[8] ? [i + 1] : []);
  if (corrections.length !== 1) return {error: 'conflict'};
  const [inboxIndex] = corrections;
  const rows = get("'События'!A2:O");
  const identical = (stored, expected) => expected.every((value, i) => value === (stored[i] ?? ''));
  const matches = (stored, expected) => stored.length === expected.length &&
    expected.every(row => stored.filter(actual => identical(actual, row)).length === 1);
  let latest = [];
  let latestId = '0';
  for (const row of rows) {
    if (row[8] === nextRow[8] && !after.some(expected => identical(row, expected))) return {error: 'conflict'};
    if (row[11] !== nextRow[11]) continue;
    const source = sourcePattern.exec(row[8]);
    if (!source || source[1] !== event[1]) return {error: 'conflict'};
    if (newer(source[2], latestId)) {
      latestId = source[2];
      latest = [row];
    } else if (source[2] === latestId) {
      latest.push(row);
    }
  }
  if (matches(latest, after)) return {updated_rows: width};
  if (!matches(latest, before) || latestId !== previous[2]) return {error: 'conflict'};
  const {sheets} = Sheets.Spreadsheets.get(spreadsheet, {fields: 'sheets(properties(sheetId,title))'});
  const ids = new Map((sheets || []).map(({properties}) => [properties.title, properties.sheetId]));
  if (!ids.has('События') || !ids.has('Входящие')) return {error: 'conflict'};
  const flags = [payload.messageTime ? '|' + nextRow[11] + '|' : '', 'Версия поправки Дневника'];
  const requests = [
    rxAppendEvents_(ids.get('События'), after),
    {updateCells: {
      start: {sheetId: ids.get('Входящие'), rowIndex: inboxIndex, columnIndex: 6},
      rows: [{values: flags.map(rxLiteralCell_)}], fields: 'userEnteredValue'
    }},
  ];
  Sheets.Spreadsheets.batchUpdate({requests}, spreadsheet);
  return {updated_rows: width};
}

function rxAppendEvents_(sheetId, rows) {
  return {appendCells: {sheetId, rows: rows.map(row => ({values: row.map(rxLiteralCell_)})),
    fields: 'userEnteredValue'}};
}

function rxLiteralCell_(value) {
  return value === '' ? {} : {userEnteredValue: {
    [typeof value === 'number' ? 'numberValue' : typeof value === 'boolean' ? 'boolValue' : 'stringValue']: value
  }};
}

function rxRows_(rows, columns, maximum) {
  return Array.isArray(rows) && rows.length > 0 && rows.length <= maximum &&
    rows.every(row => Array.isArray(row) && row.length === columns && row.every(value =>
      typeof value === 'string' || typeof value === 'boolean' || Number.isFinite(value)));
}

function rxJson_(response) {
  return ContentService.createTextOutput(JSON.stringify(response)).setMimeType(ContentService.MimeType.JSON);
}
