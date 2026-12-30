'use strict';
const trUI = (...args) => window.LauncherI18n.t(...args);
const uiMessage = value => window.LauncherI18n.message(value);
// ───────── мост к Python ─────────
const api = () => new Proxy(window.pywebview.api, {get: (target, method) => async (...args) => {
  const result = await target[method](...args);
  if (result && typeof result.error === 'string') result.error = uiMessage(result.error);
  return result;
}});
const $ = (id) => document.getElementById(id);

let STATE = {};
let TREE = null;
// ДВА независимых понятия (как в проводнике/почте):
//  • selected — ВЫБОР: строки, отмеченные чекбоксом (Ctrl/Shift), для МАССОВЫХ действий.
//  • activeIid — ВЫДЕЛЕНИЕ: одна активная (текущая) строка, подсвечена; драйвит связи и (i).
const selected = new Set();          // «выбрано» чекбоксом — iid листьев (для действий)
let activeIid = null;                // «выделена» — активная строка (одна), драйвит связи
const collapsed = new Set();         // свёрнутые узлы
const NODE = {};                     // iid -> узел (для быстрых проверок)
let busy = false;
let paused = false;                 // ⏸ операция приостановлена игроком
let reconcileTimer = null;
let gameRunning = false;
let launchingGame = false;
let pollingGame = false;
let gameStatusVersion = 0;
let observedGamePath = '';
// доступность: клавиатурная навигация по дереву (roving tabindex)
let treeCursor = null;      // data-iid/data-key строки, на которой сейчас «курсор»
let _treeRefocus = false;   // после перерисовки вернуть фокус на курсор (только при действии с клавиатуры)

// состояния и их описание (для легенды и фильтра)
const STATES = [
  { k: 'ok', get label() { return trUI('установлен'); }, badge: 'b-ok', get tip() { return trUI('мод установлен — всё в порядке'); } },
  { k: 'upd', get label() { return trUI('обновление'); }, badge: 'b-upd', get tip() { return trUI('для мода вышла новая версия'); } },
  { k: 'queued', get label() { return trUI('добавлен'); }, badge: 'b-queued', get tip() { return trUI('добавлен в профиль, но ещё не установлен'); } },
  { k: 'avail', get label() { return trUI('доступен'); }, badge: 'b-avail', get tip() { return trUI('есть в каталоге — можно установить'); } },
  { k: 'miss', get label() { return trUI('недоступен'); }, badge: 'b-miss', get tip() { return trUI('в профиле есть, но в каталоге не найден'); } },
  { k: 'unknown', get label() { return trUI('не в каталоге'); }, badge: 'b-unknown', get tip() { return trUI('установлен, но в каталоге его нет'); } },
  { k: 'frozen', get label() { return trUI('не обновляется'); }, badge: 'b-frozen', get tip() { return trUI('вы пометили мод 🔒 — он не проверяется и не обновляется'); } },
  { k: 'load', get label() { return trUI('каталог грузится'); }, badge: 'b-load', get tip() { return trUI('каталог ещё загружается'); } },
];
const filter = { states: new Set(STATES.map((s) => s.k)), inGame: false, inProfile: false, camps: new Set(), tags: new Set(), onlyHidden: false, noTags: false };
let anchorIid = null;                // якорь для диапазона ВЫБОРА по Shift

// отображаемые названия сборок (внутренние ключи остаются как есть — это только показ)
const CAMP_LABELS = {
  get redux() { return trUI('ПБ «Свободная Бухта»'); },
  universe: 'Space Rangers Universe (Community)',
  original: 'Original',
};
const campLabel = (c) => CAMP_LABELS[c] || trUI(c);
// короткие метки-бейджи сборки (как UNI/REDUX на вики). 'shared' — служебный
// сборка (Redux+Uni+Orig одновременно): бейджа/фильтра «Общ» больше нет, такие
// моды показываются без метки сборки.
const CAMP_BADGE = { redux: 'REDUX', universe: 'UNI', original: 'ORIG' };
function labelBadges(labels) {
  const cs = (labels || []).filter((c) => c !== 'shared');
  if (!cs.length) return '';
  return ' ' + cs.map((c) =>
    `<span class="lbl lbl-${esc(c)}" title="${esc(campLabel(c))}">${esc(CAMP_BADGE[c] || c.toUpperCase())}</span>`
  ).join('');
}

// данные диалога добавления
let CAMPPACKS = {};
let packsByUnit = {};
let modsByKey = {};                  // key(папка) → {key,name,camps,desc} для диалога добавления
let ALLMODS = [];                    // плоский список всех модов (для поиска по названию)
let SELECTED_SEARCH = null;          // выбранный в поиске мод {id, source, name, camps}
let addCatalogMessage = '';

// ───────── события из Python ─────────
window.__emit = (event, data) => {
  switch (event) {
    case 'log': appendLog(data); break;
    case 'tree_dirty': refreshTree(); break;
    case 'op_begin': onOpBegin(data); break;
    case 'op_paused': onOpPaused(data); break;
    case 'op_end': onOpEnd(data); break;
    case 'progress': onProgress(data); break;
    case 'merge_plan': onMergePlan(data); break;
    case 'merge_silent': onMergeSilent(data); break;
    case 'preview_begin': onPreviewBegin(data); break;
    case 'preview_plan': onPreviewPlan(data); break;
    case 'preview_error': onPreviewError(data); break;
    case 'deps_confirm': onDepsConfirm(data); break;
    case 'self_update_applying': onSelfUpdateApplying(data); break;
    case 'self_update_failed': onSelfUpdateFailed(data); break;
  }
};

// лаунчер сейчас закроется и перезапустится — показать блокирующее сообщение
function onSelfUpdateApplying(data) {
  const d = document.createElement('div');
  d.style.cssText = 'position:fixed;inset:0;z-index:99999;display:flex;align-items:center;'
    + 'justify-content:center;background:rgba(0,0,0,.72);color:#fff;font-size:18px;text-align:center';
  d.innerHTML = trUI`Обновление до v${esc((data && data.version) || '')} установлено.<br>`
    + trUI('Лаунчер закроется и запустится заново…');
  document.body.appendChild(d);
}
function onSelfUpdateFailed(data) {
  toast(trUI('Автообновление не удалось — открываю страницу релиза'), 'warn');
  if (data && data.url) api().open_url(data.url);
}

// ───────── инициализация ─────────
window.addEventListener('pywebviewready', init);

async function init() {
  STATE = await api().get_state();
  window.LauncherI18n.captureStatic(document.body);
  window.LauncherI18n.setLanguage(STATE.language || 'ru');
  window.LauncherI18n.applyStatic();
  applyState();
  buildStateChecks();
  buildCampChips();
  buildLegend();
  wireUI();
  setInterval(refreshGameStatus, 2000);
  refreshTree();
  checkSelfUpdate();                  // фоновая проверка новой версии лаунчера
  maybeAutoTour();                    // при первом запуске — показать обучающий тур
}

async function checkSelfUpdate() {
  let r;
  try { r = await api().check_self_update(); } catch (e) { return; }
  if (!r || !r.ok || !r.update) return;
  $('verBadge').textContent = trUI`⬆ обновить до v${r.version}`;
  $('verBadge').classList.add('upd');
  $('verBadge').title = r.can_auto ? trUI('Нажмите, чтобы обновить лаунчер') : trUI('Нажмите, чтобы скачать');
  $('verBadge').onclick = () => startSelfUpdate(r);   // клик по бейджу = сразу обновление
  appendLog(trUI`⬆ Доступна новая версия лаунчера: ${r.version} (у вас ${r.current}). `
    + (r.can_auto ? trUI('Нажмите на бейдж версии внизу, чтобы обновить.') : trUI('Скачать: ') + (r.url || '')), 'acc');
  toast(trUI`Доступна новая версия лаунчера: ${r.version}. Проверьте её в настройках.`, 'ok');
}

function applyState() {
  document.documentElement.dataset.theme = STATE.theme || 'dark';
  $('themeBtn').dataset.icon = STATE.theme === 'light' ? 'sun' : 'moon';
  const sel = $('profileSel');
  sel.innerHTML = '';
  (STATE.profiles || []).forEach((p) => {
    const o = document.createElement('option');
    o.value = o.textContent = p;
    if (p === STATE.current_profile) o.selected = true;
    sel.appendChild(o);
  });
  const gp = $('gamePath');
  gp.textContent = STATE.game_path || trUI('Папка игры не выбрана');
  gp.title = STATE.game_path ? trUI('Папка игры: {0}. Нажмите, чтобы выбрать другую.', STATE.game_path)
    : trUI('Папка, куда установлена игра. Нажмите, чтобы выбрать.');
  gp.classList.toggle('unset', !STATE.game_path);
  if (observedGamePath !== (STATE.game_path || '')) {
    observedGamePath = STATE.game_path || '';
    gameStatusVersion++;
    gameRunning = false;
    refreshGameStatus();
  }
  updateGameLaunchButton();
  $('setupHint').style.display = STATE.game_path ? 'none' : 'flex';
  const vm = $('viewSeg').querySelector(`input[value="${STATE.tree_mode || 'section'}"]`);
  if (vm) vm.checked = true;
  const nm = $('nameSeg').querySelector(`input[value="${STATE.name_mode || 'folder'}"]`);
  if (nm) nm.checked = true;
  // левый рельс: свёрнут/развёрнут (запоминается между запусками)
  applyRailVisibility(!!STATE.rail_collapsed);
  applyLayout();
  updateColHeader();
  $('verBadge').textContent = (STATE.is_rwt ? 'SR Mods Launcher (RWT)' : 'SR Mods Launcher')
    + (STATE.version ? ' v' + STATE.version : '');
  $('repoDot').classList.toggle('on', !!STATE.repo);
  $('tokenDot').classList.toggle('on', !!STATE.has_token);
  $('repoStatus').title = STATE.repo ? trUI('Репозиторий задан') : trUI('Репозиторий не задан');
  $('tokenStatus').title = STATE.has_token ? trUI('Токен GitHub задан') : trUI('Токен GitHub не задан');
  $('verboseChk').checked = !!STATE.log_verbose;
  $('logBox').dataset.empty = trUI('В журнале пока нет записей.');
  $('logBox').classList.toggle('show-verbose', !!STATE.log_verbose);
  if ($('railDescInList')) $('railDescInList').checked = !!STATE.desc_in_list;
  if ($('fShowHidden')) $('fShowHidden').checked = !!STATE.show_hidden;
  applyInterfaceMode();
  applyView();
}

// ───────── вид: масштаб (zoom) · размер текста (шрифты) · контраст (цвета) ─────────
// пределы регуляторов (проценты); шаг степперов
const VIEW_LIM = { scale: [80, 160], text: [80, 170], contrast: [100, 150] };
const VIEW_STEP = 10;
const clampView = (k, v) => Math.max(VIEW_LIM[k][0], Math.min(VIEW_LIM[k][1], Math.round(v / VIEW_STEP) * VIEW_STEP));

function _lerpHex(a, b, t) {
  const p = (h) => [parseInt(h.slice(1, 3), 16), parseInt(h.slice(3, 5), 16), parseInt(h.slice(5, 7), 16)];
  const [ar, ag, ab] = p(a), [br, bg, bb] = p(b);
  const c = (x, y) => Math.round(x + (y - x) * t).toString(16).padStart(2, '0');
  return `#${c(ar, br)}${c(ag, bg)}${c(ab, bb)}`;
}
// Максимальный контраст относительно цветов выбранного интерфейса.
const CONTRAST_TARGETS = {
  dark:  { '--fg': '#ffffff', '--muted': '#d6def2', '--line': '#637695' },
  light: { '--fg': '#000000', '--muted': '#28364e', '--line': '#9baecb' },
};

// размер текста: множим ВСЕ font-size из таблиц стилей (CSSOM), не трогая раскладку zoom'ом.
// Собираем базовые значения один раз; так избегаем «уползания» интерфейса при масштабе.
let FONT_RULES = null;
function collectFontRules() {
  FONT_RULES = [];
  for (const sheet of document.styleSheets) {
    let rules;
    try { rules = sheet.cssRules; } catch (e) { continue; }   // кросс-доменные — пропускаем
    for (const r of rules) collectRule(r);
  }
  function collectRule(rule) {
    if (rule.style?.fontSize?.endsWith('px')) {
      FONT_RULES.push({ style: rule.style, base: parseFloat(rule.style.fontSize) });
    }
    if (rule.cssRules) for (const child of rule.cssRules) collectRule(child);
  }
}
function applyTextScale(mult) {
  if (FONT_RULES === null) collectFontRules();
  for (const fr of FONT_RULES) fr.style.fontSize = (fr.base * mult).toFixed(2) + 'px';
}

function refreshScaledLayout() {
  const zoom = Number(document.documentElement.style.zoom) || 1;
  const width = window.innerWidth / zoom;
  document.documentElement.classList.toggle('flow-layout',
    width <= 760 || window.innerHeight / zoom <= 540);
  const upperProfile = STATE.interface_mode === 'classic' && width >= 1050;
  const host = $(upperProfile ? 'appBar' : 'contextBar');
  const profile = $('profileControl');
  if (profile.parentElement !== host) {
    const focused = document.activeElement;
    host.insertBefore(profile, $(upperProfile ? 'gamePath' : 'basePick'));
    if (profile.contains(focused)) focused.focus({preventScroll: true});
  }
  reflowToolbar();
}

function applyView() {
  const scale = clampView('scale', +(STATE.ui_scale || 100));
  const text = clampView('text', +(STATE.text_scale || 100));
  const contrast = clampView('contrast', +(STATE.contrast || 100));
  // 1) размер только текста — множитель шрифтов (раскладка/кнопки не раздуваются)
  applyTextScale(text / 100);
  document.documentElement.classList.toggle('large-type', text >= 130);
  // 2) масштаб всего интерфейса — zoom с компенсацией: тело держим равным вьюпорту,
  //    иначе при <100% появляется пустая область, а при >100% часть UI уходит за край.
  const root = document.documentElement, z = scale / 100;
  if (scale === 100) {
    root.style.zoom = '';
    document.body.style.width = '';
    document.body.style.height = '';
  } else {
    root.style.zoom = String(z);
    document.body.style.width = `calc(100vw / ${z})`;
    document.body.style.height = `calc(100vh / ${z})`;
  }
  // 3) контраст — интерполяция ключевых переменных читаемости от «как в теме» к максимуму
  const theme = root.dataset.theme === 'light' ? 'light' : 'dark';
  const t = (contrast - 100) / 50;
  const targets = CONTRAST_TARGETS[theme];
  const colors = Object.keys(targets);
  colors.forEach((name) => root.style.removeProperty(name));
  if (t > 0) {
    const natural = getComputedStyle(root);
    const startingColors = colors.map((name) => natural.getPropertyValue(name).trim());
    colors.forEach((name, i) => root.style.setProperty(name, _lerpHex(startingColors[i], targets[name], t)));
  }
  // подписи степперов + блокировка кнопок на краях диапазона
  const setStep = (valId, minId, plusId, key, val, label) => {
    if (!$(valId)) return;
    $(valId).textContent = label;
    if ($(minId)) $(minId).disabled = val <= VIEW_LIM[key][0];
    if ($(plusId)) $(plusId).disabled = val >= VIEW_LIM[key][1];
  };
  setStep('setScaleVal', 'setScaleMinus', 'setScalePlus', 'scale', scale, scale + '%');
  setStep('setTextVal', 'setTextMinus', 'setTextPlus', 'text', text, text + '%');
  setStep('setContrastVal', 'setContrastMinus', 'setContrastPlus', 'contrast', contrast,
          contrast <= 100 ? trUI('обычный') : '+' + (contrast - 100) + '%');
  // те же степперы дублируются на pre-модалке первого запуска (firstRunOverlay) —
  // держим их подписи/края в синхроне (setStep — no-op, если элементов нет)
  setStep('frTextVal', 'frTextMinus', 'frTextPlus', 'text', text, text + '%');
  setStep('frScaleVal', 'frScaleMinus', 'frScalePlus', 'scale', scale, scale + '%');
  setStep('frContrastVal', 'frContrastMinus', 'frContrastPlus', 'contrast', contrast,
          contrast <= 100 ? trUI('обычный') : '+' + (contrast - 100) + '%');
  refreshScaledLayout();
}

function updateColHeader() {
  // показываем измерение, ОБРАТНОЕ группировке
  $('colDim').textContent = (STATE.tree_mode === 'section') ? trUI('Папка') : trUI('Раздел');
}

// ───────── проводка ─────────
function wireUI() {
  $('setLanguage').onchange = async () => {
    const language = $('setLanguage').value;
    const result = await api().set_language(language);
    if (!result || !result.ok) { toast((result && result.error) || trUI('Не удалось'), 'err'); return; }
    STATE.language = language;
    window.LauncherI18n.setLanguage(language);
    window.LauncherI18n.applyStatic();
    applyState();
    buildStateChecks(); buildCampChips(); buildLegend();
    refreshTree();
    openSettings();
  };
  $('themeBtn').onclick = toggleTheme;
  $('launchBtn').onclick = launchGame;
  $('gamePath').onclick = browseGame;
  $('chooseGameBtn').onclick = browseGame;
  $('settingsBtn').onclick = openSettings;
  // справка и обучение
  $('helpBtn').onclick = () => show('helpOverlay');
  $('tourBtn').onclick = () => show('trainingOverlay');
  $('helpCloseBtn').onclick = () => hide('helpOverlay');
  $('helpTourBtn').onclick = () => { hide('helpOverlay'); show('trainingOverlay'); };
  document.querySelectorAll('#helpOverlay [data-help-target]').forEach((link) => {
    link.onclick = () => {
      const target = $(link.dataset.helpTarget);
      if (target.disabled) return;
      hide('helpOverlay');
      if (link.hasAttribute('data-help-focus')) target.focus();
      else target.click();
    };
  });
  $('trainingClose').onclick = () => hide('trainingOverlay');
  $('trainingBasic').onclick = () => { hide('trainingOverlay'); startTour('basic'); };
  $('trainingFull').onclick = () => { hide('trainingOverlay'); startTour('full'); };
  $('helpGitBtn').onclick = () => api().open_url(STATE.help_url || HELP_URL_FALLBACK);
  $('tourNext').onclick = () => tourGo(1);
  $('tourPrev').onclick = () => tourGo(-1);
  $('tourSkip').onclick = endTour;
  // клавиатура в туре: ←/→ — шаги, Tab не выпускает фокус за карточку подсказки
  $('tourOverlay').addEventListener('keydown', (e) => {
    if (e.key === 'ArrowRight') { e.preventDefault(); tourGo(1); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); tourGo(-1); }
    else if (e.key === 'Tab') {
      const f = focusables($('tourTip'));
      if (!f.length) return;
      const first = f[0], last = f[f.length - 1];
      const inside = $('tourTip').contains(document.activeElement);
      if (e.shiftKey && (document.activeElement === first || !inside)) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && (document.activeElement === last || !inside)) { e.preventDefault(); first.focus(); }
    }
  });
  $('verBadge').onclick = openSettings;   // клик по версии/«доступна vX» → Настройки (проверка)
  $('profileSel').onchange = (e) => switchProfile(e.target.value);
  $('profileMenuBtn').onclick = openProfiles;

  $('viewSeg').querySelectorAll('input').forEach((r) => r.onchange = () => setViewMode(r.value));
  $('nameSeg').querySelectorAll('input').forEach((r) => r.onchange = () => setNameMode(r.value));
  $('searchInp').oninput = onSearchInput;
  $('searchClear').onclick = () => { $('searchInp').value = ''; onSearchInput(); $('searchInp').focus(); };
  $('expandBtn').onclick = () => { collapsed.clear(); renderTree(); };
  $('relHead').onclick = toggleRelPanel;
  $('collapseBtn').onclick = collapseAll;
  $('treeBody').addEventListener('keydown', onTreeKey);   // доступность: стрелки/Enter/Space по дереву
  $('clearModsBtn').onclick = doClearMods;
  // Панели, упрощённый вид и меню «Ещё».
  $('railToggle').onclick = toggleRail;
  $('interfaceBtn').onclick = changeInterfaceMode;
  $('simpleViewBtn').onclick = () => changeLayout(true);
  $('sideToggle').onclick = () => changeLayout(false);
  document.querySelectorAll('.side-tab').forEach((t) => t.onclick = () => setSideTab(t.dataset.tab));
  $('moreBtn').onclick = (e) => {
    e.stopPropagation();
    setPopupOpen('moreMenu', 'moreBtn', $('moreMenu').classList.contains('hidden'));
  };
  $('moreCompat').onclick = () => { hideMoreMenu(); checkCompat(); };
  $('campVariantsBtn').onclick = () => { hideMoreMenu(); openCampVariants(); };
  $('restoreSkipBtn').onclick = () => { hideMoreMenu(); restoreSkips(); };
  window.addEventListener('resize', refreshScaledLayout);
  $('baseSel').onchange = async () => {
    const v = $('baseSel').value;
    await api().set_base(v);
    toast(v ? trUI`База: ${campLabel(v)}` : trUI('База: авто (по диску)'), 'ok');
  };
  $('baseAutoBtn').onclick = async () => {
    const r = await api().autodetect_base();
    if (!r || !r.ok) toast((r && r.error) || trUI('Не удалось'), 'err');
    else toast(trUI('Определяю базу по файлам в Mods…'), 'ok');
  };
  $('refreshBtn').onclick = () => startCheckUpdates();

  // фильтр
  $('filterBtn').onclick = (e) => {
    e.stopPropagation();
    setPopupOpen('filterPop', 'filterBtn', $('filterPop').classList.contains('hidden'));
  };
  $('fAll').onclick = () => { STATES.forEach((s) => filter.states.add(s.k)); syncStateChecks(); applyFilter(); };
  $('fNone').onclick = () => { filter.states.clear(); syncStateChecks(); applyFilter(); };
  $('fImportant').onclick = () => {
    filter.states = new Set(STATES.map((s) => s.k)); filter.states.delete('ok');
    syncStateChecks(); applyFilter();
  };
  $('fInGame').onchange = (e) => { filter.inGame = e.target.checked; applyFilter(); };
  $('fInProfile').onchange = (e) => { filter.inProfile = e.target.checked; applyFilter(); };
  $('fShowHidden').onchange = (e) => toggleShowHidden(e.target.checked);
  $('fOnlyHidden').onchange = (e) => {
    filter.onlyHidden = e.target.checked;
    // скрытые моды не приходят в дерево без «показывать скрытые» → включаем автоматически
    if (filter.onlyHidden && !STATE.show_hidden) { $('fShowHidden').checked = true; toggleShowHidden(true); }
    else applyFilter();
  };
  $('legendBtn').onclick = () => $('legendBar').classList.toggle('hidden');

  // действия
  $('addBtn').onclick = openAdd;
  $('installBtn').onclick = onInstallClick;
  $('mergeBtn').onclick = startMerge;
  $('compatBtn').onclick = checkCompat;
  $('clearSelBtn').onclick = () => { selected.clear(); anchorIid = null; renderTree(); };
  $('removeBtn').onclick = removeSelected;

  $('modcfgReadBtn').onclick = () => api().modcfg_to_profile().then((r) => {
    if (r.ok) { toast(trUI`Считано ${r.count} модов из игры`, 'ok'); refreshTree(); } else toast(r.error, 'err');
  });
  $('modcfgWriteBtn').onclick = modcfgWrite;
  $('disableAllBtn').onclick = disableAllMods;
  $('clearLogBtn').onclick = () => { $('logBox').innerHTML = ''; };
  $('saveLogBtn').onclick = saveLog;
  $('verboseChk').onchange = (e) => {
    // подробные записи в журнале уже накоплены — просто показываем/прячем их
    $('logBox').classList.toggle('show-verbose', e.target.checked);
    $('logBox').scrollTop = $('logBox').scrollHeight;
    api().set_verbose(e.target.checked);
  };
  $('setAlwaysPlan').onchange = (e) => {
    STATE.always_show_plan = e.target.checked;
    api().set_always_show_plan(e.target.checked);
  };
  $('setFreezeHidden').onchange = (e) => {
    STATE.freeze_hidden = e.target.checked;
    api().set_freeze_hidden(e.target.checked).then(() => refreshTree());
  };
  $('railDescInList').onchange = (e) => {
    STATE.desc_in_list = e.target.checked;
    api().set_desc_in_list(e.target.checked).then(() => refreshTree());
  };
  // регуляторы вида — степперы (−/＋). Ползунки не годятся: масштаб = zoom, и бегунок
  // «уползал» бы из-под курсора при перетаскивании. Клик применяет сразу и сохраняет.
  const bumpView = (key, cfgKey, apiFn, delta) => {
    const cur = clampView(key, +(STATE[cfgKey] || 100));
    const next = clampView(key, cur + delta * VIEW_STEP);
    if (next === cur) return;
    STATE[cfgKey] = next; applyView(); api()[apiFn](next);
  };
  $('setScaleMinus').onclick = () => bumpView('scale', 'ui_scale', 'set_ui_scale', -1);
  $('setScalePlus').onclick = () => bumpView('scale', 'ui_scale', 'set_ui_scale', +1);
  $('setTextMinus').onclick = () => bumpView('text', 'text_scale', 'set_text_scale', -1);
  $('setTextPlus').onclick = () => bumpView('text', 'text_scale', 'set_text_scale', +1);
  $('setContrastMinus').onclick = () => bumpView('contrast', 'contrast', 'set_contrast', -1);
  $('setContrastPlus').onclick = () => bumpView('contrast', 'contrast', 'set_contrast', +1);
  const resetView = (cfgKey, apiFn) => { STATE[cfgKey] = 100; applyView(); api()[apiFn](100); };
  $('setTextReset').onclick = () => resetView('text_scale', 'set_text_scale');
  $('setScaleReset').onclick = () => resetView('ui_scale', 'set_ui_scale');
  $('setContrastReset').onclick = () => resetView('contrast', 'set_contrast');
  // те же регуляторы на pre-модалке первого запуска (dubli): та же логика bumpView/resetView
  $('frTextMinus').onclick = () => bumpView('text', 'text_scale', 'set_text_scale', -1);
  $('frTextPlus').onclick = () => bumpView('text', 'text_scale', 'set_text_scale', +1);
  $('frTextReset').onclick = () => resetView('text_scale', 'set_text_scale');
  $('frScaleMinus').onclick = () => bumpView('scale', 'ui_scale', 'set_ui_scale', -1);
  $('frScalePlus').onclick = () => bumpView('scale', 'ui_scale', 'set_ui_scale', +1);
  $('frScaleReset').onclick = () => resetView('ui_scale', 'set_ui_scale');
  $('frContrastMinus').onclick = () => bumpView('contrast', 'contrast', 'set_contrast', -1);
  $('frContrastPlus').onclick = () => bumpView('contrast', 'contrast', 'set_contrast', +1);
  $('frContrastReset').onclick = () => resetView('contrast', 'set_contrast');
  // первый запуск: «Продолжить» → тур; «Пропустить обучение» → закрыть и не показывать снова
  $('frContinueBtn').onclick = () => { hide('firstRunOverlay'); startTour('basic'); };
  $('frSkipBtn').onclick = () => { hide('firstRunOverlay'); endTour(); };
  $('cancelBtn').onclick = () => api().cancel();

  // контекстное меню журнала (ПКМ)
  $('logBox').oncontextmenu = (e) => { e.preventDefault(); openLogCtxMenu(e); };
  $('logCtxSelectAll').onclick = () => { selectLog(); hideLogCtxMenu(); };
  $('logCtxCopy').onclick = () => { copyLog(); hideLogCtxMenu(); };
  $('logCtxSave').onclick = () => { hideLogCtxMenu(); saveLog(); };
  $('logCtxClear').onclick = () => { $('logBox').innerHTML = ''; hideLogCtxMenu(); };

  // настройки
  $('setCancelBtn').onclick = () => hide('settingsOverlay');
  $('setSaveBtn').onclick = saveSettings;
  $('setBrowseBtn').onclick = async () => { const p = await api().pick_game_folder(); if (p) $('setGamePath').value = p; };
  $('setUpdateBtn').onclick = manualCheckUpdate;
  $('forkAddBtn').onclick = addFork;
  // база в настройках меняется сразу (как селектор в панели) + перерисовать порядок
  $('setBase').onchange = async () => { await api().set_base($('setBase').value); loadSetOrder(); };
  $('setOrdAddBtn').onclick = () => {
    const v = $('setOrdAdd').value;
    if (v && !SET_ORDER.includes(v)) { SET_ORDER.push(v); api().set_update_extra(SET_ORDER.slice(1)); renderSetOrder(); }
  };
  // профили
  $('createProfBtn').onclick = createProfile;
  $('openProfilesBtn').onclick = async () => {
    const r = await api().open_profiles_folder();
    if (!r || !r.ok) toast((r && r.error) || trUI('Не удалось открыть папку'), 'err');
  };
  $('importProfBtn').onclick = async () => {
    const r = await api().import_profile();
    if (r && r.ok) {
      await switchProfile(r.name);
      renderProfList();
      toast(trUI`Профиль загружен: ${r.name}`, 'ok');
    } else if (!r || !r.cancelled) {
      toast((r && r.error) || trUI('Не удалось загрузить профиль'), 'err');
    }
  };
  $('profCloseBtn').onclick = () => hide('profileOverlay');
  $('confirmCancel').onclick = () => hide('confirmOverlay');
  // добавление
  document.querySelectorAll('#addModeSeg button').forEach((b) => b.onclick = () => setAddMode(b.dataset.amode));
  $('addSearchInp').oninput = renderSearchResults;
  $('addCancelBtn').onclick = () => hide('addOverlay');
  $('addOkBtn').onclick = doAdd;
  $('addCamp').onchange = onAddCamp;
  $('addPack').onchange = onAddPack;
  $('addMod').onchange = onAddModSel;
  // обновление
  $('pauseBtn').onclick = () => api().set_paused(!paused);
  $('mergeApplyBtn').onclick = doMergeApply;
  $('mergeSkipBtn').onclick = () => { hide('mergeOverlay'); api().merge_skip(false); };
  // «больше не предлагать» — пропустить и пометить мод 🔒 (чтобы не жать это каждый раз)
  $('mergeFreezeBtn').onclick = () => {
    hide('mergeOverlay');
    api().merge_skip(true).then(() => {
      toast(trUI('🔒 мод исключён из обновлений (снять — ПКМ по строке)'), 'ok');
      refreshTree();
    });
  };

  // закрытие по клику на фон — только для «безопасных» модалок
  // (confirm/merge завязаны на состояние бэкенда → закрываются только кнопками)
  ['settingsOverlay', 'profileOverlay', 'addOverlay', 'compatOverlay', 'helpOverlay', 'promptOverlay'].forEach((id) =>
    $(id).onclick = (e) => { if (e.target === $(id)) hide(id); });
  $('compatCloseBtn').onclick = () => hide('compatOverlay');
  // контекстное меню (ПКМ)
  $('ctxOpenMod').onclick = () => { if (ctxMid) api().open_mod_folder(ctxMid); hideCtxMenu(); };
  $('ctxOpenMods').onclick = () => { api().open_mods_folder(); hideCtxMenu(); };
  $('ctxHide').onclick = () => {
    const mids = ctxTargetMids(); hideCtxMenu();
    if (!mids.length) return;
    // хоть один показан → скрываем все выбранные; иначе показываем все
    const anyShown = mids.some((m) => { const n = nodeByMid(m); return n && !n.hidden; });
    api().set_mods_hidden(mids, anyShown).then(() => {
      mids.forEach((m) => selected.delete('d:' + m)); refreshTree();
    });
  };
  $('ctxFreeze').onclick = () => {
    const mids = ctxTargetMids(); hideCtxMenu();
    if (!mids.length) return;
    // хоть один обновляется → замораживаем все выбранные; иначе размораживаем
    const anyLive = mids.some((m) => { const n = nodeByMid(m); return n && !n.frozen; });
    api().set_mods_frozen(mids, anyLive).then(() => {
      toast(anyLive ? trUI`🔒 не обновляю: ${mids.length}` : trUI`🔓 обновляю снова: ${mids.length}`, 'ok');
      refreshTree();
    });
  };
  $('ctxTags').onclick = () => {
    const mids = ctxTargetMids(); hideCtxMenu();
    if (!mids.length) return;
    if (mids.length > 1) {                       // массово: ДОБАВить теги ко всем выбранным
      tagEditor(trUI`Теги: ${mids.length} мод(ов)`,
        trUI('Эти теги будут ДОБАВЛЕНЫ ко всем выбранным модам (существующие теги останутся).'), '')
        .then((tags) => { if (tags && tags.length) api().add_mods_tags(mids, tags).then(() => refreshTree()); });
    } else {
      editTagsFor(mids[0]);                       // один мод: задать точный набор тегов
    }
  };
  $('ctxNote').onclick = () => {
    // заметка — всегда для ОДНОГО мода (строки под курсором), даже при множественном
    // выборе: массовая запись одной заметки многим модам не нужна (отзыв 1).
    const mid = ctxMid; hideCtxMenu();
    if (mid) editNoteFor(mid);
  };
  $('ctxPlan').onclick = () => { const iid = ctxIid; hideCtxMenu(); if (iid) previewPlan(iid); };
  $('planCloseBtn').onclick = () => hide('planOverlay');
  $('planBytes').onchange = () => renderPlanTable();
  $('planOverlay').onclick = (e) => { if (e.target === $('planOverlay')) hide('planOverlay'); };
  setupPlanPanel();
  $('planUpdateBtn').onclick = () => {
    const iid = PLAN_IID; hide('planOverlay');
    if (!iid) return;
    api().start_merge([iid]).then((r) => { if (!r.ok) toast(r.error, 'err'); });
  };
  $('ctxRemoveOne').onclick = () => {
    const iid = ctxNode && ctxNode.iid; hideCtxMenu();
    if (iid) removeRows([iid]);          // строка мода из сборки → исключение, а не снос сборки
  };
  $('ctxCancelAdd').onclick = () => {
    hideCtxMenu();
    confirmBox(trUI('Отменить все добавления?'),
      trUI('Очистит очередь профиля (все добавленные, ещё не установленные записи). Файлы на диске не тронет.'),
      () => api().clear_queue().then(() => { selected.clear(); refreshTree(); toast(trUI('Все добавления отменены'), 'ok'); }),
      null, { okLabel: trUI('Отменить всё'), okDanger: true });
  };
  document.addEventListener('click', () => { hideCtxMenu(); hideLogCtxMenu(); hideMoreMenu(); });
  document.addEventListener('scroll', () => { hideCtxMenu(); hideLogCtxMenu(); hideMoreMenu(); }, true);
  // план обновления: клики по чипам-фильтрам/тогглу вида (делегирование — контейнер
  // перерисовывается) и по узлам-папкам дерева (свернуть/развернуть)
  $('planHead').addEventListener('click', (e) => {
    const chip = e.target.closest('.plan-chip');
    if (chip) { PLAN_FILTER = chip.getAttribute('data-fkey') || null; renderPlanControls(); renderPlanTable(); return; }
    if (e.target.closest('.plan-viewtog')) { PLAN_TREE = !PLAN_TREE; renderPlanControls(); renderPlanTable(); }
  });
  $('planBody').addEventListener('click', (e) => {
    const dir = e.target.closest('.plan-dir');
    if (!dir) return;
    const k = dir.getAttribute('data-dir');
    if (PLAN_TREE_COLLAPSED.has(k)) PLAN_TREE_COLLAPSED.delete(k); else PLAN_TREE_COLLAPSED.add(k);
    renderPlanTable();
  });
  // Esc закрывает верхнюю открытую модалку / поповер
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    // Esc на экране читаемости = «Продолжить»: закрыть и перейти к туру (не бросать новичка)
    if (!$('firstRunOverlay').classList.contains('hidden')) { $('frContinueBtn').click(); return; }
    if (!$('tourOverlay').classList.contains('hidden')) { endTour(); return; }
    if (!$('ctxMenu').classList.contains('hidden')) { hideCtxMenu(); return; }
    if (!$('logCtxMenu').classList.contains('hidden')) { hideLogCtxMenu(); return; }
    if (!$('moreMenu').classList.contains('hidden')) { hideMoreMenu(); $('moreBtn').focus(); return; }
    if (!$('filterPop').classList.contains('hidden')) { hideFilter(); $('filterBtn').focus(); return; }
    // Esc закрывает верхнюю (последнюю по z-index) плавающую карточку мода
    if (modCards.size) {
      let top = null, tz = -1;
      modCards.forEach((c, m) => { const z = +c.style.zIndex || 0; if (z >= tz) { tz = z; top = m; } });
      if (top) { closeModCard(top); return; }
    }
    // Подтверждение — ВЫШЕ обычных модалок (его зовут из окна профилей/обновлений),
    // поэтому Esc снимает сперва его, а не окно под ним.
    if (!$('confirmOverlay').classList.contains('hidden')) { $('confirmCancel').click(); return; }
    for (const id of ['planOverlay', 'helpOverlay', 'compatOverlay', 'addOverlay', 'profileOverlay', 'settingsOverlay']) {
      if (!$(id).classList.contains('hidden')) { hide(id); return; }
    }
    if (!$('mergeOverlay').classList.contains('hidden')) { $('mergeSkipBtn').click(); return; }
    if (selected.size) { selected.clear(); anchorIid = null; renderTree(); return; }  // снять выбор (12)
  });
  // закрыть фильтр-поповер по клику вне
  document.addEventListener('click', (e) => {
    if (!$('filterPop').classList.contains('hidden') &&
        !$('filterPop').contains(e.target) && e.target !== $('filterBtn')) {
      hideFilter();
    }
  });
}

// ───────── фильтр ─────────
function buildStateChecks() {
  $('stateChecks').innerHTML = STATES.map((s) => `
    <label class="pop-chk"><input type="checkbox" class="fstate" value="${s.k}" ${filter.states.has(s.k) ? 'checked' : ''}>
      <span class="badge ${s.badge}">${s.label}</span></label>`).join('');
  document.querySelectorAll('.fstate').forEach((c) => c.onchange = () => {
    c.checked ? filter.states.add(c.value) : filter.states.delete(c.value);
    applyFilter();
  });
}
function syncStateChecks() {
  document.querySelectorAll('.fstate').forEach((c) => c.checked = filter.states.has(c.value));
}
function applyFilter() {
  const n = (filter.states.size < STATES.length ? 1 : 0) + (filter.inGame ? 1 : 0)
    + (filter.inProfile ? 1 : 0) + (filter.camps.size ? 1 : 0) + (filter.tags.size ? 1 : 0)
    + (filter.onlyHidden ? 1 : 0) + (filter.noTags ? 1 : 0);
  $('filterCount').textContent = n ? String(n) : '';
  renderTree();
}
function passFilter(node) {
  if (STATE.simple_view) return !node.hidden;
  if (!filter.states.has(node.status_class)) return false;
  if (filter.inGame && !node.in_game) return false;
  if (filter.inProfile && !node.in_profile) return false;
  if (filter.onlyHidden && !node.hidden) return false;            // «только скрытые» (14)
  if (filter.noTags && (node.tags || []).length) return false;    // «без тега» (16)
  if (filter.camps.size) {                        // быстрый фильтр по метке сборки
    const labs = node.labels || [];
    if (!labs.some((c) => filter.camps.has(c))) return false;
  }
  if (filter.tags.size) {                          // быстрый фильтр по пользовательскому тегу
    const tags = node.tags || [];
    if (!tags.some((t) => filter.tags.has(t))) return false;
  }
  return true;
}
// показать/скрыть скрытые моды (галочка в поповере фильтра)
function toggleShowHidden(val) {
  STATE.show_hidden = !!val;
  if ($('fShowHidden')) $('fShowHidden').checked = !!val;
  api().set_show_hidden(!!val).then(() => refreshTree());
}
// быстрые фильтры-чипы по пользовательским тегам (строятся по TREE.all_tags)
function buildTagChips() {
  const tags = (TREE && TREE.all_tags) || [];
  const sec = $('tagSec');
  if (!tags.length) { sec.style.display = 'none'; filter.tags.clear(); filter.noTags = false; return; }
  sec.style.display = '';
  for (const t of [...filter.tags]) if (!tags.includes(t)) filter.tags.delete(t);
  const noTagChip = trUI`<button class="chip-f notag-f${filter.noTags ? ' on' : ''}" data-notag="1" title="Показать только моды БЕЗ ваших тегов">∅ без тега</button>`;
  $('tagChips').innerHTML = noTagChip + tags.map((t) =>
    trUI`<button class="chip-f utag-f${filter.tags.has(t) ? ' on' : ''}" data-tag="${esc(t)}" title="Показать только с тегом «${esc(t)}»">${esc(t)}</button>`).join('');
  $('tagChips').querySelectorAll('.notag-f').forEach((b) => b.onclick = () => {
    filter.noTags = !filter.noTags;
    b.classList.toggle('on', filter.noTags);
    applyFilter();
  });
  $('tagChips').querySelectorAll('.utag-f').forEach((b) => b.onclick = () => {
    const t = b.dataset.tag;
    filter.tags.has(t) ? filter.tags.delete(t) : filter.tags.add(t);
    b.classList.toggle('on', filter.tags.has(t));
    applyFilter();
  });
}
// быстрые фильтры-чипы по метке сборки
function buildCampChips() {
  const camps = ['universe', 'redux', 'original'];   // без «Общ»/shared — это Redux+Uni+Orig
  $('campChips').innerHTML = camps.map((c) =>
    trUI`<button class="chip-f lbl-${c}" data-camp="${c}" title="Показать только «${esc(campLabel(c))}»">${esc(CAMP_BADGE[c] || c)}</button>`).join('');
  $('campChips').querySelectorAll('.chip-f').forEach((b) => b.onclick = () => {
    const c = b.dataset.camp;
    filter.camps.has(c) ? filter.camps.delete(c) : filter.camps.add(c);
    b.classList.toggle('on', filter.camps.has(c));
    applyFilter();
  });
}

// ───────── легенда ─────────
function buildLegend() {
  const parts = STATES.map((s) =>
    `<span class="lg"><span class="badge ${s.badge}">${s.label}</span> — ${s.tip}</span>`);
  parts.push(trUI('<span class="lg"><span class="toggle ro on">✓</span> «В игре» — мод подключён в самой игре</span>'));
  parts.push(trUI('<span class="lg"><span class="toggle on">✓</span> «В профиле» — мод входит в текущий профиль (кликабельно)</span>'));
  $('legendBar').innerHTML = parts.join('');
}

// ───────── тема ─────────
function toggleTheme() {
  const next = (document.documentElement.dataset.theme === 'light') ? 'dark' : 'light';
  document.documentElement.dataset.theme = next;
  $('themeBtn').dataset.icon = next === 'light' ? 'sun' : 'moon';
  STATE.theme = next;
  applyView();               // переинтерполировать контраст под новую тему
  api().set_theme(next);
}

// ───────── дерево ─────────
async function refreshTree() {
  TREE = await api().get_tree(false);
  STATE.base = TREE.base;
  if ($('baseSel')) $('baseSel').value = TREE.base_manual || '';   // селектор базы в панели
  buildTagChips();
  const hc = TREE.hidden_count || 0;
  if ($('hiddenCnt')) $('hiddenCnt').textContent = hc ? `(${hc})` : '';
  const sc = TREE.skipped_count || 0;           // убраны из добавленной сборки — можно вернуть
  if ($('restoreSkipBtn')) $('restoreSkipBtn').style.display = sc ? '' : 'none';
  if ($('skipCnt')) $('skipCnt').textContent = sc ? `(${sc})` : '';
  if ($('fShowHidden')) $('fShowHidden').checked = !!TREE.show_hidden;
  renderTree();
  paintRelList();                         // обновить строки-копии в списке связей из свежих узлов
  const q = TREE.queue || {};
  $('queueLbl').textContent = q.count ? trUI`в профиле: ${q.count}${q.size ? ' · ~' + uiMessage(q.size) : ''}` : '';
}

function colValue(n) { return STATE.tree_mode === 'section' ? n.folder : n.section; }

// ввод в поле поиска: показать/скрыть крестик очистки + перерисовать дерево
function onSearchInput() {
  const has = !!($('searchInp').value || '').length;
  $('searchClear').classList.toggle('hidden', !has);
  renderTree();
}

function renderTree() {
  for (const k in NODE) delete NODE[k];
  const body = $('treeBody');
  const camps = (TREE && TREE.camps) || [];
  body.parentElement.classList.toggle('empty-tree', !camps.length);
  if (!camps.length) {
    // Пустой профиль сам предлагает сборку: пресеты «всё одной сборкой» жили в окне
    // «Профили модов», и новичок их не находил — шёл по каскаду «Добавить мод» в девять
    // шагов. Пустой список всё равно ничего не показывает — отдаём место выбору.
    body.innerHTML = trUI`<div class="tree-empty qstart">
      <h3>С чего начать</h3>
      <div class="qs-sub">Выберите сборку — добавим её движок и все моды.<br>Дальше останется нажать «Установить моды».</div>
      <div class="camp-picks" id="qsCamps"><div class="sub">Загрузка списка сборок…</div></div>
      <button class="qs-manual" id="qsManual">или собрать профиль вручную →</button></div>`;
    $('qsManual').onclick = openAdd;
    fillQuickStart();
    updateActionButtons();
    return;
  }
  const q = ($('searchInp').value || '').trim().toLowerCase();
  const visible = (n) => passFilter(n) &&
    (!q || n.label.toLowerCase().includes(q) || (n.name || '').toLowerCase().includes(q)
      || (n.desc || '').toLowerCase().includes(q) || (n.full_desc || '').toLowerCase().includes(q));

  // Сборка БОЛЬШЕ НЕ уровень дерева: объединяем все сборки, группируем только по
  // пакам/разделам; сборка виден в бейдже мода и через быстрые фильтры по метке.
  const directAll = [];
  const packMap = new Map();                    // label пака/раздела -> [моды]
  for (const camp of camps) {
    camp.mods.forEach((n) => directAll.push(n));
    camp.packs.forEach((pk) => {
      if (!packMap.has(pk.label)) packMap.set(pk.label, []);
      packMap.get(pk.label).push(...pk.mods);
    });
  }
  const directVis = directAll.filter(visible);
  const packs = [...packMap.entries()]
    .map(([label, mods]) => ({ label, mods: mods.filter(visible) }))
    .filter((x) => x.mods.length)
    .sort((a, b) => a.label.localeCompare(b.label, 'ru'));

  const rows = [];
  for (const n of directVis) { NODE[n.iid] = n; rows.push(leafRow(n, 1)); }
  for (const { label, mods } of packs) {
    const pkey = 'p:' + label;
    const pCol = collapsed.has(pkey);
    rows.push(groupRow('pack', label, pkey, pCol, mods.length, statusCounts(mods), toggleCounts(mods)));
    if (pCol) continue;
    // моды из поставки игры — отдельной подгруппой в конце пака, чтобы не смешивались
    // со скачиваемыми (игрок принял их за «ORIG/REDUX-моды» и не понимал, зачем они тут)
    const stockMods = mods.filter((n) => n.stock);
    const ownMods = stockMods.length ? mods.filter((n) => !n.stock) : mods;
    for (const n of ownMods) { NODE[n.iid] = n; rows.push(leafRow(n, 2)); }
    if (!stockMods.length) continue;
    const skey = 's:' + label;
    const sCol = collapsed.has(skey);
    rows.push(groupRow('stock', trUI('Идут с игрой'), skey, sCol, stockMods.length,
      statusCounts(stockMods), toggleCounts(stockMods), 2));
    if (sCol) continue;
    for (const n of stockMods) { NODE[n.iid] = n; rows.push(leafRow(n, 3)); }
  }
  body.innerHTML = rows.length ? rows.join('')
    : trUI`<div class="tree-empty">Ничего не подходит под фильтр.<br>Снимите фильтр или измените поиск.</div>`;

  // _treeRefocus: после перерисовки вернуть фокус на строку курсора → стрелки ↑/↓ сразу
  // переключают строки (а не прокручивают список), пока фокус не увели в другое место.
  body.querySelectorAll('.row.group').forEach((el) => el.onclick = () => { treeCursor = el.dataset.key; _treeRefocus = true; toggleCollapse(el.dataset.key); });
  body.querySelectorAll('.row.leaf').forEach((el) => el.onclick = (e) => { treeCursor = el.dataset.iid; _treeRefocus = true; onLeafClick(e, el.dataset.iid); });
  body.querySelectorAll('.row-check').forEach((el) => el.onclick = (e) => {
    e.stopPropagation(); treeCursor = el.dataset.iid; _treeRefocus = true; onLeafClick(e, el.dataset.iid, { check: true }); });
  body.querySelectorAll('.toggle.click').forEach((el) =>
    el.onclick = (e) => { e.stopPropagation(); onToggleClick(el); });
  body.querySelectorAll('.info-btn').forEach((el) =>
    el.onclick = (e) => { e.stopPropagation(); openModInfo(el.dataset.mid); });
  body.querySelectorAll('.utag').forEach((el) =>            // клик по вашему тегу — редактор тегов мода
    el.onclick = (e) => { e.stopPropagation(); if (el.dataset.mid) editTagsFor(el.dataset.mid); });
  body.querySelectorAll('.var-opt').forEach((el) =>
    el.onclick = (e) => { e.stopPropagation(); onVariantClick(el); });
  body.querySelectorAll('.row.leaf').forEach((el) =>
    el.oncontextmenu = (e) => { e.preventDefault(); openCtxMenu(e, el.dataset.iid); });
  applyTreeRoving();
  updateActionButtons();
}

// ───────── доступность: клавиатурная навигация по дереву ─────────
function treeRows() { return [...$('treeBody').querySelectorAll('.row')]; }
function rowId(el) { return el.dataset.iid || el.dataset.key || ''; }
// после каждой перерисовки: ровно одна строка получает tabindex=0 (точка входа Tab),
// остальные — -1; при действии с клавиатуры возвращаем на неё фокус.
function applyTreeRoving() {
  const rows = treeRows();
  if (!rows.length) { treeCursor = null; return; }
  let i = rows.findIndex((r) => rowId(r) === treeCursor);
  if (i < 0) i = 0;
  treeCursor = rowId(rows[i]);
  rows.forEach((r, j) => { r.tabIndex = (j === i ? 0 : -1); });
  if (_treeRefocus) { _treeRefocus = false; try { rows[i].focus(); } catch (e) {} }
}
function moveTreeFocus(i) {
  const rows = treeRows();
  if (!rows.length) return;
  i = Math.max(0, Math.min(rows.length - 1, i));
  treeCursor = rowId(rows[i]);
  rows.forEach((r, j) => { r.tabIndex = (j === i ? 0 : -1); });
  try { rows[i].focus(); } catch (e) {}
  // стрелки перемещают ВЫДЕЛЕНИЕ (активную строку) → связи следуют (отложенно)
  const iid = rows[i].dataset.iid;
  if (iid && !rows[i].classList.contains('group')) activateRow(iid, false, true);
}
function onTreeKey(e) {
  const rows = treeRows();
  if (!rows.length) return;
  let idx = rows.indexOf(e.target.closest ? e.target.closest('.row') : null);
  if (idx < 0) idx = rows.findIndex((r) => rowId(r) === treeCursor);
  if (idx < 0) idx = 0;
  const row = rows[idx];
  const isGroup = row.classList.contains('group');
  const key = e.key;
  if (key === 'ArrowDown') { e.preventDefault(); moveTreeFocus(idx + 1); }
  else if (key === 'ArrowUp') { e.preventDefault(); moveTreeFocus(idx - 1); }
  else if (key === 'Home') { e.preventDefault(); moveTreeFocus(0); }
  else if (key === 'End') { e.preventDefault(); moveTreeFocus(rows.length - 1); }
  else if (key === 'ArrowRight' && isGroup) {
    e.preventDefault();
    if (collapsed.has(row.dataset.key)) { treeCursor = row.dataset.key; _treeRefocus = true; toggleCollapse(row.dataset.key); }
    else moveTreeFocus(idx + 1);            // уже раскрыт → к первому ребёнку
  }
  else if (key === 'ArrowLeft') {
    e.preventDefault();
    if (isGroup && !collapsed.has(row.dataset.key)) { treeCursor = row.dataset.key; _treeRefocus = true; toggleCollapse(row.dataset.key); }
    else { for (let j = idx - 1; j >= 0; j--) if (rows[j].classList.contains('group')) { moveTreeFocus(j); break; } }
  }
  else if (key === ' ' || key === 'Spacebar') {          // Space — ВЫБРАТЬ строку (галочка)
    e.preventDefault();
    if (isGroup) { treeCursor = row.dataset.key; _treeRefocus = true; toggleCollapse(row.dataset.key); }
    else { _treeRefocus = true; onLeafClick(e, row.dataset.iid, { check: true }); }
  }
  else if (key === 'Enter') {                              // Enter — свернуть/раскрыть группу или переключить «в профиле»
    e.preventDefault();
    if (isGroup) { treeCursor = row.dataset.key; _treeRefocus = true; toggleCollapse(row.dataset.key); }
    else {
      const tg = row.querySelector('.toggle.click');
      if (tg) { treeCursor = row.dataset.iid; _treeRefocus = true; setTimeout(() => { _treeRefocus = false; }, 1500); onToggleClick(tg); }
      else { _treeRefocus = true; onLeafClick(e, row.dataset.iid); }   // мод без записи в профиле — просто выделить
    }
  }
  else if ((key === 'i' || key === 'I') && !isGroup) {    // i — подробнее о моде
    const ib = row.querySelector('.info-btn');
    if (ib) { e.preventDefault(); openModInfo(ib.dataset.mid); }
  }
  else if (key === 'ContextMenu' || (e.shiftKey && key === 'F10')) {
    if (!isGroup) {
      e.preventDefault();
      const r = row.getBoundingClientRect();
      openCtxMenu({ clientX: r.left + 24, clientY: r.bottom - 6 }, row.dataset.iid);
    }
  }
}

function groupRow(kind, label, key, isCol, count, counts, tc, depth) {
  const icon = kind === 'stock' ? 'game' : 'folder';
  const tw = isCol ? '▸' : '▾';
  // паки/разделы — верхний уровень (сборка убрана); depth=2 — подгруппа внутри пака
  const lvl = depth === 2 ? 'lvl2' : 'lvl1';
  // в свёрнутом состоянии содержимое не видно → показываем разбивку по статусам
  // (цветные цифры через «/»); в развёрнутом достаточно общего счётчика.
  const cell = (isCol && counts) ? statusCountHtml(counts) : `<span class="tag">${count}</span>`;
  // сколько модов группы подключено в игре / входит в профиль (0 не показываем)
  const gc = (n, title) => n ? trUI`<span class="gcnt" title="${title}: ${n} из ${count}">${n}</span>` : '';
  const inGame = tc ? gc(tc.g, trUI('Подключено в игре')) : '';
  const inProf = tc ? gc(tc.p, trUI('В профиле')) : '';
  const labelText = trUI('{0}, группа, {1}, в игре {2}, в профиле {3}', label, count, tc?.g || 0, tc?.p || 0);
  return `<div class="row group ${kind} ${lvl}" data-key="${esc(key)}" role="treeitem" aria-level="${depth === 2 ? 2 : 1}" aria-expanded="${isCol ? 'false' : 'true'}" aria-label="${esc(labelText)}">
    <div class="name"><span class="tw" aria-hidden="true">${tw}</span><span class="group-icon" data-icon="${icon}" aria-hidden="true"></span><span class="label">${esc(label)}</span></div>
    <div class="cell"></div><div class="cell">${inGame}</div><div class="cell">${inProf}</div>
    <div class="cell">${cell}</div></div>`;
}
// сколько модов группы подключено в игре / входит в профиль
function toggleCounts(mods) {
  let g = 0, p = 0;
  (mods || []).forEach((n) => { if (n.in_game) g++; if (n.in_profile) p++; });
  return { g, p };
}
// разбивка узлов по статусам (status_class -> количество)
function statusCounts(mods, packsVis) {
  const all = [...(mods || [])];
  (packsVis || []).forEach((x) => all.push(...x.mods));
  const c = {};
  all.forEach((n) => { c[n.status_class] = (c[n.status_class] || 0) + 1; });
  return c;
}
// цветные цифры по статусам через «/» (в порядке STATES), с подсказкой
function statusCountHtml(counts) {
  const parts = STATES.filter((s) => counts[s.k]).map((s) =>
    `<span class="sc b-${s.k}" title="${esc(s.label)}: ${counts[s.k]}">${counts[s.k]}</span>`);
  return parts.length
    ? `<span class="scount">${parts.join('<span class="sc-sep">/</span>')}</span>`
    : '<span class="tag">0</span>';
}

// пользовательские теги мода (отличны по стилю от меток сборок)
function userTags(tags, mid) {
  return (tags || []).map((t) =>
    trUI`<span class="utag" data-mid="${esc(mid || '')}" data-tag="${esc(t)}" title="Ваш тег «${esc(t)}» — клик: редактировать теги мода">${esc(t)}</span>`).join('');
}
function leafRow(n, lvl) {
  const isSel = selected.has(n.iid);            // ВЫБРАНА (галочка, для действий)
  const isAct = n.iid && n.iid === activeIid;   // ВЫДЕЛЕНА (активная строка)
  const sel = (isSel ? ' sel' : '') + (isAct ? ' active' : '');
  const hid = n.hidden ? ' hidden-mod' : '';
  const check = n.iid
    ? `<button type="button" class="row-check${isSel ? ' on' : ''}" data-iid="${esc(n.iid)}" tabindex="-1" aria-pressed="${isSel}"
        title="${trUI('Выбрать для массовых действий (Ctrl — по одной, Shift — диапазон)')}"><span class="mod-check" aria-hidden="true"></span></button>`
    : '<span class="row-check ghost"></span>';
  const inGame = `<span class="toggle ro${n.in_game ? ' on' : ''}" title="${n.in_game ? trUI('подключён в игре') : trUI('не подключён в игре')}"><span class="mod-check" aria-hidden="true"></span></span>`;
  const inProf = n.mid
    ? `<button type="button" class="toggle click${n.in_profile ? ' on' : ''}" data-mid="${esc(n.mid)}" data-on="${n.in_profile ? 1 : 0}"
        tabindex="-1" aria-pressed="${!!n.in_profile}" title="${trUI('нажмите, чтобы включить/выключить в профиле')}"><span class="mod-check" aria-hidden="true"></span></button>`
    : '';
  const info = n.has_info ? modInfoButton(n.mid) : '';
  const noteIc = n.note
    ? `<span class="note-ic" data-icon="note" title="${esc(trUI('Заметка: {0}', n.note))}"></span>` : '';
  // полное описание в списке (настройка) — иначе краткое; ничего, если пусто
  const descText = (STATE.desc_in_list && n.full_desc) ? n.full_desc : n.desc;
  const desc = descText ? `<div class="mdesc${STATE.desc_in_list && n.full_desc ? ' full' : ''}">${esc(descText)}</div>` : '';
  const date = n.date ? trUI`<span class="mdate" title="дата последнего изменения мода разработчиком (если неизвестна — дата файлов на диске); можно выделить и скопировать">${esc(n.date)}</span>` : '';
  const disp = (STATE.name_mode === 'module' && n.name) ? n.name : n.label;
  // во втором режиме рядом показываем папку мелким, чтобы не терять ориентир
  const alt = (STATE.name_mode === 'module' && n.name && n.name !== n.label)
    ? trUI`<span class="alt-name" title="имя папки на диске">${esc(n.label)}</span>` : '';
  // мод из комплекта игры: приписка к заголовку. Метки сборок оставляем — они про то,
  // в каких каталогах мод числится, а не про то, откуда он взялся на диске.
  const stock = n.stock
    ? trUI('<span class="stock-note" title="Мод входит в поставку игры (Steam кладёт его в Mods сам) — скачивать и устанавливать не нужно">(поставляется с игрой)</span>') : '';
  const hidMark = n.hidden
    ? `<span class="hid-mark" data-icon="hidden" title="${trUI('Скрыт из списка (виден, т.к. включён показ скрытых)')}"></span>` : '';
  const frzMark = n.frozen
    ? `<span class="frz-mark" data-icon="lock" title="${n.frozen_by_hidden
        ? trUI('Не обновляется: мод скрыт, а в настройках включено «скрытые моды не обновлять»')
        : trUI('Не обновляется: вы пометили мод 🔒 (ПКМ по строке — снять пометку)')}"></span>` : '';
  const status = String(uiMessage(n.status) || '').replace(/^[✅⬆➕📥❌⚠🔒⏳]\uFE0F?\s*/u, '');
  const dimension = esc(colValue(n) || '');
  const gameFlag = n.in_game ? `<span class="row-ingame">${trUI('В игре')}</span>` : '';
  return `<div class="row leaf lvl${lvl}${sel}${hid}${n.frozen ? ' frozen-mod' : ''}" data-iid="${esc(n.iid)}" data-mid="${esc(n.mid || '')}" role="treeitem" aria-level="${lvl}" aria-selected="${isSel ? 'true' : 'false'}" aria-label="${esc(disp)}, ${esc(status)}${n.in_game ? trUI(', в игре') : ''}${n.in_profile ? trUI(', в профиле') : ''}${n.hidden ? trUI(', скрыт') : ''}">
    <div class="name">${check}
      <div class="label-wrap">
        <div class="name-line">${hidMark}${frzMark}<span class="label" title="${esc(disp)}">${esc(disp)}</span></div>
        <div class="name-meta">${stock}${labelBadges(n.labels)}${userTags(n.tags, n.mid)}${alt}${date}${dimension ? `<span class="row-dim" title="${dimension}">${dimension}</span>` : ''}${gameFlag}</div>
        ${variantSwitch(n)}${desc}
      </div>${noteIc}${info}</div>
    <div class="cell" title="${dimension}">${dimension}</div>
    <div class="cell">${inGame}</div>
    <div class="cell">${inProf}</div>
    <div class="cell"><span class="badge state-badge b-${n.status_class}"><span class="state-label">${esc(status)}</span></span></div></div>`;
}

function modInfoButton(mid) {
  return `<button type="button" class="info-btn" data-mid="${esc(mid)}" tabindex="-1" title="${trUI('Подробнее о моде')}"><span class="info-glyph" aria-hidden="true"></span></button>`;
}

// метка кнопки варианта: предпочитаем НАЗВАНИЕ БАЗОВОЙ СБОРКИ (а не имя пака). В узком
// переключателе строки — короткий бейдж сборки (REDUX/UNI/ORIG), в карточке (full) —
// полное имя. Если у двух вариантов метка сборки совпала бы (Pol/Shu в одной сборке) —
// оставляем имя мода, чтобы их различать.
function variantLabel(v, all, full) {
  const camp = (v.camps && v.camps.length === 1) ? v.camps[0] : null;
  // гибрид (Pol/Shu, где один из вариантов сам раздаётся в нескольких сборках): одной
  // метки мало — нужны и имя варианта, и сборка, иначе кнопки «ORIG/UNI/REDUX» не
  // показывают, где Pol, а где Shu
  if (v.dual && camp) return `${v.name} · ${full ? campLabel(camp) : (CAMP_BADGE[camp] || camp.toUpperCase())}`;
  const dup = camp && all.filter((x) => x.camps && x.camps.length === 1 && x.camps[0] === camp).length > 1;
  if (!camp || dup) return v.name;
  return full ? campLabel(camp) : (CAMP_BADGE[camp] || camp.toUpperCase());
}
// переключатель варианта мода в одной папке: смена = пометка «обновление»
function variantSwitch(n) {
  if (!n.variants || n.variants.length < 2) return '';
  const opts = n.variants.map((v) => {
    const on = v.key === n.chosen ? ' on' : '';
    const col = (v.camps && v.camps.length) ? ' lbl-' + v.camps[0] : '';
    const tag = (v.camps || []).map((c) => CAMP_BADGE[c] || c).join(',');
    const txt = variantLabel(v, n.variants);
    return trUI`<button class="var-opt${on}${col}" data-mid="${esc(n.mid)}" data-key="${esc(v.key)}"
      title="Сборка «${esc(txt)}» [${esc(tag)}]${on ? trUI(' — выбрана') : trUI(' — выбрать (потребует перекачки)')}">${esc(txt)}</button>`;
  }).join('');
  return trUI`<span class="var-switch" title="Вариант мода в этой папке: можно только один. Смена = перекачать при обновлении.">${opts}</span>`;
}
function onVariantClick(el) {
  if (busy) return;
  if (el.classList.contains('on')) return;
  const mid = el.dataset.mid, key = el.dataset.key;
  // оптимистично: сразу меняем выбранный вариант и метку сборки в модели+DOM, не
  // дожидаясь ответа бэкенда — «я же уже выбрал мод с другой меткой».
  setVariantVisual(mid, key);
  api().set_variant(mid, key).then((r) => {
    if (r && r.ok) refreshTree(); else if (r) { toast(r.error, 'err'); refreshTree(); }
  });
}
// мгновенно отразить выбор варианта Pol/Shu: chosen + метки сборки по всем узлам mid
function setVariantVisual(mid, key) {
  const apply = (n) => {
    if (n.mid !== mid || !n.variants) return;
    const v = n.variants.find((x) => x.key === key);
    if (!v) return;
    n.chosen = key;
    n.labels = (v.camps || []).slice();
  };
  for (const k in NODE) apply(NODE[k]);
  (TREE.camps || []).forEach((c) => {
    [...c.mods, ...c.packs.flatMap((p) => p.mods)].forEach(apply);
  });
  renderTree();
}
// сворачивание групп — чистый просмотр, во время операции тоже разрешено (отзыв 3)
function toggleCollapse(key) { collapsed.has(key) ? collapsed.delete(key) : collapsed.add(key); renderTree(); }
function collapseAll() {
  (TREE.camps || []).forEach((c) => c.packs.forEach((p) => collapsed.add('p:' + p.label)));
  renderTree();
}

// ───────── выбор ─────────
let _relTimer = null;
// подсветить активную строку в DOM без полной перерисовки (для навигации стрелками)
function markActiveDom(iid) {
  $('treeBody').querySelectorAll('.row.leaf.active').forEach((r) => r.classList.remove('active'));
  if (iid) {
    const el = [...$('treeBody').querySelectorAll('.row.leaf')].find((r) => r.dataset.iid === iid);
    if (el) el.classList.add('active');
  }
}
// установить активную (ВЫДЕЛЕННУЮ) строку → связи следуют за ней. immediate=false —
// отложенно (навигация стрелками не спамит бэкенд запросами связей на каждый шаг).
function activateRow(iid, immediate, dom) {
  activeIid = iid || null;
  if (dom) markActiveDom(iid);
  const cn = iid ? (NODE[iid] || allNodes().find((x) => x.iid === iid)) : null;
  const mid = cn && cn.mid ? cn.mid : null;
  clearTimeout(_relTimer);
  if (immediate) renderRelList(mid);
  else _relTimer = setTimeout(() => renderRelList(mid), 220);
}
function setActiveRow(iid) { activateRow(iid, true, false); }
// клик по строке. Обычный клик — только ВЫДЕЛЕНИЕ (активная строка). Чекбокс / Ctrl /
// Shift — ВЫБОР (галочки, набор `selected`) для массовых действий. Понятия независимы:
// обычный клик НЕ меняет галочки, чекбокс НЕ переносит фокус связей неожиданно.
function onLeafClick(e, iid, opt) {
  if (!iid) return;
  opt = opt || {};
  const wantSelect = opt.check || e.ctrlKey || e.metaKey || e.shiftKey;   // операция ВЫБОРА
  // Shift — диапазон ВЫБОРА от якоря до текущего по видимому порядку строк
  if (e.shiftKey && anchorIid && anchorIid !== iid) {
    const leaves = [...$('treeBody').querySelectorAll('.row.leaf')].map((r) => r.dataset.iid);
    const a = leaves.indexOf(anchorIid), b = leaves.indexOf(iid);
    if (a >= 0 && b >= 0) {
      const [lo, hi] = a < b ? [a, b] : [b, a];
      for (let i = lo; i <= hi; i++) selected.add(leaves[i]);
      setActiveRow(iid); renderTree();
      return;                            // якорь НЕ двигаем — можно тянуть диапазон дальше
    }
  }
  if (wantSelect) {                       // ВЫБОР: переключить галочку строки
    selected.has(iid) ? selected.delete(iid) : selected.add(iid);
  }
  anchorIid = iid;                        // якорь для будущего Shift-диапазона (любой клик)
  // ВЫДЕЛЕНИЕ: активной становится строка в любом случае (и при выборе тоже)
  setActiveRow(iid);
  renderTree();
}
// индекс записи профиля из iid: 'p3' (обычная) или 'p3#Кат/Мод' (мод развёрнутого сборки)
function pidxOf(iid) { const m = /^p(\d+)(#|$)/.exec(iid || ''); return m ? parseInt(m[1]) : null; }
function selectedPidx() {
  const out = new Set();
  [...selected].forEach((i) => { const n = pidxOf(i); if (n !== null) out.add(n); });
  return [...out];
}
// узел мода по mid (сначала видимые в NODE, затем полный обход дерева)
function nodeByMid(mid) {
  if (!mid) return null;
  for (const k in NODE) if (NODE[k] && NODE[k].mid === mid) return NODE[k];
  return allNodes().find((x) => x.mid === mid) || null;
}
// уникальные mid ВЫБРАННЫХ (галочкой) строк
function selectedMids() {
  const out = [], seen = new Set();
  selected.forEach((iid) => {
    const n = NODE[iid] || allNodes().find((x) => x.iid === iid);
    if (n && n.mid && !seen.has(n.mid)) { seen.add(n.mid); out.push(n.mid); }
  });
  return out;
}
// цели ПКМ-действия: правый клик по ВЫБРАННОЙ строке при наличии выбора → весь выбор;
// иначе — только строка под курсором (конвенция проводника). Убирает баг «тег/скрытие
// применялись лишь к одной строке из нескольких выделенных».
function ctxTargetMids() {
  const selM = selectedMids();
  if (ctxNode && selected.has(ctxNode.iid) && selM.length > 1) return selM;
  return ctxMid ? [ctxMid] : [];
}
// редактор тегов ОДНОГО мода (точный набор: пустое поле убирает все теги)
function editTagsFor(mid) {
  const n = nodeByMid(mid);
  if (!n) return Promise.resolve();
  return tagEditor(trUI('Теги мода'), trUI('Через запятую. Пустое поле уберёт все теги.'), (n.tags || []).join(', '))
    .then((tags) => {
      if (tags === null) return;
      return api().set_mod_tags(mid, tags).then(() => { refreshTree(); refreshCardMeta(mid); });
    });
}
// редактор заметки ОДНОГО мода (для карточки)
function editNoteFor(mid) {
  const n = nodeByMid(mid);
  if (!n) return Promise.resolve();
  return promptModal(trUI('Личная заметка'), trUI('Видна как 📝 в строке мода. Ctrl+Enter — сохранить.'),
    n.note || '', true).then((v) => {
    if (v === null) return;
    return api().set_mod_note(mid, v).then(() => { refreshTree(); refreshCardMeta(mid); });
  });
}
// перерисовать тело открытой карточки мода (после правки тегов/заметки — данные из свежих узлов)
function refreshCardMeta(mid) {
  const card = modCards.get(mid);
  if (card && card._info) renderModCard(card, mid, card._info);
}
// модалка ввода тегов с чипами уже существующих тегов (клик по чипу — добавить в поле,
// чтобы переиспользовать написанное имя тега, а не набирать заново — отзыв 13).
function tagEditor(title, hint, initial) {
  const existing = (TREE && TREE.all_tags) || [];
  return promptModal(title, hint, initial, false, { chips: existing }).then((v) => {
    if (v === null) return null;                 // отмена
    return v.split(',').map((s) => s.trim()).filter(Boolean);
  });
}
// все узлы-моды дерева (включая свёрнутые группы, которых нет в NODE)
function allNodes() {
  const out = [];
  ((TREE && TREE.camps) || []).forEach((c) => {
    out.push(...c.mods);
    c.packs.forEach((p) => out.push(...p.mods));
  });
  return out;
}

// ───────── второй список: связи выбранного мода (те же колонки, строки-копии) ─────────
let relMid = null;      // mid, для которого сейчас показаны связи
let relInfo = null;     // закэшированная карточка (requires/dependents/conflicts) — чтобы
                        // перерисовывать строки из свежих узлов дерева без повторной загрузки
function _confArr(i) {
  return (i.conflicts_ref && i.conflicts_ref.length) ? i.conflicts_ref
    : (i.conflicts || []).map((c) => ({ name: c, mid: '' }));
}
// подгрузить связи мода и показать (из клика по строке основного/связанного списка)
async function renderRelList(mid) {
  relMid = mid || null;
  const sub = $('relSub'), body = $('relBody');
  if (!mid) { relInfo = null; sub.textContent = trUI('— выделите мод в списке'); body.innerHTML = ''; return; }
  // панель НЕ разворачиваем автоматически — состояние сворачивания за пользователем (#1);
  // содержимое обновляем всегда, чтобы при разворачивании показать текущий выбор
  sub.textContent = trUI('— загрузка…');
  let r; try { r = await api().get_mod_info(mid, null); } catch (e) { r = null; }
  if (relMid !== mid) return;                  // успели выбрать другой мод
  relInfo = (r && r.ok) ? r.info : null;
  paintRelList();
}
// перерисовать строки из кэша relInfo + СВЕЖИХ узлов дерева (после refresh/переключений)
function paintRelList() {
  const sub = $('relSub'), body = $('relBody');
  if (!relMid || !relInfo) { if (!relMid) sub.textContent = trUI('— выделите мод в списке'); return; }
  const i = relInfo;
  const groups = [
    [trUI('Требует'), i.requires, trUI('Моды, которые нужны этому')],
    [trUI('Нужен для'), i.dependents, trUI('Моды, которые зависят от этого')],
    [trUI('Конфликтует'), _confArr(i), trUI('Несовместимо одновременно')],
  ];
  const total = groups.reduce((s, g) => s + ((g[1] || []).length), 0);
  sub.textContent = trUI`— ${i.name || relMid.split('/').pop()} · связей: ${total}`;
  if (!total) { body.innerHTML = trUI('<div class="tree-empty">У этого мода нет связей (требований, зависимостей, конфликтов).</div>'); return; }
  const byMid = new Map();
  allNodes().forEach((n) => { if (n.mid && !byMid.has(n.mid)) byMid.set(n.mid, n); });
  const rows = [];
  for (const [label, arr, tip] of groups) {
    if (!arr || !arr.length) continue;
    rows.push(relGroupRow(label, arr.length, tip));
    for (const x of arr) {
      const node = x && x.mid ? byMid.get(x.mid) : null;
      rows.push(node ? leafRow(node, 2) : relMissingRow(x));
    }
  }
  body.innerHTML = rows.join('');
  wireRelBody(body);
}
function relGroupRow(label, count, tip) {
  return `<div class="row group rel-group" title="${esc(tip)}">
    <div class="name"><span class="label">${esc(label)}</span></div>
    <div class="cell"></div><div class="cell"></div><div class="cell"></div>
    <div class="cell"><span class="tag">${count}</span></div></div>`;
}
// мод-связь, которого нет в текущем списке (не установлен и не в профиле)
function relMissingRow(x) {
  const nm = (x && (x.name || x.mid)) || '?';
  const info = x && x.mid ? modInfoButton(x.mid) : '';
  return trUI`<div class="row leaf lvl2 rel-missing" data-mid="${esc((x && x.mid) || '')}">
    <div class="name"><span class="row-check ghost"></span>
      <span class="label-wrap"><span class="name-line"><span class="label">${esc(nm)}</span></span></span>${info}</div>
    <div class="cell"></div><div class="cell"></div><div class="cell"></div>
    <div class="cell"><span class="badge b-miss" title="Мода нет в вашем списке (не установлен и не в профиле)">нет в списке</span></div></div>`;
}
function wireRelBody(body) {
  body.querySelectorAll('.row.leaf').forEach((el) => {
    el.onclick = (e) => { if (e.target.closest('.info-btn,.toggle.click,.var-opt,.row-check')) return; selectRelMid(el.dataset.mid); };
    el.oncontextmenu = (e) => { if (!el.dataset.iid) return; e.preventDefault(); openCtxMenu(e, el.dataset.iid); };
  });
  body.querySelectorAll('.info-btn').forEach((el) =>
    el.onclick = (e) => { e.stopPropagation(); openModInfo(el.dataset.mid); });
  body.querySelectorAll('.toggle.click').forEach((el) =>
    el.onclick = (e) => { e.stopPropagation(); onToggleClick(el); });
  body.querySelectorAll('.var-opt').forEach((el) =>
    el.onclick = (e) => { e.stopPropagation(); onVariantClick(el); });
}
// выбрать связанный мод: подсветить в основном списке (если есть) + показать ЕГО связи
function selectRelMid(mid) {
  if (!mid) return;
  const node = allNodes().find((n) => n.mid === mid);
  // клик по связи ВЫДЕЛЯЕТ мод (активная строка), галочки-выбор не трогаем
  if (node) { activeIid = node.iid; anchorIid = node.iid; renderTree(); }
  const el = [...$('treeBody').querySelectorAll('.row.leaf')].find((r) => r.dataset.mid === mid);
  if (el) el.scrollIntoView({ block: 'nearest' });
  renderRelList(mid);
}
function toggleRelPanel() {
  const w = $('relWrap');
  const col = w.classList.toggle('collapsed');
  $('relHead').setAttribute('aria-expanded', String(!col));
  $('relHead').querySelector('.rel-tw').textContent = col ? '▸' : '▾';
}
function updateActionButtons() {
  const pidx = selectedPidx();
  const mergeSel = [...selected].some((i) => NODE[i] && NODE[i].mergeable);
  const hasUpdates = allNodes().some((n) => n.mergeable && n.status_class === 'upd');
  const hasSet = !!(TREE && TREE.queue && TREE.queue.count);
  $('addBtn').disabled = busy;
  $('helpOpenAdd').disabled = busy;
  $('removeBtn').disabled = busy || !pidx.length;
  // единая кнопка установки (как «Обновить»): есть выделение → «выбранное», иначе → «весь профиль»
  const ib = $('installBtn');
  if (pidx.length) {
    ib.textContent = trUI('Установить выбранное');
    ib.disabled = busy;
  } else {
    ib.textContent = trUI('Установить моды');
    ib.disabled = busy || !hasSet;
  }
  const mb = $('mergeBtn');
  mb.textContent = mergeSel ? trUI('Обновить выбранные') : trUI('Обновить моды');
  mb.title = mergeSel || hasUpdates
    ? trUI('Скачать найденные обновления и применить их с сохранением ваших правок.')
    : trUI('Новые версии ищет кнопка «Проверить обновления».');
  mb.disabled = busy || checkingRequest || !(mergeSel || hasUpdates);
  mb.classList.toggle('primary', !mb.disabled);
  $('refreshBtn').disabled = busy || checkingRequest || !STATE.game_path;
  $('compatBtn').disabled = busy;
  // «Снять выбор (N)» — видна только когда есть выбранные галочкой строки (отзыв 12)
  const csb = $('clearSelBtn');
  if (csb) {
    const cnt = selected.size;
    csb.style.display = cnt ? '' : 'none';
    csb.textContent = trUI`Снять выбор (${cnt})`;
    csb.disabled = busy;
  }
  $('moreCompat').disabled = busy;
  reflowToolbar();                                 // текст кнопок мог измениться → пересчитать перенос
}

// ───────── toggle «в профиле» с проверкой зависимостей/конфликтов ─────────
function setToggleVisual(mid, on) {
  // обновить все строки/узлы с этим mid (модель в памяти + DOM)
  for (const k in NODE) if (NODE[k].mid === mid) NODE[k].in_profile = on;
  (TREE.camps || []).forEach((c) => {
    [...c.mods, ...c.packs.flatMap((p) => p.mods)].forEach((n) => { if (n.mid === mid) n.in_profile = on; });
  });
  document.querySelectorAll(`.toggle.click[data-mid="${cssEsc(mid)}"]`).forEach((t) => {
    t.classList.toggle('on', on);
    t.setAttribute('aria-pressed', String(on));
    t.dataset.on = on ? '1' : '0';
  });
}
function applyToggleNow(mid, on, add, disable) {
  setToggleVisual(mid, on);
  (add || []).forEach((m) => setToggleVisual(m, true));
  (disable || []).forEach((m) => setToggleVisual(m, false));
  api().toggle_enabled(mid, on, add || [], disable || []).then(refreshTree);
}
function onToggleClick(el) {
  if (busy) return;                       // во время операции не трогаем подключение
  const mid = el.dataset.mid;
  const on = el.dataset.on !== '1';
  if (on) {
    // включение: каскад зависимостей/конфликтов/нехватки
    api().plan_enable(mid).then((r) => {
      const c = r && r.cascade;
      if (!c) { applyToggleNow(mid, true); return; }
      showCascade(mid, c);
    }).catch(() => applyToggleNow(mid, true));
  } else {
    // выключение: каскад зависящих модов (их надо отключить следом)
    api().plan_disable(mid).then((r) => {
      const c = r && r.cascade;
      if (!c) { applyToggleNow(mid, false); return; }
      showDisableCascade(mid, c);
    }).catch(() => applyToggleNow(mid, false));
  }
}

function showCascade(mid, c) {
  const myName = nameOfMid(mid);
  let body = trUI`Подключение мода <b>${esc(myName)}</b> повлечёт изменения:`;
  if (c.add && c.add.length) {
    const names = c.add.map((m, i) => esc((c.add_names && c.add_names[i]) || m));
    body += trUI`<div class="csc add"><b>➕ подключатся (зависимости):</b><br>${names.join(', ')}</div>`;
  }
  if (c.disable && c.disable.length) {
    const names = c.disable.map((m, i) => esc((c.disable_names && c.disable_names[i]) || m));
    body += trUI`<div class="csc del"><b>➖ отключатся (конфликт):</b><br>${names.join(', ')}</div>`;
  }
  if (c.missing && c.missing.length) {
    body += trUI`<div class="note" style="border-left-color:var(--danger);margin-top:8px">
      ⛔ Невозможно подключить: отсутствует необходимый мод — <b>${esc(c.missing.join(', '))}</b>.<br>
      Сначала добавьте его в профиль или установите.</div>`;
  }
  if (c.block) {                           // обязательной зависимости нет нигде — блок
    confirmBox(trUI('Нельзя подключить мод'), body, null, null,
      { okHidden: true, cancelLabel: trUI('Понятно') });
    return;
  }
  body += trUI`<div style="margin-top:10px">Продолжить?</div>`;
  confirmBox(trUI('Подключить мод?'), body, () => applyToggleNow(mid, true, c.add, c.disable));
}

function showDisableCascade(mid, c) {
  const myName = nameOfMid(mid);
  const names = (c.disable || []).map((m, i) => esc((c.disable_names && c.disable_names[i]) || m));
  const body = trUI`Отключение мода <b>${esc(myName)}</b> повлечёт изменения:
    <div class="csc del"><b>➖ также отключатся (зависят от него):</b><br>${names.join(', ')}</div>
    <div style="margin-top:10px">Продолжить?</div>`;
  confirmBox(trUI('Отключить мод?'), body, () => applyToggleNow(mid, false, [], c.disable));
}

function nameOfMid(mid) {
  for (const k in NODE) if (NODE[k].mid === mid) {
    return (STATE.name_mode === 'module' && NODE[k].name) ? NODE[k].name : NODE[k].label;
  }
  return mid.split('/').pop();
}
function cssEsc(s) { return String(s).replace(/["\\]/g, '\\$&'); }

// ───────── действия установки/удаления ─────────
// единая кнопка: с выделением — ставим выбранное, без — весь профиль (как «Обновить»)
function onInstallClick() {
  if (busy) return;
  if (selectedPidx().length) installSelected();
  else installWholeSet();
}
function installSelected() {
  const pidx = selectedPidx();
  if (!pidx.length) { toast(trUI('Выберите строку профиля (📋) в списке'), 'err'); return; }
  confirmBox(trUI('Установить выбранное?'),
    trUI`Будет скачано и установлено: <b>${pidx.length}</b> позиц.<br>Это может занять время и трафик. Продолжить?`,
    () => api().install(pidx).then(handleOpStart));
}
function installWholeSet() {
  // запускаем резолв зависимостей; подтверждение покажется по событию deps_confirm
  api().install_set_with_deps().then(handleOpStart);
}
function onDepsConfirm(d) {
  const order = d.order || [], deps = new Set(d.added_deps || []);
  const lines = order.map((mid) => '• ' + mid + (deps.has(mid) ? trUI('   (зависимость)') : ''));
  if ((d.count || 0) > order.length) lines.push(trUI`… и ещё ${d.count - order.length}`);
  // Не показываем «сборок: N» (для пользователя это ничего не значит): выводим
  // количество модов, когда оно известно (каталожные моды), а целые сборки/паки
  // называем по-человечески — «все моды сборки …».
  const parts = [];
  if (d.count) {
    let s = trUI`Будет установлено модов: <b>${d.count}</b>`;
    if (deps.size) s += trUI` <span style="color:var(--muted)">(из них зависимостей: ${deps.size})</span>`;
    parts.push(s);
  }
  (d.bulk_items || []).forEach((b) => {
    if (b.type === 'camp') {
      const what = b.part === 'base' ? trUI('Базовые файлы игры (движок + фиксы)')
        : b.part === 'mods' ? trUI('Все моды сборки') : trUI('Вся сборка');
      parts.push(`${what}: <b>${esc(campLabel(b.camp))}</b>`);
    } else if (b.type === 'unit') {
      parts.push(b.mod === '_base'
        ? trUI`Базовые файлы игры из пака «<b>${esc(b.name || 'пак')}</b>»`
        : trUI`Весь пак «<b>${esc(b.name || 'пак')}</b>»`);
    } else parts.push(trUI`Архив «<b>${esc(b.name || trUI('архив'))}</b>»`);
  });
  let body = parts.length ? parts.join('<br>') + '.' : '';
  if (lines.length) body += `<div style="margin-top:8px;font-family:var(--mono);font-size:12px;max-height:190px;overflow:auto;color:var(--muted)">${lines.map(esc).join('<br>')}</div>`;
  if (d.missing_deps && d.missing_deps.length)
    body += trUI`<div class="note">⚠ Не найдены в каталоге: ${esc(d.missing_deps.join(', '))}</div>`;
  if (d.conflicts && d.conflicts.length)
    body += trUI`<div class="note">⚠ Конфликты (показаны, не снимаются): ${d.conflicts.map((p) => esc(p[0] + '⟷' + p[1])).join('; ')}</div>`;
  if (!parts.length) body += trUI('<div class="note">Нечего устанавливать.</div>');
  confirmBox(trUI('Установить все'), body,
    () => api().confirm_install_deps(),
    () => api().cancel_deps());
}
function removeSelected() {
  removeRows([...selected].filter((i) => /^p\d+/.test(i)));
}
// Убрать выделенные СТРОКИ. Мод, развёрнутый из добавленной сборки, своей записи профиля
// не имеет (iid = 'p{idx}#{mid}'), и раньше он сводился к номеру записи: диалог обещал
// «1 позиция», а сносил всю сборку со всеми её модами (жалоба тестера). Теперь бэкенд
// разделяет: свои записи удаляются, моды сборки — заносятся в её список исключений.
async function removeRows(iids) {
  if (!iids || !iids.length) return;
  let r;
  try { r = await api().remove_preview(iids); } catch (e) { r = null; }
  if (!r || !r.ok) { toast(trUI('Не удалось разобрать выделение'), 'err'); return; }
  if (!r.record_count && !r.skip_count) { toast(trUI('Эти строки из профиля не убираются'), 'ok'); return; }
  const parts = [];
  if (r.skip_count) {
    const names = (r.skip_names || []).join(', ');
    parts.push(trUI`Будет убрано модов из добавленной сборки: <b>${r.skip_count}</b>`
      + (names ? `<div class="sub" style="margin:4px 0 8px">${esc(names)}${r.skip_count > (r.skip_names || []).length ? ' …' : ''}</div>` : '')
      + trUI`<div class="sub">Сама сборка останется в профиле — эти моды просто не будут ставиться.</div>`);
  }
  (r.records || []).forEach((rec) => {
    parts.push(trUI`Будет убрана запись «<b>${esc(rec.name || trUI('позиция'))}</b>»`
      + (rec.mods_lost
        ? trUI`<div class="note">⚠ Это целая сборка: вместе с ней из списка исчезнет модов — <b>${rec.mods_lost}</b>.</div>`
        : ''));
  });
  confirmBox(trUI('Убрать из профиля?'),
    parts.join('<br>')
    + trUI`<br><span style="color:var(--muted)">Файлы на диске не удаляются — они просто перестают ставиться.</span>`,
    () => api().remove_rows(iids).then((res) => {
      selected.clear(); refreshTree();
      if (res && res.ok && res.skipped) toast(trUI`Убрано модов из сборки: ${res.skipped}`, 'ok');
    }));
}
// «Отменить добавление» из контекстного меню: убрать запись профиля (мод/пак/сборка)
function cancelAdd(pidx) {
  api().remove_pidx([pidx]).then(() => { selected.clear(); refreshTree(); toast(trUI('Добавление отменено'), 'ok'); });
}
// вернуть в набор все моды, убранные из добавленных сборок
function restoreSkips() {
  const n = (TREE && TREE.skipped_count) || 0;
  if (!n) { toast(trUI('Исключённых модов нет'), 'ok'); return; }
  confirmBox(trUI('Вернуть исключённые моды?'),
    trUI`Моды, убранные из добавленных сборок (<b>${n}</b>), снова появятся в списке и будут ставиться.`,
    () => api().restore_camp_skips().then((r) => {
      refreshTree();
      if (r && r.ok) toast(trUI`Возвращено модов: ${r.restored}`, 'ok');
    }));
}
function handleOpStart(r) { if (!r || !r.ok) toast((r && r.error) || trUI('Не удалось запустить'), 'err'); }

async function doClearMods() {
  const info = await api().mods_info();
  if (!info.ok) { toast(info.error, 'err'); return; }
  if (!info.count) {
    toast(info.kept ? trUI('Удалять нечего — остались только базовые моды игры') : trUI('Папка Mods уже пуста'), 'ok');
    return;
  }
  const keptNote = info.kept
    ? trUI`<br><span style="color:var(--ok)">Базовые моды игры (${info.kept} файл.) будут сохранены.</span>` : '';
  // ШАГ 1
  confirmBox(trUI('Очистить папку Mods?'),
    trUI`Будут удалены установленные моды из папки игры:<br>
     <span style="font-family:var(--mono);font-size:12px;color:var(--muted)">${esc(info.path)}</span><br>
     Файлов к удалению: <b>${info.count}</b>.${keptNote}<br><br>
     <span style="color:var(--danger)">Действие необратимо.</span> Сама игра не затрагивается.`,
    () => {
      // ШАГ 2 — кнопка согласия переставлена (okSwap), чтобы исключить случайный двойной клик
      confirmBox(trUI('Точно удалить моды?'),
        trUI`Подтвердите ещё раз: удалить <b>${info.count}</b> файл(ов) модов?<br>
         <span style="color:var(--muted)">Отменить будет нельзя.</span>`,
        () => api().clear_mods().then((r) => {
          if (r && r.ok) {
            toast(trUI`Удалено файлов: ${r.removed}` + (r.kept ? trUI` · сохранено базовых: ${r.kept}` : ''), 'ok');
            refreshTree();
          } else {
            toast((r && r.error) || trUI('Не удалось очистить папку модов'), 'err');
            if (r && r.partial) refreshTree();
          }
        }),
        null,
        { okLabel: trUI`🗑 Да, удалить ${info.count}`, cancelLabel: trUI('Нет, отмена'), okDanger: true, okSwap: true });
    },
    null, { okLabel: trUI('Далее…') });
}

// ───────── версии модов одной сборкой (массовое переключение вариантов) ─────────
// Мод, лежащий в нескольких сборках, переключался только поштучно кнопками в строке
// («бегать по всему списку и везде тыкать redux» — жалоба игрока).
async function openCampVariants() {
  const seen = new Set(), mids = [];
  allNodes().forEach((n) => {
    if (!n.mid || !n.variants || n.variants.length < 2 || seen.has(n.mid)) return;
    seen.add(n.mid); mids.push(n.mid);
  });
  if (!mids.length) { toast(trUI('Модов с версиями из разных сборок не найдено'), 'ok'); return; }
  const list = await loadCampChoices(false);
  if (!list || !list.length) { toast(trUI('Список сборок недоступен'), 'err'); return; }
  let sel = PROF_BASE_CAMP || '';
  confirmBox(trUI('Версии модов — одной сборкой'),
    trUI`<div class="sub" style="margin-bottom:9px">Часть модов раздаётся сразу в нескольких сборках.
      Выберите сборку — у таких модов будет выбрана её версия. Моды, которых в этой сборке нет,
      останутся как есть; выбор Pol/Shu не трогаем — это разные моды, а не версии одного.</div>
     <div class="camp-picks" id="cvCamps">${campPickHTML(list, sel, false)}</div>
     <div class="sub" id="cvCount" style="margin-top:9px">Выберите сборку.</div>`,
    () => applyCampVariants(sel, mids), null, { okLabel: trUI('Переключить') });
  const preview = async (camp) => {
    sel = camp;
    $('confirmBody').querySelectorAll('.camp-pick').forEach((x) =>
      x.classList.toggle('on', x.dataset.camp === camp));
    $('cvCount').textContent = trUI('Считаю…');
    const r = await api().set_variants_camp(camp, mids, true);
    if (!$('cvCount')) return;                    // окно успели закрыть
    if (!r || !r.ok) { $('cvCount').textContent = (r && r.error) || trUI('Не удалось посчитать'); return; }
    const sk = r.skipped || {};
    // почему переключилось «не всё» — раньше пропуски были молчаливыми (отзыв тестера)
    const why = [];
    if (sk.variant) why.push(trUI`у ${sk.variant} версия этой сборки — под другим вариантом (Pol/Shu), это разные моды: выберите вручную кнопкой в строке`);
    if (sk.no_version) why.push(trUI`${sk.no_version} в этой сборке нет — останутся как есть`);
    if (sk.already) why.push(trUI`${sk.already} уже этой сборки`);
    $('cvCount').innerHTML =
      (r.count ? trUI`Будет переключено модов: <b>${r.count}</b>. Их файлы придётся перекачать при установке.`
        : trUI('Переключать нечего — все такие моды уже этой сборки.'))
      + (why.length ? trUI`<div class="sub" style="margin-top:6px">Не тронуто: ${esc(why.join('; '))}.</div>` : '');
  };
  $('confirmBody').querySelectorAll('.camp-pick').forEach((b) => b.onclick = () => preview(b.dataset.camp));
  if (sel) preview(sel);
}
async function applyCampVariants(camp, mids) {
  if (!camp) { toast(trUI('Выберите сборку'), 'err'); return; }
  const r = await api().set_variants_camp(camp, mids, false);
  if (!r || !r.ok) { toast((r && r.error) || trUI('Не удалось'), 'err'); return; }
  if (!r.count) { toast(trUI('Все такие моды уже этой сборки'), 'ok'); return; }
  refreshTree();
  toast(trUI`Переключено модов: ${r.count}`
    + (r.redownload ? trUI` · перекачать при установке: ${r.redownload}` : ''), 'ok');
}

// ───────── совместимость ─────────
async function checkCompat() {
  $('compatBody').innerHTML = trUI('<div class="sub">Проверяю…</div>');
  show('compatOverlay');
  let r;
  try { r = await api().check_compat(); }
  catch (e) { $('compatBody').innerHTML = trUI('<div class="sub">Ошибка проверки.</div>'); return; }
  const items = (r && r.items) || [];
  const ic = { ok: '✓', warn: '⚠', info: 'ⓘ' };
  $('compatBody').innerHTML = items.map((it) =>
    `<div class="compat-row ${it.level}"><span class="ci">${ic[it.level] || '•'}</span>
       <span>${esc(it.text)}</span></div>`).join('');
  const warns = items.filter((it) => it.level === 'warn').length;
  toast(warns ? trUI`Замечаний: ${warns}` : trUI('Проблем не найдено ✓'), warns ? 'err' : 'ok');
}

// ───────── ModCFG ─────────
function modcfgWrite() {
  confirmBox(trUI('Записать профиль в игру?'),
    trUI`В игре будут подключены ровно те моды, что отмечены «в профиле».<br>
     Текущее подключение в игре будет перезаписано. Продолжить?`,
    () => api().profile_to_modcfg().then((r) => {
      if (!r.ok) { toast(r.error, 'err'); return; }
      let m = trUI`Подключено в игре: ${r.count}`;
      if (r.missing && r.missing.length) m += trUI` (но ${r.missing.length} нет на диске)`;
      toast(m, r.missing && r.missing.length ? 'err' : 'ok');
      refreshTree();
    }));
}
function disableAllMods() {
  confirmBox(trUI('Отключить все моды в профиле?'),
    trUI`Снимутся <b>все</b> галочки «в профиле».<br>
     <span style="color:var(--muted)">Подключение в самой игре и файлы на диске не меняются.
     Чтобы применить к игре — нажмите «⟸ Записать профиль в игру».</span>`,
    () => api().disable_all_mods().then((r) => {
      if (!r || !r.ok) { toast((r && r.error) || trUI('Не удалось'), 'err'); return; }
      toast(trUI('Все моды отключены в профиле'), 'ok');
      refreshTree();
    }), null, { okLabel: trUI('Отключить все'), okDanger: true });
}

// ───────── журнал: контекстное меню / копирование / сохранение ─────────
function logText() {
  // копируем/сохраняем ровно то, что видно: подробные строки — только при включённом
  // «Подробном логе» (иначе они скрыты и в файл попадать не должны)
  const showV = $('logBox').classList.contains('show-verbose');
  return [...$('logBox').children]
    .filter((el) => showV || !el.classList.contains('l-v'))
    .map((el) => el.textContent).join('\n');
}
function selectLog() {
  const box = $('logBox');
  const sel = window.getSelection();
  const range = document.createRange();
  range.selectNodeContents(box);
  sel.removeAllRanges();
  sel.addRange(range);
}
function copyLog() {
  const sel = String(window.getSelection() || '');
  const text = sel.trim() ? sel : logText();
  const done = () => toast(trUI('Скопировано в буфер обмена'), 'ok');
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done, () => fallbackCopy(text, done));
  } else { fallbackCopy(text, done); }
}
function fallbackCopy(text, done) {
  const ta = document.createElement('textarea');
  ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.appendChild(ta); ta.select();
  try { document.execCommand('copy'); done(); } catch (e) { toast(trUI('Не удалось скопировать'), 'err'); }
  document.body.removeChild(ta);
}
async function saveLog() {
  const text = logText();
  if (!text.trim()) { toast(trUI('Журнал пуст'), 'err'); return; }
  const r = await api().save_log(text);
  if (r && r.ok) toast(trUI('Журнал сохранён'), 'ok');
  else if (r && r.cancelled) { /* пользователь отменил */ }
  else toast((r && r.error) || trUI('Не удалось сохранить'), 'err');
}
function openLogCtxMenu(e) {
  hideCtxMenu();
  const menu = $('logCtxMenu');
  menu.classList.remove('hidden');
  const w = menu.offsetWidth || 200, h = menu.offsetHeight || 120;
  menu.style.left = Math.min(e.clientX, window.innerWidth - w - 6) + 'px';
  menu.style.top = Math.min(e.clientY, window.innerHeight - h - 6) + 'px';
  const first = menu.querySelector('button');
  if (first) setTimeout(() => { try { first.focus(); } catch (err) {} }, 20);
}
function hideLogCtxMenu() { $('logCtxMenu').classList.add('hidden'); }

// ───────── рельс / вкладки / меню «Ещё» / переполнение тулбара ─────────
function toggleRail() {
  const collapsed = !$('filterRail').classList.contains('collapsed');
  applyRailVisibility(collapsed);
  try { api().set_rail_collapsed(collapsed); } catch (e) {}
  if (collapsed) hideFilter();
  reflowToolbar();
}
function applyRailVisibility(collapsed) {
  $('filterRail').classList.toggle('collapsed', collapsed);
  $('railToggle').classList.toggle('active', !collapsed);
  $('railToggle').setAttribute('aria-expanded', String(!collapsed));
}
function applyInterfaceMode() {
  const classic = STATE.interface_mode === 'classic';
  document.documentElement.dataset.interface = classic ? 'classic' : 'remaster';
  const button = $('interfaceBtn');
  button.textContent = classic ? trUI('Вернуть ремастер') : trUI('Классический интерфейс');
}
async function changeInterfaceMode() {
  const button = $('interfaceBtn');
  if (button.getAttribute('aria-disabled') === 'true') return;
  const mode = STATE.interface_mode === 'classic' ? 'remaster' : 'classic';
  button.setAttribute('aria-disabled', 'true');
  try {
    if (!(await api().set_interface_mode(mode))) throw new Error('Interface setting was not saved');
    STATE.interface_mode = mode;
    applyInterfaceMode();
    applyView();
  } catch (error) {
    toast(trUI('Не удалось сохранить выбор интерфейса.'), 'err');
  } finally {
    button.removeAttribute('aria-disabled');
  }
}
function sidePreference() { return STATE.simple_view ? 'simple_side_collapsed' : 'side_collapsed'; }
function sideCollapsed() { return STATE[sidePreference()] ?? !!STATE.simple_view; }
function applyLayout() {
  const simple = !!STATE.simple_view;
  const closed = sideCollapsed();
  document.body.classList.toggle('simple-view', simple);
  $('simpleViewBtn').setAttribute('aria-pressed', String(simple));
  $('simpleViewLabel').textContent = simple ? trUI('Полный вид') : trUI('Упрощённый вид');
  $('simpleViewBtn').title = $('simpleViewLabel').textContent;
  $('gameSidePanel').hidden = closed;
  const side = $('sideToggle');
  side.classList.toggle('active', !closed);
  side.setAttribute('aria-expanded', String(!closed));
  side.title = closed ? trUI('Открыть панель «Игра / Журнал»') : trUI('Свернуть панель «Игра / Журнал»');
  side.setAttribute('aria-label', side.title);
}
async function changeLayout(changeView) {
  const simple = !!STATE.simple_view;
  const preference = changeView ? 'simple_view' : sidePreference();
  const value = changeView ? !simple : !sideCollapsed();
  const toggle = $('simpleViewBtn');
  const side = $('sideToggle');
  toggle.disabled = side.disabled = true;
  try {
    const saved = changeView ? await api().set_simple_view(value) : await api().set_side_collapsed(value, simple);
    if (!saved) throw new Error('Layout preference was not saved');
    STATE[preference] = value;
    applyLayout();
    if (changeView) {
      hideFilter();
      hideMoreMenu();
      if (TREE) renderTree();
    }
    reflowToolbar();
  } catch (e) {
    toast(changeView ? trUI('Не удалось сохранить вид интерфейса.') : trUI('Не удалось сохранить положение панели.'), 'err');
  } finally { toggle.disabled = side.disabled = false; }
}
function setSideTab(name) {
  document.querySelectorAll('.side-tab').forEach((tab) => {
    const active = tab.dataset.tab === name;
    tab.classList.toggle('on', active);
    tab.setAttribute('aria-pressed', String(active));
  });
  $('paneGame').classList.toggle('hidden', name !== 'game');
  $('paneLog').classList.toggle('hidden', name !== 'log');
  if (name === 'log') $('logBox').scrollTop = $('logBox').scrollHeight;
}
function setPopupOpen(menu, control, open) {
  $(menu).classList.toggle('hidden', !open);
  $(control).setAttribute('aria-expanded', String(open));
}
function hideMoreMenu() { setPopupOpen('moreMenu', 'moreBtn', false); }
function hideFilter() { setPopupOpen('filterPop', 'filterBtn', false); }
// В узком окне «Совместимость» доступна из «Ещё», а основные кнопки могут переноситься.
function reflowToolbar() {
  const tb = $('actionsToolbar');
  tb.classList.remove('narrow');
  tb.classList.toggle('narrow', tb.scrollWidth > tb.clientWidth + 1);
}

// ───────── запуск/папка ─────────
function updateGameLaunchButton() {
  const button = $('launchBtn');
  const status = $('gameCardStatus');
  const label = launchingGame ? trUI('Запускается…') : gameRunning ? trUI('Запущено') : trUI('Играть');
  if (button.textContent !== label) button.textContent = label;
  button.title = gameRunning ? trUI('Игра запущена') : trUI('Запустить Space Rangers HD');
  button.disabled = busy || launchingGame || gameRunning || !observedGamePath;
  button.classList.toggle('running', gameRunning);
  button.dataset.icon = gameRunning ? 'check' : 'play';
  const statusLabel = gameRunning || launchingGame ? label
    : observedGamePath ? trUI('Папка игры выбрана') : trUI('Папка игры не выбрана');
  if (status.textContent !== statusLabel) status.textContent = statusLabel;
  status.classList.toggle('running', gameRunning);
  status.classList.toggle('unset', !observedGamePath);
}
async function refreshGameStatus() {
  if (pollingGame || launchingGame || !observedGamePath) return;
  pollingGame = true;
  const version = gameStatusVersion;
  try {
    const status = await api().get_game_status();
    if (version === gameStatusVersion && typeof status?.running === 'boolean') {
      gameRunning = status.running;
      updateGameLaunchButton();
    }
  } catch (e) {
    // Сохраняем последнее известное состояние и повторяем проверку по таймеру.
  } finally { pollingGame = false; }
}
async function launchGame() {
  if ($('launchBtn').disabled) return;
  const version = ++gameStatusVersion;
  launchingGame = true;
  updateGameLaunchButton();
  try {
    const result = await api().launch_game();
    if (!result?.ok) toast(result?.error || trUI('Не удалось запустить игру.'), 'err');
    else if (version === gameStatusVersion) gameRunning = result.running === true;
  } catch (e) {
    toast(trUI('Не удалось запустить игру.'), 'err');
  } finally {
    launchingGame = false;
    updateGameLaunchButton();
    refreshGameStatus();
  }
}
async function browseGame() {
  if (busy) {
    toast(trUI('Идёт операция — папку игры можно сменить после её окончания.'), 'err');
    return;
  }
  const p = await api().browse_game();
  if (p) { STATE.game_path = p; applyState(); refreshTree(); toast(trUI('Папка игры выбрана'), 'ok'); }
}

// ───────── профили/настройки ─────────
async function switchProfile(name) {
  const res = await api().switch_profile(name);
  if (!res || res.ok === false || res.busy) {
    toast((res && res.error) || trUI('Идёт операция — профиль можно сменить после её окончания.'), 'err');
    return;
  }
  STATE = res;
  if ((STATE.current_profile || '').toLowerCase() !== String(name || '').toLowerCase()) {
    applyState();
    return;
  }
  applyState(); selected.clear(); activeIid = null; relMid = null; renderRelList(null); refreshTree();
}
const PRESET_CAMPS = ['universe', 'redux', 'original'];   // вшитые пресеты «всё одной метки»
let CAMPCHOICES = null;        // кэш get_camp_choices (сборки для быстрого старта)
let QUICK_SEL = '';            // выбранная сборка во вкладке «Быстрый старт»
let PROF_BASE_CAMP = null;     // сборка, движок которой уже в профиле (или null)

// Список сборок для быстрого старта. force=true — перезапросить (in_profile меняется
// после добавления). Ошибку не глотаем молча: вызывающий покажет её в своём месте.
async function loadCampChoices(force) {
  if (CAMPCHOICES && !force) return CAMPCHOICES;
  let r; try { r = await api().get_camp_choices(); } catch (e) { r = null; }
  if (!r || !r.ok) return null;
  CAMPCHOICES = r.camps || [];
  PROF_BASE_CAMP = r.base_camp || null;
  return CAMPCHOICES;
}
// Одна кнопка сборки. sel — какую подсветить, disableDone — гасить уже набранные.
function campPickHTML(list, sel, disableDone) {
  return list.map((c) => {
    const done = disableDone && c.in_profile;
    const cnt = (c.mods === null || c.mods === undefined) ? '' : `${c.mods} ${plural(c.mods, trUI('мод'), trUI('мода'), trUI('модов'))}`;
    const meta = done ? trUI('уже в профиле') : cnt;
    return `<button class="camp-pick${c.camp === sel ? ' on' : ''}" data-camp="${esc(c.camp)}"${done ? ' disabled' : ''}
      title="${esc(uiMessage(c.title))}${cnt ? ' — ' + cnt : ''}">
      <span class="lbl lbl-${esc(c.camp)}">${esc(CAMP_BADGE[c.camp] || c.camp.toUpperCase())}</span>
      <span class="cp-name">${esc(uiMessage(c.title))}</span>
      ${meta ? `<span class="cp-meta">${esc(meta)}</span>` : ''}</button>`;
  }).join('');
}
function plural(n, one, few, many) {
  const a = Math.abs(n) % 100, b = a % 10;
  if (a > 10 && a < 20) return many;
  if (b > 1 && b < 5) return few;
  return b === 1 ? one : many;
}
function openProfiles() {
  $('newProfName').value = '';
  renderProfList();
  renderPresets();
  show('profileOverlay');
}
function renderPresets() {
  $('presetRow').innerHTML = PRESET_CAMPS.map((c) =>
    trUI`<button class="pbtn" data-camp="${esc(c)}" title="Добавить все моды сборки «${esc(campLabel(c))}» в профиль">
       <span class="lbl lbl-${esc(c)}">${esc(CAMP_BADGE[c] || c.toUpperCase())}</span> Всё «${esc(campLabel(c))}»
     </button>`).join('');
  $('presetRow').querySelectorAll('.pbtn').forEach((b) => b.onclick = () => addPreset(b.dataset.camp));
}
// Сборка целиком = две явные записи: движок сборки и её моды (раньше была одна мутная
// запись «вся сборка»). Если движок уже занят другой сборкой — бэк откажет.
// withBase=false → только моды (движок игрок оставляет свой).
// Возвращает {ok, dup} — вызывающий сам решает, что сказать и что перерисовать.
async function addWholeCamp(camp, withBase) {
  let rb = { ok: true, dup: true };
  if (withBase !== false) {
    rb = await api().add_mod({ mode: 'src', camp, pack: null, part: 'base' });
    if (!rb || (!rb.ok && !rb.dup)) return { ok: false, error: (rb && rb.error) || trUI('Не удалось') };
  }
  const rm = await api().add_mod({ mode: 'src', camp, pack: null, part: 'mods' });
  if (!rm || (!rm.ok && !rm.dup)) return { ok: false, error: (rm && rm.error) || trUI('Не удалось') };
  CAMPCHOICES = null;                       // набор изменился → пересчитать «уже в профиле»
  return { ok: true, dup: !!(rb.dup && rm.dup) };
}
// экран пустого профиля: подставить сборки, клик = добавить целиком и перерисовать
async function fillQuickStart() {
  const box = $('qsCamps');
  if (!box) return;
  const list = await loadCampChoices(true);
  if (!$('qsCamps')) return;                 // дерево успели перерисовать
  if (!list || !list.length) {
    $('qsCamps').innerHTML = trUI('<div class="sub">Список сборок недоступен — проверьте подключение и нажмите «➕ Добавить мод».</div>');
    return;
  }
  $('qsCamps').innerHTML = campPickHTML(list, '', false);
  $('qsCamps').querySelectorAll('.camp-pick').forEach((b) => b.onclick = async () => {
    if (busy) return;
    b.disabled = true;
    const ok = await addPreset(b.dataset.camp, true);
    if (!ok) b.disabled = false;
  });
}
async function addPreset(camp, withBase) {
  const r = await addWholeCamp(camp, withBase);
  if (!r.ok) { toast(r.error, 'err'); return false; }
  if (r.dup) { toast(trUI`«${campLabel(camp)}» уже в профиле`, 'ok'); return true; }
  refreshTree();
  toast(trUI`Добавлено «всё ${campLabel(camp)}» — нажмите «Установить моды»`, 'ok');
  return true;
}

// ───────── проверка обновлений: порядок сборок ─────────
let pendingAfterDetect = false;
let checkingRequest = false;
let ORDER_EDIT = [];              // редактируемый порядок в диалоге (incl. база на [0])
let ORDER_ALL = [];

async function startCheckUpdates(afterDetect = false) {
  if (busy || checkingRequest) return;
  checkingRequest = true;
  updateActionButtons();
  try {
    const st = await api().get_update_order();
    if (!st?.ok) { toast(st?.error || trUI('Не удалось получить состояние'), 'err'); return; }
    if (!st.base && !st.has_mercs) {
      if (afterDetect) {
        toast(trUI('Выберите базовую сборку в полном виде и повторите проверку.'), 'warn');
        return;
      }
      confirmBox(trUI('Базовая сборка не выбрана'),
        trUI('Для проверки обновлений нужно знать базовую сборку.<br>Определить её автоматически по файлам в папке Mods?'),
        detectBaseForUpdate,
        null, { okLabel: trUI('Определить автоматически'), cancelLabel: trUI('Отмена') });
    } else if (st.base && st.needs_order) {
      openOrderDialog(st, runUpdateCheck);
    } else {
      await runUpdateCheck();
    }
  } catch (e) {
    toast(trUI('Не удалось начать проверку обновлений.'), 'err');
  } finally {
    checkingRequest = false;
    updateActionButtons();
  }
}

async function detectBaseForUpdate() {
  pendingAfterDetect = true;
  try {
    const result = await api().autodetect_base();
    if (result?.ok) return;
    toast(result?.error || trUI('Не удалось начать проверку обновлений.'), 'err');
  } catch (e) {
    toast(trUI('Не удалось начать проверку обновлений.'), 'err');
  }
  pendingAfterDetect = false;
}

async function runUpdateCheck(extra) {
  if (busy) return;
  try {
    const result = await api().refresh_remote(Array.isArray(extra) ? extra : null);
    if (!result?.ok) toast(result?.error || trUI('Не удалось начать проверку обновлений.'), 'err');
  } catch (e) {
    toast(trUI('Не удалось начать проверку обновлений.'), 'err');
  }
}

function openOrderDialog(st, onConfirm) {
  ORDER_EDIT = (st.order || []).slice();
  ORDER_ALL = (st.all_camps || []).slice();
  confirmBox(trUI('Порядок проверки обновлений'),
    `<p class="ord-help">${trUI('Сначала проверьте версии. Найденные обновления можно будет применить кнопкой «Обновить моды».')}</p>
     <p class="ord-help">${trUI('Для каждого мода лаунчер берёт первую сборку из списка, в которой этот мод есть. Добавьте сборку, если у вас есть моды из неё.')}</p>
     <div id="ordList" class="ord-list"></div>
     <div class="ord-add"><select id="ordAdd" aria-label="${trUI('Дополнительная сборка')}"></select><button class="mini" id="ordAddBtn">${trUI('➕ Добавить сборку')}</button></div>`,
    () => onConfirm(ORDER_EDIT.slice(1)),
    null, { okLabel: trUI('Проверить версии'), cancelLabel: trUI('Отмена') });
  const addBtn = $('ordAddBtn');
  if (addBtn) addBtn.onclick = () => {
    const v = $('ordAdd').value;
    if (v && !ORDER_EDIT.includes(v)) { ORDER_EDIT.push(v); renderOrderEditor(); }
  };
  renderOrderEditor();
}

function renderOrderEditor() {
  const list = $('ordList'); if (!list) return;
  list.innerHTML = ORDER_EDIT.map((c, i) => `
    <div class="ord-row">
      <span class="ord-num">${i + 1}</span>
      <span class="lbl lbl-${c}">${esc(CAMP_BADGE[c] || c.toUpperCase())}</span>
      <span class="ord-name">${esc(campLabel(c))}${i === 0 ? trUI(' — базовый') : ''}</span>
      <span class="spacer"></span>
      ${i > 1 ? trUI`<button class="mini" data-up="${i}" title="Выше">▲</button>` : ''}
      ${i >= 1 && i < ORDER_EDIT.length - 1 ? trUI`<button class="mini" data-down="${i}" title="Ниже">▼</button>` : ''}
      ${i >= 1 ? trUI`<button class="mini danger" data-del="${i}" title="Убрать">✖</button>` : ''}
    </div>`).join('');
  const rem = ORDER_ALL.filter((c) => !ORDER_EDIT.includes(c));
  const sel = $('ordAdd'), addBtn = $('ordAddBtn');
  if (sel) sel.innerHTML = rem.map((c) => `<option value="${c}">${esc(campLabel(c))}</option>`).join('');
  if (addBtn) addBtn.disabled = !rem.length;
  list.querySelectorAll('[data-del]').forEach((b) => b.onclick = () => { ORDER_EDIT.splice(+b.dataset.del, 1); renderOrderEditor(); });
  list.querySelectorAll('[data-up]').forEach((b) => b.onclick = () => { const i = +b.dataset.up; [ORDER_EDIT[i - 1], ORDER_EDIT[i]] = [ORDER_EDIT[i], ORDER_EDIT[i - 1]]; renderOrderEditor(); });
  list.querySelectorAll('[data-down]').forEach((b) => b.onclick = () => { const i = +b.dataset.down; [ORDER_EDIT[i + 1], ORDER_EDIT[i]] = [ORDER_EDIT[i], ORDER_EDIT[i + 1]]; renderOrderEditor(); });
}

function renderProfList() {
  const box = $('profList');
  const profs = STATE.profiles || [];
  box.innerHTML = profs.map((p) => {
    const cur = (p || '').toLowerCase() === (STATE.current_profile || '').toLowerCase();
    const del = ((p || '').toLowerCase() === 'default')
      ? '<span style="width:26px"></span>'
      : trUI`<button class="btn ghost danger prof-del" data-prof="${esc(p)}" title="Удалить профиль">✕</button>`;
    return `<div class="prof-row${cur ? ' cur' : ''}" data-prof="${esc(p)}">
      <span class="prof-mark">${cur ? '●' : '○'}</span>
      <span class="prof-name">${esc(p)}</span>${del}</div>`;
  }).join('');
  box.querySelectorAll('.prof-row').forEach((el) => el.onclick = (e) => {
    if (e.target.closest('.prof-del')) return;          // клик по ✕ не переключает
    const name = el.dataset.prof;
    if ((name || '').toLowerCase() !== (STATE.current_profile || '').toLowerCase()) pickProfile(name);
  });
  box.querySelectorAll('.prof-del').forEach((b) => b.onclick = (e) => {
    e.stopPropagation(); deleteProfileByName(b.dataset.prof);
  });
}
async function pickProfile(name) {
  const res = await api().switch_profile(name);
  if (!res || res.ok === false || res.busy) {
    toast((res && res.error) || trUI('Идёт операция — профиль можно сменить после её окончания.'), 'err');
    return;
  }
  STATE = res;
  if ((STATE.current_profile || '').toLowerCase() !== String(name || '').toLowerCase()) {
    applyState();
    renderProfList();
    return;
  }
  applyState(); selected.clear(); activeIid = null; relMid = null; renderRelList(null); refreshTree();
  renderProfList();                                     // окно остаётся открытым
  toast(trUI`Профиль: ${STATE.current_profile}`, 'ok');
}
async function createProfile() {
  const name = $('newProfName').value.trim(); if (!name) return;
  const r = await api().new_profile(name);
  if (!r.ok) { toast(r.error, 'err'); return; }
  STATE = r.state; applyState(); selected.clear(); activeIid = null; relMid = null; renderRelList(null); refreshTree();
  $('newProfName').value = '';
  renderProfList();                                     // НЕ закрываем — остаёмся в списке
  toast(trUI('Профиль создан'), 'ok');
}
function deleteProfileByName(name) {
  confirmBox(trUI('Удалить профиль?'),
    trUI`Удалить профиль «<b>${esc(name)}</b>»? Действие необратимо.<br>
     <span style="color:var(--muted)">Файлы модов на диске не трогаются — удаляется только набор.</span>`,
    async () => {
      const r = await api().delete_profile(name);
      if (!r.ok) { toast(r.error, 'err'); return; }
      STATE = r.state; applyState(); selected.clear(); activeIid = null; relMid = null; renderRelList(null); refreshTree();
      renderProfList(); toast(trUI('Профиль удалена'), 'ok');
    });
}
let FORKS = [];   // [{repo, token?, has_token}] — редактируемая копия списка форков
function renderForks() {
  const box = $('forkList');
  if (!FORKS.length) { box.innerHTML = trUI('<div class="sub" style="opacity:.7">Форки не добавлены.</div>'); return; }
  box.innerHTML = FORKS.map((f, i) => trUI`
    <div class="fork-row" style="display:flex;align-items:center;gap:6px;margin:4px 0">
      <span style="opacity:.6;width:18px;text-align:right">${i + 1}.</span>
      <span style="flex:1;font-family:monospace">${esc(f.repo)}${f.has_token ? ' 🔒' : ''}</span>
      <button class="btn ghost" data-fk="up" data-i="${i}" title="Выше (приоритетнее)" ${i === 0 ? 'disabled' : ''}>↑</button>
      <button class="btn ghost" data-fk="down" data-i="${i}" title="Ниже" ${i === FORKS.length - 1 ? 'disabled' : ''}>↓</button>
      <button class="btn ghost danger" data-fk="del" data-i="${i}" title="Удалить">✕</button>
    </div>`).join('');
  box.querySelectorAll('button[data-fk]').forEach((b) => b.onclick = () => {
    const i = +b.dataset.i, act = b.dataset.fk;
    if (act === 'del') FORKS.splice(i, 1);
    else if (act === 'up' && i > 0) { [FORKS[i - 1], FORKS[i]] = [FORKS[i], FORKS[i - 1]]; }
    else if (act === 'down' && i < FORKS.length - 1) { [FORKS[i + 1], FORKS[i]] = [FORKS[i], FORKS[i + 1]]; }
    renderForks();
  });
}
function addFork() {
  const repo = $('forkRepo').value.trim();
  if (!repo) { toast(trUI('Укажите owner/repo дополнительного репозитория'), 'err'); return; }
  if (FORKS.some((f) => f.repo === repo)) { toast(trUI('Такой репозиторий уже в списке'), 'err'); return; }
  const token = $('forkToken').value.trim();
  FORKS.push({ repo, token, has_token: !!token });
  $('forkRepo').value = ''; $('forkToken').value = '';
  renderForks();
}
function openSettings() {
  $('setLanguage').value = STATE.language || 'ru';
  $('setGamePath').value = STATE.game_path || '';
  $('setBase').value = (TREE && TREE.base_manual) || '';
  $('setRepo').value = STATE.repo || '';
  $('setToken').value = '';
  $('forkRepo').value = ''; $('forkToken').value = '';
  $('setUpdateStatus').innerHTML = trUI`Текущая: v${esc(STATE.version || '?')}`;
  $('setAlwaysPlan').checked = !!STATE.always_show_plan;
  $('setFreezeHidden').checked = !!STATE.freeze_hidden;
  FORKS = (STATE.forks || []).map((f) => ({ repo: f.repo, has_token: f.has_token, token: '' }));
  renderForks();
  loadSetOrder();
  show('settingsOverlay');
}

// редактор «Порядок проверки обновлений» в Настройках (сохраняется сразу)
let SET_ORDER = [];
async function loadSetOrder() {
  const st = await api().get_update_order();
  if (!st || !st.ok) return;
  SET_ORDER = (st.order || []).slice();
  ORDER_ALL = (st.all_camps || []).slice();
  renderSetOrder();
}
function renderSetOrder() {
  const list = $('setOrdList'); if (!list) return;
  if (!SET_ORDER.length) {
    list.innerHTML = trUI`<div class="ord-empty">Сначала выберите базовую сборку выше.</div>`;
    if ($('setOrdAdd')) $('setOrdAdd').innerHTML = '';
    if ($('setOrdAddBtn')) $('setOrdAddBtn').disabled = true;
    return;
  }
  list.innerHTML = SET_ORDER.map((c, i) => `
    <div class="ord-row">
      <span class="ord-num">${i + 1}</span>
      <span class="lbl lbl-${c}">${esc(CAMP_BADGE[c] || c.toUpperCase())}</span>
      <span class="ord-name">${esc(campLabel(c))}${i === 0 ? trUI(' — базовый') : ''}</span>
      <span class="spacer"></span>
      ${i > 1 ? trUI`<button class="mini" data-up="${i}" title="Выше">▲</button>` : ''}
      ${i >= 1 && i < SET_ORDER.length - 1 ? trUI`<button class="mini" data-down="${i}" title="Ниже">▼</button>` : ''}
      ${i >= 1 ? trUI`<button class="mini danger" data-del="${i}" title="Убрать">✖</button>` : ''}
    </div>`).join('');
  const rem = ORDER_ALL.filter((c) => !SET_ORDER.includes(c));
  const sel = $('setOrdAdd'), addBtn = $('setOrdAddBtn');
  if (sel) sel.innerHTML = rem.map((c) => `<option value="${c}">${esc(campLabel(c))}</option>`).join('');
  if (addBtn) addBtn.disabled = !rem.length;
  const persist = () => { api().set_update_extra(SET_ORDER.slice(1)); renderSetOrder(); };
  list.querySelectorAll('[data-del]').forEach((b) => b.onclick = () => { SET_ORDER.splice(+b.dataset.del, 1); persist(); });
  list.querySelectorAll('[data-up]').forEach((b) => b.onclick = () => { const i = +b.dataset.up; [SET_ORDER[i - 1], SET_ORDER[i]] = [SET_ORDER[i], SET_ORDER[i - 1]]; persist(); });
  list.querySelectorAll('[data-down]').forEach((b) => b.onclick = () => { const i = +b.dataset.down; [SET_ORDER[i + 1], SET_ORDER[i]] = [SET_ORDER[i], SET_ORDER[i + 1]]; persist(); });
}
// запустить обновление лаунчера: авто-скачивание+замена (.exe) или откат на страницу релиза
async function startSelfUpdate(info) {
  let r;
  try { r = await api().download_self_update(); } catch (e) { r = null; }
  if (r && r.ok) {
    // прогресс идёт через op_begin/progress/op_end; по готовности прилетит self_update_applying
    appendLog(trUI`Скачиваю новую версию лаунчера v${info.version}…`, 'acc');
    return;
  }
  // не .exe-сборка или занято/ошибка → откат на ручное скачивание страницы релиза
  if (r && r.error && r.error !== 'dev') { toast(r.error, 'warn'); return; }
  if (info.url) { api().open_url(info.url); toast(trUI('Открыл страницу релиза для ручного скачивания'), 'ok'); }
}

// ручная проверка обновления лаунчера (кнопка в Настройках)
async function manualCheckUpdate() {
  const st = $('setUpdateStatus');
  st.innerHTML = trUI('Проверяю…');
  let r;
  try { r = await api().check_self_update(); } catch (e) { r = null; }
  if (!r || !r.ok) { st.innerHTML = trUI`<span style="color:var(--warn)">Не удалось проверить${r && r.error ? ': ' + esc(r.error) : ''}</span>`; return; }
  if (r.update) {
    const label = r.can_auto ? trUI('Обновить сейчас') : trUI('Скачать');
    st.innerHTML = trUI`<span style="color:var(--accent)">Доступна v${esc(r.version)}</span> (у вас v${esc(r.current)}). `
      + `<a href="#" id="setUpdDl">${label}</a>`;
    const dl = $('setUpdDl');
    if (dl) dl.onclick = (e) => { e.preventDefault(); startSelfUpdate(r); };
    // подсветим бейдж версии в подвале
    $('verBadge').textContent = trUI`⬆ доступна v${r.version}`; $('verBadge').classList.add('upd');
    $('verBadge').onclick = () => startSelfUpdate(r);
  } else {
    st.innerHTML = trUI`<span style="color:var(--ok)">У вас последняя версия (v${esc(r.current)}).</span>`;
  }
}
async function saveSettings() {
  const token = $('setToken').value;
  // папку игры, репозиторий, токен, базу и форки сохраняем одним вызовом:
  // при busy=True или ошибке записи отказ сохраняет прежние источники и путь без частичных изменений
  const forks = FORKS.map((f) => ({ repo: f.repo, token: f.token || '' }));
  let res;
  try {
    res = await api().save_settings($('setGamePath').value, $('setRepo').value,
      token === '' ? null : token, $('setBase').value, forks);
  } catch (e) {
    toast((e && e.message) || trUI('Не удалось сохранить настройки'), 'err');
    return;
  }
  if (!res || res.ok === false || res.busy) {
    toast((res && res.error) || trUI('Не удалось сохранить настройки'), 'err');
    return;
  }
  STATE = res;
  applyState(); refreshTree(); hide('settingsOverlay'); toast(trUI('Настройки сохранены'), 'ok');
}
async function setViewMode(mode) {
  document.querySelectorAll('#viewSeg button').forEach((b) => b.classList.toggle('on', b.dataset.mode === mode));
  STATE.tree_mode = mode; updateColHeader();
  await api().set_tree_mode(mode);
  refreshTree();
}
async function setNameMode(mode) {
  document.querySelectorAll('#nameSeg button').forEach((b) => b.classList.toggle('on', b.dataset.nmode === mode));
  STATE.name_mode = mode;
  await api().set_name_mode(mode);
  renderTree();                         // имя уже есть в узлах — перерисовки достаточно
}

// ───────── добавление мода ─────────
async function openAdd(options = {}) {
  const remembered = STATE.add_selection || {};
  ALLMODS = [];                         // profile membership changes after each addition
  SELECTED_SEARCH = null;
  addCatalogMessage = '';
  $('addSearchInp').value = '';
  $('addStatus').textContent = trUI('Загрузка списка паков…');
  $('addCamp').innerHTML = trUI('<option value="">— выберите сборку —</option>');
  $('addPack').innerHTML = ''; $('addPack').disabled = true;
  $('addMod').innerHTML = ''; $('addMod').disabled = true;
  $('addUrl').value = '';
  // пустой профиль → сразу «Быстрый старт» (человеку нужна сборка целиком, а не поиск
  // по названию); профиль уже собран → как раньше, поиск по названию
  setAddMode(options.mode || remembered.mode || ((TREE && (TREE.camps || []).length) ? 'search' : 'quick'));
  show('addOverlay');
  const r = await api().get_camp_packs();
  if (!r.ok) { $('addStatus').textContent = trUI('Ошибка: ') + r.error; return; }
  CAMPPACKS = r.camps || {};
  Object.keys(CAMPPACKS).sort().forEach((c) => {
    const o = document.createElement('option'); o.value = c; o.textContent = campLabel(c); $('addCamp').appendChild(o);
  });
  $('addStatus').textContent = trUI`Сборок: ${Object.keys(CAMPPACKS).length}`;
  if (remembered.camp && CAMPPACKS[remembered.camp]) {
    $('addCamp').value = remembered.camp;
    onAddCamp();
    if ([...$('addPack').options].some(o => o.value === remembered.pack)) {
      $('addPack').value = remembered.pack;
      await onAddPack();
      if ([...$('addMod').options].some(o => o.value === remembered.mod)) {
        $('addMod').value = remembered.mod;
        onAddModSel();
      }
    }
  }
}
function setAddMode(mode) {
  document.querySelectorAll('#addModeSeg button').forEach((b) => {
    const active = b.dataset.amode === mode;
    b.classList.toggle('on', active);
    b.setAttribute('aria-pressed', String(active));
  });
  $('addQuick').style.display = mode === 'quick' ? 'block' : 'none';
  $('addSearch').style.display = mode === 'search' ? 'block' : 'none';
  $('addSrc').style.display = mode === 'src' ? 'block' : 'none';
  $('addFork').style.display = mode === 'fork' ? 'block' : 'none';
  $('addOverlay').dataset.mode = mode;
  updateAddButton();
  if (mode === 'search') loadAllMods();
  if (mode === 'quick') fillQuickTab();
}
// вкладка «Быстрый старт»: выбор сборки + галочка движка. Ставится не сразу по клику
// (в отличие от экрана пустого профиля), а по кнопке «Добавить» — как в остальных вкладках.
async function fillQuickTab() {
  const list = await loadCampChoices(true);
  const box = $('quickCamps');
  if (!box) return;
  if (!list || !list.length) {
    box.innerHTML = trUI('<div class="sub">Список сборок недоступен — проверьте подключение.</div>');
    return;
  }
  if (!QUICK_SEL || !list.some((c) => c.camp === QUICK_SEL && !c.in_profile)) {
    const free = list.find((c) => !c.in_profile);
    QUICK_SEL = free ? free.camp : '';
  }
  box.innerHTML = campPickHTML(list, QUICK_SEL, true);
  box.querySelectorAll('.camp-pick').forEach((b) => b.onclick = () => {
    QUICK_SEL = b.dataset.camp;
    box.querySelectorAll('.camp-pick').forEach((x) => x.classList.toggle('on', x === b));
  });
  // движок уже набран → вторую базу бэк не пустит; галочку снимаем и объясняем
  const chk = $('quickWithBase'), lab = chk && chk.parentElement;
  if (chk) {
    const busyBase = !!PROF_BASE_CAMP;
    chk.checked = !busyBase;
    chk.disabled = busyBase;
    if (lab) lab.querySelector('span').textContent = busyBase
      ? trUI`движок уже есть в профиле — от сборки «${campLabel(PROF_BASE_CAMP)}»`
      : trUI('добавить движок сборки — нужен, если игра ещё без модов');
  }
}
async function loadAllMods() {
  if (ALLMODS.length) { renderSearchResults(); return; }
  addCatalogMessage = trUI('Загрузка каталога…');
  renderSearchResults();
  let r; try { r = await api().get_all_mods(); } catch (e) { r = null; }
  ALLMODS = r?.ok ? (r.mods || []) : [];
  addCatalogMessage = r?.ok ? '' : (r?.error || trUI('Каталог недоступен'));
  renderSearchResults();
}
function renderSearchResults() {
  const q = ($('addSearchInp').value || '').trim().toLowerCase();
  let list = ALLMODS;
  if (STATE.xenomods_version) {
    list = [{id: 'author:xenomods', name: `XenoMods ${STATE.xenomods_version}`,
             desc: trUI('Архив Xenomorphchyma с модами и загрузчиком XenoNative.'), authorPack: true}, ...list];
  }
  if (q) list = list.filter((m) => m.name.toLowerCase().includes(q)
    || (m.desc || '').toLowerCase().includes(q) || m.id.toLowerCase().includes(q));
  const total = list.length;
  list = list.slice(0, 200);
  SELECTED_SEARCH = list.find((m) => m.id === SELECTED_SEARCH?.id) || null;
  updateAddButton();
  $('addSearchList').innerHTML = list.map((m) =>
    `<button type="button" class="add-row${SELECTED_SEARCH?.id === m.id ? ' sel' : ''}" data-id="${esc(m.id)}" aria-pressed="${SELECTED_SEARCH?.id === m.id}">
       <span class="ar-main"><span class="ar-name">${esc(m.name)}</span>${labelBadges(m.camps)}${m.in_profile ? trUI('<span class="already-added">✓ в профиле</span>') : ''}</span>
       ${m.desc ? `<span class="ar-desc">${esc(m.desc)}</span>` : ''}
     </button>`).join('') + (total > 200 ? trUI`<div class="sub">…и ещё ${total - 200} — уточните запрос.</div>` : '')
     + (addCatalogMessage || !list.length ? `<div class="sub">${esc(addCatalogMessage || trUI('Ничего не найдено.'))}</div>` : '');
  $('addSearchList').querySelectorAll('.add-row').forEach((el) => el.onclick = () => {
    $('addSearchList').querySelectorAll('.add-row').forEach((x) => {
      x.classList.toggle('sel', x === el);
      x.setAttribute('aria-pressed', String(x === el));
    });
    SELECTED_SEARCH = list.find((x) => x.id === el.dataset.id) || null;
    updateAddButton();
  });
}
function updateAddButton() {
  const external = $('addOverlay').dataset.mode === 'search' && SELECTED_SEARCH?.authorPack;
  $('addOkBtn').textContent = external ? trUI('Установить…') : trUI('Добавить');
}
function confirmMercsInstall(pack) {
  const body = [
    `<b>${esc(pack.name)}</b><br>${esc(pack.desc)}`,
    trUI('Загрузка напрямую с GitHub Whisky для личной игры. В комплект входит DLL.'),
    trUI('Прежние файлы сохранятся в UniverseMercs-backup-… рядом с игрой. Лаунчер не заменит Rangers.exe и не изменит список включённых модов.'),
    trUI('Для игры нужны ExpPanel, UtilityFunctionsPack, ExpHullsBases, ExpPilotBridge и ExpRepair. Для значков нужен NotSoMiniIcons.'),
    trUI('Не включайте RiseOfTheProtectorate вместе с ZelDomiks или AMod_Invaders.'),
  ].join('<br><br>');
  confirmBox(trUI('Установить Universe Mercs?'), body, async () => {
    try {
      const result = await api().install_universe_mercs(pack.revision);
      if (!result?.ok) { toast(result?.error || trUI('Не удалось начать установку Universe Mercs.'), 'err'); return; }
      hide('addOverlay');
    } catch (e) { toast(trUI('Не удалось начать установку Universe Mercs.'), 'err'); }
  }, null, {okLabel: trUI('Скачать и установить'), cancelLabel: trUI('Отмена')});
}
function confirmXenoModsInstall() {
  confirmBox(trUI('Установить XenoMods?'),
    trUI('Лаунчер скачает архив автора (382 МБ) и установит моды и загрузчик XenoNative в папку игры. При конфликте с установленными файлами установка остановится.'),
    async () => {
      try {
        const result = await api().install_xenomods();
        if (!result?.ok) { toast(result?.error || trUI('Не удалось начать установку XenoMods.'), 'err'); return; }
        hide('addOverlay');
      } catch (e) { toast(trUI('Не удалось начать установку XenoMods.'), 'err'); }
    }, null, {okLabel: trUI('Скачать и установить'), cancelLabel: trUI('Отмена')});
}
function onAddCamp() {
  const camp = $('addCamp').value;
  const packs = CAMPPACKS[camp] || [];
  packsByUnit = {};
  // «вся сборка» разделена на две ЯВНЫЕ операции: движок и моды. Раньше один пункт
  // делал и то и другое, и по строке в профиле нельзя было понять, что именно едет.
  // Первым — «вся сборка»: разделение на движок/моды нужно меньшинству, а читалось как
  // «Все моды сборки не включают базу» (отзыв игрока). Целое идёт до частей.
  $('addPack').innerHTML = trUI('<option value="__all__">★ Вся сборка (движок + все моды)</option>')
    + trUI('<option value="__base__">★ Базовые файлы игры (движок + фиксы)</option>')
    + trUI('<option value="__mods__">★ Все моды сборки</option>');
  packs.forEach((p) => {
    packsByUnit[p.unit] = p;
    const o = document.createElement('option');
    o.value = p.unit;
    o.textContent = `${p.name}  [${p.unit}]` + (p.game_root ? trUI('  ⚙ патчит игру') : '') + (p.in_profile ? trUI('  ✓ в профиле') : '');
    $('addPack').appendChild(o);
  });
  $('addPack').disabled = !camp;
  $('addMod').innerHTML = ''; $('addMod').disabled = true;
}
const PART_HINT = {
  get __all__() { return trUI('Движок сборки и все её моды — обычный выбор. В профиль лягут две строки: движок и моды, их можно убрать по отдельности.'); },
  get __base__() { return trUI('Движок сборки: Rangers.exe, DATA, CFG + фиксы к базе. Держать можно только одну базу — сейвы привязаны к ней.'); },
  get __mods__() { return trUI('Все моды сборки, без файлов движка. Моды разных сборок совмещать можно.'); },
};
async function onAddPack() {
  $('addMod').innerHTML = ''; $('addMod').disabled = true;
  const unit = $('addPack').value;
  if (!unit || PART_HINT[unit]) {             // вся сборка / её часть (движок / моды)
    // третий селект тут не при чём: пустой, но кликабельный список читался как
    // «мод не выбран» — показываем прочерк и держим его отключённым
    $('addMod').innerHTML = trUI('<option value="">— не требуется —</option>');
    $('addStatus').textContent = PART_HINT[unit] || '';
    return;
  }
  const p = packsByUnit[unit]; if (!p) return;
  $('addStatus').textContent = trUI('Загрузка модов пака…');
  const r = await api().get_unit_mods(p.camp, p.unit);
  if (!r.ok) { $('addStatus').textContent = trUI('Ошибка: ') + r.error; return; }
  $('addMod').innerHTML = trUI('<option value="">★ весь пак</option>');
  const campTag = p.camp ? `  [${CAMP_BADGE[p.camp] || p.camp.toUpperCase()}]` : '';
  modsByKey = {};
  (r.mods || []).forEach((m) => {
    modsByKey[m.key] = m;
    const o = document.createElement('option');
    o.value = m.key;
    // показываем имя варианта ЭТОЙ сборки (redux→Pol*), а не имя папки (Shu*)
    o.textContent = (m.key === '_base' ? uiMessage(m.name) : (m.name || m.key)) + campTag + (m.in_profile ? trUI('  ✓ в профиле') : '');
    $('addMod').appendChild(o);
  });
  $('addMod').disabled = false;
  $('addStatus').textContent = trUI`Модов в паке: ${(r.mods || []).length}`
    + (p.addon ? trUI(' · пак по выбору: в «Вся сборка» не входит, а его файлы игры (свой Rangers.exe и др.) лягут поверх движка сборки') : '');
}
async function onAddModSel() {
  const mid = $('addMod').value;
  // '_base' (базовые файлы игры) идёт общим путём: имя и пояснение уже пришли с бэка
  if (!mid) { $('addStatus').textContent = ''; return; }
  // краткое описание берём из варианта сборки (уже пришло с get_unit_mods) — иначе
  // get_mod_info по папке вернул бы Shu-вариант для redux-пака
  const m = modsByKey[mid];
  if (m && (m.name || m.desc)) {
    $('addStatus').innerHTML = m.desc
      ? `<b>${esc(m.name || mid.split('/').pop())}</b> — ${esc(m.desc).replace(/\n/g, ' ')}`
      : `<b>${esc(m.name || mid.split('/').pop())}</b>`;
    return;
  }
  $('addStatus').textContent = mid;
}
async function doAdd() {
  const mode = $('addOverlay').dataset.mode || 'search';
  const selection = {mode, camp: $('addCamp').value, pack: $('addPack').value, mod: $('addMod').value};
  STATE.add_selection = selection;
  try { await api().set_add_selection(selection); } catch (error) {}
  let payload;
  if (mode === 'quick') {
    if (!QUICK_SEL) { toast(trUI('Выберите сборку'), 'err'); return; }
    const withBase = $('quickWithBase').checked && !$('quickWithBase').disabled;
    const r = await addWholeCamp(QUICK_SEL, withBase);
    if (!r.ok) { toast(r.error, 'err'); return; }
    hide('addOverlay'); refreshTree();
    toast(r.dup ? trUI`«${campLabel(QUICK_SEL)}» уже в профиле`
      : trUI`Добавлено «всё ${campLabel(QUICK_SEL)}» — нажмите «Установить моды»`, 'ok');
    return;
  }
  if (mode === 'search') {
    if (!SELECTED_SEARCH) { toast(trUI('Выберите мод из списка'), 'err'); return; }
    if (SELECTED_SEARCH.id === 'author:universe_mercs') { confirmMercsInstall(SELECTED_SEARCH); return; }
    if (SELECTED_SEARCH.id === 'author:xenomods') { confirmXenoModsInstall(); return; }
    payload = { mode: 'search', id: SELECTED_SEARCH.id,
      source: SELECTED_SEARCH.source || '', name: SELECTED_SEARCH.name };
  } else if (mode === 'fork') {
    const url = $('addUrl').value.trim();
    if (!url) { toast(trUI('Укажите ссылку на дескриптор'), 'err'); return; }
    payload = { mode: 'fork', url };
  } else {
    const camp = $('addCamp').value;
    if (!camp) { toast(trUI('Выберите сборку'), 'err'); return; }
    const unit = $('addPack').value;
    if (unit === '__all__') {                 // вся сборка = движок + моды, две записи
      const r = await addWholeCamp(camp, true);
      if (!r.ok) { toast(r.error, 'err'); return; }
      hide('addOverlay'); refreshTree();
      toast(r.dup ? trUI`«${campLabel(camp)}» уже в профиле` : trUI`Добавлено «всё ${campLabel(camp)}»`, 'ok');
      return;
    }
    const part = PART_HINT[unit] ? unit.replace(/_/g, '') : '';   // __base__ → base
    const pack = part ? null : (unit ? packsByUnit[unit] : null);
    payload = { mode: 'src', camp, part,
      pack: pack ? { camp: pack.camp, unit: pack.unit, name: pack.name } : null,
      mod: part ? '' : $('addMod').value };
  }
  const r = await api().add_mod(payload);
  if (!r.ok) { toast(r.error, 'err'); return; }
  hide('addOverlay'); refreshTree(); toast(trUI('Добавлено в профиль'), 'ok');
}

// ───────── обновление с сохранением правок ─────────
function startMerge() {
  let iids = [...selected].filter((i) => NODE[i] && NODE[i].mergeable);
  if (!iids.length) {
    // ничего не выбрано → обновить ВСЕ моды с обновлением (значок ⬆), включая свёрнутые
    const seen = new Set();
    iids = allNodes().filter((n) => {
      if (!(n.mergeable && n.status_class === 'upd')) return false;
      if (n.mid) { if (seen.has(n.mid)) return false; seen.add(n.mid); }
      return true;
    }).map((n) => n.iid);
    if (!iids.length) {
      toast(trUI('Обновлений не найдено. Нажмите «Проверить обновления» над списком модов.'), 'err');
      return;
    }
  }
  api().start_merge(iids).then((r) => { if (!r.ok) toast(r.error, 'err'); });
}
const MG_WHY = {
  get conflict_text() { return trUI('и вы, и мод правили этот текст'); },
  get conflict_binary() { return trUI('и вы, и мод правили этот файл'); },
  get conflict_deleted() { return trUI('мод удалил файл, у вас есть правки'); },
};
function mgFiles(n) { return n === 1 ? trUI('1 файлу') : trUI`${n} файлам`; }
function plF(n) { n = Math.abs(n); const d = n % 10, dd = n % 100;
  return (dd >= 11 && dd <= 14) ? trUI('файлов') : d === 1 ? trUI('файл') : (d >= 2 && d <= 4) ? trUI('файла') : trUI('файлов'); }
// сворачиваемый блок «что применится автоматически»
function mgAutoDetail(groups, labels) {
  const order = ['update', 'add', 'automerge', 'deleted_clean', 'player_only'];
  let inner = '', count = 0;
  for (const st of order) {
    const files = groups[st]; if (!files || !files.length) continue;
    count += files.length;
    inner += `<div class="mg-agroup"><div class="mg-atitle">${esc(uiMessage(labels[st] || st))} (${files.length})</div>
      <div class="mg-files">${files.map(esc).join('<br>')}</div></div>`;
  }
  if (!inner) return '';
  return trUI`<details class="mg-auto"><summary>Что применится автоматически (${count})</summary>${inner}</details>`;
}
function onMergePlan(plan) {
  const s = plan.summary || {};
  const conflicts = plan.conflicts || [];
  const groups = plan.groups || {}, labels = plan.labels || {};
  const head = $('mergeHead'), cf = $('mergeConflicts'), gr = $('mergeGroups');
  $('mergeRemember').checked = false;

  if (conflicts.length) {
    // ── режим РЕШЕНИЙ: видны только конфликты, авто-изменения — под спойлером ──
    $('mergeTitle').textContent = trUI`Решения по обновлению · ${plan.id || ''}`;
    const corruptWarn = plan.snapshot_corrupt
      ? trUI('<div class="mg-warn" style="color:var(--warn);margin-bottom:8px">⚠ Снимок прошлой установки повреждён: ваши файлы выбраны по умолчанию, чтобы не потерять правки.</div>')
      : '';
    head.innerHTML = corruptWarn + trUI`<div class="mg-intro">Всё остальное уже готово к установке. Осталось выбрать по ${mgFiles(conflicts.length)}:</div>`;
    cf.innerHTML = conflicts.map((c, i) => {
      const seg = c.options.map((o) =>
        `<button type="button" class="seg-b${o.code === c.default ? ' on' : ''}" data-code="${esc(o.code)}">${esc(uiMessage(o.label))}</button>`).join('');
      return `<div class="mg-cf" data-relpath="${esc(c.relpath)}">
        <div class="mg-cf-h"><span class="mg-num">${i + 1}</span><span class="mg-path" title="${esc(c.relpath)}">${esc(c.display)}</span></div>
        <div class="mg-why">${esc(MG_WHY[c.status] || '')}</div>
        <div class="seg">${seg}</div>
      </div>`;
    }).join('') +
      trUI`<div class="mg-bulk">Быстро для всех:
        <button type="button" class="btn mini" id="cfAllMine">мои везде</button>
        <button type="button" class="btn mini" id="cfAllTheirs">новые везде</button></div>`;
    gr.innerHTML = mgAutoDetail(groups, labels);
    // выбор сегмента внутри строки
    cf.querySelectorAll('.mg-cf .seg').forEach((seg) => seg.querySelectorAll('.seg-b').forEach((b) => {
      b.onclick = () => { seg.querySelectorAll('.seg-b').forEach((x) => x.classList.remove('on')); b.classList.add('on'); };
    }));
    const bulk = (prefer) => cf.querySelectorAll('.mg-cf .seg').forEach((seg) => {
      const btns = [...seg.querySelectorAll('.seg-b')];
      const pick = prefer.map((code) => btns.find((b) => b.dataset.code === code)).find(Boolean);
      if (pick) { btns.forEach((x) => x.classList.remove('on')); pick.classList.add('on'); }
    });
    $('cfAllMine').onclick = () => bulk(['mine', 'keep']);
    $('cfAllTheirs').onclick = () => bulk(['theirs', 'delete']);
    $('mergeRememberWrap').style.display = '';
    $('mergeSkipBtn').textContent = trUI('Пропустить мод');
    $('mergeApplyBtn').textContent = trUI('Применить');
  } else {
    // ── режим ВЕРДИКТА: включён «всегда показывать план», конфликтов нет ──
    $('mergeTitle').textContent = trUI('Обновление мода');
    const repl = (s.update || 0) + (s.automerge || 0), kept = s.player_only || 0, gone = s.deleted_clean || 0;
    const bullets = [];
    if (repl) bullets.push(trUI`обновляется ${repl} ${plF(repl)}`);
    if (s.add) bullets.push(trUI`добавляется ${s.add} ${plF(s.add)}`);
    if (gone) bullets.push(trUI`${gone} ${plF(gone)} больше не нужны новой версии`);
    if (kept) bullets.push(trUI`ваши правки сохранены (${kept} ${plF(kept)})`);
    head.innerHTML = trUI`<div class="mg-verdict"><div class="mg-vic ok">✔</div>
        <div><div class="mg-vt">${esc(plan.id || '')} <span class="mg-ver">· ${esc(plan.version_old || '—')} → ${esc(plan.version_new || '—')}</span></div>
        <div class="mg-vsub">Всё обновится автоматически.</div></div></div>
      <ul class="mg-b">${bullets.map((b) => `<li>${esc(b)}</li>`).join('')}</ul>
      <div class="mg-safe">Ничего из ваших правок не потеряется.</div>`;
    cf.innerHTML = '';
    gr.innerHTML = mgAutoDetail(groups, labels);
    $('mergeRememberWrap').style.display = 'none';
    $('mergeSkipBtn').textContent = trUI('Пропустить');
    $('mergeApplyBtn').textContent = trUI('Обновить');
  }
  show('mergeOverlay');
}
function doMergeApply() {
  const decisions = {};
  $('mergeConflicts').querySelectorAll('.mg-cf').forEach((row) => {
    const on = row.querySelector('.seg-b.on') || row.querySelector('.seg-b');
    if (on) decisions[row.dataset.relpath] = on.dataset.code;
  });
  const remember = $('mergeRemember').checked;
  hide('mergeOverlay');
  api().apply_merge(decisions, remember);
}
function onMergeSilent(d) {
  const details = d && (d.sub_parts || (d.sub ? [d.sub] : []));
  const sub = details && details.length ? ' · ' + details.map(uiMessage).join(' · ') : '';
  toast('✔ ' + ((d && uiMessage(d.text)) || trUI('Обновлено')) + sub, 'ok');
}

// ───────── план обновления (просмотр, из ПКМ «Посмотреть план обновления») ─────────
let PLAN_IID = null;
let PLAN_DATA = null;                    // последний план (для перерисовки при переключении «в байтах»)
const PLAN_ST = {
  get add() { return trUI('➕ добавится'); }, get update() { return trUI('⬆ заменится'); }, get automerge() { return trUI('🔀 авто-слияние'); },
  get player_only() { return trUI('✋ ваш файл'); }, get conflict_text() { return trUI('⚠ конфликт'); }, get conflict_binary() { return trUI('⚠ конфликт'); },
  get conflict_deleted() { return trUI('⚠ удалён (у вас правки)'); }, get deleted_clean() { return trUI('🗑 удалится'); },
};
const SRC_CLASS = { developer: 'src-developer', hotfix: 'src-hotfix', disk: 'src-disk' };
const SRC_KIND = { get developer() { return trUI('разработчик'); }, get hotfix() { return trUI('хотфикс'); }, get disk() { return trUI('ваш диск'); } };

// группы действий для фильтра/счётчиков плана (per-file status → группа). Конфликты
// (текст/бинарь/удалён-с-правками) объединены в одну группу, как счётчик summary.conflicts.
const PLAN_GROUPS = [
  { key: 'update', get label() { return trUI('заменится'); }, st: ['update'] },
  { key: 'add', get label() { return trUI('добавится'); }, st: ['add'] },
  { key: 'automerge', get label() { return trUI('авто-слияние'); }, st: ['automerge'] },
  { key: 'player_only', get label() { return trUI('ваш файл'); }, st: ['player_only'] },
  { key: 'conflict', get label() { return trUI('конфликт'); }, st: ['conflict_text', 'conflict_binary', 'conflict_deleted'] },
  { key: 'deleted_clean', get label() { return trUI('удалится'); }, st: ['deleted_clean'] },
];
let PLAN_FILTER = null;                  // активная группа-фильтр (ключ) или null = все
let PLAN_TREE = false;                   // вид: дерево по папкам (sticky между открытиями)
let PLAN_TREE_COLLAPSED = new Set();     // свёрнутые узлы-папки (по полному пути), сброс на новый план

function planGroupCounts(files) {
  const c = {}, st2g = {};
  for (const g of PLAN_GROUPS) { c[g.key] = 0; for (const s of g.st) st2g[s] = g.key; }
  for (const f of files) { const k = st2g[f.status]; if (k) c[k]++; }
  return c;
}

// размер: КБ/МБ по умолчанию, точные байты — при включённом тоггле «в байтах»
function fmtSize(b, bytes) {
  if (b == null) return '—';
  if (bytes) return b.toLocaleString('ru-RU') + trUI(' Б');
  if (b < 1024) return b + trUI(' Б');
  if (b < 1024 * 1024) return (b / 1024).toFixed(b < 10240 ? 1 : 0) + trUI(' КБ');
  return (b / (1024 * 1024)).toFixed(1) + trUI(' МБ');
}
// «мой файл → обновление» в одной ячейке: приглушённое старое, акцентное новое
function cmpCell(mine, their, pick, bytes) {
  const mv = mine ? esc(pick(mine)) : null;
  const tv = their ? esc(pick(their)) : null;
  if (mv != null && tv != null) return `<span class="c-mine">${mv}</span><span class="c-arrow">→</span><span class="c-new">${tv}</span>`;
  if (tv != null) return `<span class="c-new">${tv}</span>`;              // только новое (add)
  if (mv != null) return `<span class="c-mine">${mv}</span>`;            // только моё (удаление/player_only)
  return '<span class="c-none">—</span>';
}

// окно плана — перемещаемое и с регулируемым размером (как i-popup строк):
// тянем за заголовок — двигаем, за правый нижний угол — CSS resize; геометрия в localStorage
function loadPlanGeom() { try { return JSON.parse(localStorage.getItem('planGeom') || 'null'); } catch (e) { return null; } }
function savePlanGeom(m) {
  try {
    localStorage.setItem('planGeom', JSON.stringify({
      left: parseInt(m.style.left) || 0, top: parseInt(m.style.top) || 0,
      width: m.offsetWidth, height: m.offsetHeight,
    }));
  } catch (e) {}
}
function applyPlanGeom() {
  const ov = $('planOverlay'), m = ov.querySelector('.plan-modal');
  ov.classList.add('free');                        // абсолютное позиционирование (как карточка мода)
  const g = loadPlanGeom(), vw = window.innerWidth, vh = window.innerHeight;
  let w = Math.min((g && g.width) || Math.min(900, vw * 0.94), vw - 8);
  let h = Math.min((g && g.height) || Math.round(vh * 0.74), vh - 8);
  m.style.width = w + 'px'; m.style.height = h + 'px';
  let left = (g && g.left != null) ? g.left : Math.round((vw - w) / 2);
  let top = (g && g.top != null) ? g.top : Math.round((vh - h) / 2);
  m.style.left = Math.max(2, Math.min(left, vw - 80)) + 'px';
  m.style.top = Math.max(2, Math.min(top, vh - 40)) + 'px';
}
function setupPlanPanel() {
  const ov = $('planOverlay'), m = ov.querySelector('.plan-modal'), h = $('planTitle');
  h.addEventListener('mousedown', (e) => {
    const r = m.getBoundingClientRect();
    const dx = e.clientX - r.left, dy = e.clientY - r.top;
    const move = (ev) => {
      m.style.left = Math.max(2, Math.min(ev.clientX - dx, window.innerWidth - 60)) + 'px';
      m.style.top = Math.max(2, Math.min(ev.clientY - dy, window.innerHeight - 30)) + 'px';
    };
    const up = () => { savePlanGeom(m); document.removeEventListener('mousemove', move); document.removeEventListener('mouseup', up); };
    document.addEventListener('mousemove', move);
    document.addEventListener('mouseup', up);
    e.preventDefault();
  });
  if (window.ResizeObserver) {
    const ro = new ResizeObserver(() => {
      if (ov.classList.contains('hidden')) return;   // не сохраняем геометрию скрытого окна
      clearTimeout(m._rot); m._rot = setTimeout(() => savePlanGeom(m), 300);
    });
    ro.observe(m);
  }
}

function previewPlan(iid) {
  PLAN_IID = iid; PLAN_DATA = null;
  onPreviewBegin();                     // мгновенная обратная связь — окно в состоянии загрузки
  api().preview_update_plan(iid).then((r) => {
    if (!r || !r.ok) { hide('planOverlay'); PLAN_IID = null; toast((r && r.error) || trUI('Не удалось построить план'), 'warn'); }
  });
}

function onPreviewBegin() {
  $('planTitle').textContent = trUI('План обновления');
  $('planHead').innerHTML = '';
  $('planLegend').innerHTML = '';
  $('planUpdateBtn').style.display = 'none';
  $('planBytesWrap').style.display = 'none';
  $('planBody').innerHTML = trUI('<div class="plan-empty">Собираю план (читаю каталог и сверяю файлы на диске)…</div>');
  if ($('planOverlay').classList.contains('hidden')) { applyPlanGeom(); show('planOverlay'); }
}

function onPreviewError(d) {
  hide('planOverlay');
  PLAN_IID = null;
  toast((d && d.error) || trUI('Не удалось построить план'), 'warn');
}

function onPreviewPlan(p) {
  PLAN_DATA = p;
  PLAN_FILTER = null;                    // новый план — сбрасываем фильтр и свёрнутые узлы
  PLAN_TREE_COLLAPSED = new Set();
  $('planTitle').textContent = trUI('План обновления · ') + esc(p.name || p.id || '');
  const vt = (p.version_old || p.version_new)
    ? trUI`<div class="plan-ver">Версия: <b>${esc(p.version_old || '—')}</b> → <b>${esc(p.version_new || '—')}</b>`
      + `${p.source_label ? trUI(' · сборка ') + esc(p.source_label) : ''}</div>`
    : '';
  // чипы-счётчики стали фильтрами по действию + переключатель «дерево/список» — рендер
  // в отдельном контейнере (перерисовывается при клике без повторного запроса плана)
  $('planHead').innerHTML = vt + '<div id="planCtls" class="plan-ctlbar"></div>'
    + trUI('<div class="plan-note" style="margin-top:0">Колонки «Дата»/«Размер»: <b>ваш файл на диске</b> → <b>обновление</b>.</div>');
  renderPlanControls();
  renderPlanTable();
  $('planLegend').innerHTML = trUI('Источник: ')
    + trUI('<span class="src-badge src-developer">пак сборки</span> ')
    + trUI('<span class="src-badge src-hotfix">хотфикс-репозиторий</span>');
  $('planUpdateBtn').style.display = (p.files || []).length ? '' : 'none';
  $('planBytesWrap').style.display = (p.files || []).length ? '' : 'none';
}

// панель управления планом: чипы-фильтры по действию (с счётчиками) + тоггл вида
function renderPlanControls() {
  const p = PLAN_DATA; if (!p || !$('planCtls')) return;
  const files = p.files || [];
  const counts = planGroupCounts(files);
  const chips = [`<button type="button" class="plan-chip${PLAN_FILTER ? '' : ' on'}" data-fkey="">`
    + trUI`Все <b>${files.length}</b></button>`];
  for (const g of PLAN_GROUPS) if (counts[g.key])
    chips.push(`<button type="button" class="plan-chip${PLAN_FILTER === g.key ? ' on' : ''}" `
      + `data-fkey="${g.key}"><b>${counts[g.key]}</b> ${esc(g.label)}</button>`);
  const tog = files.length
    ? trUI`<button type="button" class="plan-viewtog" data-tree title="Свернуть файлы по папкам">`
      + `${PLAN_TREE ? trUI('☰ Список') : trUI('🗂 Дерево')}</button>`
    : '';
  $('planCtls').innerHTML = `<div class="plan-chips">${chips.join('')}</div>${tog}`;
}

// одна файловая строка таблицы; в дереве (tree) путь — только имя файла с отступом depth
function planFileRow(f, bytes, tree, depth) {
  const detail = f.source === 'hotfix'
    ? (f.source_detail || '').split('/').pop()
    : (f.source_detail || '');
  const kindTip = SRC_KIND[f.source] || f.source;
  const src = `<span class="src-badge ${SRC_CLASS[f.source] || ''}" title="${esc(kindTip + (detail ? ': ' + detail : ''))}">${esc(detail || kindTip)}</span>`;
  const dOnly = (d) => (d || '').split(' ')[0] || '—';
  const dTitle = esc(((f.mine && f.mine.date) || '') + ((f.mine && f.their) ? '  →  ' : '') + ((f.their && f.their.date) || ''));
  const dateCell = cmpCell(f.mine, f.their, (x) => dOnly(x.date), false);
  const sizeCell = cmpCell(f.mine, f.their, (x) => fmtSize(x.size, bytes), bytes);
  const base = f.path.split(/[\/\\]/).pop();
  const pathHtml = tree
    ? `<span class="f-leaf" style="padding-left:${8 + depth * 16}px">${esc(base)}</span>`
    : esc(f.path).replace(/\//g, '/<wbr>');
  return `<tr><td class="f-st">${esc(PLAN_ST[f.status] || f.status)}</td>`
    + `<td class="f-path" title="${esc(f.path)}">${pathHtml}</td>`
    + `<td class="f-src">${src}</td>`
    + `<td class="f-cmp" title="${dTitle}">${dateCell}</td>`
    + `<td class="f-cmp">${sizeCell}</td></tr>`;
}

// древовидный рендер: строим дерево по сегментам пути, сжимаем цепочки одиночных папок
// (Evolution/EvoTranc/DATA/Items → один узел), узлы-папки сворачиваются кликом.
function planTreeRows(files, bytes) {
  const root = { dirs: new Map(), files: [] };
  for (const f of files) {
    const parts = f.path.split(/[\/\\]/).filter(Boolean);
    parts.pop();                                    // имя файла — не часть пути папок
    let node = root;
    for (const seg of parts) {
      if (!node.dirs.has(seg)) node.dirs.set(seg, { dirs: new Map(), files: [] });
      node = node.dirs.get(seg);
    }
    node.files.push(f);
  }
  const count = (node) => {
    let n = node.files.length;
    for (const c of node.dirs.values()) n += count(c);
    return n;
  };
  const rows = [];
  const walk = (node, prefix, depth) => {
    const dirs = [...node.dirs.entries()].sort((a, b) => a[0].localeCompare(b[0], 'ru'));
    for (let [name, child] of dirs) {
      let full = prefix ? prefix + '/' + name : name;
      while (child.files.length === 0 && child.dirs.size === 1) {   // сжатие цепочки
        const [cn, cc] = [...child.dirs.entries()][0];
        name += '/' + cn; full += '/' + cn; child = cc;
      }
      const collapsed = PLAN_TREE_COLLAPSED.has(full);
      rows.push(`<tr class="plan-dir" data-dir="${esc(full)}"><td colspan="5" style="padding-left:${8 + depth * 16}px">`
        + `<span class="tri">${collapsed ? '▸' : '▾'}</span> 📁 <span class="dir-name">${esc(name)}</span>`
        + ` <span class="dir-n">${count(child)}</span></td></tr>`);
      if (!collapsed) walk(child, full, depth + 1);
    }
    const fs = node.files.slice().sort((a, b) => a.path.localeCompare(b.path, 'ru'));
    for (const f of fs) rows.push(planFileRow(f, bytes, true, depth));
  };
  walk(root, '', 0);
  return rows.join('');
}

// перерисовка только таблицы (переключение «в байтах»/фильтра/вида — без запроса плана)
function renderPlanTable() {
  const p = PLAN_DATA; if (!p) return;
  const bytes = $('planBytes').checked;
  let files = p.files || [];
  if (!files.length) {
    $('planBody').innerHTML = trUI('<div class="plan-empty">Изменяемых файлов нет — мод уже актуален')
      + (p.reconciled ? trUI('. Ложная пометка «⬆ обновление» снята.') : '.') + '</div>';
    return;
  }
  if (PLAN_FILTER) {                                 // фильтр по группе действий
    const g = PLAN_GROUPS.find((x) => x.key === PLAN_FILTER);
    const set = new Set(g ? g.st : []);
    files = files.filter((f) => set.has(f.status));
  }
  const body = PLAN_TREE ? planTreeRows(files, bytes)
    : files.map((f) => planFileRow(f, bytes, false, 0)).join('');
  const gLab = (PLAN_GROUPS.find((x) => x.key === PLAN_FILTER) || {}).label;
  const filterNote = PLAN_FILTER
    ? trUI`<div class="plan-note">Показаны только «${esc(gLab)}»: ${files.length} файл(ов). Чип «Все» — снять фильтр.</div>`
    : '';
  $('planBody').innerHTML =
    '<div class="plan-scroll"><table class="plan-table">'
    + '<thead><tr>'
    + trUI('<th>Действие</th><th>Файл</th><th>Источник</th>')
    + trUI('<th class="col-cmp">Дата</th><th class="col-cmp">Размер</th>')
    + `</tr></thead><tbody>${body}</tbody></table></div>`
    + filterNote
    + (p.unchanged ? trUI`<div class="plan-note">Без изменений: ${p.unchanged} файл(ов) — в список не включены.</div>` : '');
}

// ───────── прогресс/лог ─────────
// контролы таблицы/тулбара, блокируемые на время операции (прокрутку не трогаем)
// Во время операции блокируем только ДЕЙСТВИЯ (что-то ставят/меняют на диске). Просмотр
// остаётся живым: поиск, фильтр, сворачивание групп, карточка мода, настройки — иначе
// на получасовой закачке лаунчер превращается в кирпич (отзыв 3).
const BUSY_CTRLS = ['addBtn', 'installBtn', 'mergeBtn', 'compatBtn', 'removeBtn',
  'clearModsBtn', 'refreshBtn', 'helpOpenAdd',
  'disableAllBtn', 'modcfgReadBtn', 'modcfgWriteBtn', 'moreCompat'];
function setBusyControls(on) {
  document.body.classList.toggle('busy', on);
  BUSY_CTRLS.forEach((id) => { const e = $(id); if (e) e.disabled = on; });
  updateGameLaunchButton();
  document.querySelectorAll('#viewSeg input, #nameSeg input').forEach((b) => b.disabled = on);
  if (on) hideFilter();
}
function onOpBegin() {
  busy = true;
  paused = false;
  setPauseBtn(false);
  setBusyControls(true);
  setSideTab('log');                       // во время операции показываем журнал
  $('progressCard').classList.remove('hidden');
  $('progBar').classList.add('pulse');
  $('progBar').removeAttribute('aria-valuenow');
  $('progText').textContent = trUI('Подготовка…');
  $('progRight').textContent = '';
}
// ⏸ пауза: бэкенд останавливается на ближайшей контрольной точке (мегабайт скачивания /
// файл), UI остаётся живым. Кнопка одна и та же — пауза/продолжить.
function setPauseBtn(on) {
  const b = $('pauseBtn');
  if (!b) return;
  b.textContent = on ? trUI('Продолжить') : trUI('Пауза');
  b.dataset.icon = on ? 'play' : 'pause';
  b.classList.toggle('primary', on);
  b.title = on ? trUI('Продолжить операцию с того же места')
    : trUI('Приостановить скачивание, чтобы спокойно посмотреть настройки или найти мод');
}
function onOpPaused(d) {
  paused = !!(d && d.paused);
  setPauseBtn(paused);
  $('progBar').classList.toggle('paused', paused);
  if (paused) $('progText').textContent = trUI('Пауза. Нажмите «Продолжить».');
}
function onOpEnd(d) {
  busy = false;
  paused = false;
  setPauseBtn(false);
  $('progBar').classList.remove('paused');
  setBusyControls(false);
  $('progBar').classList.remove('pulse');
  $('progBar').setAttribute('aria-valuenow', '100');
  $('progBar').querySelector('i').style.width = '100%';
  $('progText').textContent = uiMessage((d && d.status) || trUI('Готово'));
  setTimeout(() => $('progressCard').classList.add('hidden'), 1600);
  updateActionButtons();
  toast((d && d.status) || trUI('Готово'), (d && (d.error || d.status === 'Ошибка')) ? 'err' : 'ok');
  if (pendingAfterDetect) {
    pendingAfterDetect = false;
    setTimeout(() => startCheckUpdates(true), 200);
  }
}
function onProgress(d) {
  const bar = $('progBar');
  if (paused) return;                    // на паузе полосу и текст не трогаем
  if (d.mode === 'parts' || d.mode === 'pct') {
    bar.setAttribute('aria-valuenow', String(Math.min(100, Math.max(0, Number(d.pct) || 0))));
  }
  if (d.mode === 'parts') {
    bar.classList.remove('pulse');
    bar.querySelector('i').style.width = (d.pct || 0) + '%';
    // процент внутри части тоже учтён (полоса больше не стоит на месте по 300 МБ)
    const parts = d.parts && !d.parts.endsWith('/0') ? trUI` · части ${d.parts}` : '';
    const file = d.file ? ` · ${d.file}` : '';
    const fileSize = d.file && +d.file_total_mb ? trUI` (${d.file_done_mb}/${d.file_total_mb} МБ)` : '';
    const others = d.active_count > 1 ? trUI` · ещё ${d.active_count - 1}` : '';
    $('progText').textContent = `${uiMessage(d.ctx) || trUI('Установка')}${parts} · ${d.pct || 0}%${file}${fileSize}${others}`;
    const dl = (d.gb && d.gb !== '0.00') ? trUI`${d.gb} ГБ` : (d.mb && d.mb !== '0' ? trUI`${d.mb} МБ` : '');
    $('progRight').textContent = dl ? `↓ ${dl}` : '';
  } else if (d.mode === 'pct') {
    bar.classList.remove('pulse');
    bar.querySelector('i').style.width = (d.pct || 0) + '%';
    $('progRight').textContent = (d.pct || 0) + '%';
  }
}
function appendLog(data, cls) {
  // data — либо строка (обычная запись), либо {msg, v:true} (подробная/verbose).
  // Подробные записи хранятся всегда и лишь скрываются классом .l-v, пока не включён
  // «Подробный лог» — поэтому при переключении режима видны и старые подробные строки.
  const verbose = data && typeof data === 'object' && data.v;
  const msg = uiMessage(verbose ? data.msg : data);
  const box = $('logBox');
  const line = document.createElement('div');
  let klass = cls;
  if (!klass) {
    const s = String(msg);
    if (/ОШИБКА|error/i.test(s)) klass = 'err';
    else if (/^===|^---|готово|законче/i.test(s)) klass = 'acc';
    else if (/[✓✔]/.test(s)) klass = 'ok';
  }
  line.className = (klass ? 'l-' + klass : '') + (verbose ? ' l-v' : '');
  const ts = document.createElement('span');
  ts.className = 'l-ts';
  ts.textContent = logStamp() + ' ';
  line.appendChild(ts);
  line.appendChild(document.createTextNode(msg));
  box.appendChild(line);
  box.scrollTop = box.scrollHeight;
}
function logStamp() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  return `[${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}]`;
}

// ───────── контекстное меню (ПКМ по моду) ─────────
let ctxMid = null, ctxPidx = null, ctxNode = null, ctxIid = null;
function openCtxMenu(e, iid) {
  const n = NODE[iid];
  ctxNode = n || null;
  ctxIid = iid || null;
  ctxMid = (n && n.mid) || null;
  ctxPidx = pidxOf(iid);                 // запись профиля (добавленная) — можно отменить
  $('ctxOpenMod').style.display = ctxMid ? '' : 'none';
  // скрытие/теги/заметки — только для настоящих модов (есть mid)
  const hasMid = !!ctxMid;
  $('ctxHide').style.display = hasMid ? '' : 'none';
  $('ctxFreeze').style.display = hasMid ? '' : 'none';
  $('ctxTags').style.display = hasMid ? '' : 'none';
  $('ctxNote').style.display = hasMid ? '' : 'none';
  if (hasMid) {
    // если правый клик по выбранной строке и выбрано несколько — действия массовые
    const nSel = (n && selected.has(n.iid)) ? selectedMids().length : 1;
    const suf = nSel > 1 ? ` (${nSel})` : '';
    const anyShown = nSel > 1 ? selectedMids().some((m) => { const x = nodeByMid(m); return x && !x.hidden; }) : !n.hidden;
    $('ctxHide').textContent = (anyShown ? trUI('Скрыть из списка') : trUI('Показать в списке')) + suf;
    const anyLive = nSel > 1 ? selectedMids().some((m) => { const x = nodeByMid(m); return x && !x.frozen; }) : !n.frozen;
    $('ctxFreeze').textContent = (anyLive ? trUI('Не обновлять') : trUI('Обновлять снова')) + suf;
    $('ctxFreeze').dataset.icon = anyLive ? 'lock' : 'refresh';
    $('ctxTags').textContent = trUI('🏷 Теги…') + suf;
    $('ctxNote').textContent = trUI('📝 Заметка…');   // заметка всегда для одной строки — без (N)
  }
  // «Посмотреть план обновления» — только для строк с обновлением (значок ⬆) и мержимых
  const canPlan = !!(n && n.mergeable && !n.managed_by_mercs && n.status_class === 'upd');
  $('ctxPlan').style.display = canPlan ? '' : 'none';
  $('ctxPlanSep').style.display = canPlan ? '' : 'none';
  $('ctxRemoveOne').style.display = (ctxPidx !== null) ? '' : 'none';   // убрать эту строку
  $('ctxCancelAdd').style.display = (ctxPidx !== null) ? '' : 'none';   // отменить все добавления
  const menu = $('ctxMenu');
  menu.classList.remove('hidden');
  const w = menu.offsetWidth || 200, h = menu.offsetHeight || 80;
  menu.style.left = Math.min(e.clientX, window.innerWidth - w - 6) + 'px';
  menu.style.top = Math.min(e.clientY, window.innerHeight - h - 6) + 'px';
  // доступность: фокус на первый пункт — меню управляется Enter/Tab/Esc с клавиатуры
  const firstBtn = [...menu.querySelectorAll('button')].find((b) => b.style.display !== 'none');
  if (firstBtn) setTimeout(() => { try { firstBtn.focus(); } catch (err) {} }, 20);
}
function hideCtxMenu() { $('ctxMenu').classList.add('hidden'); }

// ───────── окно (i): плавающие немодальные карточки мода ─────────
// Карточки — не модалки: перетаскиваются за заголовок, ресайзятся за угол, сворачиваются
// в шапку, и можно держать НЕСКОЛЬКО открытыми (сравнить два мода). Дедуп по mid.
// «Связи» разворачиваются ВТОРОЙ таблицей ПОД основной (в том же окне, не попап): клик по
// связи показывает ПОЛНУЮ карточку связанного мода ниже, с такой же информацией.
const modCards = new Map();     // mid -> элемент .mod-card
let cardZ = 500;                // текущий верхний z-index (растёт при фокусе карточки)

function bringCardFront(card) { card.style.zIndex = String(++cardZ); }

// геометрия (позиция+размер) запоминается между открытиями (localStorage)
function loadCardGeom() {
  try { return JSON.parse(localStorage.getItem('modCardGeom') || 'null'); } catch (e) { return null; }
}
function saveCardGeom(card) {
  try {
    localStorage.setItem('modCardGeom', JSON.stringify({
      left: parseInt(card.style.left) || 0, top: parseInt(card.style.top) || 0,
      width: card.offsetWidth, height: card.offsetHeight,
    }));
  } catch (e) {}
}

function makeCardDraggable(card, handle) {
  handle.addEventListener('mousedown', (e) => {
    if (e.target.closest('.mc-close, .mc-collapse, .mc-title-txt')) return;   // кнопки и САМ текст имени — не тащим (текст можно выделить/скопировать); пустая область шапки тащит
    bringCardFront(card);
    const r = card.getBoundingClientRect();
    const dx = e.clientX - r.left, dy = e.clientY - r.top;
    card.classList.add('dragging');
    const move = (ev) => {
      let x = ev.clientX - dx, y = ev.clientY - dy;
      x = Math.max(2, Math.min(x, window.innerWidth - 60));
      y = Math.max(2, Math.min(y, window.innerHeight - 30));
      card.style.left = x + 'px'; card.style.top = y + 'px';
    };
    const up = () => { card.classList.remove('dragging'); saveCardGeom(card); document.removeEventListener('mousemove', move); document.removeEventListener('mouseup', up); };
    document.addEventListener('mousemove', move);
    document.addEventListener('mouseup', up);
    e.preventDefault();
  });
}

function closeModCard(mid) {
  const c = modCards.get(mid);
  if (c) { if (c._ro) c._ro.disconnect(); c.remove(); modCards.delete(mid); }
}

async function openModInfo(mid, variant) {
  if (!mid) return;
  let card = modCards.get(mid);
  if (!card) {
    card = document.createElement('div');
    card.className = 'mod-card';
    // геометрия из памяти + каскад-смещение, если уже открыты другие карточки
    const g = loadCardGeom();
    const off = modCards.size * 26;
    const clamp = (v, max) => Math.max(2, Math.min(v, max));
    if (g) {
      card.style.left = clamp((g.left || 40) + off, window.innerWidth - 80) + 'px';
      card.style.top = clamp((g.top || 60) + off, window.innerHeight - 40) + 'px';
      if (g.width) card.style.width = g.width + 'px';
      if (g.height) card.style.height = g.height + 'px';
    } else {
      card.style.left = clamp(Math.max(20, window.innerWidth / 2 - 300) + off, window.innerWidth - 80) + 'px';
      card.style.top = (70 + off) + 'px';
    }
    card.innerHTML = trUI`<div class="mc-head"><button class="mc-collapse" title="Свернуть в заголовок">▾</button><span class="mc-title"><span class="mc-title-txt">Загрузка…</span></span><button class="mc-close" title="Закрыть (Esc)">✕</button></div>
      <div class="mc-body"><div class="sub">Загрузка…</div></div>`;
    document.body.appendChild(card);
    modCards.set(mid, card);
    makeCardDraggable(card, card.querySelector('.mc-head'));
    card.querySelector('.mc-close').onclick = () => closeModCard(mid);
    const collBtn = card.querySelector('.mc-collapse');
    collBtn.onclick = () => {
      const c = card.classList.toggle('collapsed');
      collBtn.textContent = c ? '▸' : '▾';
      collBtn.title = c ? trUI('Развернуть') : trUI('Свернуть в заголовок');
    };
    card.addEventListener('mousedown', () => bringCardFront(card));
    // ресайз за угол (CSS resize:both) → запоминаем размер
    if (window.ResizeObserver) {
      card._ro = new ResizeObserver(() => { clearTimeout(card._rot); card._rot = setTimeout(() => saveCardGeom(card), 250); });
      card._ro.observe(card);
    }
  }
  bringCardFront(card);
  let r;
  try { r = await api().get_mod_info(mid, variant || null); } catch (e) { r = null; }
  if (!modCards.has(mid)) return;                    // карточку закрыли, пока грузилось
  if (!r || !r.ok) { card.querySelector('.mc-body').innerHTML = trUI('<div class="sub">Нет информации (ModuleInfo не найден).</div>'); return; }
  renderModCard(card, mid, r.info);
}

// полные строки карточки (вариант/авторы/кратко/описание/раздел/расположение) — общие
// для основной карточки и для развёрнутой ниже связанной (одинаковая полнота информации)
function cardInfoRows(i, mid) {
  const para = (t) => esc(t).replace(/\n/g, '<br>');
  const rows = [];
  if (i.variants && i.variants.length > 1) {
    const tabs = i.variants.map((v) => {
      const on = v.key === i.variant_key ? ' on' : '';
      const tag = (v.camps || []).filter((c) => c !== 'shared').map((c) => CAMP_BADGE[c] || c).join(',');
      const txt = variantLabel(v, i.variants, true);
      return trUI`<button class="var-opt info-var${on}" data-key="${esc(v.key)}"
        title="Показать описание варианта «${esc(txt)}»${tag ? ' [' + esc(tag) + ']' : ''}">${esc(txt)}${tag ? ' <span class="sub">' + esc(tag) + '</span>' : ''}</button>`;
    }).join('');
    rows.push(trUI`<div class="i-row"><div class="i-k">Вариант</div><div class="i-v"><span class="var-switch">${tabs}</span></div></div>`);
  }
  if (i.authors) rows.push(trUI`<div class="i-row"><div class="i-k">Авторы</div><div class="i-v">${para(i.authors)}</div></div>`);
  if (i.small) rows.push(trUI`<div class="i-row"><div class="i-k">Кратко</div><div class="i-v">${para(i.small)}</div></div>`);
  if (i.full) rows.push(trUI`<div class="i-row"><div class="i-k">Описание</div><div class="i-v">${i.full_html || para(i.full)}</div></div>`);
  if (i.section) rows.push(trUI`<div class="i-row"><div class="i-k">Раздел</div><div class="i-v">${esc(i.section)}</div></div>`);
  // откуда установлен: сборка + пак(и), давшие файлы (отзыв 5)
  const si = i.source_info;
  if (si) {
    const camp = campLabel(si.camp);
    const packs = (si.packs || []).map((p) =>
      `<span class="src-pack" title="${esc(p.unit)}">${esc(p.title || p.unit)}${p.role ? ' <span class="sub">· ' + esc(p.role) + '</span>' : ''}</span>`
    ).join(' <span class="sub">+</span> ');
    const note = (si.packs || []).length > 1
      ? trUI('<div class="sub">Файлы мода собраны из нескольких паков сборки по порядку установки: следующий пак перекрывает файлы предыдущего.</div>')
      : '';
    const choice = si.choice
      ? trUI('<div class="sub">Есть варианты из разных паков/сборок — переключатель «Вариант» выше.</div>') : '';
    rows.push(trUI`<div class="i-row"><div class="i-k">Откуда</div><div class="i-v">
      <span class="lbl lbl-${esc(si.camp)}" style="margin-left:0">${esc(camp)}</span> ${packs}${note}${choice}</div></div>`);
  }
  // ваши теги + заметка (редактируются прямо из карточки)
  const node = nodeByMid(mid);
  if (node) {
    const tags = node.tags || [];
    const tagHtml = tags.length
      ? tags.map((t) => trUI`<span class="utag" data-mid="${esc(mid)}" data-tag="${esc(t)}" title="Клик — редактировать теги">${esc(t)}</span>`).join(' ')
      : trUI('<span class="sub">нет</span>');
    rows.push(trUI`<div class="i-row"><div class="i-k">Ваши теги</div><div class="i-v">${tagHtml}
      <button class="mini card-tags" data-mid="${esc(mid)}" title="Изменить теги мода">✎ теги</button></div></div>`);
    const noteHtml = node.note ? para(node.note) : trUI('<span class="sub">нет</span>');
    rows.push(trUI`<div class="i-row"><div class="i-k">Заметка</div><div class="i-v">${noteHtml}
      <button class="mini card-note" data-mid="${esc(mid)}" title="Изменить заметку">✎ заметка</button></div></div>`);
    // 🔒 «не обновлять» — прямо из карточки (отзыв 1)
    const frz = !!node.frozen;
    if (node.managed_by_mercs) {
      rows.push(`<div class="i-row"><div class="i-k">Universe Mercs</div><div class="i-v">${trUI('Все четыре мода обновляются вместе. Блокировка одного приостанавливает обновление комплекта.')}</div></div>`);
    }
    rows.push(trUI`<div class="i-row"><div class="i-k">Обновления</div><div class="i-v">${frz
      ? trUI('<span class="badge b-frozen">🔒 не обновляется</span>')
      : trUI('<span class="sub">обновляется как обычно</span>')}
      <button class="mini card-freeze" data-mid="${esc(mid)}" title="${frz
        ? trUI('Вернуть мод в проверку обновлений')
        : trUI('Сохранять эту версию мода при проверке и установке обновлений.')}">${
        frz ? trUI('🔓 обновлять') : trUI('🔒 не обновлять')}</button>
      ${node.frozen_by_hidden ? trUI('<div class="sub">Причина: мод скрыт, а в настройках включено «скрытые моды не обновлять».</div>') : ''}</div></div>`);
  }
  rows.push(trUI`<div class="i-row"><div class="i-k">Расположение</div><div class="i-v"><code>${esc(i.location || '')}</code></div></div>`);
  const multi = i.variants && i.variants.length > 1;
  if (!i.installed) rows.push(`<div class="note" style="margin-top:8px">${multi
    ? trUI('Показан вариант из каталога — на диске может стоять другой.')
    : trUI('Мод ещё не установлен — показаны данные из каталога (без описания).')}</div>`);
  return rows.join('');
}
function renderModCard(card, mid, i) {
  card._info = i;                                   // для перерисовки после правки тегов/заметки
  card.querySelector('.mc-title-txt').textContent = i.name || mid.split('/').pop();
  const body = card.querySelector('.mc-body');
  body.innerHTML = cardInfoRows(i, mid);
  body.querySelectorAll('.info-var').forEach((el) =>
    el.onclick = () => { if (!el.classList.contains('on')) openModInfo(mid, el.dataset.key); });
  body.querySelectorAll('.card-tags, .utag').forEach((el) =>
    el.onclick = (e) => { e.stopPropagation(); editTagsFor(el.dataset.mid || mid); });
  body.querySelector('.card-note') && (body.querySelector('.card-note').onclick =
    (e) => { e.stopPropagation(); editNoteFor(mid); });
  const frzBtn = body.querySelector('.card-freeze');
  if (frzBtn) frzBtn.onclick = (e) => {
    e.stopPropagation();
    const node = nodeByMid(mid);
    const val = !(node && node.frozen);
    api().set_mod_frozen(mid, val).then(() => {
      toast(val ? trUI('🔒 мод исключён из обновлений') : trUI('🔓 мод снова обновляется'), 'ok');
      refreshTree().then(() => refreshCardMeta(mid));
    });
  };
}

// ───────── утилиты ─────────
// доступность: селектор фокусируемых элементов внутри модалки
const FOCUS_SEL = 'a[href],button:not([disabled]),input:not([disabled]):not([type=hidden]),'
  + 'select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
function focusables(root) {
  return [...root.querySelectorAll(FOCUS_SEL)]
    .filter((el) => el.offsetWidth || el.offsetHeight || el.getClientRects().length);
}
// ───────── обучающий тур ─────────
const HELP_URL_FALLBACK =
  'https://github.com/ArtYudin89/sr-mods-launcher/blob/master/README.md';
// Шаги тура: sel — CSS-селектор подсвечиваемого элемента (null = карточка по центру).
const TOUR_STEPS = [
  { sel: null, get title() { return trUI('Добро пожаловать!'); },
    get text() { return trUI('Это SR Mods Launcher — он скачивает, ставит, обновляет и организует моды для Space Rangers HD. Тур покажет всё по порядку: настройку игры, профили и сборки, добавление модов, список с тегами/заметками и запуск. Пройти можно за пару минут, а повторить — кнопкой 🎓 в любой момент.'); } },
  { sel: '#gamePath', get title() { return trUI('Папка игры'); },
    get text() { return trUI('Сначала укажите, где установлена игра (там лежит Rangers.exe). Моды ставятся в подпапку Mods. Клик по адресу — выбрать папку; лаунчер умеет и сам найти типовые пути Steam.'); } },
  { sel: '#profileSel', get title() { return trUI('Профиль модов'); },
    get text() { return trUI('Профиль — это сохранённый набор модов (база + список). Держите несколько под разные партии и переключайтесь здесь. Кнопка ＋ рядом открывает окно управления профилями — его посмотрим на следующем шаге.'); } },
  { sel: '#profileOverlay .modal', open: 'profile', get title() { return trUI('Окно профилей'); },
    get text() { return trUI('Здесь: список ваших профилей (клик — переключиться), «Пресеты» для быстрого старта — добавить в профиль СРАЗУ всю сборку (Redux / Universe / Original), создание нового профиля, а также 📥 загрузка присланного профиля и 📂 папка с файлами профилей. Профиль переносимый — можно отдать другому игроку.'); } },
  { sel: '.base-pick', get title() { return trUI('Базовая сборка'); },
    get text() { return trUI('Второй ряд шапки: базовая сборка, относительно которой проверяются обновления. «Авто» определит её по файлам в Mods (кнопка 🎯). Кнопка «Проверить обновления» находится над списком модов. Важно: сейвы привязаны к базе, посреди партии базу менять нельзя.'); } },
  { sel: '#addOverlay .modal', open: 'add', get title() { return trUI('Добавление модов'); },
    get text() { return trUI('Четыре способа. «⚡ Быстрый старт» — взять сборку целиком: движок и все её моды одной кнопкой; пока профиль пуст, эта вкладка открыта сразу. «🔎 По названию» — поиск по всему каталогу. «🗂 Сборка → Пак → Мод» — выбор по цепочке: вся сборка, только движок, только моды, отдельный пак или один мод. «🔗 По ссылке» — форк-мод по URL дескриптора. Выбранное попадает в очередь профиля, а ставится потом кнопкой «Установить моды».'); } },
  { sel: '#railToggle', get title() { return trUI('Фильтры и вид списка'); },
    get text() { return trUI('Левая панель: как группировать список (по папкам или по разделам ModuleInfo), поиск по имени/описанию, фильтры по состоянию, «только скрытые», «без тега» и чипы ваших тегов и меток сборок. Панель сворачивается кнопкой ▤.'); } },
  { sel: '#treeBody', get title() { return trUI('Список модов'); },
    get text() { return trUI('Все моды профиля и установленные на диске. Клик по строке — ВЫДЕЛИТЬ её (активная, подсветка — ею управляются «Связи» и карточка ⓘ). Галочка «В профиле» включает/выключает мод в наборе, «В игре» — подключён ли он в самой игре. У модов с несколькими версиями справа переключатель сборки (REDUX / UNI / имя пака) — можно выбрать, из какой сборки взять мод. В строке также дата мода (её можно выделить и скопировать). Пока профиль пуст, вместо списка здесь предлагают выбрать сборку целиком. Моды из поставки игры помечены «(поставляется с игрой)» и собраны в подгруппу «Идут с игрой» — их ставить не нужно, они уже в игре.'); } },
  { sel: '#treeBody', get title() { return trUI('Теги, заметки, скрытие'); },
    get text() { return trUI('Правый клик по моду: 🙈 скрыть из списка, 🏷 свои теги (по ним потом фильтровать — чипы кликабельны), 📝 личная заметка (значок 📝 у кнопки ⓘ, текст — при наведении). Всё это видно и в карточке ⓘ (подвижное окно, можно открыть несколько). Если выделено несколько модов — скрытие и теги применяются ко всем сразу.'); } },
  { sel: '#treeBody', get title() { return trUI('Массовый выбор'); },
    get text() { return trUI('Слева от строк — чекбоксы для массовых действий: отметьте несколько (Shift — диапазон, Ctrl — по одной), и правый клик применит действие ко всему выбору. «✖ Снять выбор» в тулбаре (или Esc) сбрасывает отметки. Выделение (подсветка) и выбор (галочки) — разные вещи: первое для просмотра, второе для пакетных операций.'); } },
  { sel: '#relWrap', get title() { return trUI('Связи мода'); },
    get text() { return trUI('Сворачиваемый список под основным. Выделите мод — здесь теми же строками появятся моды, которые он ТРЕБУЕТ, для которых он НУЖЕН и с которыми КОНФЛИКТУЕТ (в т.ч. односторонние конфликты — кто объявил конфликт с ним). Клик по связи — перейти к тому моду.'); } },
  { sel: '#modActions', get title() { return trUI('Установить и обновить'); },
    get text() { return trUI('«Установить моды» скачивает моды профиля. Для новых версий нажмите «Проверить обновления», затем «Обновить моды». Ваши правки сохранятся. При конфликте лаунчер предложит выбрать, какую версию файла оставить. Дополнительные действия находятся в меню «Ещё».'); } },
  { sel: '#compatBtn', get title() { return trUI('Проверка совместимости'); },
    get text() { return trUI('Покажет, всё ли в наборе согласовано: есть ли ровно одна база, на месте ли фиксы, нет ли конфликтов и незакрытых зависимостей, не сменилась ли база (предупреждение о сейвах). Ничего не меняет — только показывает, решение за вами.'); } },
  { sel: '.side-tabs', get title() { return trUI('Игра и Журнал'); },
    get text() { return trUI('Вкладка «Игра» переносит список подключённых модов из игры в профиль или из профиля в игру. Вкладка «Журнал» показывает ход работы лаунчера. Для диагностики включите «Подробный лог».'); } },
  { sel: '#settingsOverlay .modal', open: 'settings', get title() { return trUI('Настройки'); },
    get text() { return trUI('Здесь: папка игры и 🔄 проверка новой версии лаунчера; «тихий режим» обновлений; «полное описание в списке» и «показывать скрытые моды». В блоке «Дополнительно» — база профиля, порядок проверки обновлений по нескольким сборкам, репозиторий, GitHub-токен (нужен только для приватного) и дополнительные репозитории-форки. Обычно тут менять ничего не нужно.'); } },
  { sel: '#launchBtn', get title() { return trUI('Играть'); },
    get text() { return trUI('Запускает Space Rangers HD с текущими модами (перед запуском лаунчер выставит правильный порядок подключения, чтобы игра не ругалась). Это всё основное — можно начинать!'); } },
  { sel: '#helpBtn', get title() { return trUI('Справка и повтор'); },
    get text() { return trUI('Этот тур всегда можно запустить снова кнопкой 🎓, а краткую справку со ссылкой на полную инструкцию на GitHub — кнопкой ❔ рядом.'); } },
];
const BASIC_TOUR_STEPS = [
  { sel: null, get title() { return trUI('Скачать и начать играть'); },
    get text() { return trUI('Всего четыре действия: выбрать папку игры, добавить сборку, скачать её и нажать «Играть». Профили и отдельные моды можно освоить позже в подробном туре.'); } },
  { sel: '#gamePath', get title() { return trUI('1. Выберите папку игры'); },
    get text() { return trUI('Нажмите на адрес вверху и выберите папку, где лежит Rangers.exe. Если путь уже указан правильно, переходите дальше.'); } },
  { sel: '#addOverlay .modal', open: 'add', get title() { return trUI('2. Выберите сборку'); },
    get text() { return trUI('Нажмите «Добавить мод», откройте «Быстрый старт» и выберите сборку. Для полной установки оставьте галочку «добавить движок сборки», затем нажмите «Добавить».'); } },
  { sel: '#installBtn', get title() { return trUI('3. Скачайте моды'); },
    get text() { return trUI('Нажмите «Установить моды». Большая сборка скачивается долго: внизу видны текущий архив, объём и ход загрузки. Загрузку можно поставить на паузу и продолжить той же кнопкой.'); } },
  { sel: '#launchBtn', get title() { return trUI('4. Запустите игру'); },
    get text() { return trUI('Когда установка закончится, нажмите «Играть». Подробный тур всегда доступен по кнопке 🎓 вверху.'); } },
];
let tourIdx = 0;
let tourSteps = TOUR_STEPS;
// окна, которые тур открывает на своём шаге (чтобы показать их вживую), с функциями
// открытия; закрываются автоматически при переходе на другой шаг / завершении тура.
const TOUR_MODALS = {
  profile: { overlay: 'profileOverlay', open: openProfiles },
  add: { overlay: 'addOverlay', open: () => openAdd(tourSteps === BASIC_TOUR_STEPS ? {mode: 'quick'} : {}) },
  settings: { overlay: 'settingsOverlay', open: openSettings },
};
let _tourModal = null;   // ключ окна, открытого туром (или null)
function tourSyncModal(step) {
  const want = (step && step.open) || null;
  if (_tourModal && _tourModal !== want) {   // закрыть открытое туром чужое окно
    try { hide(TOUR_MODALS[_tourModal].overlay); } catch (e) {}
    _tourModal = null;
  }
  if (want && _tourModal !== want) {         // открыть окно текущего шага
    try { TOUR_MODALS[want].open(); } catch (e) {}
    _tourModal = want;
  }
}

function maybeAutoTour() {
  // при первом запуске сперва показываем экран читаемости (Размер текста/Масштаб/Контраст),
  // чтобы новичок с нечитаемым текстом мог настроить его ДО тура. «Продолжить» → тур.
  if (STATE && !STATE.tutorial_done) setTimeout(() => show('firstRunOverlay'), 500);
}
function startTour(mode = 'full') {
  tourSteps = mode === 'basic' ? BASIC_TOUR_STEPS : TOUR_STEPS;
  tourIdx = 0;
  $('tourOverlay').classList.remove('hidden');
  renderTourStep();
  setTimeout(() => { try { $('tourNext').focus(); } catch (e) {} }, 40);
}
function endTour() {
  tourSyncModal(null);                  // закрыть окно, если тур его открывал
  $('tourOverlay').classList.add('hidden');
  $('tourOverlay').style.background = '';
  if (STATE) STATE.tutorial_done = true;
  try { api().set_tutorial_done(true); } catch (e) {}
}
function tourGo(d) {
  const n = tourIdx + d;
  if (n < 0) return;
  if (n >= tourSteps.length) { endTour(); return; }
  tourIdx = n;
  renderTourStep();
}
function renderTourStep() {
  const step = tourSteps[tourIdx];
  tourSyncModal(step);                   // открыть/закрыть окно шага (настройки/профили/добавление)
  $('tourTipTitle').textContent = step.title;
  $('tourTipText').textContent = step.text;
  $('tourStep').textContent = trUI`Шаг ${tourIdx + 1} из ${tourSteps.length}`;
  $('tourPrev').style.display = tourIdx === 0 ? 'none' : '';
  $('tourNext').textContent = (tourIdx === tourSteps.length - 1) ? trUI('Готово ✓') : trUI('Далее →');
  // окно открыто скрывает фокус на своём первом поле — вернём фокус на кнопку тура,
  // чтобы навигация Enter/Tab оставалась на туре, а не внутри окна
  if (_tourModal) setTimeout(() => { try { $('tourNext').focus(); } catch (e) {} }, 60);
  const hi = $('tourHi'), tip = $('tourTip'), ov = $('tourOverlay');
  const el = step.sel ? document.querySelector(step.sel) : null;
  const zoom = parseFloat(getComputedStyle(document.documentElement).zoom) || 1;
  tip.style.maxHeight = Math.max(100, window.innerHeight / zoom - 16) + 'px';
  const physical = (el && (el.offsetWidth || el.offsetHeight)) ? el.getBoundingClientRect() : null;
  const r = physical ? Object.fromEntries(['left', 'top', 'right', 'bottom', 'width', 'height']
    .map((key) => [key, physical[key] / zoom])) : null;
  if (r) {
    // подсветка вокруг цели; затемнение фона делает box-shadow самой подсветки
    const pad = 6;
    hi.style.display = 'block';
    hi.style.left = (r.left - pad) + 'px';
    hi.style.top = (r.top - pad) + 'px';
    hi.style.width = (r.width + pad * 2) + 'px';
    hi.style.height = (r.height + pad * 2) + 'px';
    ov.style.background = '';
    positionTourTip(tip, r);
  } else {
    // без цели — карточка по центру, затемняем весь оверлей
    hi.style.display = 'none';
    ov.style.background = 'rgba(0,0,0,.62)';
    tip.style.transform = 'translate(-50%,-50%)';
    tip.style.left = '50%';
    tip.style.top = '50%';
  }
}
function positionTourTip(tip, r) {
  tip.style.transform = '';
  tip.style.left = '0px'; tip.style.top = '0px';        // показать для замера
  const tw = tip.offsetWidth, th = tip.offsetHeight;
  const zoom = parseFloat(getComputedStyle(document.documentElement).zoom) || 1;
  const vw = window.innerWidth / zoom, vh = window.innerHeight / zoom, gap = 14;
  let top = r.bottom + gap;                             // по умолчанию — под целью
  if (top + th > vh - 8) top = r.top - gap - th;        // не влезло снизу → над целью
  top = Math.max(8, Math.min(top, vh - th - 8));
  let left = r.left + r.width / 2 - tw / 2;             // по центру цели
  left = Math.max(8, Math.min(left, vw - tw - 8));
  tip.style.left = left + 'px';
  tip.style.top = top + 'px';
}
window.addEventListener('resize', () => {
  if (!$('tourOverlay').classList.contains('hidden')) renderTourStep();
});

const _trap = [];   // стек открытых модалок: {el, box, prev, handler} — для focus-trap и возврата фокуса
function show(id) {
  const el = $(id);
  const prev = document.activeElement;               // куда вернуть фокус при закрытии
  el.classList.remove('hidden');
  // доступность: при открытии окна ставим фокус на первое поле, иначе на первую кнопку —
  // чтобы можно было сразу печатать / подтвердить Enter, а не кликать мышью
  const box = el.querySelector('.modal, .popover, .ctx-menu') || el;
  const target = box.querySelector('input:not([type=hidden]),select,textarea')
    || box.querySelector('button');
  if (target) setTimeout(() => { try { target.focus(); } catch (e) {} }, 30);
  // focus-trap: Tab/Shift+Tab не выпускают фокус за пределы окна (циклично)
  const handler = (e) => {
    if (e.key !== 'Tab') return;
    const f = focusables(box);
    if (!f.length) return;
    const first = f[0], last = f[f.length - 1];
    const inside = box.contains(document.activeElement);
    if (e.shiftKey && (document.activeElement === first || !inside)) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && (document.activeElement === last || !inside)) { e.preventDefault(); first.focus(); }
  };
  el.addEventListener('keydown', handler);
  _trap.push({ el, box, prev, handler });
}
function hide(id) {
  const el = $(id);
  el.classList.add('hidden');
  // снять focus-trap этой модалки и вернуть фокус туда, где он был до открытия
  const i = _trap.map((t) => t.el).lastIndexOf(el);
  if (i >= 0) {
    const t = _trap.splice(i, 1)[0];
    el.removeEventListener('keydown', t.handler);
    try { if (t.prev && document.contains(t.prev)) t.prev.focus(); } catch (e) {}
  }
}
function confirmBox(title, html, onOk, onCancel, opts) {
  opts = opts || {};
  $('confirmTitle').textContent = title;
  $('confirmBody').innerHTML = html;
  const ok = $('confirmOk');
  const cancel = $('confirmCancel');
  ok.style.display = opts.okHidden ? 'none' : '';
  ok.textContent = opts.okLabel || trUI('Продолжить');
  cancel.textContent = opts.cancelLabel || trUI('Отмена');
  ok.classList.toggle('danger', !!opts.okDanger);
  // okSwap: переставить кнопку согласия в ПРОТИВОПОЛОЖНОЕ место (для второго
  // подтверждения опасных действий) — чтобы случайный двойной клик не «протолкнул» оба
  ok.parentElement.style.flexDirection = opts.okSwap ? 'row-reverse' : '';
  show('confirmOverlay');
  // Фокус уводим внутрь подтверждения: иначе он остаётся на кнопке под ним (напр. ✕
  // профиля в окне профилей) и Enter/Esc этого окна до подтверждения не доходят.
  try { (opts.okHidden ? cancel : ok).focus(); } catch (e) {}
  const done = (fn) => { hide('confirmOverlay'); $('confirmOverlay').onkeydown = null; if (fn) fn(); };
  ok.onclick = () => done(onOk);
  cancel.onclick = () => done(onCancel);
  // Enter подтверждает (кроме многострочных полей), Esc отменяет — без мыши
  // stopPropagation обязателен: иначе Escape, погасив подтверждение, всплывёт до
  // document и закроет ещё и модалку под ним (окно профилей) — одним нажатием два окна
  $('confirmOverlay').onkeydown = (e) => {
    if (e.key === 'Enter' && e.target.tagName !== 'TEXTAREA' && !opts.okHidden) {
      e.preventDefault(); e.stopPropagation(); done(onOk);
    } else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); done(onCancel); }
  };
}
// модальный ввод строки/текста (замена window.prompt, которого нет в pywebview).
// Возвращает Promise<string> (значение) или Promise<null> при отмене.
function promptModal(title, hint, initial, multiline, opts) {
  opts = opts || {};
  return new Promise((resolve) => {
    $('promptTitle').textContent = title;
    $('promptHint').textContent = hint || '';
    $('promptHint').style.display = hint ? '' : 'none';
    const inp = $('promptInput'), area = $('promptArea');
    const field = multiline ? area : inp;
    const other = multiline ? inp : area;
    other.style.display = 'none';
    field.style.display = '';
    field.value = initial || '';
    // чипы существующих значений (теги): клик добавляет значение в поле через запятую
    const chipsBox = $('promptChips');
    if (chipsBox) {
      const chips = opts.chips || [];
      if (chips.length) {
        chipsBox.style.display = '';
        chipsBox.innerHTML = trUI('<span class="sub">Существующие теги (клик — добавить):</span><br>') +
          chips.map((t) => `<button type="button" class="chip-pick" data-tag="${esc(t)}">${esc(t)}</button>`).join('');
        chipsBox.querySelectorAll('.chip-pick').forEach((b) => b.onclick = () => {
          const parts = field.value.split(',').map((s) => s.trim()).filter(Boolean);
          const t = b.dataset.tag;
          if (!parts.some((p) => p.toLowerCase() === t.toLowerCase())) parts.push(t);
          field.value = parts.join(', ');
          try { field.focus(); } catch (e) {}
        });
      } else { chipsBox.style.display = 'none'; chipsBox.innerHTML = ''; }
    }
    show('promptOverlay');
    setTimeout(() => { try { field.focus(); field.select && field.select(); } catch (e) {} }, 40);
    const done = (val) => { hide('promptOverlay'); $('promptOverlay').onkeydown = null; resolve(val); };
    $('promptOk').onclick = () => done(field.value);
    $('promptCancel').onclick = () => done(null);
    $('promptOverlay').onkeydown = (e) => {
      // однострочное — Enter сохраняет; многострочное (заметка) — Ctrl/Cmd+Enter (обычный
      // Enter переносит строку); Esc отменяет
      if (e.key === 'Enter' && (!multiline || e.ctrlKey || e.metaKey)) { e.preventDefault(); done(field.value); }
      else if (e.key === 'Escape') { e.preventDefault(); done(null); }
    };
  });
}
// ───────── подсказки «?» ─────────
// Значки «?» рядом с названиями настроек раньше жили на одном лишь title: наведи и жди.
// По клику не происходило ничего — и это читалось как «кнопка сломана» (отзыв 2).
// Теперь клик открывает нормальную плашку с тем же текстом (Esc / клик мимо — закрыть).
function closeHelpTip() {
  const t = document.getElementById('helpTip');
  if (t) t.remove();
}
function openHelpTip(el) {
  const txt = window.LauncherI18n.attribute(el, 'title');
  if (!txt) return;
  const wasOpen = document.getElementById('helpTip');
  closeHelpTip();
  if (wasOpen && wasOpen._src === el) return;        // повторный клик по тому же «?» — закрыть
  el.dataset.help = txt;
  el.removeAttribute('title');                       // чтобы браузерная подсказка не мешала
  const tip = document.createElement('div');
  tip._src = el;
  tip.id = 'helpTip';
  tip.className = 'help-tip';
  const html = esc(txt).split('\n').join('<br>');
  tip.innerHTML = `<div class="help-tip-txt">${html}</div>`
    + trUI('<button class="help-tip-x" title="Закрыть">✕</button>');
  document.body.appendChild(tip);
  const r = el.getBoundingClientRect();
  const w = tip.offsetWidth, h = tip.offsetHeight;
  let left = Math.min(r.left, window.innerWidth - w - 10);
  let top = r.bottom + 6;
  if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 6);
  tip.style.left = Math.max(8, left) + 'px';
  tip.style.top = top + 'px';
  tip.querySelector('.help-tip-x').onclick = closeHelpTip;
}
document.addEventListener('click', (e) => {
  const q = e.target.closest && e.target.closest('.help-q');
  if (q) { e.preventDefault(); e.stopPropagation(); openHelpTip(q); return; }
  if (!(e.target.closest && e.target.closest('#helpTip'))) closeHelpTip();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') { closeHelpTip(); return; }
  const q = (e.key === 'Enter' || e.key === ' ') && e.target.classList
    && e.target.classList.contains('help-q');
  if (q) { e.preventDefault(); openHelpTip(e.target); }
});

function toast(msg, kind) {
  msg = uiMessage(msg);
  const t = document.createElement('div');
  t.className = 'toast' + (kind ? ' ' + kind : '');
  t.textContent = msg;
  $('toastWrap').appendChild(t);
  setTimeout(() => { t.style.opacity = '0'; setTimeout(() => t.remove(), 300); }, 2600);
}
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
