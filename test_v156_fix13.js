// v156-fix13: B2 (AUD-44) — инвентарь live-слушателей index chief/non-chief/driver/pending, точечный track, detach→0, лимиты;
// A5 — baseline/эквивалентность и замеры ordersMapJson/_collectOrderChanges (инкрементальный diff НЕ внедрялся: P3, см. отчёт).
const fs = require('fs');
const path = require('path');
const { JSDOM, VirtualConsole } = require(path.join(process.env.LOCALAPPDATA, 'Temp', 'opencode', 'v148_test', 'node_modules', 'jsdom'));
const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');
let okN = 0, failN = 0;
const ok = (c, m) => { if (c) okN++; else { failN++; console.log('FAIL ' + m); } };
const clone = v => v === undefined ? undefined : JSON.parse(JSON.stringify(v));
const sleep = ms => new Promise(r => setTimeout(r, ms));

// ===================== статика =====================
ok(html.indexOf('const APP_V=156;') >= 0 && fs.readFileSync(path.join(__dirname, 'ver.json'), 'utf8') === '{"v":156}\n', 'APP_V=156 и ver.json не менялись');
ok(!html.includes('\r\n') && html.charCodeAt(0) !== 0xFEFF && !html.endsWith('\n'), 'index.html: LF, без BOM, без финального \\n');
ok((html.match(/<script\b/g) || []).length === 9 && (html.match(/<link\b/g) || []).length === 3 && (html.match(/<meta\b/g) || []).length === 3, 'script/link/meta = 9/3/3 (fix12) — не изменились');
ok(['function listenerInventory(', 'function listenerCount(', 'function _liveOn(', 'function _liveOff(', 'function _liveOffAll(', 'function attachRootLive(', 'function attachUsers(', 'function attachDrvLive(', 'function attachTrackLive(', 'function syncTrackWatch(', 'function detachLive(', 'function _trackWantMap('].every(f => html.indexOf(f) >= 0), 'B2: реестр/функции слушателей на месте');
// attachRootLive: ровно 4 постоянных root-слушателя
const segRoot = html.slice(html.indexOf('function attachRootLive('), html.indexOf('/* ---- экраны ожидания', html.indexOf('function attachRootLive(')));
ok((segRoot.match(/_liveOn\(/g) || []).length === 4 && ['orders', 'drivers', 'drv', 'settings'].every(k => segRoot.indexOf("rootDb.child('" + k + "')") >= 0), 'B2 static: attachRootLive — ровно 4 root-слушателя: orders, drivers, drv, settings');
ok(segRoot.indexOf("'taxi_rozh/track'") < 0 && segRoot.indexOf('syncTrackWatch()') >= 0, 'B2 static: attachRootLive не слушает весь track (только syncTrackWatch — точечно)');
// attachUsers: self для всех; users/all — только chief; non-chief — safe once + таймер 45с
const segUsers = html.slice(html.indexOf('function attachUsers('), html.indexOf('function attachDrvLive(', html.indexOf('function attachUsers(')));
ok((segUsers.match(/_liveOn\(/g) || []).length === 2 && segUsers.indexOf("_liveOn(usersDb,'taxi_users'") >= 0 && segUsers.indexOf("if(profile&&profile.chief)usersAllId=_liveOn(usersDb,'taxi_users'") >= 0, 'B2 static: attachUsers — self всегда; users/all (root taxi_users) только при profile.chief');
ok(segUsers.indexOf('else{try{syncUsersSafe();}catch(e){}try{_usersSafeTimerStart();}catch(e){}}') >= 0, 'B2 static: non-chief — только одноразовый syncUsersSafe() + таймер, без users/all');
const segSafe = html.slice(html.indexOf('function syncUsersSafe('), html.indexOf('function loadStatsOnce('));
ok(segSafe.indexOf("usersDb.child(p).once('value')") >= 0 && segSafe.indexOf("k+'/role'") >= 0 && segSafe.indexOf("k+'/status'") >= 0 && segSafe.indexOf("k+'/hasDocs'") >= 0, 'B2 static: non-chief читает role/status/hasDocs водителей ТОЛЬКО через .once (без постоянных safe-слушателей)');
ok(segSafe.indexOf('.on(') < 0 && segSafe.indexOf('_liveOn') < 0 && html.indexOf('function _usersSafeTimerStart(') >= 0 && html.indexOf('},45000);') >= 0, 'B2 static: syncUsersSafe не создаёт .on; safe-таймер 45 с');
// geo/zones/stats — one-shot, не live
const segGeo = html.slice(html.indexOf('function attachGeoLive('), html.indexOf('function geoApply(', html.indexOf('function attachGeoLive(')));
const segZones = html.slice(html.indexOf('function attachZonesLive('), html.indexOf('function loadZonesOnce(', html.indexOf('function attachZonesLive(')));
ok(segGeo.indexOf('_liveOn') < 0 && segGeo.indexOf('loadGeoOnce()') >= 0 && html.indexOf("rootDb.child('geo').once('value')") >= 0, 'B2 static: geo — одноразовое чтение (loadGeoOnce/.once), не live-слушатель');
ok(segZones.indexOf('_liveOn') < 0 && segZones.indexOf('loadZonesOnce()') >= 0 && html.indexOf("rootDb.child('zones').once('value')") >= 0, 'B2 static: zones — одноразовое чтение (loadZonesOnce/.once), не live-слушатель');
ok(html.indexOf("rootDb.child('statsReset').on(") < 0 && html.indexOf("_liveOn(rootDb.child('statsReset") < 0 && html.indexOf('function loadStatsOnce(') >= 0 && (html.match(/_liveOn\([^\n]*statsReset/g) || []).length === 0, 'B2 static: statsReset* — одноразовые чтения; .on(statsReset*) и _liveOn(statsReset*) отсутствуют');
// track: только точечно и только активные acc/way с trackKey
const segWant = html.slice(html.indexOf('function _trackWantMap('), html.indexOf('function _trackPointCb('));
ok(segWant.indexOf("o.status==='acc'||o.status==='way'") >= 0 && segWant.indexOf('o.trackKey') >= 0 && html.indexOf("rootDb.child('track/'+oid+'/'+key)") >= 0 && html.indexOf("'taxi_rozh/track/'+oid+'/'+key") >= 0, 'B2 static: _trackWantMap — только активные acc/way заказы с trackKey; путь track/<oid>/<key> точечный (syncTrackWatch)');
ok(html.indexOf("rootDb.child('track').on(") < 0 && html.indexOf("rootDb.child('track').on('value'") < 0, 'B2 static: root/track целиком не слушается');
// .info/* — без .on
ok(html.indexOf("ref('.info/connected')") < 0 && html.indexOf("ref('.info/serverTimeOffset').on(") < 0 && html.indexOf("firebase.database().ref('.info/serverTimeOffset').once('value')") >= 0 && !/_liveOn\([^\n]*\.info\//.test(html), 'B2 static: .info/connected не используется; .info/serverTimeOffset — только once, БЕЗ .on(value)-слушателей');
// driver self / track point / detach
const segDrv = html.slice(html.indexOf('function attachDrvLive('), html.indexOf('function detachLive(', html.indexOf('function attachDrvLive(')));
ok((segDrv.match(/_liveOn\(/g) || []).length === 1 && segDrv.indexOf("'taxi_rozh/drv/'+uid") >= 0, 'B2 static: attachDrvLive — только drv/<uid>/self (1 слушатель)');
ok(html.indexOf('function detachLive(') >= 0 && html.indexOf('_liveOffAll(); /* v156-fix11 (AUD-35)') >= 0 && html.indexOf("usersAttached=false;drvAttached=false;geoAttached=false;rootAttached=false;T_TRACK=false;T_LIVE={};") >= 0, 'B2 static: detachLive снимает ВСЕ live-слушатели реестра и сбрасывает флаги (повторный attach возможен)');

// ===================== стенд =====================
const store = { listeners: {}, onCalls: [], offCalls: [], events: [], onceVals: {}, writes: [], transactions: [], signOuts: 0, authCb: null, authUser: null };
function resetStore() { Object.assign(store, { listeners: {}, onCalls: [], offCalls: [], events: [], onceVals: {}, writes: [], transactions: [], signOuts: 0 }); }
function mkRef(p) {
  const r = { path: p,
    on(ev, cb, errCb) { (store.listeners[p] = store.listeners[p] || {})[ev] = (store.listeners[p][ev] || []).concat([cb]); store.onCalls.push([p, ev, typeof errCb === 'function']); return r; },
    off(ev, cb) { store.offCalls.push([p, ev]); const m = store.listeners[p]; if (m && m[ev]) { if (typeof cb === 'function') { m[ev] = m[ev].filter(x => x !== cb); if (!m[ev].length) delete m[ev]; } else delete m[ev]; } return r; },
    once() { store.events.push(['once', p]); if (p in store.onceVals) { const v = store.onceVals[p]; return Promise.resolve({ val: () => clone(v) }); } return Promise.resolve({ val: () => null }); },
    set(v) { store.writes.push(['set', p, clone(v)]); return Promise.resolve(); },
    update(v) { store.writes.push(['update', p, clone(v)]); return Promise.resolve(); },
    push(v) { store.writes.push(['push', p, clone(v)]); return Promise.resolve({ key: 'k' }); },
    transaction(cb) { store.transactions.push([p, cb]); store.events.push(['transaction', p]); return Promise.resolve({ committed: true, snapshot: { val: () => null } }); },
    child(c) { return mkRef(p + '/' + c); }, orderByChild() { return r; }, limitToLast() { return r; },
    remove() { store.writes.push(['remove', p]); return Promise.resolve(); } };
  return r;
}
const vc = new VirtualConsole(); const errs = []; vc.on('jsdomError', e => errs.push(e.message));
const dom = new JSDOM(html, {
  url: 'https://lamer2015.github.io/taxi/?v=156', runScripts: 'dangerously', pretendToBeVisual: true, virtualConsole: vc,
  beforeParse(window) {
    window.__alerts = []; window.__taxiReload = () => { window.__reloads = (window.__reloads || 0) + 1; };
    window.fetch = () => Promise.resolve({ ok: true, json: () => Promise.resolve({ v: 156 }) });
    window.firebase = {
      initializeApp() {},
      auth() { return { onAuthStateChanged(cb) { store.authCb = cb; }, get currentUser() { return store.authUser; }, signOut() { store.signOuts++; return Promise.resolve(); } }; },
      database() { return { ref(p) { return mkRef(p || 'root'); } }; },
      messaging() { return { getToken() { return Promise.resolve('TOK'); }, deleteToken() { return Promise.resolve(); } }; }
    };
    window.L = {};
    window.alert = m => { (window.__alerts = window.__alerts || []).push(String(m)); };
    window.confirm = () => true;
  }
});
const W = dom.window, E = c => dom.window.eval(c);
const activePaths = () => { const out = []; Object.keys(store.listeners).forEach(p => { const m = store.listeners[p]; if (m && m.value && m.value.length) out.push(p); }); return out.sort(); };
const activeCount = () => Object.keys(store.listeners).reduce((n, p) => n + ((store.listeners[p] && store.listeners[p].value) ? store.listeners[p].value.length : 0), 0);
const inv = () => JSON.parse(E("JSON.stringify(listenerInventory())"));
const clean = () => {
  try { E("try{detachLive();}catch(e){} try{_usersSafeTimerStop();}catch(e){} try{for(var _k in ADMIN_BUSY)delete ADMIN_BUSY[_k];}catch(e){} role=null;uid=null;profile=null;S=null;USERS={};curWait=null;expandedDrv=null;blockReason='';lastNotif=null; try{T_LIVE={};trackSubs={};}catch(e){}"); } catch (e) {}
  resetStore();
};
function setupDisp(chief) {
  clean();
  E("beep=function(){}; notify=function(){}; role='disp'; uid='chief1'; profile={chief:" + (chief ? 'true' : 'false') + ",role:'disp',status:'ok',fio:'Павел',email:'p@x'};" +
    "S={drivers:[{id:'d1',uid:'d1',name:'Галя',phone:'+79990000000',car:'Лада',carNum:'А001АА',birth:'',onShift:true,rate:13},{id:'d2',uid:'d2',name:'Женя',phone:'+79990000001',car:'',carNum:'',birth:'',onShift:true,rate:13}],orders:[],drvRaw:{},statsReset:0,statsResetDay:0,statsResetMon:0,settings:{},geo:{}};" +
    "USERS={}; FMT={orders:'v2',drivers:'v2'}; curPanel='settings'; expandedDrv=null; T_LIVE={}; DRV_COPY_BASE={}; try{syncSnapAll();}catch(e){} render();");
}

(async function () {
  ok(errs.length === 0, 'jsdom: ошибок загрузки нет: ' + errs.slice(0, 2).join('; '));
  // =====================================================================================
  // B2: chief — покой 6, +1/2/3 поездки 7/8/9; track точечно; detach→0
  // =====================================================================================
  setupDisp(true);
  E("attachUsers(); attachRootLive();"); await sleep(30);
  let paths = activePaths();
  ok(activeCount() === 6 && paths.join(',') === ['taxi_rozh/drivers', 'taxi_rozh/drv', 'taxi_rozh/orders', 'taxi_rozh/settings', 'taxi_users', 'taxi_users/chief1'].join(','), 'B2 chief в покое — ровно 6 .on(value): root orders/drivers/drv/settings + users/all + users/self; получено ' + activeCount() + ' [' + paths.join(',') + ']');
  ok(!paths.some(p => p.indexOf('.info/') === 0) && !paths.includes('taxi_rozh/track') && !paths.some(p => p.indexOf('taxi_rozh/statsReset') === 0) && !paths.includes('taxi_rozh/geo') && !paths.includes('taxi_rozh/zones'), 'B2 chief: нет слушателей .info/*, всего track, statsReset*, geo, zones');
  let iv = inv();
  ok(E("listenerCount()") === 6 && iv.length === 6 && typeof E("window.__taxiListeners") === 'function' && typeof E("window.__taxiListenerCount") === 'function', 'B2: listenerInventory()/listenerCount()/window.__taxiListeners отражают 6 слушателей');
  const tagOf = p => (inv().find(x => x.path === p) || {}).tag;
  ok(tagOf('taxi_rozh/orders') === 'root/orders' && tagOf('taxi_rozh/drivers') === 'root/drivers' && tagOf('taxi_rozh/drv') === 'root/drv' && tagOf('taxi_rozh/settings') === 'root/settings' && tagOf('taxi_users') === 'users/all' && tagOf('taxi_users/chief1') === 'users/self', 'B2: теги инвентаря корректны (root/orders, root/drivers, root/drv, root/settings, users/all, users/self)');
  ok(iv.find(x => x.path === 'taxi_users/chief1').hasErr === true && iv.find(x => x.path === 'taxi_users').hasErr === true && iv.filter(x => x.path.indexOf('taxi_rozh/') === 0).every(x => x.hasErr === false), 'B2: error-callback есть у users/self и users/all; root-слушатели — без error-callback (как fix11)');
  // one-shot: stats/geo/zones не добавляют .on
  const onBefore = store.onCalls.length;
  try { await E("loadStatsOnce()"); await E("loadGeoOnce()"); await E("loadZonesOnce()"); E("attachGeoLive(); attachZonesLive();"); } catch (e) { ok(false, 'B2 one-shot: ошибка ' + (e && e.message)); }
  await sleep(20);
  ok(activeCount() === 6 && store.onCalls.length === onBefore, 'B2: loadStatsOnce/loadGeoOnce/loadZonesOnce/attachGeoLive/attachZonesLive не добавляют .on-слушателей (осталось 6)');
  ok(store.events.some(e => e[0] === 'once' && e[1] === 'taxi_rozh/statsReset') && store.events.some(e => e[0] === 'once' && e[1] === 'taxi_rozh/statsResetDay') && store.events.some(e => e[0] === 'once' && e[1] === 'taxi_rozh/statsResetMon'), 'B2: statsReset/statsResetDay/statsResetMon читаются одноразово (.once)');
  ok(store.events.some(e => e[0] === 'once' && e[1] === 'taxi_rozh/geo') && store.events.some(e => e[0] === 'once' && e[1] === 'taxi_rozh/zones'), 'B2: geo и zones читаются одноразово (.once), без live-слушателей');
  // track: 0 → 6; 1 → 7; 2 → 8; 3 → 9
  ok(activeCount() === 6 && E("JSON.stringify(S.orders.map(function(o){return o.id;}))") === '[]', 'B2: без активных поездок track-слушателей нет (6)');
  E("S.orders.push({id:1001,from:'A',to:'B',price:100,status:'acc',drvId:'d1',created:1,trackKey:'tkA'}); syncSnapOrders(); syncTrackWatch();");
  paths = activePaths();
  ok(activeCount() === 7 && paths.includes('taxi_rozh/track/1001/tkA') && !paths.includes('taxi_rozh/track') && tagOf('taxi_rozh/track/1001/tkA') === 'track/1001', 'B2: chief + 1 активная поездка — 7; точечный track/1001/tkA (тег track/1001), весь track не слушается');
  // точечный callback наполняет T_LIVE
  const cb1 = store.listeners['taxi_rozh/track/1001/tkA'].value[0];
  cb1({ val: () => ({ tkA: { lat: 53.24, lon: 50.05, t: Date.now(), st: 'acc', k: 'tkA' } }) });
  ok(E("T_LIVE['1001'] && T_LIVE['1001'].tkA && T_LIVE['1001'].tkA.lat") === 53.24 && E("T_TRACK") === true, 'B2: callback точечного track-слушателя наполняет T_LIVE[orderId] и T_TRACK=true');
  E("S.orders.push({id:1002,from:'C',to:'D',price:120,status:'way',drvId:'d2',created:2,trackKey:'tkB'}); syncSnapOrders(); syncTrackWatch();");
  ok(activeCount() === 8 && activePaths().includes('taxi_rozh/track/1002/tkB'), 'B2: chief + 2 активные поездки — 8 (≤8)');
  E("S.orders.push({id:1003,from:'E',to:'F',price:130,status:'acc',drvId:'d1',created:3,trackKey:'tkC'}); syncSnapOrders(); syncTrackWatch();");
  ok(activeCount() === 9 && activePaths().filter(p => p.indexOf('taxi_rozh/track/') === 0).length === 3, 'B2: chief + 3 активные поездки — 9 (максимум 6 базовых + N точечных track); лимит ≤8 относится к покою/1–2 поездкам');
  // смена ключа — переподписка
  E("S.orders[0].trackKey='tkA2'; syncSnapOrders(); syncTrackWatch();");
  paths = activePaths();
  ok(activeCount() === 9 && !paths.includes('taxi_rozh/track/1001/tkA') && paths.includes('taxi_rozh/track/1001/tkA2') && E("typeof T_LIVE['1001']") === 'undefined', 'B2: смена trackKey — переподписка на track/1001/tkA2, старый слушатель снят, устаревший T_LIVE очищен');
  // завершение — снятие
  E("S.orders[0].status='done'; S.orders[1].status='dec'; S.orders[2].status='done'; syncSnapOrders(); syncTrackWatch();");
  ok(activeCount() === 6 && !activePaths().some(p => p.indexOf('taxi_rozh/track') === 0) && E("Object.keys(T_LIVE).length") === 0 && E("T_TRACK") === false, 'B2: все поездки завершены — track-слушатели сняты (снова 6), T_LIVE пуст, T_TRACK=false');
  // detach → 0; повторный attach → 6
  E("detachLive();");
  ok(activeCount() === 0 && inv().length === 0 && E("listenerCount()") === 0 && E("Object.keys(T_LIVE).length") === 0 && E("T_TRACK") === false, 'B2: detachLive снимает ВСЕ слушатели (0), чистит реестр и T_LIVE');
  ok(store.offCalls.some(c => c[0] === 'taxi_users/chief1') && store.offCalls.some(c => c[0] === 'taxi_rozh/orders') && store.offCalls.some(c => c[0] === 'taxi_rozh/track/1001/tkA2'), 'B2: off вызван для self, root-узлов и точечных track-слушателей');
  E("attachUsers(); attachRootLive();"); await sleep(20);
  ok(activeCount() === 6 && E("usersAttached") === true && E("rootAttached") === true, 'B2: после detachLive повторный attachUsers/attachRootLive снова даёт 6 слушателей (флаги сброшены)');
  // chief → non-chief (снятие chief-флага): users/all снимается, safe once + таймер, 5 слушателей
  E("onUsersSelf({val:function(){return {role:'disp',status:'ok',chief:false,fio:'Павел'};}})"); await sleep(40);
  paths = activePaths();
  ok(activeCount() === 5 && !paths.includes('taxi_users') && paths.join(',') === ['taxi_rozh/drivers', 'taxi_rozh/drv', 'taxi_rozh/orders', 'taxi_rozh/settings', 'taxi_users/chief1'].join(',') && E("!!usersSafeT") === true, 'B2: снятие chief-флага (onUsersSelf chief:false) — users/all снят, осталось 5 (root 4 + self), запущен safe-таймер; root taxi_users отсутствует');
  ok(store.events.some(e => e[0] === 'once' && e[1] === 'taxi_users/d1/role') && store.events.some(e => e[0] === 'once' && e[1] === 'taxi_users/d1/status') && store.events.some(e => e[0] === 'once' && e[1] === 'taxi_users/d1/hasDocs'), 'B2: после снятия chief-флага профили водителей читаются ТОЛЬКО одноразово (role/status/hasDocs)');
  // обратно chief → users/all добавлен, safe-таймер остановлен, 6
  E("onUsersSelf({val:function(){return {role:'disp',status:'ok',chief:true,fio:'Павел'};}})"); await sleep(40);
  paths = activePaths();
  ok(activeCount() === 6 && paths.includes('taxi_users') && E("!!usersSafeT") === false, 'B2: возврат chief-флага — users/all снова слушается, safe-таймер остановлен, 6 слушателей');

  // =====================================================================================
  // B2: non-chief — покой 5, +1/2 поездки 6/7; нет users/all; safe once; root drv остаётся (нужен для копий)
  // =====================================================================================
  setupDisp(false);
  E("attachUsers(); attachRootLive();"); await sleep(40);
  paths = activePaths();
  ok(activeCount() === 5 && paths.join(',') === ['taxi_rozh/drivers', 'taxi_rozh/drv', 'taxi_rozh/orders', 'taxi_rozh/settings', 'taxi_users/chief1'].join(','), 'B2 non-chief в покое — ровно 5: self + root orders/drivers/drv/settings; root taxi_users/users-all отсутствует; получено ' + activeCount() + ' [' + paths.join(',') + ']');
  ok(!paths.includes('taxi_users') && store.events.filter(e => e[0] === 'once' && e[1] === 'taxi_users/d1/status').length === 1 && store.events.some(e => e[0] === 'once' && e[1] === 'taxi_users/d2/role') && E("!!usersSafeT") === true, 'B2 non-chief: role/status/hasDocs водителей — одноразовые .once; постоянных safe-слушателей и users/all нет; safe-таймер активен');
  ok(E("JSON.stringify(listenerInventory().map(function(x){return x.tag;}))") === JSON.stringify(['users/self', 'root/orders', 'root/drivers', 'root/drv', 'root/settings']), 'B2 non-chief: теги ровно users/self + 4 root; users/all отсутствует');
  E("S.orders=[{id:2001,from:'A',to:'B',price:100,status:'acc',drvId:'d1',created:1,trackKey:'tkN'}]; syncSnapOrders(); syncTrackWatch();");
  ok(activeCount() === 6 && activePaths().includes('taxi_rozh/track/2001/tkN'), 'B2 non-chief + 1 активная поездка — 6');
  E("S.orders.push({id:2002,from:'C',to:'D',price:110,status:'way',drvId:'d2',created:2,trackKey:'tkN2'}); syncSnapOrders(); syncTrackWatch();");
  ok(activeCount() === 7 && activePaths().includes('taxi_rozh/track/2002/tkN2'), 'B2 non-chief + 2 активные поездки — 7');
  E("detachLive();");
  ok(activeCount() === 0 && E("!!usersSafeT") === false && inv().length === 0, 'B2 non-chief detachLive → 0 слушателей и safe-таймер остановлен');

  // =====================================================================================
  // B2: driver — только users/self + drv/self (2); root-слушателей нет; pending — только self (1)
  // =====================================================================================
  clean();
  E("role='drv'; uid='d1'; profile={role:'drv',status:'ok',fio:'Галя'}; S={drivers:[{id:'d1',uid:'d1',name:'Галя',onShift:true}],orders:[],drvRaw:{}}; USERS={d1:{role:'drv',status:'ok'}}; try{syncSnapAll();}catch(e){}");
  E("attachUsers(); attachDrvLive(); attachGeoLive(); attachRootLive(); syncTrackWatch();"); await sleep(30);
  paths = activePaths();
  ok(activeCount() === 2 && paths.join(',') === ['taxi_rozh/drv/d1', 'taxi_users/d1'].join(','), 'B2 driver: ровно 2 слушателя — users/self (taxi_users/d1) и drv/self (taxi_rozh/drv/d1); root orders/drivers/drv/settings/track/users-all отсутствуют; получено ' + activeCount() + ' [' + paths.join(',') + ']');
  ok(!paths.some(p => p.indexOf('taxi_rozh/') === 0 && p !== 'taxi_rozh/drv/d1') && !paths.includes('taxi_users') && !paths.some(p => p.indexOf('taxi_rozh/track') === 0), 'B2 driver: нет root-drv/root-orders/users-all/track-слушателей (только свои узлы)');
  ok(store.events.some(e => e[0] === 'once' && e[1] === 'taxi_rozh/geo'), 'B2 driver: geo читается одноразово (.once), не live');
  E("attachUsers(); attachDrvLive();"); await sleep(10);
  ok(activeCount() === 2, 'B2 driver: повторные attachUsers/attachDrvLive идемпотентны (флаги usersAttached/drvAttached) — по-прежнему 2');
  E("detachLive();");
  ok(activeCount() === 0 && E("usersAttached") === false && E("drvAttached") === false && inv().length === 0, 'B2 driver detachLive → 0, флаги сброшены');
  // pending: только self (1)
  clean();
  E("role=null; uid='p1'; profile={role:'drv',status:'pending',fio:'Новичок'}; S=null; USERS={};");
  E("attachUsers();"); await sleep(20);
  paths = activePaths();
  ok(activeCount() === 1 && paths.join(',') === 'taxi_users/p1' && !paths.includes('taxi_users'), 'B2 pending: только users/self (1) — root-слушателей нет; одобрение обрабатывается onUsersSelf');
  E("detachLive();");
  ok(activeCount() === 0, 'B2 pending detachLive → 0');

  // =====================================================================================
  // A5: baseline/эквивалентность ordersMapJson/_collectOrderChanges (код НЕ менялся — P3)
  // =====================================================================================
  function mkOrders(n, nDrv) {
    const T = 1700000000000; const orders = [], drivers = [], users = {};
    for (let d = 1; d <= nDrv; d++) { drivers.push({ id: 'd' + d, uid: 'd' + d, name: 'Водитель ' + d, phone: '+7999000' + d, car: 'Лада', carNum: 'А' + d, birth: '', onShift: d % 2 === 0, rate: 13, paidComm: 0 }); users['d' + d] = { role: 'drv', status: 'ok', fio: 'Водитель ' + d }; }
    for (let i = 1; i <= n; i++) {
      const st = (i % 5 === 0) ? 'acc' : (i % 7 === 0) ? 'way' : (i % 3 === 0) ? 'done' : (i % 11 === 0) ? 'dec' : 'new';
      const o = { id: 100000 + i, from: 'Улица ' + i, to: 'Дом ' + i, phone: '+799900000' + (i % 100), price: 100 + (i % 200), waitFee: (i % 4 === 0) ? 10 : 0, type: 'Поездка', comment: i % 9 === 0 ? 'Комментарий ' + i : '', status: st, drvId: 'd' + ((i % nDrv) + 1), created: T - 900000 + i * 100, statusT: T - 900000 + i * 100, trackKey: 'tk' + (100000 + i) };
      if (st === 'done') o.doneT = T - 800000 + i * 100; if (st === 'acc' || st === 'way') o.accT = T - 700000 + i * 100; if (st === 'way') o.wayT = T - 600000 + i * 100;
      orders.push(o);
    }
    return { orders, drivers, users };
  }
  function loadA5(n, nDrv) {
    const d = mkOrders(n, nDrv);
    clean();
    E("beep=function(){}; notify=function(){}; role='disp'; uid='chief1'; profile={chief:true,role:'disp',status:'ok',fio:'Павел'};" +
      "S={drivers:" + JSON.stringify(d.drivers) + ",orders:" + JSON.stringify(d.orders) + ",drvRaw:{},statsReset:0,statsResetDay:0,statsResetMon:0,settings:{},geo:{}};" +
      "USERS=" + JSON.stringify(d.users) + "; FMT={orders:'v2',drivers:'v2'}; curPanel='settings'; expandedDrv=null; lastNotif=null; T_LIVE={}; DRV_COPY_BASE={}; try{syncSnapAll();}catch(e){}");
    return d;
  }
  // --- 300 заказов / 50 водителей: эталонная полная сериализация vs _collectOrderChanges ---
  let d300 = loadA5(300, 50);
  let sync0 = JSON.parse(E("JSON.stringify(SYNC.orders)"));
  ok(Object.keys(sync0).length === 300 && sync0['100001'] === JSON.stringify(d300.orders[0]) && Object.keys(JSON.parse(E("JSON.stringify(SYNC.drivers)"))).length === 50, 'A5: syncSnapAll построил SYNC.orders (300) и SYNC.drivers (50) — эталонные полные строки JSON.stringify');
  E("window.__baseOrders=JSON.parse(JSON.stringify(S.orders)); window.__baseSyncOrders=Object.assign({},SYNC.orders);");
  let oc0 = JSON.parse(E("(function(){var oc=_collectOrderChanges();return JSON.stringify({c:oc.changed.length,r:oc.removed.length});})()"));
  ok(oc0.c === 0 && oc0.r === 0, 'A5: без изменений _collectOrderChanges() → changed=0, removed=0');
  // мутация: 1 изменённый (price), 1 новый, 1 удалённый
  E("(function(){var o=S.orders[10];o.price=(+o.price||0)+1;S.orders.push({id:999999,from:'Новый',to:'Заказ',price:100,status:'new',drvId:null,created:Date.now(),statusT:Date.now()});S.orders.splice(3,1);})()");
  let oc = JSON.parse(E("(function(){var oc=_collectOrderChanges();return JSON.stringify({changed:oc.changed.map(function(c){return {id:c.id,isNew:c.isNew,oldIsNull:c.old===null,hasNew:!!c.o};}),removed:oc.removed.map(function(r){return r.id;}),refChanged:oc.changed.map(function(c){return S.orders.indexOf(c.o)>=0;}),refRemoved:oc.removed.map(function(r){return r.old&&r.old.id!=null;})});})()"));
  let refMap = JSON.parse(E("JSON.stringify(ordersMapJson(S.orders))"));
  let refChanged = Object.keys(refMap).filter(id => refMap[id] !== sync0[id]).sort();
  let refRemoved = Object.keys(sync0).filter(id => !(id in refMap)).sort();
  let gotChanged = oc.changed.map(c => String(c.id)).sort(), gotRemoved = oc.removed.map(String).sort();
  ok(JSON.stringify(gotChanged) === JSON.stringify(refChanged) && JSON.stringify(gotRemoved) === JSON.stringify(refRemoved), 'A5 (300): _collectOrderChanges даёт ТОТ ЖЕ набор changed/removed, что эталонное сравнение полной сериализации ordersMapJson(S.orders) с SYNC.orders: changed=' + JSON.stringify(gotChanged) + ' removed=' + JSON.stringify(gotRemoved));
  ok(gotChanged.length === 2 && gotRemoved.length === 1 && oc.refChanged.every(Boolean) && oc.refRemoved.every(Boolean) && oc.changed.every(c => c.hasNew === true), 'A5 (300): changed = изменённый + новый (c.o — ссылки на объекты S.orders), removed = удалённый; old сохраняется');
  ok(oc.changed.filter(c => c.isNew === true).length === 1 && oc.changed.filter(c => c.oldIsNull === false).length === 1, 'A5 (300): isNew=true только у нового заказа; у изменённого old не null');
  // v2 paths
  let v2 = JSON.parse(E("(function(){var oc=_collectOrderChanges();var p=_v2OrderPaths(oc);return JSON.stringify({keys:Object.keys(p).sort(),changedVals:oc.changed.map(function(c){return p['orders/'+c.id]===c.o;}),removedNull:oc.removed.map(function(r){return p['orders/'+r.id]===null;}),len:Object.keys(p).length});})()"));
  let wantV2 = ['orders/100011', 'orders/100004', 'orders/999999'].sort();
  ok(v2.len === 3 && JSON.stringify(v2.keys) === JSON.stringify(wantV2) && v2.changedVals.every(Boolean) && v2.removedNull.every(Boolean), 'A5 (300): _v2OrderPaths — ровно orders/<изменённый>, orders/<новый> и orders/<удалённый>=null; формат v2 (per-order) не изменился: ' + JSON.stringify(v2.keys));
  // legacy apply: _applyOrderDiffArr(base, oc) === S.orders
  let applied = E("(function(){var oc=_collectOrderChanges();window.__oc=oc;var arr=_applyOrderDiffArr(window.__baseOrders,oc);return JSON.stringify(arr);})()");
  ok(applied === E("JSON.stringify(S.orders)"), 'A5 (300): _applyOrderDiffArr(база до мутаций, oc) восстанавливает ровно текущий S.orders (legacy-путь, формат массива не изменился)');
  // legacy _sendLegacyNode: transaction получает базу и применяет oc
  store.transactions.length = 0;
  const trRes = JSON.parse(await E("_sendLegacyNode('orders',window.__oc,_applyOrderDiffArr,_v2OrderPaths).then(function(r){return JSON.stringify(r);})"));
  ok(trRes && trRes.ok === true && trRes.scope === 'orders' && store.transactions.length === 1 && store.transactions[0][0] === 'taxi_rozh/orders', 'A5 (300): _sendLegacyNode("orders") использует transaction на taxi_rozh/orders (legacy-формат сохранён)');
  // (вызов cb из Node: функция страницы; результат сравниваем с S.orders)
  let legacyOut = null;
  try { legacyOut = JSON.stringify(store.transactions[0][1](clone(JSON.parse(E("JSON.stringify(window.__baseOrders)"))))); } catch (e) { legacyOut = 'ERR:' + (e && e.message); }
  ok(legacyOut === E("JSON.stringify(S.orders)") && E("FMT.orders") === 'v2', 'A5 (300): transaction-callback legacy-ветки применяет тот же diff к базе и даёт текущий S.orders (FMT в тесте не переключался — _sendLegacyNode вызван напрямую)');
  // rollback: _dispSnapState → мутации → _dispRollback → S.orders/SYNC восстановлены, повторный diff пуст
  let snapRes = JSON.parse(E("(function(){syncSnapOrders();var snap=_dispSnapState();var before=JSON.stringify(S.orders),bs=JSON.stringify(SYNC.orders);S.orders[7].price=777;S.orders.push({id:888888,from:'X',to:'Y',price:1,status:'new',drvId:null,created:1,statusT:1});S.orders.splice(9,1);SYNC.orders['100011']='changed';var mid=(_collectOrderChanges().changed.length);_dispRollback(snap);var oc=_collectOrderChanges();return JSON.stringify({mid:mid,ordersOk:JSON.stringify(S.orders)===before,syncOk:JSON.stringify(SYNC.orders)===bs,afterC:oc.changed.length,afterR:oc.removed.length,len:S.orders.length});})()"));
  ok(snapRes.mid >= 1 && snapRes.ordersOk === true && snapRes.syncOk === true && snapRes.afterC === 0 && snapRes.afterR === 0 && snapRes.len === 300, 'A5 (300) rollback: _dispSnapState → мутации → _dispRollback восстанавливает S.orders и SYNC.orders (карта строк), после отката _collectOrderChanges пуст (ничего не «залипло» на запись)');
  // после rollback новые изменения снова детектируются
  E("S.orders[0].price=(+S.orders[0].price||0)+2;");
  let ocAfter = JSON.parse(E("(function(){var oc=_collectOrderChanges();return JSON.stringify({ids:oc.changed.map(function(c){return String(c.id);})});})()"));
  ok(ocAfter.ids.length === 1 && ocAfter.ids[0] === '100001', 'A5 (300): после rollback новое изменение снова детектируется (100001)');
  // ключевые пути обновления SYNC (важно для будущего инкрементального diff; сейчас код не менялся)
  let syncPaths = JSON.parse(E("(function(){syncSnapOrders();var a=_collectOrderChanges();S.orders[0].price=(+S.orders[0].price||0)+3;_editSync(100001);var b=_collectOrderChanges();S.orders[1].price=(+S.orders[1].price||0)+1;var c=_collectOrderChanges();S.orders[0].price=(+S.orders[0].price||0)+5;var d=_collectOrderChanges();syncSnapOrders();var e=_collectOrderChanges();_editRemoveLocal(100003);var f=_collectOrderChanges();return JSON.stringify({a:a.changed.length,aR:a.removed.length,b:b.changed.length,bR:b.removed.length,c:c.changed.map(function(x){return String(x.id);}),d:d.changed.length,e:e.changed.length,eR:e.removed.length,f:f.changed.length,fR:f.removed.length,has100003:S.orders.some(function(o){return String(o.id)==='100003';}),syncHas100003:('100003' in SYNC.orders)});})()"));
  ok(syncPaths.a === 0 && syncPaths.aR === 0 && syncPaths.b === 0 && syncPaths.bR === 0, 'A5 SYNC: syncSnapOrders() и _editSync(id) обновляют SYNC.orders — diff после них пуст (локальная оптимистичная синхронизация eSave)');
  ok(JSON.stringify(syncPaths.c) === JSON.stringify(['100002']) && syncPaths.d === 2 && syncPaths.e === 0 && syncPaths.eR === 0, 'A5 SYNC: _editSync(100001) скрывает только 100001 из diff; следующее изменение 100002 детектируется; затем изменены оба (100001+100002, d=2); syncSnapOrders() (live-эхо) снова обнуляет diff');
  ok(syncPaths.has100003 === false && syncPaths.syncHas100003 === false && syncPaths.f === 0 && syncPaths.fR === 0, 'A5 SYNC: _editRemoveLocal(id) удаляет запись и из S.orders, и из SYNC.orders — diff не считает её removed (удаление не пишется; важно для будущего dirty-подхода)');
  // вернуть 300-заказов в согласованное состояние перед _dispSave-сценариями не нужно: они используют clean()+свой S

  // --- _dispSave: v2 per-order update; legacy transaction (малый набор, drvId=null, чтобы без drv-путей) ---
  clean();
  E("beep=function(){}; notify=function(){}; role='disp'; uid='chief1'; profile={chief:true,role:'disp',status:'ok',fio:'Павел'}; S={drivers:[],orders:[{id:1,from:'A',to:'B',price:100,status:'new',drvId:null,created:1,statusT:1,type:'Поездка'},{id:2,from:'C',to:'D',price:200,status:'new',drvId:null,created:2,statusT:2,type:'Поездка'}],drvRaw:{},statsReset:0,statsResetDay:0,statsResetMon:0,settings:{},geo:{}}; USERS={}; FMT={orders:'v2',drivers:'v2'}; try{syncSnapAll();}catch(e){}");
  E("S.orders[0].price=105; S.orders.push({id:3,from:'E',to:'F',price:300,status:'new',drvId:null,created:3,statusT:3,type:'Поездка'});");
  store.writes.length = 0;
  let saveV2 = JSON.parse(await E("_dispSave().then(function(r){return JSON.stringify(r);})"));
  const upd = store.writes.filter(w => w[0] === 'update' && w[1] === 'taxi_rozh');
  const updKeys = upd.length ? Object.keys(upd[0][2]).sort() : [];
  const allUpdKeys = upd.reduce((a, w) => a.concat(Object.keys(w[2])), []);
  ok(saveV2 && saveV2.ok === true && saveV2.scopes.indexOf('orders') >= 0 && upd.length >= 1 && updKeys.indexOf('orders/1') >= 0 && updKeys.indexOf('orders/3') >= 0 && updKeys.indexOf('orders/2') < 0 && allUpdKeys.indexOf('orders/2') < 0 && allUpdKeys.indexOf('orders/1') >= 0 && allUpdKeys.indexOf('orders/3') >= 0, 'A5 _dispSave (v2): пишутся только изменённый orders/1 и новый orders/3 (per-order update, orders/2 не пишется); формат v2 сохранён: ' + JSON.stringify(updKeys) + ' / всего ключей ' + JSON.stringify(allUpdKeys.sort()));
  // legacy
  clean();
  E("beep=function(){}; notify=function(){}; role='disp'; uid='chief1'; profile={chief:true,role:'disp',status:'ok',fio:'Павел'}; S={drivers:[],orders:[{id:1,from:'A',to:'B',price:100,status:'new',drvId:null,created:1,statusT:1,type:'Поездка'},{id:2,from:'C',to:'D',price:200,status:'new',drvId:null,created:2,statusT:2,type:'Поездка'}],drvRaw:{},statsReset:0,statsResetDay:0,statsResetMon:0,settings:{},geo:{}}; USERS={}; FMT={orders:'legacy',drivers:'v2'}; try{syncSnapAll();}catch(e){}");
  E("S.orders[0].price=105; S.orders.push({id:3,from:'E',to:'F',price:300,status:'new',drvId:null,created:3,statusT:3,type:'Поездка'});");
  store.transactions.length = 0; store.writes.length = 0;
  let saveLeg = JSON.parse(await E("_dispSave().then(function(r){return JSON.stringify(r);})"));
  ok(saveLeg && saveLeg.ok === true && store.transactions.length === 1 && store.transactions[0][0] === 'taxi_rozh/orders' && !store.writes.some(w => w[0] === 'update' && w[1] === 'taxi_rozh' && w[2] && w[2]['orders/1']), 'A5 _dispSave (legacy): заказы пишутся transaction на taxi_rozh/orders (не per-order update) — legacy-формат сохранён');
  let legCbOut = null;
  try { legCbOut = JSON.stringify(store.transactions[0][1]([{ id: 1, from: 'A', to: 'B', price: 100, status: 'new', drvId: null, created: 1, statusT: 1, type: 'Поездка' }, { id: 2, from: 'C', to: 'D', price: 200, status: 'new', drvId: null, created: 2, statusT: 2, type: 'Поездка' }])); } catch (e) { legCbOut = 'ERR:' + (e && e.message); }
  ok(legCbOut === E("JSON.stringify(S.orders)"), 'A5 _dispSave (legacy): transaction-callback применяет diff к legacy-массиву и даёт текущий S.orders (изменённый 1, новый 3, 2 сохранён)');

  // --- замеры 300/50 и 1000/200 (информационно; пороги с большим запасом) ---
  function hrt() { return process.hrtime.bigint(); }
  function ms(a, b, reps) { return Number(b - a) / 1e6 / reps; }
  async function bench(n, nDrv, reps) {
    loadA5(n, nDrv);
    let t0 = hrt(); for (let i = 0; i < reps; i++) E("_collectOrderChanges()"); let tCollect = ms(t0, hrt(), reps);
    t0 = hrt(); for (let i = 0; i < reps; i++) E("ordersMapJson(S.orders)"); let tMap = ms(t0, hrt(), reps);
    t0 = hrt(); for (let i = 0; i < reps; i++) E("_dispSnapState()"); let tSnap = ms(t0, hrt(), reps);
    t0 = hrt(); for (let i = 0; i < reps; i++) E("JSON.stringify(S.orders)"); let tBig = ms(t0, hrt(), reps);
    E("S.orders[10].price=(+S.orders[10].price||0)+1;S.orders.push({id:999999,from:'Новый',to:'Заказ',price:100,status:'new',drvId:null,created:Date.now(),statusT:Date.now()});S.orders.splice(3,1);");
    t0 = hrt(); for (let i = 0; i < reps; i++) E("_collectOrderChanges()"); let tCollectMix = ms(t0, hrt(), reps);
    let det = JSON.parse(E("(function(){var oc=_collectOrderChanges();return JSON.stringify({ids:oc.changed.map(function(c){return String(c.id);}).sort(),rem:oc.removed.map(function(r){return String(r.id);})});})()"));
    const res = { n, nDrv, reps, collectNoChangeMs: +tCollect.toFixed(3), collectOneChangeMs: +tCollectMix.toFixed(3), ordersMapJsonMs: +tMap.toFixed(3), dispSnapStateMs: +tSnap.toFixed(3), stringifyWholeOrdersMs: +tBig.toFixed(3), payloadBytes: E("JSON.stringify(S.orders).length"), changed: det.ids, removed: det.rem };
    console.log('INFO A5 bench ' + n + '/' + nDrv + ': ' + JSON.stringify(res));
    return res;
  }
  let b300 = await bench(300, 50, 7);
  let b1000 = await bench(1000, 200, 4);
  ok(b300.changed.length === 2 && b300.removed.length === 1 && b1000.changed.length === 2 && b1000.removed.length === 1, 'A5 bench: на 300 и 1000 заказах _collectOrderChanges корректно находит 2 changed + 1 removed');
  ok(b300.collectOneChangeMs < 200 && b1000.collectOneChangeMs < 500 && b300.collectNoChangeMs < 200 && b1000.collectNoChangeMs < 500 && b1000.dispSnapStateMs < 1000, 'A5 bench: время с большим запасом (300: collect ' + b300.collectOneChangeMs + ' мс, 1000: collect ' + b1000.collectOneChangeMs + ' мс, snap1000 ' + b1000.dispSnapStateMs + ' мс; пороги 200/500/1000 мс)');

  ok(errs.length === 0, 'jsdom: после всех сценариев ошибок нет: ' + errs.slice(0, 2).join('; '));
  console.log('TOTAL OK=' + okN + ' FAIL=' + failN + ' jsdomErrors=' + errs.length);
  process.exit(failN ? 1 : 0);
})().catch(e => { console.error('CRASH', e && e.stack || e); process.exit(2); });
