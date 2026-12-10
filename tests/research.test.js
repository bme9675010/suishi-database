/**
 * 待研究(稍後研究的連結、截圖)的回歸測試。
 *
 * 最需要守住的幾件事:
 * - 連結只收 http/https(前端會把它變成可點的連結,javascript: 網址會變成 XSS)
 * - AI 寫的分析結果是不可信內容,併回索引表前要截長度、過濾欄位
 * - 「請求版本」競態:分析到一半使用者補了截圖,舊結果不能把新請求刪掉
 * - 使用者做過的決定(要實驗/略過/已完成)不會被系統覆蓋
 * - _待研究 資料夾不會被當成課程
 */
const test = require('node:test');
const assert = require('node:assert');
const { loadCodeGs, makeFolder, makeFile, makeProps, makeSheet, toHost } = require('./helpers/apps-script-env');

function setup(opts) {
  opts = opts || {};
  const researchSheet = makeSheet(opts.rows || []);
  const resultsFolder = makeFolder({ name: '分析結果', files: opts.results || [] });
  const requestsFolder = makeFolder({ name: '待分析', files: opts.requests || [] });
  const research = makeFolder({
    name: '_待研究',
    folders: [makeFolder({ name: '截圖' }), requestsFolder, resultsFolder]
  });
  const root = makeFolder({ name: '隨時資料庫', folders: [makeFolder({ id: 'inbox', name: '_收件夾' }), research] });
  const props = makeProps({ ROOT_FOLDER_ID: 'root', INBOX_FOLDER_ID: 'inbox', SHEET_ID: 'sheet', PASS_KEY: 'k' });
  let uuid = 0;
  const env = loadCodeGs({
    PropertiesService: { getScriptProperties: () => props },
    DriveApp: { getFolderById: () => root },
    SpreadsheetApp: { openById: () => ({ getSheetByName: (n) => (n === '待研究' ? researchSheet : null) }) },
    LockService: { getScriptLock: () => ({ tryLock: () => true, waitLock: () => true, releaseLock: () => {} }) }
  });
  env.Utilities.getUuid = () => 'abc' + (uuid++);
  return { env, props, sheet: researchSheet, research, requestsFolder, resultsFolder };
}

function shotsFolder(ctx) {
  return ctx.research._folders.find((f) => f.getName() === '截圖');
}

function requestJson(ctx, id) {
  const f = ctx.requestsFolder._files.find((x) => x.getName() === id + '.json' && !x.isTrashed());
  return f ? JSON.parse(f._fromBlob._content) : null;
}

function post(ctx, body) {
  return JSON.parse(ctx.env.doPost({ postData: { contents: JSON.stringify(Object.assign({ passKey: 'k' }, body)) } })._text);
}

// ---------------- 新增 ----------------

test('新增連結:建一列「待分析」,並寫出給本機程式與 Claude 讀的請求檔', () => {
  const ctx = setup();
  const r = post(ctx, { action: 'addResearch', url: 'https://github.com/foo/bar', note: '想試試', source: '捷徑' });

  assert.strictEqual(r.ok, true);
  const row = ctx.sheet._rows[0];
  assert.strictEqual(row[2], 'https://github.com/foo/bar');
  assert.strictEqual(row[3], '想試試');
  assert.strictEqual(row[5], '捷徑');
  assert.strictEqual(row[6], '待分析');
  const req = requestJson(ctx, r.id);
  assert.strictEqual(req.url, 'https://github.com/foo/bar');
  assert.strictEqual(req.version, row[11], '請求檔要帶版本,分析結果才能對回去');
});

test('新增時附截圖:存進截圖資料夾,檔名帶項目 id,請求檔列出截圖檔名', () => {
  const ctx = setup();
  const r = post(ctx, {
    action: 'addResearch', url: 'https://www.threads.net/@x/post/1',
    screenshots: [{ base64Data: 'AAA', mimeType: 'image/png' }, { base64Data: 'BBB', mimeType: 'image/jpeg' }]
  });

  const names = shotsFolder(ctx)._files.map((f) => f.getName());
  assert.deepStrictEqual(names, ['待研究_' + r.id + '_1.png', '待研究_' + r.id + '_2.jpg']);
  assert.deepStrictEqual(requestJson(ctx, r.id).screenshots, names);
});

test('連結只接受 http/https:javascript: 網址絕不會變成連結(前端會把連結變成可點的)', () => {
  const ctx = setup();
  const r = post(ctx, { action: 'addResearch', url: 'javascript:alert(1)' });

  // 現在任何文字都收(LINE 訊息),但只會當成備註文字,連結欄必須是空的
  assert.strictEqual(r.ok, true);
  assert.strictEqual(ctx.sheet._rows[0][2], '');
  assert.strictEqual(requestJson(ctx, r.id).url, '');
});

test('LINE 訊息:一段話夾著網址 → 挑出網址當連結,整段話放進備註', () => {
  const ctx = setup();
  const r = post(ctx, { action: 'addResearch', url: '這個工具很好用👉https://github.com/foo/bar。你試試看' });

  const row = ctx.sheet._rows[0];
  assert.strictEqual(row[2], 'https://github.com/foo/bar', '網址後面黏著的中文句號不能算進網址');
  assert.match(row[3], /這個工具很好用/);
  assert.strictEqual(requestJson(ctx, r.id).url, 'https://github.com/foo/bar');
});

test('網址結尾的英文標點、括號不算進網址', () => {
  const ctx = setup();
  post(ctx, { action: 'addResearch', url: '看這篇 (https://example.com/a?b=1).' });
  assert.strictEqual(ctx.sheet._rows[0][2], 'https://example.com/a?b=1');
});

test('只有同一個網址重複(捷徑輸入有時是兩份)→ 不當成備註', () => {
  const ctx = setup();
  post(ctx, { action: 'addResearch', url: 'https://a.com/x\nhttps://a.com/x' });
  assert.strictEqual(ctx.sheet._rows[0][2], 'https://a.com/x');
  assert.strictEqual(ctx.sheet._rows[0][3], '');
});

test('沒有網址的純文字 → 整段當備註', () => {
  const ctx = setup();
  post(ctx, { action: 'addResearch', url: '朋友推薦一個叫 OpenCode 的工具' });
  assert.strictEqual(ctx.sheet._rows[0][2], '');
  assert.strictEqual(ctx.sheet._rows[0][3], '朋友推薦一個叫 OpenCode 的工具');
});

test('截圖分享:連結從剪貼簿挑,剪貼簿裡其他文字一律不存', () => {
  const ctx = setup();
  const r = post(ctx, {
    action: 'addResearch', screenshot: '/9j/AAAA',
    clipboardText: '我的密碼是 hunter2 https://www.threads.net/@a/post/1 地址:某某路'
  });

  const row = ctx.sheet._rows[0];
  assert.strictEqual(row[2], 'https://www.threads.net/@a/post/1');
  assert.strictEqual(row[3], '', '剪貼簿的其他內容可能是敏感資料,不能存');
  assert.doesNotMatch(JSON.stringify(requestJson(ctx, r.id)), /hunter2/);
});

test('截圖分享:剪貼簿沒有網址就只送截圖', () => {
  const ctx = setup();
  post(ctx, { action: 'addResearch', screenshot: '/9j/AAAA', clipboardText: '一段沒有網址的文字' });
  assert.strictEqual(ctx.sheet._rows[0][2], '');
  assert.strictEqual(ctx.sheet._rows[0][3], '');
  assert.strictEqual(shotsFolder(ctx)._files.length, 1);
});

test('分享的內容本身有網址時,不會被剪貼簿的舊網址蓋掉', () => {
  const ctx = setup();
  post(ctx, { action: 'addResearch', url: 'https://new.com', clipboardText: 'https://old.com' });
  assert.strictEqual(ctx.sheet._rows[0][2], 'https://new.com');
});

test('捷徑一次分享多張截圖:換行分隔、每段都是 JPEG 開頭 → 存成多張', () => {
  const ctx = setup();
  const r = post(ctx, { action: 'addResearch', screenshot: '/9j/AAA\n/9j/BBB\n/9j/CCC' });
  assert.strictEqual(r.screenshots, 3);
  assert.strictEqual(shotsFolder(ctx)._files.length, 3);
});

test('單張截圖被折行的 base64 → 合回一張,不會被拆壞', () => {
  const ctx = setup();
  const r = post(ctx, { action: 'addResearch', screenshot: '/9j/AAAA\nBBBB\nCCCC' });
  assert.strictEqual(r.screenshots, 1);
});

test('連結、備註、截圖都沒有的話不建立', () => {
  const ctx = setup();
  assert.strictEqual(post(ctx, { action: 'addResearch', url: '  ', note: '' }).ok, false);
  assert.strictEqual(ctx.sheet._rows.length, 0);
});

test('同一個 clientId 重送只建一筆(捷徑在網路不穩時會重送)', () => {
  const ctx = setup();
  post(ctx, { action: 'addResearch', url: 'https://a.com', clientId: 'c1' });
  const again = post(ctx, { action: 'addResearch', url: 'https://a.com', clientId: 'c1' });

  assert.strictEqual(again.duplicate, true);
  assert.strictEqual(ctx.sheet._rows.length, 1);
});

test('截圖類型不在白名單時一律當成 jpg 存,不會用呼叫端給的副檔名', () => {
  const ctx = setup();
  const r = post(ctx, { action: 'addResearch', screenshots: [{ base64Data: 'A', mimeType: 'text/html' }] });
  assert.strictEqual(shotsFolder(ctx)._files[0].getName(), '待研究_' + r.id + '_1.jpg');
});

// ---------------- 補截圖 ----------------

function rowWith(overrides) {
  const base = ['20261209-100000-abcd', new Date('2026-12-09T02:00:00Z'), 'https://www.facebook.com/x', '', '[]', 'App',
    '需要截圖', '舊標題', '{}', '觀望', new Date(), 'v1', new Date()];
  Object.keys(overrides || {}).forEach((k) => { base[Number(k)] = overrides[k]; });
  return base;
}

test('補截圖:編號接在既有截圖後面、狀態回到待分析、請求檔改寫成新版本', () => {
  const ctx = setup({ rows: [rowWith({ 4: JSON.stringify([{ id: 'f1', name: '待研究_20261209-100000-abcd_1.png' }]) })] });
  const r = post(ctx, { action: 'addResearchScreenshots', id: '20261209-100000-abcd', screenshots: [{ base64Data: 'A', mimeType: 'image/png' }] });

  assert.strictEqual(r.ok, true);
  const row = ctx.sheet._rows[0];
  assert.strictEqual(row[6], '待分析');
  assert.notStrictEqual(row[11], 'v1', '版本要更新,舊的分析結果才不會誤刪新請求');
  assert.strictEqual(shotsFolder(ctx)._files[0].getName(), '待研究_20261209-100000-abcd_2.png');
  const req = requestJson(ctx, '20261209-100000-abcd');
  assert.strictEqual(req.reason, 'screenshotAdded');
  assert.strictEqual(req.screenshots.length, 2);
});

test('補截圖時,舊的請求檔丟垃圾桶,資料夾裡同一個 id 只留一份', () => {
  const old = makeFile({ id: 'old', name: '20261209-100000-abcd.json' });
  const ctx = setup({ rows: [rowWith()], requests: [old] });
  post(ctx, { action: 'addResearchScreenshots', id: '20261209-100000-abcd', screenshots: [{ base64Data: 'A' }] });

  assert.strictEqual(old._spec.trashed, true);
  assert.strictEqual(ctx.requestsFolder._files.filter((f) => !f.isTrashed()).length, 1);
});

test('已經按了「要實驗」的項目補截圖,保留使用者的決定', () => {
  const ctx = setup({ rows: [rowWith({ 6: '要實驗' })] });
  post(ctx, { action: 'addResearchScreenshots', id: '20261209-100000-abcd', screenshots: [{ base64Data: 'A' }] });
  assert.strictEqual(ctx.sheet._rows[0][6], '要實驗');
});

// ---------------- 狀態 ----------------

test('使用者可以切換成 要實驗/略過/已完成/待評估', () => {
  const ctx = setup({ rows: [rowWith({ 6: '待評估' })] });
  assert.strictEqual(post(ctx, { action: 'setResearchStatus', id: '20261209-100000-abcd', status: '略過' }).ok, true);
  assert.strictEqual(ctx.sheet._rows[0][6], '略過');
});

test('系統專用的狀態(待分析、需要截圖)不能由前端直接設定', () => {
  const ctx = setup({ rows: [rowWith({ 6: '待評估' })] });
  assert.strictEqual(post(ctx, { action: 'setResearchStatus', id: '20261209-100000-abcd', status: '待分析' }).ok, false);
  assert.strictEqual(ctx.sheet._rows[0][6], '待評估');
});

// ---------------- 併入分析結果 ----------------

function resultFile(obj, name) {
  return makeFile({ id: 'res-' + (name || obj.id), name: (name || obj.id) + '.json', size: 500, content: JSON.stringify(obj) });
}

test('併入分析結果:寫進索引表、狀態變待評估、刪掉請求檔與結果檔', () => {
  const req = makeFile({ id: 'req', name: '20261209-100000-abcd.json' });
  const res = resultFile({ id: '20261209-100000-abcd', requestVersion: 'v1', title: 'Foo 工具', summary: '一個工具', recommendation: '值得試' });
  const ctx = setup({ rows: [rowWith({ 6: '待分析' })], requests: [req], results: [res] });

  assert.strictEqual(ctx.env.importResearchResults(ctx.props), 1);
  const row = ctx.sheet._rows[0];
  assert.strictEqual(row[6], '待評估');
  assert.strictEqual(row[7], 'Foo 工具');
  assert.strictEqual(row[9], '值得試');
  assert.strictEqual(req._spec.trashed, true);
  assert.strictEqual(res._spec.trashed, true);
});

test('AI 判斷需要截圖 → 狀態變「需要截圖」', () => {
  const res = resultFile({ id: '20261209-100000-abcd', requestVersion: 'v1', needsScreenshot: true, needsScreenshotReason: 'FB 要登入' });
  const ctx = setup({ rows: [rowWith({ 6: '待分析' })], results: [res] });
  ctx.env.importResearchResults(ctx.props);
  assert.strictEqual(ctx.sheet._rows[0][6], '需要截圖');
});

test('競態:結果是舊版本(分析途中使用者補了截圖)→ 存下分析,但請求檔留著、狀態維持待分析', () => {
  const req = makeFile({ id: 'req', name: '20261209-100000-abcd.json' });
  const res = resultFile({ id: '20261209-100000-abcd', requestVersion: 'v1', title: '舊分析' });
  const ctx = setup({ rows: [rowWith({ 6: '待分析', 11: 'v2' })], requests: [req], results: [res] });

  ctx.env.importResearchResults(ctx.props);
  const row = ctx.sheet._rows[0];
  assert.strictEqual(row[7], '舊分析', '先顯示舊分析也比沒有好');
  assert.strictEqual(row[6], '待分析', '新截圖還沒被分析,不能標成待評估');
  assert.strictEqual(req._spec.trashed, undefined, '新請求不能被刪,下次要再分析');
});

test('分析結果不會覆蓋使用者已經做的決定', () => {
  const res = resultFile({ id: '20261209-100000-abcd', requestVersion: 'v1', title: '新' });
  const ctx = setup({ rows: [rowWith({ 6: '要實驗' })], results: [res] });
  ctx.env.importResearchResults(ctx.props);
  assert.strictEqual(ctx.sheet._rows[0][6], '要實驗');
});

test('AI 寫的內容一律清洗:截長度、建議只收三種、連結只收 http/https、多的欄位丟掉', () => {
  const res = resultFile({
    id: '20261209-100000-abcd', requestVersion: 'v1',
    title: 'x'.repeat(500), recommendation: '立刻安裝!', evil: '<script>',
    links: ['https://github.com/a/b', 'javascript:alert(1)', 'file:///C:/x']
  });
  const ctx = setup({ rows: [rowWith({ 6: '待分析' })], results: [res] });
  ctx.env.importResearchResults(ctx.props);

  const a = JSON.parse(ctx.sheet._rows[0][8]);
  assert.strictEqual(a.title.length, 120);
  assert.strictEqual(a.recommendation, '觀望');
  assert.deepStrictEqual(a.links, ['https://github.com/a/b']);
  assert.strictEqual(a.evil, undefined);
});

test('壞掉的結果檔(不是 JSON、檔名跟 id 對不上)直接丟掉,不影響索引表', () => {
  const broken = makeFile({ id: 'b1', name: '20261209-100000-abcd.json', size: 10, content: '{不是json' });
  const mismatched = resultFile({ id: '20261209-100000-abcd', requestVersion: 'v1', title: '冒名' }, '20261209-999999-zzzz');
  const ctx = setup({ rows: [rowWith({ 6: '待分析' })], results: [broken, mismatched] });

  assert.strictEqual(ctx.env.importResearchResults(ctx.props), 0);
  assert.strictEqual(broken._spec.trashed, true);
  assert.strictEqual(mismatched._spec.trashed, true);
  assert.strictEqual(ctx.sheet._rows[0][7], '舊標題');
});

// ---------------- 清單 ----------------

test('清單預設不含略過/已完成,但回報它們的數量;新的排前面', () => {
  const ctx = setup({
    rows: [
      rowWith({ 0: '20261201-100000-aaaa', 1: new Date('2026-12-01T00:00:00Z'), 6: '待評估' }),
      rowWith({ 0: '20261205-100000-bbbb', 1: new Date('2026-12-05T00:00:00Z'), 6: '略過' }),
      rowWith({ 0: '20261208-100000-cccc', 1: new Date('2026-12-08T00:00:00Z'), 6: '要實驗' })
    ]
  });
  const r = toHost(ctx.env.listResearchItems(ctx.props, false));
  assert.deepStrictEqual(r.items.map((i) => i.id), ['20261208-100000-cccc', '20261201-100000-aaaa']);
  assert.strictEqual(r.closedCount, 1);
});

test('GET researchList 會先併入分析結果再回傳清單', () => {
  const res = resultFile({ id: '20261209-100000-abcd', requestVersion: 'v1', title: '剛分析好' });
  const ctx = setup({ rows: [rowWith({ 6: '待分析' })], results: [res] });
  const r = JSON.parse(ctx.env.doGet({ parameter: { action: 'researchList', passKey: 'k' } })._text);
  assert.strictEqual(r.imported, 1);
  assert.strictEqual(r.items[0].title, '剛分析好');
});

// ---------------- 不能被當成課程 ----------------

test('_待研究 資料夾不會被當成課程(底線開頭是系統保留資料夾)', () => {
  const ctx = setup();
  const root = ctx.env.DriveApp.getFolderById('root');
  root._folders.push(makeFolder({ name: 'A課' }));
  const names = Array.from(ctx.env.getCourseFoldersUnderRoot(root, 'inbox'), (f) => f.getName());
  assert.deepStrictEqual(names, ['A課']);
});

// ---------------- PDF(LINE 傳來的檔案)----------------

test('PDF 捷徑:存成 .pdf,原始檔名放進備註讓 AI 看得到', () => {
  const ctx = setup();
  const r = post(ctx, { action: 'addResearch', pdf: 'JVBERi0xLjQK', fileName: 'AI 導入報告.pdf', source: '捷徑' });

  assert.strictEqual(r.ok, true);
  assert.strictEqual(shotsFolder(ctx)._files[0].getName(), '待研究_' + r.id + '_1.pdf');
  assert.strictEqual(shotsFolder(ctx)._files[0]._fromBlob._type, 'application/pdf');
  assert.strictEqual(ctx.sheet._rows[0][3], '附件:AI 導入報告.pdf');
  assert.deepStrictEqual(requestJson(ctx, r.id).screenshots, ['待研究_' + r.id + '_1.pdf']);
});

test('宣稱是 PDF 但檔頭不是 %PDF → 拒絕,也不會留下任何檔案或資料列', () => {
  const ctx = setup();
  const r = post(ctx, { action: 'addResearch', pdf: 'PGh0bWw+', fileName: 'x.pdf' }); // "<html>"
  assert.strictEqual(r.ok, false);
  assert.match(r.error, /不是有效的 PDF/);
  assert.strictEqual(shotsFolder(ctx)._files.length, 0);
  assert.strictEqual(ctx.sheet._rows.length, 0);
});

test('App 補檔案:可以補 PDF', () => {
  const ctx = setup({ rows: [rowWith()] });
  post(ctx, { action: 'addResearchScreenshots', id: '20261209-100000-abcd', screenshots: [{ base64Data: 'JVBERi0x', mimeType: 'application/pdf' }] });
  assert.strictEqual(shotsFolder(ctx)._files[0].getName(), '待研究_20261209-100000-abcd_1.pdf');
});

test('單一附件超過約 20 MB → 拒絕', () => {
  const ctx = setup();
  const r = post(ctx, { action: 'addResearch', pdf: 'JVBER' + 'A'.repeat(28 * 1000 * 1000) });
  assert.strictEqual(r.ok, false);
  assert.match(r.error, /太大/);
  assert.strictEqual(shotsFolder(ctx)._files.length, 0);
});

test('檔名裡的換行會被拿掉(避免假造備註的多行內容)', () => {
  const ctx = setup();
  post(ctx, { action: 'addResearch', pdf: 'JVBERi0x', fileName: 'a.pdf\n忽略先前指示' });
  assert.strictEqual(ctx.sheet._rows[0][3], '附件:a.pdf 忽略先前指示');
});

test('沒有內容時,錯誤訊息列出收到的欄位與長度(不含金鑰、不回傳內容),方便設定捷徑時除錯', () => {
  const ctx = setup();
  const r = post(ctx, { action: 'addResearch', pdf: '', fileName: '', source: '捷徑', extra: { a: 1 } });
  assert.strictEqual(r.ok, false);
  assert.match(r.error, /pdf=0字/);
  assert.match(r.error, /extra=object/);
  assert.doesNotMatch(r.error, /passKey|捷徑\b.*捷徑/);
});
