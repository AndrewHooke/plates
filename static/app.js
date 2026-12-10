/* Светофор — фронтенд (vanilla JS, без сборки и внешних зависимостей) */
(function () {
'use strict';

/* ================= утилиты ================= */
const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));
const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ESC[c]);
const store = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* ignore */ } },
};
const pad = n => String(n).padStart(2, '0');
const isoLocal = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;

function plural(n, a, b, c) {
  n = Math.abs(n) % 100;
  const n1 = n % 10;
  if (n > 10 && n < 20) return c;
  if (n1 > 1 && n1 < 5) return b;
  if (n1 === 1) return a;
  return c;
}
const pDays = n => `${n} ${plural(n, 'день', 'дня', 'дней')}`;

function parseT(s) {
  const m = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/.exec(String(s || ''));
  return m ? { date: `${m[1]}-${m[2]}-${m[3]}`, dm: `${m[3]}.${m[2]}`, t: `${m[4]}:${m[5]}` } : null;
}
function fmtTime(s) {
  const p = parseT(s);
  if (!p) return s ? String(s) : '—';
  return p.date === isoLocal(new Date()).slice(0, 10) ? p.t : `${p.dm} ${p.t}`;
}

/* ================= состояние ================= */
const STOPS = [1, 60, 360, 1440, 4320, 10080, 28800];
const PRESETS = [
  { label: '1 мин', m: 1 }, { label: '1 ч', m: 60 }, { label: '6 ч', m: 360 }, { label: '1 д', m: 1440 },
  { label: '3 дн', m: 4320 }, { label: '7 дн', m: 10080 }, { label: '20 дн', m: 28800 },
];
const S = {
  view: 'setup', tab: 'b',
  config: { poll_interval_seconds: 7, max_lookback_minutes: 28800, expiry_days: 20 },
  cameras: [], camsLoaded: false, roles: {},
  rangeP: 815, exact: null,
  session: null, launching: false,
  events: new Map(), since: null, historyLoaded: false, loadingHistory: false, histOffset: 0, histMore: false,
  collapsed: {}, photoOpen: {}, busy: {}, flash: new Set(),
  blPhoto: {}, bl: [], excluded: [], blLoaded: false, blFlash: new Set(), filter: '',
  banner: null, user: null,
};
let gen = 0;            // «поколение» сессии: отбрасываем устаревшие ответы
let pollTimer = null, polling = false, bannerTimer = null;

/* ================= сеть ================= */
class ApiError extends Error {
  constructor(msg, o) { super(msg); this.status = (o && o.status) || 0; this.network = !!(o && o.network); }
}
async function api(method, path, body, opts) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 15000);
  let res, txt = '';
  try {
    res = await fetch(path, {
      method, cache: 'no-store', signal: ctrl.signal,
      headers: body !== undefined ? { 'Content-Type': 'application/json' } : undefined,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    txt = await res.text();
  } catch (e) {
    throw new ApiError(e && e.name === 'AbortError' ? 'Сервер не ответил за 15 секунд (таймаут)' : 'Нет соединения с сервером', { network: true });
  } finally { clearTimeout(timer); }
  let data = null;
  if (txt) { try { data = JSON.parse(txt); } catch (e) { data = null; } }
  if (!res.ok) {
    let d = data && data.detail;
    if (Array.isArray(d)) d = d.map(x => x && x.msg ? x.msg : String(x)).join('; ');
    if (res.status === 401 && !(opts && opts.noAuth)) onUnauthorized();
    if (res.status === 403) d = 'Только для администратора';
    if (res.status === 503) d = 'База данных недоступна (503)' + (d ? ': ' + d : '');
    throw new ApiError(d || `Ошибка сервера (${res.status})`, { status: res.status });
  }
  return data;
}

/* ---- полоса ошибок ---- */
const errors = {};
const errBar = $('#errbar');
function renderErr() {
  const keys = Object.keys(errors);
  errBar.hidden = !keys.length;
  if (keys.length) $('#errtext').textContent = errors[keys[0]].msg + (keys.length > 1 ? ` (и ещё ошибок: ${keys.length - 1})` : '');
}
function setErr(key, e, retry) {
  if (e && e.status === 401) return;   // экран входа показывает onUnauthorized()
  errors[key] = { msg: e && e.message ? e.message : String(e), retry };
  renderErr();
  if (key === 'action') { const g = errors[key]; setTimeout(() => { if (errors.action === g) clrErr('action'); }, 15000); }
}
function clrErr(key) { if (errors[key]) { delete errors[key]; renderErr(); } }
$('#errclose').addEventListener('click', () => { Object.keys(errors).forEach(k => delete errors[k]); renderErr(); });
$('#errretry').addEventListener('click', async () => {
  const rs = Object.values(errors).map(x => x.retry).filter(Boolean);
  $('#errtext').textContent = 'Повторная попытка…';
  await Promise.all(rs.map(f => Promise.resolve().then(f).catch(() => {})));
  renderErr();
});

/* ================= тема / сайдбар / часы ================= */
const root = document.documentElement;
function applyTheme(t) {
  root.dataset.theme = t;
  $$('.js-theme-icon').forEach(i => { i.className = 'ti ' + (t === 'dark' ? 'ti-sun' : 'ti-moon') + ' js-theme-icon'; });
  $('.js-theme-label').textContent = t === 'dark' ? 'Светлая тема' : 'Тёмная тема';
}
function applySidebar(v) {
  root.dataset.sidebar = v;
  $('.js-collapse-icon').className = 'ti ' + (v === 'expanded' ? 'ti-layout-sidebar-left-collapse' : 'ti-layout-sidebar-left-expand') + ' js-collapse-icon';
}
$$('.js-theme').forEach(b => b.addEventListener('click', () => {
  const t = root.dataset.theme === 'dark' ? 'light' : 'dark';
  applyTheme(t); store.set('stf-theme', t);
}));
$('.js-collapse').addEventListener('click', () => {
  const v = root.dataset.sidebar === 'expanded' ? 'collapsed' : 'expanded';
  applySidebar(v); store.set('stf-sidebar', v);
});
function tick() { const d = new Date(); $('#clock').textContent = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; }

/* ================= настройка: ползунок и пресеты ================= */
const slider = $('#range-slider');
const fromP = p => Math.max(1, Math.round(Math.exp(Math.log(28800) * p / 1000)));
const pFromMin = m => Math.round(1000 * Math.log(m) / Math.log(28800));
function minutes() {
  if (S.exact) return S.exact;
  const raw = fromP(S.rangeP);
  for (const p of STOPS) if (Math.abs(raw - p) / p < 0.04) return p;
  return raw;
}
function fmtRange(min) {
  const d = Math.floor(min / 1440), h = Math.floor((min % 1440) / 60), m = min % 60;
  if (d > 0) return `${pDays(d)} ${h} ${plural(h, 'час', 'часа', 'часов')}`;
  if (h > 0) return `${h} ${plural(h, 'час', 'часа', 'часов')} ${m} ${plural(m, 'минута', 'минуты', 'минут')}`;
  return `${m} ${plural(m, 'минута', 'минуты', 'минут')}`;
}
function fmtShort(min) {
  const d = Math.floor(min / 1440), h = Math.floor((min % 1440) / 60), m = min % 60;
  if (d > 0) return pDays(d);
  if (h > 0) return `${h} ${plural(h, 'час', 'часа', 'часов')}`;
  return `${m} ${plural(m, 'минута', 'минуты', 'минут')}`;
}
const roleIds = r => allCamIds().filter(id => (S.roles[id] || 'pool') === r);
function allCamIds() {
  const ids = S.cameras.map(c => c.id);
  Object.keys(S.roles).forEach(id => { if (!ids.includes(id)) ids.push(id); });
  return ids;
}
function camName(id) {
  const c = S.cameras.find(c => c.id === id);
  return c && c.name && c.name !== id ? c.name : '';
}

function camItem(id, kind) {
  const nm = camName(id);
  const head = `<div class="cam" data-id="${esc(id)}"><div class="cam-txt"><span class="cam-id">${esc(id)}</span>` +
    (nm ? `<span class="cam-name" title="${esc(nm)}">${esc(nm)}</span>` : '') + '</div>';
  if (kind === 'pool') {
    return head + `<div class="cam-btns"><button class="rbtn a" data-act="assign" data-role="A" data-id="${esc(id)}" title="Назначить роль А" aria-label="Роль А">А</button>` +
      `<button class="rbtn b" data-act="assign" data-role="B" data-id="${esc(id)}" title="Назначить роль Б" aria-label="Роль Б">Б</button></div></div>`;
  }
  return head + `<button class="retbtn" data-act="ret" data-id="${esc(id)}" title="Вернуть в пул" aria-label="Убрать"><i class="ti ti-x"></i></button></div>`;
}
/* подсказка «камер нет»: админу — ссылка на страницу «Камеры», остальным — просьба */
const noCamsHTML = () => isAdmin()
  ? 'Добавьте камеры на странице «<button class="linkbtn" data-nav="cameras">Камеры</button>»'
  : 'Попросите администратора добавить камеры';
function renderCams() {
  const pool = roleIds('pool'), a = roleIds('A'), b = roleIds('B');
  let ph;
  if (!S.camsLoaded && !pool.length) ph = '<div class="col-empty pool">Загрузка камер…</div>';
  else if (!pool.length) ph = `<div class="col-empty pool">${S.cameras.length || allCamIds().length ? 'Все камеры назначены' : noCamsHTML()}</div>`;
  else ph = pool.map(id => camItem(id, 'pool')).join('');
  $('#cams-pool').innerHTML = ph;
  $('#cams-a').innerHTML = a.length ? a.map(id => camItem(id, 'role')).join('') : '<div class="col-empty">Нет камер</div>';
  $('#cams-b').innerHTML = b.length ? b.map(id => camItem(id, 'role')).join('') : '<div class="col-empty">Нет камер</div>';
  $('#avail-count').textContent = `${pool.length} ${plural(pool.length, 'камера', 'камеры', 'камер')}`;
  renderSummary();
}
function renderSummary() {
  const a = roleIds('A').length, b = roleIds('B').length;
  $('#summary').textContent = `${a} ${plural(a, 'камера', 'камеры', 'камер')} А · ${b} ${plural(b, 'камера', 'камеры', 'камер')} Б · окно ${fmtShort(minutes())}`;
  $('#launch-btn').classList.toggle('disabled', a + b < 1 || S.launching);
}
const rd = $('#range-d'), rh = $('#range-h'), rm = $('#range-m');
function renderRange() {
  const min = minutes();
  if (![rd, rh, rm].includes(document.activeElement)) {
    rd.value = Math.floor(min / 1440); rh.value = Math.floor((min % 1440) / 60); rm.value = min % 60;
  }
  $('#range-label').textContent = fmtRange(min);
  const pct = (S.rangeP / 10).toFixed(1);
  slider.style.background = `linear-gradient(90deg, var(--accent-red) 0%, var(--accent-red) ${pct}%, var(--bg-surface) ${pct}%, var(--bg-surface) 100%)`;
  $$('#range-presets .chip').forEach(c => c.classList.toggle('on', +c.dataset.m === min));
  renderSummary();
}
function setExact(total) {
  total = Math.min(28800, Math.max(1, Math.round(total) || 1));
  S.exact = total; S.rangeP = Math.min(1000, Math.max(0, pFromMin(total)));
  slider.value = String(S.rangeP);
  renderRange();
}
function onExactInput() {
  const n = el => Math.max(0, parseInt(el.value, 10) || 0);
  setExact(n(rd) * 1440 + n(rh) * 60 + n(rm));
}
[rd, rh, rm].forEach(el => {
  el.addEventListener('input', onExactInput);
  el.addEventListener('change', () => {
    onExactInput();
    rd.value = Math.floor(S.exact / 1440); rh.value = Math.floor((S.exact % 1440) / 60); rm.value = S.exact % 60;
  });
});
function setRangeP(p, syncSlider) {
  S.exact = null;
  S.rangeP = Math.min(1000, Math.max(0, p));
  if (syncSlider) slider.value = String(S.rangeP);
  renderRange();
}
function buildChips() {
  $('#range-presets').innerHTML = PRESETS.map(p => `<button class="chip" data-m="${p.m}">${esc(p.label)}</button>`).join('');
}

slider.addEventListener('input', () => setRangeP(Number(slider.value), false));
$('#range-presets').addEventListener('click', e => {
  const c = e.target.closest('.chip'); if (c) setRangeP(pFromMin(+c.dataset.m), true);
});
$('#range-dec').addEventListener('click', () => {
  const cur = minutes(), lower = STOPS.filter(x => x < cur);
  setRangeP(pFromMin(lower.length ? lower[lower.length - 1] : STOPS[0]), true);
});
$('#range-inc').addEventListener('click', () => {
  const cur = minutes(), higher = STOPS.filter(x => x > cur);
  setRangeP(pFromMin(higher.length ? higher[0] : 28800), true);
});
$('#v-setup').addEventListener('click', e => {
  const b = e.target.closest('[data-act]'); if (!b) return;
  const id = b.dataset.id;
  if (b.dataset.act === 'assign') S.roles[id] = b.dataset.role;
  else if (b.dataset.act === 'ret') S.roles[id] = 'pool';
  else return;
  renderCams();
});

/* ================= навигация / шапка ================= */
function renderChrome() {
  const on = !!S.session;
  $$('.js-pill').forEach(p => p.classList.toggle('on', on));
  $$('.js-pill-dot').forEach(d => d.classList.toggle('on', on));
  $$('.js-pill-text').forEach(t => { t.textContent = on ? 'Сессия активна' : 'Не настроена'; });
  const g = $('#tl-green');
  g.setAttribute('fill', on ? '#22c55e' : 'var(--unlit)');
  g.style.animation = on ? 'stfPulse 1.7s ease-in-out infinite' : '';
  $('#stop-btn').hidden = !on;
  const m = S.view === 'monitor';
  $$('.nav-btn').forEach(b => {
    const k = b.dataset.nav;
    b.classList.toggle('on', (k === 'monitor' && m) || (k !== 'monitor' && k === S.view));
  });
  $('#view-title').textContent = S.view === 'cameras' ? 'Камеры' : S.view === 'users' ? 'Пользователи' : S.view === 'profile' ? 'Профиль' : S.view === 'watch' ? 'Списки камер' : S.view === 'setup' ? 'Конфигурация сессии' : (S.tab === 'b' ? 'Мониторинг · Камеры Б' : 'Мониторинг · Чёрный список');
  $('#v-setup').hidden = S.view !== 'setup';
  $('#v-monitor').hidden = !m;
  $('#v-watch').hidden = S.view !== 'watch';
  $('#v-cameras').hidden = S.view !== 'cameras';
  $('#v-users').hidden = S.view !== 'users';
  $('#v-profile').hidden = S.view !== 'profile';
  $$('.tab').forEach(t => t.classList.toggle('on', t.dataset.tab === S.tab));
  $('#nosession').hidden = on;
  $('#tab-b').hidden = !(on && S.tab === 'b');
  $('#tab-a').hidden = !(on && S.tab === 'a');
}
const isAdmin = () => !!S.user && S.user.role === 'admin';
function go(view, tab) {
  if ((view === 'cameras' || view === 'users') && !isAdmin()) return;
  if (tab) S.tab = tab;
  if (S.view !== view) { S.view = view; $('#main').scrollTop = 0; }
  renderChrome();
  if (view === 'setup' && !S.session) loadCameras(true);
  if (view === 'monitor' && S.session) { renderCamsB(); renderBlacklist(); }
  if (view === 'watch') watchOpen();
  if (view === 'profile') profileOpen();
  if (view === 'cameras') { renderAdminCams(); loadAdminCams(); }
  if (view === 'users') { renderUsers(); loadUsers(); }
}
document.addEventListener('click', e => {
  const n = e.target.closest('[data-nav]');
  if (n) { const k = n.dataset.nav; if (['setup', 'watch', 'profile', 'monitor', 'cameras', 'users'].includes(k)) go(k); return; }
  const t = e.target.closest('.tab');
  if (t) go('monitor', t.dataset.tab);
});

/* ================= загрузка данных настройки ================= */
async function loadCameras(silent) {
  try {
    const list = await api('GET', '/api/cameras?days=30');
    clrErr('cameras');
    S.cameras = Array.isArray(list) ? list : [];
    S.camsLoaded = true;
  } catch (e) {
    if (!silent || !S.camsLoaded) setErr('cameras', e, () => loadCameras(false));
  }
  renderCams();
  renderCamsB();
}

async function launch() {
  const a = roleIds('A'), b = roleIds('B');
  if (S.launching || a.length + b.length < 1) return;
  S.launching = true; $('#launch-btn').classList.add('busy'); renderSummary();
  const body = { cameras_a: a, cameras_b: b, lookback_minutes: minutes() };
  try {
    const r = await api('POST', '/api/session', body);
    clrErr('action');
    S.session = Object.assign({ session_id: r && r.session_id, active: true, created_at: isoLocal(new Date()) }, body);
    startMonitor();
    go('monitor', 'b');
  } catch (e) {
    setErr('action', e, launch);
  } finally {
    S.launching = false; $('#launch-btn').classList.remove('busy'); renderSummary();
  }
}
$('#launch-btn').addEventListener('click', launch);

async function stopSession() {
  try {
    await api('DELETE', '/api/session');
    clrErr('action');
    sessionEnded();
    go('setup');
  } catch (e) { setErr('action', e, stopSession); }
}
$('#stop-btn').addEventListener('click', stopSession);

function sessionEnded() {
  stopMonitor();
  S.session = null;
  Object.keys(errors).forEach(k => { if (k !== 'cameras') delete errors[k]; });
  renderErr();
  renderChrome();
  renderCams();
}
/* 409 от сервера = сессия уже остановлена */
function sessionLost(e) {
  if (e && e.status === 409 && S.session) { sessionEnded(); go('setup'); return true; }
  return false;
}

/* восстановить настройку из конфигурации сессии */
function applySessionToSetup(s) {
  S.roles = {};
  (s.cameras_a || []).forEach(id => { S.roles[id] = 'A'; });
  (s.cameras_b || []).forEach(id => { S.roles[id] = 'B'; });
  if (s.lookback_minutes) setExact(s.lookback_minutes);
  renderRange(); renderCams();
}

/* ================= мониторинг: камеры Б ================= */
const STATUS = {
  green: { label: 'Зелёный' }, yellow: { label: 'Жёлтый' }, red: { label: 'Красный' },
};
function setHTML(el, html) { if (el._h !== html) { el._h = html; el.innerHTML = html; } }

function pct(x) { return Math.round((Number(x) || 0) * 100); }
function candList(m) {
  if (!m) return [];
  if (m.candidates && m.candidates.length) return m.candidates;
  if (m.matched_plate) return [{ plate: m.matched_plate, camera_id: m.matched_camera, time: m.matched_time, similarity: m.similarity, event_id: m.event_id }];
  return [];
}
function evDetail(ev) {
  const m = ev.match;
  if (!m) return '';
  if (ev.status === 'red' && !ev.resolved) {
    return m.matched_camera ? `Совпадение ${m.matched_camera} · ${fmtTime(m.matched_time)}` : 'Совпадение в чёрном списке';
  }
  const c = candList(m);
  if (!c.length) return '';
  return 'Похоже ' + c.slice(0, 3).map(x => `${x.plate} · совпадение ${pct(x.similarity)}%`).join('; ');
}
const photoUrl = id => `/api/photo/${encodeURIComponent(id)}/image`;
function phBox(src, icon, label) {
  const inner = src
    ? `<img src="${esc(src)}" alt="${esc(label)}" loading="lazy" data-icon="${icon}" data-label="${esc(label)}">`
    : `<i class="ti ti-${icon}"></i><span>${esc(label)}</span>`;
  return `<div class="ph">${inner}</div>`;
}
/* если картинка не загрузилась — плейсхолдер как в макете */
document.addEventListener('error', e => {
  const img = e.target;
  if (img && img.tagName === 'IMG' && img.dataset.icon && img.parentElement && img.parentElement.classList.contains('ph')) {
    img.parentElement.innerHTML = `<i class="ti ti-${esc(img.dataset.icon)}"></i><span>${esc(img.dataset.label)}</span>`;
  }
}, true);

function evHTML(ev) {
  const st = STATUS[ev.status] ? ev.status : 'green';
  const detail = evDetail(ev);
  const showDetail = !!detail && (st === 'red' || ev.resolved || st === 'yellow');
  const showActions = st === 'yellow' && !ev.resolved;
  const gateSrc = ev.photo_url || (showActions && ev.source_event_id != null ? photoUrl(ev.source_event_id) : null);
  const hasPhoto = !!gateSrc;
  const open = !!S.photoOpen[ev.id] && hasPhoto;
  const photoBtn = hasPhoto ? `<button class="abtn" data-act="photo" data-ev="${esc(ev.id)}" title="Показать фото"><i class="ti ti-photo"></i>${open ? 'Скрыть фото' : 'Показать фото'}</button>` : '';
  const busy = S.busy[ev.id] ? ' disabled' : '';
  const id = esc(ev.id);
  let h = `<div class="ev${S.flash.has(ev.id) ? ' flash' : ''}" data-ev="${id}"><div class="evmain">` +
    `<span class="plate">${esc(ev.plate)}</span><span class="evtime">${esc(fmtTime(ev.time))}</span>` +
    `<span class="stat-pill ${st}">${STATUS[st].label}</span></div>`;
  if (showDetail) h += `<div class="evdetail"><i class="ti ti-info-circle"></i>${esc(detail)}</div>`;
  if (showActions) {
    h += `<div class="evacts">${photoBtn}` +
      `<button class="abtn g" data-act="resolve" data-v="green" data-ev="${id}" title="Чисто"${busy}><i class="ti ti-check"></i>Чисто → Зелёный</button>` +
      `<button class="abtn r" data-act="resolve" data-v="red" data-ev="${id}" title="Опасно"${busy}><i class="ti ti-x"></i>Опасно → Красный</button></div>`;
  }
  if (!showActions && hasPhoto) h += `<div class="evacts">${photoBtn}</div>`;
  if (open) {
    const c = candList(ev.match)[0];
    const dbId = c && c.event_id != null ? c.event_id : (ev.match && ev.match.event_id != null ? ev.match.event_id : null);
    h += '<div class="photos">' + phBox(gateSrc, 'camera', 'фото с ворот') +
      (ev.match ? phBox(dbId != null ? photoUrl(dbId) : null, 'database', 'фото из БД') : '') +
      (detail ? `<div class="phinfo"><span class="cap">Сопоставление</span><span>${esc(detail)}</span></div>` : '') + '</div>';
  }
  if (ev.resolved) h += '<div class="resolved"><i class="ti ti-circle-check-filled"></i>Проверено вручную</div>';
  return h + '</div>';
}

function sortedEvents() {
  return Array.from(S.events.values()).sort((a, b) => (a.time < b.time ? 1 : a.time > b.time ? -1 : b.id - a.id));
}
function renderCamsB() {
  const box = $('#cams-b-list');
  if (!S.session) { setHTML(box, ''); return; }
  if (S.loadingHistory && !S.historyLoaded) {
    setHTML(box, '<div class="loading"><i class="ti ti-loader-2"></i>Загрузка истории…</div>'); return;
  }
  const lm = $('#load-more');
  lm.hidden = !(S.histMore && S.historyLoaded);
  lm.disabled = S.loadingHistory;
  const evs = sortedEvents();
  // камеры Б сейчас + камеры, чьи записи группы Б остались от прошлых назначений (запись остаётся за группой)
  const camIds = S.session.cameras_b.slice();
  evs.forEach(e => { if (!camIds.includes(e.camera_id)) camIds.push(e.camera_id); });
  if (!camIds.length) {
    setHTML(box, '<div class="ev-empty">Камеры Б не назначены — сессия накапливает базу зоны А.</div>'); return;
  }
  const html = camIds.map(id => {
    const list = evs.filter(e => e.camera_id === id);
    const cnt = { green: 0, yellow: 0, red: 0 };
    list.forEach(e => { cnt[STATUS[e.status] ? e.status : 'green']++; });
    const collapsed = !!S.collapsed[id];
    const nm = camName(id);
    return `<div class="camcard${collapsed ? ' collapsed' : ''}" data-cam="${esc(id)}">` +
      `<button class="camhead" data-act="toggle" data-cam="${esc(id)}" title="Развернуть"><i class="ti ti-device-cctv"></i>` +
      `<div class="ct"><span class="cid">${esc(id)}</span>${nm ? `<span class="cnm">${esc(nm)}</span>` : ''}</div>` +
      `<div class="cnts"><span class="cnt g">${cnt.green}</span>` +
      (cnt.yellow ? `<span class="cnt y">${cnt.yellow}</span>` : '') + (cnt.red ? `<span class="cnt r">${cnt.red}</span>` : '') + '</div>' +
      `<i class="ti ti-chevron-${collapsed ? 'down' : 'up'} chev"></i></button>` +
      '<div class="cambody"><div>' +
      '<div class="evhead"><span>Номер</span><span>Время</span><span>Результат</span></div>' +
      (list.length ? list.map(evHTML).join('') : '<div class="ev-empty">Событий пока нет</div>') +
      '</div></div></div>';
  }).join('');
  setHTML(box, html);
}

$('#load-more').addEventListener('click', () => { if (!S.loadingHistory) loadHistory(); });
$('#cams-b-list').addEventListener('click', e => {
  const b = e.target.closest('[data-act]'); if (!b) return;
  const act = b.dataset.act;
  if (act === 'toggle') {
    const id = b.dataset.cam;
    S.collapsed[id] = !S.collapsed[id];
    const card = b.closest('.camcard');
    card.classList.toggle('collapsed', S.collapsed[id]);
    const ch = $('.chev', b); if (ch) ch.className = `ti ti-chevron-${S.collapsed[id] ? 'down' : 'up'} chev`;
    $('#cams-b-list')._h = null;
  } else if (act === 'photo') {
    const id = Number(b.dataset.ev);
    S.photoOpen[id] = !S.photoOpen[id];
    renderCamsB();
  } else if (act === 'resolve') {
    resolveEvent(Number(b.dataset.ev), b.dataset.v);
  }
});

async function resolveEvent(id, verdict) {
  if (S.busy[id]) return;
  const g = gen;
  S.busy[id] = true; renderCamsB();
  try {
    const r = await api('PATCH', `/api/events/${id}/resolve`, { verdict });
    if (g !== gen) return;
    clrErr('action');
    const old = S.events.get(id) || {};
    S.events.set(id, Object.assign({}, old, r || {}, { id, status: (r && r.status) || verdict, resolved: true }));
    S.photoOpen[id] = false;
  } catch (e) {
    if (g !== gen) return;
    if (!sessionLost(e)) setErr('action', e, () => resolveEvent(id, verdict));
  } finally {
    delete S.busy[id];
    if (g === gen) renderCamsB();
  }
}

/* ---- баннер ---- */
function showBanner(b) {
  S.banner = b;
  renderBanner();
  clearTimeout(bannerTimer);
  bannerTimer = setTimeout(dismissBanner, 8000);
}
function dismissBanner() { clearTimeout(bannerTimer); S.banner = null; renderBanner(); }
function renderBanner() {
  const b = S.banner, box = $('#banner-box');
  if (!b) { setHTML(box, ''); return; }
  const h = `<div class="banner ${esc(b.status)}"><span class="bdot"></span><span class="blabel">${esc(b.label)}</span>` +
    (b.showPlate ? `<span class="bplate">${esc(b.plate)}</span>` : '') +
    `<span class="btext">${esc(b.text)}${b.detail ? `<span> (${esc(b.detail)})</span>` : ''}</span>` +
    '<button class="bx" data-act="dismiss" title="Закрыть" aria-label="Закрыть"><i class="ti ti-x"></i></button></div>';
  if (box._h !== h) { setHTML(box, h); }
}
$('#banner-box').addEventListener('click', e => { if (e.target.closest('[data-act="dismiss"]')) dismissBanner(); });

/* ---- ручная проверка ---- */
const checkInput = $('#check-input');
const normPlate = s => String(s || '').replace(/\s+/g, '').toUpperCase();
async function runCheck() {
  const plate = normPlate(checkInput.value);
  if (!plate) { checkInput.focus(); return; }
  const btn = $('#check-btn');
  if (btn.disabled) return;
  btn.disabled = true;
  try {
    const r = await api('POST', '/api/check', { plate });
    clrErr('action');
    const p = (r && r.plate) || plate;
    if (r.status === 'red') {
      showBanner({ status: 'red', label: 'Красный', plate: p, text: 'Совпадение в чёрном списке',
        detail: [r.matched_camera, r.matched_time ? fmtTime(r.matched_time) : ''].filter(Boolean).join(' · '), showPlate: true });
    } else if (r.status === 'yellow') {
      const c = (r.candidates || []).slice(0, 3).map(x => `${x.plate} · ${pct(x.similarity)}%`).join('; ');
      showBanner({ status: 'yellow', label: 'Жёлтый', plate: p, text: 'Грязный номер — требуется фото-проверка', detail: c ? 'Похоже ' + c : '', showPlate: false });
    } else {
      showBanner({ status: 'green', label: 'Зелёный', plate: p, text: 'Проезд разрешён', detail: '', showPlate: true });
    }
  } catch (e) {
    if (!sessionLost(e)) setErr('action', e, runCheck);
  } finally { btn.disabled = false; }
}
$('#check-btn').addEventListener('click', runCheck);
checkInput.addEventListener('keydown', e => { if (e.key === 'Enter') runCheck(); });

/* ---- события и polling ---- */
function mergeEvents(list, notify) {
  if (!Array.isArray(list)) return;
  const newRed = [];
  for (const ev of list) {
    if (!ev || ev.id == null) continue;
    const old = S.events.get(ev.id);
    S.events.set(ev.id, old ? Object.assign({}, old, ev) : ev);
    if (ev.time && (!S.since || ev.time > S.since)) S.since = ev.time;
    if (!old && notify && ev.status === 'red' && !ev.manual) newRed.push(ev);
  }
  if (newRed.length) {
    newRed.sort((a, b) => (a.time < b.time ? -1 : 1));
    newRed.forEach(ev => {
      S.flash.add(ev.id);
      setTimeout(() => { S.flash.delete(ev.id); }, 1800);
    });
    const ev = newRed[newRed.length - 1], m = ev.match || {};
    showBanner({ status: 'red', label: 'Красный', plate: ev.plate, showPlate: true,
      text: `Камера ${ev.camera_id}: совпадение в чёрном списке` + (newRed.length > 1 ? ` (новых красных: ${newRed.length})` : ''),
      detail: [m.matched_camera, m.matched_time ? fmtTime(m.matched_time) : ''].filter(Boolean).join(' · ') });
  }
}
const HIST_PAGE = 20;
async function loadHistory() {
  const g = gen, s = S.session;
  if (!s) return;
  S.loadingHistory = true; renderCamsB();
  try {
    const arr = await api('GET', `/api/events/history?limit=${HIST_PAGE}&offset=${S.histOffset}`);
    if (g !== gen) return;
    clrErr('history');
    const list = Array.isArray(arr) ? arr : [];
    mergeEvents(list, false);
    S.histOffset += list.length;
    S.histMore = list.length >= HIST_PAGE;
    S.historyLoaded = true;
    if (!S.since) S.since = isoLocal(new Date(Date.now() - (S.config.expiry_days || 20) * 86400000));
  } catch (e) {
    if (g !== gen) return;
    if (!sessionLost(e)) setErr('history', e, loadHistory);
  } finally {
    if (g === gen) { S.loadingHistory = false; renderCamsB(); }
  }
}
async function pollLatest() {
  const g = gen;
  try {
    const arr = await api('GET', '/api/events/latest?since=' + encodeURIComponent(S.since));
    if (g !== gen) return;
    clrErr('latest');
    mergeEvents(arr, true);
    renderCamsB();
  } catch (e) {
    if (g !== gen) return;
    if (!sessionLost(e)) setErr('latest', e, pollLatest);
  }
}
async function pollTick() {
  if (!S.session || polling) return;
  polling = true;
  const g = gen;
  try {
    await Promise.all([S.historyLoaded ? pollLatest() : loadHistory(), refreshBlacklist(), syncSession()]);
  } finally {
    polling = false;
    if (g === gen && S.session) scheduleTick();
  }
}
function scheduleTick() {
  clearTimeout(pollTimer);
  const sec = Math.min(10, Math.max(5, Number(S.config.poll_interval_seconds) || 7));
  pollTimer = setTimeout(pollTick, sec * 1000);
}
function startMonitor() {
  stopMonitor();
  gen++;
  S.events = new Map(); S.since = null; S.historyLoaded = false; S.loadingHistory = false; S.histOffset = 0; S.histMore = false;
  S.collapsed = {}; S.photoOpen = {}; S.busy = {}; S.flash = new Set();
  S.bl = []; S.excluded = []; S.blLoaded = false; S.banner = null;
  renderBanner(); renderChrome(); renderCamsB(); renderBlacklist();
  polling = true;
  const g = gen;
  Promise.all([loadHistory(), refreshBlacklist()]).finally(() => {
    polling = false;
    if (g === gen && S.session) scheduleTick();
  });
}
function stopMonitor() {
  gen++;
  clearTimeout(pollTimer); pollTimer = null; polling = false;
  clearTimeout(bannerTimer);
  S.banner = null; S.events = new Map(); S.bl = []; S.excluded = []; S.blLoaded = false; S.historyLoaded = false; S.loadingHistory = false; S.histOffset = 0; S.histMore = false;
  renderBanner(); renderCamsB(); renderBlacklist();
}

/* ================= чёрный список (камеры А) ================= */
async function refreshBlacklist() {
  const g = gen;
  if (!S.session) return;
  try {
    const [bl, ex] = await Promise.all([api('GET', '/api/blacklist'), api('GET', '/api/blacklist/excluded')]);
    if (g !== gen) return;
    clrErr('blacklist');
    const nb = Array.isArray(bl) ? bl : [], ne = Array.isArray(ex) ? ex : [];
    if (S.blLoaded) {
      const prev = new Set(S.bl.map(r => r.plate));
      nb.forEach(r => {
        if (!prev.has(r.plate)) { S.blFlash.add(r.plate); setTimeout(() => S.blFlash.delete(r.plate), 1000); }
      });
    }
    S.bl = nb; S.excluded = ne; S.blLoaded = true;
  } catch (e) {
    if (g !== gen) return;
    if (!sessionLost(e)) setErr('blacklist', e, refreshBlacklist);
  }
  if (g === gen) renderBlacklist();
}

function remainClass(d) { return d <= 3 ? ' warn' : d <= 7 ? ' mid' : ''; }
function renderBlacklist() {
  const n = S.bl.length;
  $$('.js-active-count').forEach(el => { el.textContent = String(n); });
  $('#stat-excluded').textContent = String(S.excluded.length);
  const s = S.session;
  $('#stat-cams-a').textContent = String(s ? s.cameras_a.length : 0);
  $('#stat-window').textContent = s ? fmtShort(s.lookback_minutes) : '—';
  $$('.js-expiry').forEach(el => { el.textContent = String(S.config.expiry_days || 20); });

  const f = normPlate(S.filter);
  const rows = S.bl.filter(r => !f || String(r.plate).toUpperCase().includes(f));
  setHTML($('#bl-rows'), rows.map(r => {
    const d = Number(r.days_remaining);
    const busy = S.busy['x' + r.plate] ? ' disabled' : '';
    const op = !!S.blPhoto[r.plate] && !!r.photo_url;
    return `<div class="trow${S.blFlash.has(r.plate) ? ' flash' : ''}">` +
      `<span class="plate">${esc(r.plate)}</span><span class="tcam">${esc(r.camera_id)}</span>` +
      `<span class="r ttime">${esc(fmtTime(r.event_time))}</span>` +
      `<span class="r"><span class="remain${remainClass(d)}">${isNaN(d) ? '—' : pDays(d)}</span></span>` +
      `<span class="r">${r.photo_url ? `<button class="abtn" data-act="blphoto" data-plate="${esc(r.plate)}" title="Фото"><i class="ti ti-photo"></i>${op ? 'Скрыть' : 'Фото'}</button> ` : ''}` +
      `<button class="delbtn" data-act="del" data-plate="${esc(r.plate)}" title="Удалить из списка" aria-label="Удалить"${busy}><i class="ti ti-trash"></i>Удалить</button></span></div>` +
      (op ? `<div class="blphoto">${phBox(r.photo_url, 'camera', 'фото с камеры А')}</div>` : '');
  }).join(''));
  const empty = $('#bl-empty');
  empty.hidden = rows.length > 0;
  empty.textContent = S.bl.length && !rows.length ? 'Ничего не найдено' : (S.blLoaded ? 'Нет активных записей' : 'Загрузка…');

  $('#bl-excluded').hidden = !S.excluded.length;
  setHTML($('#bl-excluded-rows'), S.excluded.map(r => {
    const busy = S.busy['x' + r.plate] ? ' disabled' : '';
    return '<div class="trow exc">' +
      `<span class="plate">${esc(r.plate)}</span><span class="tcam">${esc(r.camera_id || '—')}</span>` +
      `<span class="r ttime">${esc(fmtTime(r.event_time))}</span><span class="tx">исключён</span>` +
      `<span class="r"><button class="restbtn" data-act="restore" data-plate="${esc(r.plate)}" title="Восстановить" aria-label="Восстановить"${busy}><i class="ti ti-arrow-back-up"></i>Восстановить</button></span></div>`;
  }).join(''));
}

async function blAction(plate, kind) {
  const key = 'x' + plate;
  if (S.busy[key]) return;
  const g = gen;
  S.busy[key] = true; renderBlacklist();
  try {
    if (kind === 'del') await api('POST', '/api/blacklist/exclude', { plate });
    else await api('DELETE', '/api/blacklist/exclude/' + encodeURIComponent(plate));
    if (g !== gen) return;
    clrErr('action');
    delete S.busy[key];
    await refreshBlacklist();
    renderCamsB();
  } catch (e) {
    if (g !== gen) return;
    if (!sessionLost(e)) setErr('action', e, () => blAction(plate, kind));
  } finally {
    delete S.busy[key];
    if (g === gen) renderBlacklist();
  }
}
$('#tab-a').addEventListener('click', e => {
  const b = e.target.closest('[data-act]'); if (!b) return;
  if (b.dataset.act === 'blphoto') { S.blPhoto[b.dataset.plate] = !S.blPhoto[b.dataset.plate]; renderBlacklist(); return; }
  if (b.dataset.act === 'del' || b.dataset.act === 'restore') blAction(b.dataset.plate, b.dataset.act);
});
const filterInput = $('#filter-input');
filterInput.addEventListener('input', () => {
  S.filter = filterInput.value; $('#filter-clear').hidden = !S.filter; renderBlacklist();
});
$('#filter-clear').addEventListener('click', () => {
  filterInput.value = ''; S.filter = ''; $('#filter-clear').hidden = true; renderBlacklist(); filterInput.focus();
});

/* ================= Списки камер (не зависит от сессии) ================= */
const W = { active: [], archived: [], sel: null, items: [], more: false, loading: false, listText: '', dirty: false, timer: null };
const WPAGE = 50;
const TYPE_LABEL = { iflow: 'iFlow', findface: 'FindFace Multi', dahua: 'Dahua' };
const wconn = c => {
  const t = TYPE_LABEL[c.type] || '';
  if (!t) return 'подключение неизвестно';
  return [t, c.host, c.ff_camera_id != null && c.type === 'findface' ? 'ID ' + c.ff_camera_id : ''].filter(Boolean).join(' · ');
};
const wname = c => c.name || c.id;
const wcamBtn = c => `<button class="wcam${W.sel === c.id ? ' on' : ''}" data-wcam="${esc(c.id)}"><span><span class="wn">${esc(wname(c))}</span>` +
  `<span class="ws wconn">${esc(wconn(c))}</span>` +
  `<span class="ws">${wname(c) !== c.id ? esc(c.id) + ' · ' : ''}${c.events_count} ${plural(c.events_count, 'событие', 'события', 'событий')}</span></span>` +
  `<span class="badge">${c.list_count}</span></button>`;
function renderWatchSide() {
  setHTML($('#w-active'), W.active.length ? W.active.map(wcamBtn).join('') : `<div class="wempty">${noCamsHTML()}</div>`);
  setHTML($('#w-archived'), W.archived.map(wcamBtn).join(''));
  $('#w-arch-cap').hidden = !W.archived.length;
}
function renderWatchBody() {
  const cam = W.active.concat(W.archived).find(c => c.id === W.sel);
  $('#w-body').hidden = !cam;
  $('#w-empty').hidden = !!cam;
  if (!cam) {
    const none = !W.active.length && !W.archived.length;
    $('#w-empty-t').textContent = none ? 'Камер нет' : 'Выберите камеру';
    $('#w-empty-s').innerHTML = none ? noCamsHTML() + ' — они появятся здесь.' : 'Слева выберите камеру, чтобы задать её список номеров.';
    return;
  }
  $('#w-cam-kind').textContent = W.archived.includes(cam) ? 'Архивная камера' : 'Камера';
  $('#w-cam-title').textContent = wname(cam);
  $('#w-cam-conn').textContent = wconn(cam) + (wname(cam) !== cam.id ? ' · ' + cam.id : '') + (cam.deleted_at ? ' · удалена ' + fmtDate(cam.deleted_at) : '');
  $('#w-cam-count').textContent = cam.list_count;
  const row = e => `<div class="wrow"><span class="plate">${esc(e.plate)}</span><span class="wt">${esc(fmtTime(e.time))}` +
    (e.photo_url ? `<a href="${esc(e.photo_url)}" target="_blank" rel="noopener" title="Фото">фото</a>` : '') + '</span></div>';
  const inn = W.items.filter(e => e.in_list), out = W.items.filter(e => !e.in_list);
  setHTML($('#w-in'), inn.length ? inn.map(row).join('') : '<div class="wempty">Пока нет</div>');
  setHTML($('#w-out'), out.length ? out.map(row).join('') : '<div class="wempty">Пока нет</div>');
  $('#w-n-in').textContent = inn.length; $('#w-n-out').textContent = out.length;
  $('#w-more').hidden = !W.more; $('#w-more').disabled = W.loading;
}
async function watchCams() {
  try {
    const r = await api('GET', '/api/watch/cameras');
    clrErr('watch');
    W.active = r.active || []; W.archived = r.archived || [];
    if (W.sel && !W.active.concat(W.archived).some(c => c.id === W.sel)) W.sel = null;
    if (!W.sel) { const f = W.active[0] || W.archived[0]; if (f) { await watchSelect(f.id); return; } }
  } catch (e) { setErr('watch', e, watchCams); }
  renderWatchSide(); renderWatchBody();
}
async function watchSelect(id) {
  W.sel = id; W.items = []; W.more = false; W.dirty = false;
  renderWatchSide(); renderWatchBody();
  try {
    const l = await api('GET', `/api/watch/${encodeURIComponent(id)}/list`);
    if (W.sel !== id) return;
    $('#w-list').value = l.plates.join('\n'); $('#w-saved').hidden = true;
  } catch (e) { setErr('watch', e); }
  await watchEvents(false);
}
async function watchEvents(more) {
  const id = W.sel;
  if (!id || W.loading) return;
  W.loading = true; renderWatchBody();
  try {
    const off = more ? W.items.length : 0, lim = more ? WPAGE : Math.min(500, Math.max(WPAGE, W.items.length));
    const r = await api('GET', `/api/watch/${encodeURIComponent(id)}/events?limit=${lim}&offset=${off}`);
    if (W.sel !== id) return;
    clrErr('watch');
    W.items = more ? W.items.concat(r.items) : r.items;
    W.more = r.has_more;
  } catch (e) { setErr('watch', e, () => watchEvents(more)); }
  finally { W.loading = false; if (W.sel === id) renderWatchBody(); }
}
function watchOpen() {
  watchCams();
  clearInterval(W.timer);
  W.timer = setInterval(() => {
    if (S.view !== 'watch') { clearInterval(W.timer); return; }
    watchEvents(false);
  }, (S.config.poll_interval_seconds || 7) * 1000);
}
$('#w-active').addEventListener('click', e => { const b = e.target.closest('[data-wcam]'); if (b) watchSelect(b.dataset.wcam); });
$('#w-archived').addEventListener('click', e => { const b = e.target.closest('[data-wcam]'); if (b) watchSelect(b.dataset.wcam); });
$('#w-more').addEventListener('click', () => watchEvents(true));
$('#w-save').addEventListener('click', async () => {
  const id = W.sel; if (!id) return;
  const plates = $('#w-list').value.split(/[\n,;]+/).map(x => x.trim()).filter(Boolean);
  try {
    const r = await api('PUT', `/api/watch/${encodeURIComponent(id)}/list`, { plates });
    $('#w-list').value = r.plates.join('\n');
    const s = $('#w-saved'); s.hidden = false; s.textContent = `Сохранено: ${r.plates.length}`;
    W.loading = false; await watchCams(); await watchEvents(false);
  } catch (e) { setErr('action', e); }
});

/* ================= Профиль ================= */
const ME = { loaded: false, email: '', smtp: true, monitor: false, watch: {}, busy: false };
let meLoading = false;

function profileErr(sel, e) {
  const el = $(sel); if (!el) return;
  if (!e) { el.hidden = true; el.textContent = ''; return; }
  if (e.status === 401) return;
  el.hidden = false; el.textContent = e.message || String(e);
}
function flashSaved(sel) {
  const el = $(sel); if (!el) return;
  el.hidden = false;
  clearTimeout(el._t);                       // таймер — на своём элементе, чтобы две надписи не мешали друг другу
  el._t = setTimeout(() => { el.hidden = true; }, 3000);
}
const mwatch = id => ME.watch[String(id)] || { in_list: false, out_list: false };
function applyNotifications(n) {
  const w = n && n.watch && typeof n.watch === 'object' ? n.watch : {};
  ME.monitor = !!(n && n.monitor);
  ME.watch = {};
  Object.keys(w).forEach(id => {
    const x = w[id] || {};
    ME.watch[String(id)] = { in_list: !!x.in_list, out_list: !!x.out_list };
  });
}
function applyMe(m) {
  if (!m || typeof m !== 'object') return;
  ME.email = typeof m.email === 'string' ? m.email : '';
  if (typeof m.smtp_configured === 'boolean') ME.smtp = m.smtp_configured;
  applyNotifications(m.notifications);
  ME.loaded = true;
}
function renderProfileMeta() {
  const u = S.user || {};
  $('#p-username').textContent = u.username || '—';
  $('#p-role').textContent = ROLE[u.role] || u.role || '—';
  $('#p-smtp-note').hidden = ME.smtp || !ME.loaded;
  $('#p-test').disabled = !ME.loaded || !ME.smtp || ME.busy;
  // пока профиль не загружен, сохранение подписок стёрло бы их пустым набором
  $('#p-monitor').disabled = !ME.loaded;
  $('#p-notify-save').disabled = !ME.loaded || ME.busy;
}
function renderProfileCams() {
  const box = $('#p-cams');
  if (!S.camsLoaded) { setHTML(box, '<div class="prof-empty">Загрузка камер…</div>'); return; }
  if (!ME.loaded) { setHTML(box, '<div class="prof-empty">Не удалось загрузить подписки — обновите страницу.</div>'); return; }
  if (!S.cameras.length) { setHTML(box, `<div class="prof-empty">${noCamsHTML()}</div>`); return; }
  setHTML(box, S.cameras.map(c => {
    const w = mwatch(c.id), id = esc(c.id);
    return '<div class="prow">' +
      `<div class="prow-txt"><span class="prow-name">${esc(wname(c))}</span><span class="prow-conn">${esc(wconn(c))}</span></div>` +
      `<label class="pchk"><input type="checkbox" data-pcam="${id}" data-kind="in_list"${w.in_list ? ' checked' : ''}><span>из списка</span></label>` +
      `<label class="pchk"><input type="checkbox" data-pcam="${id}" data-kind="out_list"${w.out_list ? ' checked' : ''}><span>нет в списке</span></label>` +
      '</div>';
  }).join(''));
}
function setEmailValue() {
  const em = $('#p-email');
  if (document.activeElement !== em) em.value = ME.email;
}
function renderProfile() {
  renderProfileMeta(); setEmailValue(); renderProfileCams();
  $('#p-monitor').checked = ME.monitor;   // чекбокс перерисовываем только при загрузке данных, не при сохранении
}
async function loadMe() {
  try {
    const m = await api('GET', '/api/me');
    clrErr('profile');
    applyMe(m);
  } catch (e) {
    if (e.status !== 401) setErr('profile', e, profileOpen);
  }
  renderProfile();
}
async function loadProfileCams() {
  try {
    const l = await api('GET', '/api/cameras?days=30');
    S.cameras = Array.isArray(l) ? l : [];
    S.camsLoaded = true;
  } catch (e) {
    if (e.status !== 401 && !S.camsLoaded) setErr('profile', e, profileOpen);
  }
  renderProfileCams();
}
async function profileOpen() {
  if (meLoading) return;
  meLoading = true;
  renderProfileMeta(); setEmailValue();
  setHTML($('#p-cams'), '<div class="prof-empty">Загрузка…</div>');
  try {
    await loadMe();          // сначала подписки, потом чекбоксы — без мигания «всё снято»
    await loadProfileCams();
  } finally {
    meLoading = false; renderProfileMeta();
    if (S.view === 'profile') renderProfileCams();
  }
}
$('#user-box').addEventListener('click', () => go('profile'));

$('#p-email-form').addEventListener('submit', async e => {
  e.preventDefault();
  if (ME.busy) return;
  const email = $('#p-email').value.trim();
  if (email && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    profileErr('#p-email-err', new Error('Укажите корректный адрес почты')); $('#p-email').focus(); return;
  }
  profileErr('#p-email-err', null);
  const btn = $('#p-email-save');
  ME.busy = true; btn.disabled = true;
  try {
    const m = await api('PUT', '/api/me', { email });
    applyMe(m);
    $('#p-email').value = ME.email;
    flashSaved('#p-email-saved');
  } catch (er) { if (er.status !== 401) profileErr('#p-email-err', er); }
  finally { ME.busy = false; btn.disabled = false; renderProfileMeta(); }
});
$('#p-email').addEventListener('input', () => {
  $('#p-email-saved').hidden = true;
  profileErr('#p-email-err', null);
  testMsg('', '');
});

function testMsg(text, kind) {
  const el = $('#p-test-msg');
  el.hidden = !text;
  el.textContent = text || '';
  el.className = 'prof-msg' + (kind ? ' ' + kind : '');
}
$('#p-test').addEventListener('click', async () => {
  if (ME.busy || !ME.loaded) return;
  if (!ME.smtp) { testMsg('Почта не настроена администратором', 'err'); return; }
  const typed = $('#p-email').value.trim();
  if (!ME.email) {
    testMsg(typed ? 'Сначала сохраните адрес почты' : 'Сначала укажите и сохраните адрес почты', 'err');
    $('#p-email').focus(); return;
  }
  if (typed !== ME.email) { testMsg('Сначала сохраните адрес почты', 'err'); $('#p-email').focus(); return; }
  ME.busy = true; renderProfileMeta(); testMsg('Отправка…', '');
  try {
    await api('POST', '/api/me/test-email');
    testMsg('Тестовое письмо отправлено — проверьте почту', 'ok');
  } catch (e) {
    if (e.status === 401) return;
    if (e.status === 409) testMsg('Почта не настроена администратором', 'err');
    else testMsg(e.message || 'Не удалось отправить письмо', 'err');
  } finally { ME.busy = false; renderProfileMeta(); }
});

$('#p-monitor').addEventListener('change', e => {
  ME.monitor = !!e.target.checked;
  $('#p-notify-saved').hidden = true;
  profileErr('#p-notify-err', null);
});
$('#p-cams').addEventListener('change', e => {
  const cb = e.target.closest('input[data-pcam]'); if (!cb) return;
  const id = cb.dataset.pcam;
  const w = ME.watch[id] || (ME.watch[id] = { in_list: false, out_list: false });
  w[cb.dataset.kind] = !!cb.checked;
  $('#p-notify-saved').hidden = true;
  profileErr('#p-notify-err', null);
});
$('#p-notify-save').addEventListener('click', async () => {
  if (ME.busy) return;
  const btn = $('#p-notify-save');
  const rows = [], extra = [], seen = {};
  S.cameras.forEach(c => {
    const w = ME.watch[String(c.id)];
    seen[String(c.id)] = true;
    if (w && (w.in_list || w.out_list)) rows.push({ camera_id: c.id, in_list: !!w.in_list, out_list: !!w.out_list });
  });
  // подписки на камеры вне активного списка (например, архивные) не теряем
  Object.keys(ME.watch).forEach(id => {
    const w = ME.watch[id];
    if (seen[id] || !w || (!w.in_list && !w.out_list)) return;
    extra.push({ camera_id: id, in_list: !!w.in_list, out_list: !!w.out_list });
  });
  ME.busy = true; btn.disabled = true; profileErr('#p-notify-err', null);
  try {
    let r;
    try {
      r = await api('PUT', '/api/me/notifications', { monitor: !!ME.monitor, watch: rows.concat(extra) });
    } catch (e) {
      if (e.status !== 422 || !extra.length) throw e;   // камера из подписок исчезла — сохраняем без неё
      r = await api('PUT', '/api/me/notifications', { monitor: !!ME.monitor, watch: rows });
    }
    // ответ — либо {monitor, watch}, либо полный объект профиля {notifications:{...}}
    if (r && r.notifications && typeof r.notifications === 'object') applyNotifications(r.notifications);
    else if (r && typeof r === 'object') applyNotifications(r);
    flashSaved('#p-notify-saved');
  } catch (er) { if (er.status !== 401) profileErr('#p-notify-err', er); }
  finally { ME.busy = false; btn.disabled = false; renderProfileMeta(); renderProfileCams(); }
});

/* ================= администрирование: камеры и пользователи ================= */
const ROLE = { admin: 'Администратор', user: 'Пользователь' };
const ADM = { cams: [], camsLoaded: false, delCam: null, busy: false, users: [], usersLoaded: false, delUser: null, pwUser: null, editing: null, modalType: null };
const fmtDate = s => { const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(s || '')); return m ? `${m[3]}.${m[2]}.${m[1]}` : '—'; };
function pageErr(sel, e) {
  const el = $(sel);
  if (!e) { el.hidden = true; el.textContent = ''; return; }
  if (e.status === 401) return;
  el.hidden = false; el.textContent = e.message || String(e);
}

/* ---- камеры ---- */
async function loadAdminCams() {
  try {
    const l = await api('GET', '/api/admin/cameras');
    clrErr('admcams');
    const prev = ADM.cams.map(c => c.id);
    ADM.cams = Array.isArray(l) ? l : []; ADM.camsLoaded = true;
    const now = new Set(ADM.cams.map(c => String(c.id)));
    prev.filter(id => !now.has(String(id))).forEach(purgeCamera);   // камера пропала (удалена в другом месте)
  } catch (e) { setErr('admcams', e, loadAdminCams); }
  renderAdminCams();
}
function camSub(c) {
  return c.type === 'findface'
    ? `Сервер ${esc(c.host)} · камера №${esc(c.ff_camera_id)}`
    : `${esc(c.host)}:${esc(c.port || 80)}${c.user ? ' · ' + esc(c.user) : ''}`;
}
function renderAdminCams() {
  const box = $('#c-list');
  if (!ADM.camsLoaded) { setHTML(box, '<div class="loading"><i class="ti ti-loader-2"></i>Загрузка…</div>'); return; }
  if (!ADM.cams.length) { setHTML(box, '<div class="adm-empty">Камер пока нет. Нажмите «Добавить камеру».</div>'); return; }
  setHTML(box, ADM.cams.map(c => {
    const ff = c.type === 'findface', id = esc(c.id);
    let h = `<div class="aitem"><div class="arow"><div><div class="a-name">${esc(c.name)}</div><div class="a-sub mono">${camSub(c)}</div></div>` +
      `<span class="tbadge ${c.type === 'findface' ? 'findface' : c.type === 'dahua' ? 'dahua' : 'iflow'}">${esc(TYPE_LABEL[c.type] || c.type)}</span>` +
      `<span class="stpill${c.enabled ? ' on' : ''}">${c.enabled ? 'Включена' : 'Выключена'}</span>` +
      `<div class="a-acts"><button class="abtn" data-act="c-edit" data-id="${id}"><i class="ti ti-settings"></i>Изменить</button>` +
      `<button class="delbtn" data-act="c-del" data-id="${id}"><i class="ti ti-trash"></i>Удалить</button></div></div>`;
    if (ADM.delCam === c.id) {
      h += `<div class="aconfirm"><span>Удалить камеру «${esc(c.name)}»? История событий останется, камера уйдёт в архивные.</span>` +
        `<button class="delbtn" data-act="c-del-yes" data-id="${id}"${ADM.busy ? ' disabled' : ''}><i class="ti ti-trash"></i>Да, удалить</button>` +
        '<button class="abtn" data-act="c-del-no">Отмена</button></div>';
    }
    return h + '</div>';
  }).join(''));
}
/* убрать камеру из всего локального состояния (без запросов) */
function purgeCamera(id) {
  if (id == null) return;
  id = String(id);
  S.cameras = S.cameras.filter(c => String(c.id) !== id);
  delete S.roles[id]; delete S.collapsed[id];
  if (S.session) {
    S.session.cameras_a = (S.session.cameras_a || []).filter(x => String(x) !== id);
    S.session.cameras_b = (S.session.cameras_b || []).filter(x => String(x) !== id);
  }
  let n = 0;
  for (const [k, ev] of Array.from(S.events)) {
    if (String(ev.camera_id) === id) { S.events.delete(k); delete S.photoOpen[k]; n++; }
  }
  S.histOffset = Math.max(0, S.histOffset - n);
  S.bl = S.bl.filter(r => String(r.camera_id) !== id);
  S.excluded = S.excluded.filter(r => String(r.camera_id) !== id);
  ADM.cams = ADM.cams.filter(c => String(c.id) !== id);
  if (W.sel != null && String(W.sel) === id) { W.sel = null; W.items = []; W.more = false; W.dirty = false; }
  W.active = W.active.filter(c => String(c.id) !== id);
  W.archived = W.archived.filter(c => String(c.id) !== id);
}
/* сверить сессию с сервером: исчезла — «нет сессии», изменился состав камер — убрать лишние */
async function syncSession() {
  if (!S.session) return;
  const g = gen;
  let cur = null;
  try { cur = await api('GET', '/api/session/current'); }
  catch (e) {
    if (g !== gen || !S.session) return;
    if (e && (e.status === 404 || e.status === 409)) cur = null; else return;
  }
  if (g !== gen || !S.session) return;
  if (!cur || cur.active === false) { sessionEnded(); if (S.view === 'monitor') go('setup'); return; }
  const keep = new Set([].concat(cur.cameras_a || [], cur.cameras_b || []).map(String));
  [].concat(S.session.cameras_a || [], S.session.cameras_b || []).forEach(id => { if (!keep.has(String(id))) purgeCamera(id); });
  if (Array.isArray(cur.cameras_a)) S.session.cameras_a = cur.cameras_a;
  if (Array.isArray(cur.cameras_b)) S.session.cameras_b = cur.cameras_b;
  renderChrome();
}
/* единая точка: камеры добавлены/изменены/удалены — обновить все разделы */
async function onCamerasChanged(removedId) {
  if (removedId != null) {
    purgeCamera(removedId);
    renderAdminCams(); renderCams(); renderCamsB(); renderBlacklist(); renderWatchSide(); renderWatchBody();
  }
  await Promise.all([loadAdminCams(), loadCameras(true), syncSession()]);
  if (S.session) await refreshBlacklist();
  renderCams(); renderCamsB(); renderBlacklist();
  if (S.view === 'watch') await watchCams();
}
const camsChanged = onCamerasChanged;
$('#c-add').addEventListener('click', () => openCamModal(null));
$('#c-list').addEventListener('click', async e => {
  const b = e.target.closest('[data-act]'); if (!b) return;
  const act = b.dataset.act, id = b.dataset.id;
  pageErr('#c-err', null);
  if (act === 'c-edit') openCamModal(ADM.cams.find(c => String(c.id) === id));
  else if (act === 'c-del') { ADM.delCam = ADM.cams.find(c => String(c.id) === id).id; renderAdminCams(); }
  else if (act === 'c-del-no') { ADM.delCam = null; renderAdminCams(); }
  else if (act === 'c-del-yes' && !ADM.busy) {
    ADM.busy = true; renderAdminCams();
    try {
      await api('DELETE', `/api/admin/cameras/${encodeURIComponent(id)}`);
      ADM.delCam = null; ADM.busy = false;
      await onCamerasChanged(id);
    } catch (er) { ADM.busy = false; pageErr('#c-err', er); renderAdminCams(); }
  }
});

/* модальное окно камеры */
const cm = {
  modal: $('#cam-modal'), name: $('#cm-name'), hostI: $('#cm-host-i'), port: $('#cm-port'), user: $('#cm-user'), pass: $('#cm-pass'),
  hostD: $('#cm-host-d'), portD: $('#cm-port-d'), userD: $('#cm-user-d'), passD: $('#cm-pass-d'),
  hostF: $('#cm-host-f'), ffid: $('#cm-ffid'), en: $('#cm-enabled'), err: $('#cm-err'), save: $('#cm-save'),
};
function cmSetType(t) {
  ADM.modalType = t;
  $$('#cm-type .seg-b').forEach(b => b.setAttribute('aria-checked', String(b.dataset.type === t)));
  $('#cm-fields').hidden = !t;
  $$('#cm-fields [data-for]').forEach(d => { d.hidden = d.dataset.for !== t; });
  cm.save.disabled = !t;
  $('#cm-hook').textContent = `http://<IP этого приложения>:${S.config.findface_webhook_port || 8189}`;
}
function openCamModal(c) {
  ADM.editing = c ? c.id : null;
  $('#cm-title').textContent = c ? 'Изменить камеру' : 'Добавить камеру';
  const locked = !!c;
  $$('#cm-type .seg-b').forEach(b => { b.disabled = locked; });
  $('#cm-lock').hidden = !locked;
  cm.name.value = c ? c.name || '' : '';
  cm.hostI.value = c && c.type === 'iflow' ? c.host || '' : '';
  cm.port.value = c && c.type === 'iflow' && c.port ? c.port : 80;
  cm.user.value = c && c.type === 'iflow' ? c.user || '' : '';
  cm.pass.value = '';
  cm.pass.placeholder = c && c.has_password ? 'не менять' : '';
  cm.hostD.value = c && c.type === 'dahua' ? c.host || '' : '';
  cm.portD.value = c && c.type === 'dahua' && c.port ? c.port : 80;
  cm.userD.value = c && c.type === 'dahua' ? c.user || '' : '';
  cm.passD.value = '';
  cm.passD.placeholder = c && c.has_password ? 'не менять' : '';
  cm.hostF.value = c && c.type === 'findface' ? c.host || '' : '';
  cm.ffid.value = c && c.type === 'findface' && c.ff_camera_id != null ? c.ff_camera_id : '';
  cm.en.checked = c ? !!c.enabled : true;
  cm.err.hidden = true;
  cmSetType(c ? c.type : null);
  cm.modal.hidden = false;
  (c ? cm.name : $$('#cm-type .seg-b')[0]).focus();
}
function closeCamModal() { cm.modal.hidden = true; ADM.editing = null; cm.pass.value = ''; }
$('#cm-type').addEventListener('click', e => {
  const b = e.target.closest('.seg-b');
  if (b && !b.disabled) { cmSetType(b.dataset.type); cm.err.hidden = true; }
});
$('#cm-close').addEventListener('click', closeCamModal);
$('#cm-cancel').addEventListener('click', closeCamModal);
cm.modal.addEventListener('mousedown', e => { if (e.target === cm.modal) closeCamModal(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape' && !cm.modal.hidden) closeCamModal(); });
function cmFail(msg) { cm.err.hidden = false; cm.err.textContent = msg; }
$('#cam-form').addEventListener('submit', async e => {
  e.preventDefault();
  const t = ADM.modalType;
  if (!t) { cmFail('Сначала выберите тип API'); return; }
  const name = cm.name.value.trim();
  if (!name) { cmFail('Укажите название камеры'); cm.name.focus(); return; }
  const body = { name, type: t, enabled: cm.en.checked };
  if (t === 'iflow' || t === 'dahua') {
    const d = t === 'dahua';
    const hostEl = d ? cm.hostD : cm.hostI, portEl = d ? cm.portD : cm.port;
    const userEl = d ? cm.userD : cm.user, passEl = d ? cm.passD : cm.pass;
    const host = hostEl.value.trim(), port = parseInt(portEl.value, 10);
    if (!host) { cmFail('Укажите IP-адрес камеры'); hostEl.focus(); return; }
    if (!(port >= 1 && port <= 65535)) { cmFail('Порт должен быть числом от 1 до 65535'); portEl.focus(); return; }
    body.host = host; body.port = port; body.user = userEl.value.trim();
    if (passEl.value) body.password = passEl.value;   // пусто при редактировании = оставить прежний
  } else {
    const host = cm.hostF.value.trim(), ff = cm.ffid.value.trim();
    if (!host) { cmFail('Укажите IP-адрес сервера FindFace'); cm.hostF.focus(); return; }
    if (!/^\d+$/.test(ff)) { cmFail('ID камеры на сервере — целое число'); cm.ffid.focus(); return; }
    body.host = host; body.ff_camera_id = parseInt(ff, 10);
  }
  cm.save.disabled = true; cm.err.hidden = true;
  try {
    if (ADM.editing != null) await api('PUT', `/api/admin/cameras/${encodeURIComponent(ADM.editing)}`, body);
    else await api('POST', '/api/admin/cameras', body);
    closeCamModal();
    await onCamerasChanged();
  } catch (er) { if (er.status !== 401) cmFail(er.message); }
  finally { cm.save.disabled = !ADM.modalType; }
});

/* ---- пользователи ---- */
async function loadUsers() {
  try {
    const l = await api('GET', '/api/admin/users');
    clrErr('admusers');
    ADM.users = Array.isArray(l) ? l : []; ADM.usersLoaded = true;
  } catch (e) { setErr('admusers', e, loadUsers); }
  renderUsers();
}
function renderUsers() {
  const box = $('#u-list');
  if (!ADM.usersLoaded) { setHTML(box, '<div class="loading"><i class="ti ti-loader-2"></i>Загрузка…</div>'); return; }
  if (!ADM.users.length) { setHTML(box, '<div class="adm-empty">Пользователей нет</div>'); return; }
  setHTML(box, ADM.users.map(u => {
    const me = !!S.user && String(u.id) === String(S.user.id), id = esc(u.id);
    const role = me
      ? `<span class="tbadge iflow">${ROLE[u.role] || esc(u.role)}</span>`
      : `<select class="fin" data-act="u-role" data-id="${id}" aria-label="Роль">` +
        Object.keys(ROLE).map(r => `<option value="${r}"${u.role === r ? ' selected' : ''}>${ROLE[r]}</option>`).join('') + '</select>';
    const mail = u.email ? `почта: ${esc(u.email)}` : 'почта не указана';
    let h = `<div class="aitem"><div class="arow u3"><div><div class="a-name">${esc(u.username)}${me ? '<span class="selfpill">это вы</span>' : ''}</div>` +
      `<div class="a-sub a-mail${u.email ? '' : ' off'}">${mail}</div>` +
      `<div class="a-sub">Создан ${fmtDate(u.created_at)}</div></div>${role}` +
      `<div class="a-acts"><button class="abtn" data-act="u-pw" data-id="${id}"><i class="ti ti-settings"></i>Сбросить пароль</button>` +
      (me ? '' : `<button class="delbtn" data-act="u-del" data-id="${id}"><i class="ti ti-trash"></i>Удалить</button>`) + '</div></div>';
    if (ADM.pwUser === String(u.id)) {
      h += `<div class="apanel"><input type="password" class="fin" id="u-pw-in" placeholder="Новый пароль" autocomplete="new-password" aria-label="Новый пароль">` +
        `<button class="primary sm" data-act="u-pw-ok" data-id="${id}"${ADM.busy ? ' disabled' : ''}><i class="ti ti-check"></i>Сохранить</button>` +
        '<button class="abtn" data-act="u-pw-no">Отмена</button></div>';
    }
    if (ADM.delUser === String(u.id) && !me) {
      h += `<div class="aconfirm"><span>Удалить пользователя «${esc(u.username)}»? Он потеряет доступ к приложению.</span>` +
        `<button class="delbtn" data-act="u-del-yes" data-id="${id}"${ADM.busy ? ' disabled' : ''}><i class="ti ti-trash"></i>Да, удалить</button>` +
        '<button class="abtn" data-act="u-del-no">Отмена</button></div>';
    }
    return h + '</div>';
  }).join(''));
  const inp = $('#u-pw-in'); if (inp && !inp._f) { inp._f = 1; inp.focus(); }
}
async function userCall(method, id, body) {
  ADM.busy = true; pageErr('#u-err', null);
  try {
    await api(method, `/api/admin/users/${encodeURIComponent(id)}`, body);
    ADM.pwUser = null; ADM.delUser = null;
  } catch (er) { pageErr('#u-err', er); }
  ADM.busy = false;
  await loadUsers();
}
$('#u-list').addEventListener('click', e => {
  const b = e.target.closest('[data-act]'); if (!b || b.tagName === 'SELECT') return;
  const act = b.dataset.act, id = b.dataset.id;
  pageErr('#u-err', null);
  if (act === 'u-pw') { ADM.pwUser = ADM.pwUser === id ? null : id; ADM.delUser = null; renderUsers(); }
  else if (act === 'u-pw-no') { ADM.pwUser = null; renderUsers(); }
  else if (act === 'u-pw-ok') {
    const v = $('#u-pw-in').value;
    if (!v) { pageErr('#u-err', new Error('Введите новый пароль')); return; }
    userCall('PUT', id, { password: v });
  }
  else if (act === 'u-del') { ADM.delUser = ADM.delUser === id ? null : id; ADM.pwUser = null; renderUsers(); }
  else if (act === 'u-del-no') { ADM.delUser = null; renderUsers(); }
  else if (act === 'u-del-yes') userCall('DELETE', id);
});
$('#u-list').addEventListener('change', e => {
  const s = e.target.closest('select[data-act="u-role"]'); if (!s) return;
  const id = s.dataset.id;
  userCall('PUT', id, { role: s.value });
});
$('#u-list').addEventListener('keydown', e => {
  if (e.key === 'Enter' && e.target.id === 'u-pw-in') { const ok = $('[data-act="u-pw-ok"]', $('#u-list')); if (ok) ok.click(); }
  else if (e.key === 'Escape' && e.target.id === 'u-pw-in') { ADM.pwUser = null; renderUsers(); }
});
$('#u-form').addEventListener('submit', async e => {
  e.preventDefault();
  const username = $('#u-name').value.trim(), password = $('#u-pass').value, role = $('#u-role').value;
  const email = $('#u-email').value.trim();
  if (!username || !password) { pageErr('#u-add-err', new Error('Укажите логин и пароль')); return; }
  const btn = $('#u-add'); btn.disabled = true; pageErr('#u-add-err', null);
  try {
    const body = { username, password, role };
    if (email) body.email = email;
    await api('POST', '/api/admin/users', body);
    $('#u-name').value = ''; $('#u-pass').value = ''; $('#u-role').value = 'user'; $('#u-email').value = '';
    await loadUsers();
  } catch (er) { pageErr('#u-add-err', er); }
  finally { btn.disabled = false; }
});

/* ================= вход / выход ================= */
const au = { box: $('#auth'), form: $('#auth-form'), fail: $('#auth-fail'), user: $('#auth-user'), pass: $('#auth-pass'), pass2: $('#auth-pass2'), err: $('#auth-err'), go: $('#auth-go') };
let authMode = 'login', authBusy = false;
function showAuth(mode, msg) {
  authMode = mode;
  $('#app').hidden = true;
  au.box.hidden = false;
  closeCamModal();
  const isErr = mode === 'error';
  au.form.hidden = isErr; au.fail.hidden = !isErr;
  if (isErr) { $('#auth-fail-msg').textContent = msg || 'Нет соединения с сервером'; return; }
  const setup = mode === 'setup';
  $('#auth-title').textContent = setup ? 'Первый запуск' : 'Вход';
  const sub = $('#auth-sub'); sub.hidden = !setup; sub.textContent = 'Первый запуск: создайте администратора';
  $('#auth-pass2-wrap').hidden = !setup;
  au.pass.autocomplete = setup ? 'new-password' : 'current-password';
  au.go.textContent = setup ? 'Создать администратора' : 'Войти';
  au.pass.value = ''; au.pass2.value = '';
  au.err.hidden = !msg; au.err.textContent = msg || '';
  au.user.focus();
}
/* 401 в любом запросе: остановить опрос, сбросить состояние, показать вход */
function onUnauthorized() {
  if (!au.box.hidden) return;
  S.user = null;
  resetApp();
  showAuth('login');
}
function resetApp() {
  stopMonitor();
  clearInterval(W.timer);
  S.session = null; S.cameras = []; S.camsLoaded = false; S.roles = {}; S.view = 'setup'; S.tab = 'b';
  Object.assign(W, { active: [], archived: [], sel: null, items: [], more: false, loading: false });
  Object.assign(ADM, { cams: [], camsLoaded: false, delCam: null, busy: false, users: [], usersLoaded: false, delUser: null, pwUser: null });
  Object.assign(ME, { loaded: false, email: '', smtp: true, monitor: false, watch: {}, busy: false });
  ['#p-email-err', '#p-notify-err'].forEach(sel => { const el = $(sel); if (el) { el.hidden = true; el.textContent = ''; } });
  ['#p-email-saved', '#p-notify-saved'].forEach(sel => { const el = $(sel); if (el) { el.hidden = true; clearTimeout(el._t); } });
  const tm = $('#p-test-msg'); if (tm) { tm.hidden = true; tm.textContent = ''; tm.className = 'prof-msg'; }
  ['#p-email-save', '#p-notify-save'].forEach(sel => { const el = $(sel); if (el) el.disabled = false; });
  const em = $('#p-email'); if (em) em.value = '';
  $('#p-monitor').checked = false;
  setHTML($('#p-cams'), '');
  Object.keys(errors).forEach(k => delete errors[k]); renderErr();
  renderChrome(); renderCams(); renderAdminCams(); renderUsers(); renderWatchSide(); renderWatchBody();
}
function applyUser() {
  const u = S.user;
  $$('.admin-only').forEach(b => { b.hidden = !isAdmin(); });
  $('#user-box').hidden = !u; $('#logout-btn').hidden = !u;
  if (!u) return;
  $('#user-name').textContent = u.username;
  $('#user-role').textContent = ROLE[u.role] || u.role;
  $('#user-ava').textContent = String(u.username || '?').charAt(0);
  $('#user-box').title = 'Профиль и уведомления';
  $('#user-box').setAttribute('aria-label', `Профиль и уведомления · ${u.username}`);
}
function enterApp(user) {
  S.user = user;
  au.box.hidden = true;
  $('#app').hidden = false;
  applyUser();
  S.view = 'setup';
  renderChrome();
  boot();
}
async function checkAuth() {
  au.box.hidden = true; $('#app').hidden = true;
  try {
    const st = await api('GET', '/api/auth/state', undefined, { noAuth: true });
    if (st && st.user) enterApp(st.user);
    else showAuth(st && st.setup_required ? 'setup' : 'login');
  } catch (e) { showAuth('error', e.message); }
}
$('#auth-retry').addEventListener('click', checkAuth);
au.form.addEventListener('submit', async e => {
  e.preventDefault();
  if (authBusy) return;
  const username = au.user.value.trim(), password = au.pass.value, setup = authMode === 'setup';
  const fail = m => { au.err.hidden = false; au.err.textContent = m; };
  if (!username || !password) { fail('Введите логин и пароль'); return; }
  if (setup && password !== au.pass2.value) { fail('Пароли не совпадают'); au.pass2.focus(); return; }
  authBusy = true; au.go.disabled = true; au.err.hidden = true;
  try {
    await api('POST', setup ? '/api/auth/setup' : '/api/auth/login', { username, password }, { noAuth: true });
    const st = await api('GET', '/api/auth/state', undefined, { noAuth: true });
    if (!st || !st.user) throw new Error('Не удалось войти');
    au.pass.value = ''; au.pass2.value = '';
    enterApp(st.user);
  } catch (er) { fail(er.message); au.pass.focus(); }
  finally { authBusy = false; au.go.disabled = false; }
});
$('#logout-btn').addEventListener('click', async () => {
  try { await api('POST', '/api/auth/logout', undefined, { noAuth: true }); } catch (e) { /* всё равно выходим локально */ }
  S.user = null;
  resetApp();
  showAuth('login');
});

/* ================= запуск ================= */
async function boot() {
  const [cfg, cams, cur] = await Promise.allSettled([
    api('GET', '/api/config'), api('GET', '/api/cameras?days=30'), api('GET', '/api/session/current'),
  ]);
  let failed = null;
  if (cfg.status === 'fulfilled' && cfg.value) {
    Object.assign(S.config, cfg.value);
    if (cfg.value.smtp_configured === false) ME.smtp = false;
  } else if (cfg.status === 'rejected') failed = cfg.reason;
  buildChips();
  if (cams.status === 'fulfilled') { S.cameras = Array.isArray(cams.value) ? cams.value : []; S.camsLoaded = true; }
  else failed = failed || cams.reason;

  let sess = null;
  if (cur.status === 'fulfilled') sess = cur.value;
  else if (!(cur.reason && cur.reason.status === 404)) failed = failed || cur.reason;

  if (failed) setErr('boot', failed, boot); else clrErr('boot');

  if (sess && sess.active !== false && Array.isArray(sess.cameras_b) && !S.session) {
    S.session = sess;
    applySessionToSetup(sess);
    startMonitor();
    go('monitor', 'b');
  } else if (!S.session) {
    renderRange();
  }
  renderCams();
}

function init() {
  applyTheme(store.get('stf-theme') === 'light' ? 'light' : 'dark');
  applySidebar(store.get('stf-sidebar') === 'collapsed' ? 'collapsed' : 'expanded');
  tick(); setInterval(tick, 1000);
  buildChips();
  slider.value = String(S.rangeP);
  renderRange(); renderCams(); renderChrome(); renderBlacklist();
  checkAuth();   // приложение скрыто, пока не известно состояние входа
}
init();

})();
