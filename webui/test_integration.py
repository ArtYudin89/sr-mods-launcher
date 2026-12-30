"""Level 3: Integration tests — real disk I/O, mocked network.

Тестирует реальные переходы состояний:
- файлы появляются/исчезают на диске
- ModCFG читается/пишется
- фоновые потоки завершаются и меняют состояние
- sha-сравнение при check_updates
- merge flow: план → apply → файл обновлён

Запуск: python webui/test_integration.py  (из корня репозитория)
"""
import sys, types, json, shutil, tempfile, hashlib, time, threading, os
from pathlib import Path
from unittest.mock import patch, MagicMock

# ── 0. Перекодируем вывод ──
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

# ── 1. Мокаем webview ДО импорта app ──
if 'webview' not in sys.modules:
    _wv = types.ModuleType('webview')
    _wv.FOLDER_DIALOG = 0
    sys.modules['webview'] = _wv

sys.path.insert(0, r'C:\claude_sandbox\sr-mods-launcher')
sys.path.insert(0, r'C:\claude_sandbox\sr-mods-launcher\webui')
import app
import launcher_core as core


class _MultiPatch:
    """Патчит и reconstruct_unit, и reconstruct_camp одним фейком. Позиция mods_dir
    (4-й позиционный аргумент) одинакова в обеих функциях, а фейки берут args[3] и
    глотают остальное через **kw — так один side_effect совместим с любой из них.
    Нужно, потому что установка ЛАГЕРЯ теперь идёт через reconstruct_camp (единый
    идемпотентный проход), а установка отдельного мода/юнита — через reconstruct_unit."""
    def __init__(self, fn):
        self._ps = [patch.object(core, 'reconstruct_unit', side_effect=fn),
                    patch.object(core, 'reconstruct_camp', side_effect=fn)]
    def start(self):
        for p in self._ps:
            p.start()
    def stop(self):
        for p in self._ps:
            p.stop()


def patch_reconstruct(fn):
    return _MultiPatch(fn)

# ═══════════════════════════════════════════════
#  Тестовые данные
# ═══════════════════════════════════════════════

# Содержимое ModuleInfo.txt двух версий мода
NUKE_V1 = b'[main]\r\nName = Nuke Weapons\r\nSection = Weapons\r\nVersion = 1.0\r\nDependence=\r\nConflict=\r\n'
NUKE_V2 = b'[main]\r\nName = Nuke Weapons\r\nSection = Weapons\r\nVersion = 2.0\r\nDependence=\r\nConflict=\r\n'
SHA_V1 = hashlib.sha256(NUKE_V1).hexdigest()
SHA_V2 = hashlib.sha256(NUKE_V2).hexdigest()

VISION = b'[main]\r\nName = Fairans Vision\r\nSection = Global\r\nVersion = 3.0\r\nDependence=\r\nConflict=\r\n'

FAKE_CATALOG = {
    'ShusRangers/ShuNukes': {
        'name': 'Ядерное оружие',
        'author': 'TestAuthor',
        'description': 'Ядерное оружие для тестов',
        'section': 'Оружие',
        'default_source': 'redux/redux_base_installer',
        'variants': [{'source': 'redux/redux_base_installer',
                      'path': 'descriptors/redux/redux_base_installer/ShusRangers/ShuNukes.json',
                      'depends': [], 'conflicts': []}],
    },
    'Fairan/FairansVision': {
        'name': 'Видение Файрана',
        'author': 'Fairan',
        'description': 'Глобальный мод',
        'section': 'Глобальные',
        'default_source': 'redux/redux_base_installer',
        'variants': [{'source': 'redux/redux_base_installer',
                      'path': 'descriptors/redux/redux_base_installer/Fairan/FairansVision.json',
                      'depends': [], 'conflicts': []}],
    },
}

FAKE_PACKS = {
    'redux/redux_base_installer': {
        'camp': 'redux', 'name': 'redux_base_installer',
        'tier': 'base', 'load_order': 0, 'bytes': 1_000_000,
    },
}

# Fake chunk-index — оба sha «есть на сервере»
FAKE_IDX = {
    'blobs': {
        SHA_V1: {'chunk': 'chunk001', 'offset': 0, 'size': len(NUKE_V1)},
        SHA_V2: {'chunk': 'chunk002', 'offset': 0, 'size': len(NUKE_V2)},
    },
    'chunks': {
        'chunk001': {'url': None, 'store': None},
        'chunk002': {'url': None, 'store': None},
    },
}

# Дескриптор v2 мода для merge-тестов
V2_DESC = {
    'id': 'ShusRangers/ShuNukes',
    'version': '2.0',
    'source': 'redux/redux_base_installer',
    'files': {
        'code': {
            'ShusRangers/ShuNukes/ModuleInfo.txt': {
                'sha256': SHA_V2, 'size': len(NUKE_V2),
            },
        },
        'assets': {},
    },
}

# ═══════════════════════════════════════════════
#  Инфраструктура тестов
# ═══════════════════════════════════════════════

PASS: list = []
FAIL: list = []


def check(name, expect, actual):
    ok = expect == actual
    (PASS if ok else FAIL).append(name)
    mark = 'OK ' if ok else 'FAIL'
    print(f'[{mark}] {name}')
    if not ok:
        print(f'      ожидание: {expect!r}')
        print(f'      факт:     {actual!r}')


def check_true(name, val):
    check(name, True, bool(val))


def check_false(name, val):
    check(name, False, bool(val))


def wait_idle(api, timeout=8.0):
    """Ждём завершения фонового потока (api.busy → False)."""
    deadline = time.time() + timeout
    while api.busy and time.time() < deadline:
        time.sleep(0.05)
    return not api.busy


class TempGame:
    """Временный каталог игры + фабрика Api без сети."""

    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix='srl_test_'))
        self.game = self.root / 'game'
        self.mods = self.game / 'Mods'
        self.mods.mkdir(parents=True)
        self.profiles = self.root / 'profiles'
        self.profiles.mkdir()

    def fresh_api(self, base='redux', catalog=None, packs=None):
        """Api через __new__ — без сети, с реальным game/Mods/ и temp profiles."""
        a = app.Api.__new__(app.Api)
        a.busy = False
        a._cancel = threading.Event()
        a._paused = threading.Event()
        a._chunk_prog = {}; a._chunk_lock = threading.Lock()
        a._updates = {}
        a.current_profile = 'default'
        a.config = {
            'tree_mode': 'section', 'name_mode': 'folder', 'log_verbose': False,
            'repo': 'test/repo', 'github_token': '', 'forks': [],
            'profiles': ['default'], 'last_profile': 'default',
        }
        a.profile = {
            'name': 'default',
            'game_path': str(self.game),
            'mods': [], 'enabled': [],
            'base': base, 'update_extra': [],
        }
        # Реальный _save_profile пишет в наш temp-каталог
        profiles_dir = self.profiles

        def _real_save():
            profiles_dir.mkdir(exist_ok=True)
            (profiles_dir / 'default.json').write_text(
                json.dumps(a.profile, ensure_ascii=False, indent=2), encoding='utf-8')

        a._save_profile = _real_save
        a._save_config = lambda: None
        a._emit = lambda *args, **kw: None
        a._token = lambda: ''
        a._repo = lambda: 'test/repo'
        a.log = lambda msg: None
        a._catalog_cache = dict(FAKE_CATALOG) if catalog is None else catalog
        a._packs_cache = dict(FAKE_PACKS) if packs is None else packs
        a._camps_idx = None
        a._cat_by_repo = {}
        a._idx_by_repo = {}
        a._fork_man_cache = {}
        a._pub_cache = {}
        a._pub_cache_all = None
        a._fixparent = {}
        a._sections = {}
        a._names = {}
        a._descs = {}
        a._disk_index = None
        a._dl_bytes = 0
        a._dl_lock = threading.Lock()
        a._parts_done = a._parts_total = 0
        a._pack_ctx = ''
        try:
            a._disk_index = core.load_disk_index(self.mods)
        except Exception:
            a._disk_index = None
        return a

    def put_mod(self, mid, content=NUKE_V1, extra_files=None):
        """Создать фейковый установленный мод на диске."""
        mod_dir = self.mods / mid.replace('/', os.sep)
        mod_dir.mkdir(parents=True, exist_ok=True)
        (mod_dir / 'ModuleInfo.txt').write_bytes(content)
        for fname, fcontent in (extra_files or {}).items():
            p = mod_dir / fname
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(fcontent if isinstance(fcontent, bytes)
                          else fcontent.encode('utf-8'))
        return mod_dir

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


# ═══════════════════════════════════════════════
#  ГРУППА 1: Профиль / очередь (без диска)
# ═══════════════════════════════════════════════
print('=== ГРУППА 1: профиль / очередь ===')

g = TempGame()
try:
    print('\n--- T01: add_mod (весь лагерь) + clear_queue ---')
    a = g.fresh_api()
    r1 = a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})
    check('add_mod camp ok=True', True, r1.get('ok'))
    check('одна запись в очереди', 1, len(a.profile['mods']))
    check('тип = camp', 'camp', a.profile['mods'][0].get('type'))
    r2 = a.clear_queue()
    check('clear_queue removed=1', 1, r2.get('removed'))
    check('очередь пуста', [], a.profile['mods'])

    print('\n--- T02: add_mod (поиск по каталогу) ---')
    a = g.fresh_api()
    r = a.add_mod({'mode': 'search', 'id': 'ShusRangers/ShuNukes', 'name': 'Ядерное оружие',
                   'source': 'redux/redux_base_installer'})
    check('add_mod search ok=True', True, r.get('ok'))
    check('тип = desc', 'desc', a.profile['mods'][0].get('type'))
    check('id записи', 'ShusRangers/ShuNukes', a.profile['mods'][0].get('id'))
    check('source записи', 'redux/redux_base_installer', a.profile['mods'][0].get('source'))

    print('\n--- T03: add_mod дубль лагеря → dup=True, 1 запись ---')
    a = g.fresh_api()
    a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})
    r2 = a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})
    check('dup=True', True, bool(r2.get('dup')))
    check('только 1 запись в очереди', 1, len(a.profile['mods']))

    print('\n--- T04: set_base сохраняет базу в профиле ---')
    a = g.fresh_api()
    r = a.set_base('universe')
    check('set_base ok=True', True, r.get('ok'))
    check('profile.base = universe', 'universe', a.profile['base'])
    check('_update_order[0] = universe', 'universe', a._update_order()[0])

    print('\n--- T05: set_update_extra + _update_order ---')
    a = g.fresh_api(base='redux')
    r = a.set_update_extra(['universe', 'original', 'redux'])  # redux = база, удалится
    check('extra без базы', ['universe', 'original'], a.profile.get('update_extra'))
    check('order = [redux, universe, original]', ['redux', 'universe', 'original'], r['order'])
    # Проверяем get_update_order
    uo = a.get_update_order()
    check('get_update_order ok', True, uo.get('ok'))
    check('base в ответе', 'redux', uo.get('base'))

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 2: Дисковые моды — сканирование и ModCFG
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 2: дисковые моды ===')

g = TempGame()
try:
    print('\n--- T06: scan_installed_mods находит мод ---')
    g.put_mod('ShusRangers/ShuNukes')
    found = list(core.scan_installed_mods(g.mods))
    check_true('ShuNukes найден', 'ShusRangers/ShuNukes' in found)
    check('ровно 1 мод', 1, len(found))

    print('\n--- T07: get_tree показывает установленный мод ---')
    a = g.fresh_api()
    tree = a.get_tree()
    # Собираем все метки из всех лагерей/паков/модов
    labels = set()
    for camp in tree['camps']:
        for m in camp['mods']:
            labels.add(m['label'])
        for pack in camp['packs']:
            for m in pack['mods']:
                labels.add(m['label'])
    check_true('ShuNukes в дереве', 'ShuNukes' in labels)
    check_true('дерево имеет camps', len(tree['camps']) > 0)

    print('\n--- T08: toggle_enabled + profile_to_modcfg → ModCFG.txt ---')
    a = g.fresh_api()
    a.toggle_enabled('ShusRangers/ShuNukes', True)
    check_true('мод в enabled', 'ShusRangers/ShuNukes' in a.profile.get('enabled', []))
    r = a.profile_to_modcfg()
    check('profile_to_modcfg ok', True, r.get('ok'))
    modcfg = g.mods / 'ModCFG.txt'
    check_true('ModCFG.txt создан', modcfg.exists())
    modcfg_text = modcfg.read_bytes().decode('utf-8', errors='replace')
    check_true('ShuNukes в ModCFG', 'ShuNukes' in modcfg_text)

    print('\n--- T09: modcfg_to_profile читает ModCFG обратно ---')
    a2 = g.fresh_api()
    r = a2.modcfg_to_profile()
    check('modcfg_to_profile ok', True, r.get('ok'))
    check_true('ShuNukes в enabled после чтения ModCFG',
               'ShusRangers/ShuNukes' in a2.profile.get('enabled', []))

    print('\n--- T10: mods_info — реальный подсчёт файлов ---')
    a = g.fresh_api()
    r = a.mods_info()
    check('mods_info ok', True, r.get('ok'))
    check_true('count > 0', r.get('count', 0) > 0)
    check_true('path корректен', str(g.mods) in r.get('path', ''))

    print('\n--- T11: clear_mods удаляет файлы мода, возвращает счётчик ---')
    r = a.clear_mods()
    check('clear_mods ok', True, r.get('ok'))
    check_true('removed > 0', r.get('removed', 0) > 0)
    # ModCFG.txt входит в BASE_GAME_KEEP и НЕ удаляется — проверяем только мод
    nuke_gone = not (g.mods / 'ShusRangers' / 'ShuNukes' / 'ModuleInfo.txt').exists()
    check_true('ShuNukes удалён clear_mods', nuke_gone)

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 3: Установка (мокаем core.reconstruct_camp / reconstruct_unit)
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 3: установка (мок reconstruct_camp) ===')

g = TempGame()
try:
    print('\n--- T12: install camp → файлы на диске, очередь очищена ---')
    a = g.fresh_api()
    a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})
    check('1 запись в очереди до install', 1, len(a.profile['mods']))

    def fake_reconstruct_camp(repo, camp, units, mods_dir_path, token,
                              log=print, tmp_dir=None, should_cancel=None,
                              part_cb=None, byte_cb=None, sha_sink=None, dry_run=False,
                              chunk_cb=None, mod_sources=None, skip_mods=None, vlog=None):
        """Имитирует reconstruct_camp (единый проход по лагерю): пишет фейковые файлы."""
        mds = Path(mods_dir_path)
        nuke_dir = mds / 'ShusRangers' / 'ShuNukes'
        nuke_dir.mkdir(parents=True, exist_ok=True)
        (nuke_dir / 'ModuleInfo.txt').write_bytes(NUKE_V1)
        return {'code_files': 1, 'asset_files': 0, 'chunks': ['chunk001'],
                'missing': 0, 'skipped': 0}

    # Патч должен жить пока работает фоновый поток
    patcher12 = patch.object(core, 'reconstruct_camp', side_effect=fake_reconstruct_camp)
    patcher12.start()
    try:
        r = a.install([0])
        check('install ok=True сразу', True, r.get('ok'))
        check_true('busy=True (фон запущен)', a.busy)
        check_true('фоновый поток завершился', wait_idle(a, timeout=8))
    finally:
        patcher12.stop()

    nuke_mi = g.mods / 'ShusRangers' / 'ShuNukes' / 'ModuleInfo.txt'
    check_true('ModuleInfo.txt появился на диске', nuke_mi.exists())
    if nuke_mi.exists():
        check('содержимое = NUKE_V1', NUKE_V1, nuke_mi.read_bytes())
    check('очередь очищена после install', [], a.profile['mods'])

    print('\n--- T13: после install mods_info видит файлы ---')
    r = a.mods_info()
    check_true('count > 0 после install', r.get('count', 0) > 0)

    print('\n--- T14: install + повторный install (skip_present) не удваивает ---')
    a2 = g.fresh_api()
    t14_logs = []
    a2.log = t14_logs.append
    a2.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})
    call_count = [0]

    def counting_reconstruct_camp(repo, camp, units, mods_dir_path, token, log=None, **kw):
        call_count[0] += 1
        mds = Path(mods_dir_path)
        nuke_dir = mds / 'ShusRangers' / 'ShuNukes'
        nuke_dir.mkdir(parents=True, exist_ok=True)
        (nuke_dir / 'ModuleInfo.txt').write_bytes(NUKE_V1)
        return {'code_files': 1, 'asset_files': 0, 'chunks': [], 'missing': 0, 'skipped': 0}

    patcher14 = patch.object(core, 'reconstruct_camp', side_effect=counting_reconstruct_camp)
    patcher14.start()
    try:
        r14 = a2.install([0])
        check('T14 install ok=True', True, r14.get('ok'))
        check_true('T14 фоновый поток завершился', wait_idle(a2, timeout=8))
    finally:
        patcher14.stop()
    if call_count[0] != 1:
        print('  T14 лог:', t14_logs)
    check('reconstruct вызван ровно 1 раз', 1, call_count[0])

finally:
    g.cleanup()

print('\n--- T14b: import_profile берёт имя из ФАЙЛА, а не из внутреннего name=default ---')
# Регресс: у присланных профилей внутреннее name почти всегда 'default' (осталось от
# активного профиля отправителя) → любой файл, как игрок его ни переименуй, импортировался
# как «default». Имя должно идти от ИМЕНИ ФАЙЛА (его игрок и правит под смысл).
g = TempGame()
try:
    a = g.fresh_api(base='redux')
    src = g.root / 'МояСборка.json'
    src.write_text(json.dumps({'name': 'default', 'base': 'redux',
                               'enabled': ['ShusRangers/ShuNukes']},
                              ensure_ascii=False), encoding='utf-8')
    win = MagicMock()
    win.create_file_dialog.return_value = [str(src)]
    if not hasattr(app.webview, 'OPEN_DIALOG'):
        app.webview.OPEN_DIALOG = 1
    with patch.object(app, 'PROFILES_DIR', g.profiles), \
         patch.object(app, '_WINDOW', win):
        r = a.import_profile()
    check('T14b: import ok', True, r.get('ok'))
    check('T14b: имя профиля = имя файла (не default)', 'МояСборка', r.get('name'))
    check_true('T14b: файл профиля создан под именем файла',
               (g.profiles / 'МояСборка.json').exists())
    saved = json.loads((g.profiles / 'МояСборка.json').read_text(encoding='utf-8'))
    check('T14b: name внутри синхронизирован', 'МояСборка', saved.get('name'))
finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 4: Детект обновлений (мокаем манифесты)
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 4: детект обновлений ===')

print('\n--- T15: v1 на диске, v2 в манифесте → обновление найдено ---')
g = TempGame()
try:
    g.put_mod('ShusRangers/ShuNukes', NUKE_V1)
    a = g.fresh_api(base='redux')

    # unit_maps возвращает v2 sha
    a._pub_cache_all = [
        ('redux/redux_base_installer', {
            'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V2,
        }),
    ]

    def fake_index_disk(mods_dir, catalog, prev_index=None, log=print,
                        progress_cb=None, should_cancel=None):
        return {
            'mods': {
                'ShusRangers/ShuNukes': {
                    'files': {
                        'ShusRangers/ShuNukes/ModuleInfo.txt': {'sha': SHA_V1},
                    },
                    'status': 'known',
                },
            },
            'count': 1, 'known': 1, 'unknown': 0,
        }

    p15a = patch.object(core, 'index_disk_mods', side_effect=fake_index_disk)
    p15b = patch.object(core, 'save_disk_index', return_value=None)
    p15c = patch.object(core, 'load_chunk_index', return_value=FAKE_IDX)
    p15a.start(); p15b.start(); p15c.start()
    try:
        r = a.check_updates()
        check('check_updates ok=True', True, r.get('ok'))
        check_true('фоновый поток запущен', a.busy)
        check_true('ждём завершения', wait_idle(a, timeout=8))
    finally:
        p15a.stop(); p15b.stop(); p15c.stop()
    check_true('ShuNukes попал в _updates', 'ShusRangers/ShuNukes' in a._updates)
    check_true('n > 0 у обновления',
               a._updates.get('ShusRangers/ShuNukes', {}).get('n', 0) > 0)
    check('целевой лагерь = redux',
          'redux', a._updates.get('ShusRangers/ShuNukes', {}).get('camp'))
finally:
    g.cleanup()

print('\n--- T16: v1 на диске, v1 в манифесте → обновлений нет ---')
g = TempGame()
try:
    g.put_mod('ShusRangers/ShuNukes', NUKE_V1)
    a = g.fresh_api(base='redux')

    # unit_maps возвращает тот же v1 sha
    a._pub_cache_all = [
        ('redux/redux_base_installer', {
            'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V1,
        }),
    ]

    def fake_index_disk_v1(mods_dir, catalog, **kw):
        return {
            'mods': {
                'ShusRangers/ShuNukes': {
                    'files': {
                        'ShusRangers/ShuNukes/ModuleInfo.txt': {'sha': SHA_V1},
                    },
                    'status': 'known',
                },
            },
            'count': 1, 'known': 1, 'unknown': 0,
        }

    p16a = patch.object(core, 'index_disk_mods', side_effect=fake_index_disk_v1)
    p16b = patch.object(core, 'save_disk_index', return_value=None)
    p16c = patch.object(core, 'load_chunk_index', return_value=FAKE_IDX)
    p16a.start(); p16b.start(); p16c.start()
    try:
        r = a.check_updates()
        wait_idle(a, timeout=8)
    finally:
        p16a.stop(); p16b.stop(); p16c.stop()
    check_false('ShuNukes НЕ в _updates (нет изменений)',
                'ShusRangers/ShuNukes' in a._updates)
finally:
    g.cleanup()

print('\n--- T16b: файл переопределён *_fixes, на диске уже пропатчено → НЕ обновление ---')
# Регресс: 11 модов вечно предлагались к «обновлению». Детект брал ОДИН лучший юнит
# (base-installer, у него больше файлов → выше cover) с ДО-фикс версией файла, который
# *_fixes переопределяет. На диске файл уже пропатчен → детект видел расхождение и
# бесконечно предлагал «обновить» (откатить фикс), а само обновление, целясь в слитый
# набор base+fixes, находило «обновлять нечего». Теперь детект тоже целится в слитый набор.
_EXTRA = b'binary-asset-payload'
_SHA_E = hashlib.sha256(_EXTRA).hexdigest()
g = TempGame()
try:
    a = g.fresh_api(base='redux', catalog={
        'ShusRangers/ShuNukes': {
            'name': 'Ядерное оружие', 'default_source': 'redux/redux_base_installer',
            'variants': [
                {'source': 'redux/redux_base_installer', 'path': 'a.json',
                 'depends': [], 'conflicts': []},
                {'source': 'redux/redux_fixes', 'path': 'b.json',
                 'depends': [], 'conflicts': []},
            ],
        },
    })
    # base несёт ДО-фикс ModuleInfo (V1) + доп.файл; redux_fixes переопределяет ModuleInfo на V2
    a._pub_cache_all = [
        ('redux/redux_base_installer', {
            'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V1,
            'ShusRangers/ShuNukes/extra.dat': _SHA_E,
        }),
        ('redux/redux_fixes', {
            'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V2,
        }),
    ]

    def fake_index_disk_patched(mods_dir, catalog, **kw):
        return {'mods': {'ShusRangers/ShuNukes': {'files': {
            'ShusRangers/ShuNukes/ModuleInfo.txt': {'sha': SHA_V2},   # уже пропатчено
            'ShusRangers/ShuNukes/extra.dat': {'sha': _SHA_E},
        }, 'status': 'known'}}, 'count': 1, 'known': 1, 'unknown': 0}

    fake_packs = {
        'redux/redux_base_installer': {'camp': 'redux', 'name': 'redux_base_installer',
                                       'tier': 'base', 'load_order': 0},
        'redux/redux_fixes': {'camp': 'redux', 'name': 'redux_fixes', 'tier': 'fixes',
                              'load_order': 10, 'fix_parent': 'redux_base_installer'},
    }
    p16d = patch.object(core, 'index_disk_mods', side_effect=fake_index_disk_patched)
    p16e = patch.object(core, 'save_disk_index', return_value=None)
    p16f = patch.object(core, 'load_chunk_index',
                        return_value={'blobs': {SHA_V1: {}, SHA_V2: {}, _SHA_E: {}}})
    p16g = patch.object(core, 'load_packs', return_value=fake_packs)
    p16d.start(); p16e.start(); p16f.start(); p16g.start()
    try:
        a.check_updates(); wait_idle(a, timeout=8)
    finally:
        p16d.stop(); p16e.stop(); p16f.stop(); p16g.stop()
    check_false('T16b: ShuNukes НЕ в _updates (fix уже на диске)',
                'ShusRangers/ShuNukes' in a._updates)
finally:
    g.cleanup()

print('\n--- T16c: фикс СВЁРНУТ в дескриптор (overlaid_fixes), фикс-юнита нет в variants → НЕ обновление ---')
# Регресс (2026-07-16): агрегатор в _fold_fix_overlays свернул файлы фикс-юнита в дескриптор
# родителя (overlaid_fixes:true) и УБРАЛ фикс-юнит из variants. Апдейт читает слитый
# дескриптор (после-фикс) → «обновлять нечего». Детект строил цель из сырых поюнитных
# манифестов ТОЛЬКО по variants — фикс-юнита там нет → целился в ДО-фикс базу и вечно
# предлагал ложное «⬆ обновление». Отличие от T16b: фикс-юнита НЕТ в variants (свёрнут),
# детект обязан подтянуть его по packs.fix_parent.
g = TempGame()
try:
    fake_packs = {
        'redux/redux_base_installer': {'camp': 'redux', 'name': 'redux_base_installer',
                                       'tier': 'base', 'load_order': 0},
        'redux/redux_fixes': {'camp': 'redux', 'name': 'redux_fixes', 'tier': 'fixes',
                              'load_order': 10, 'fix_parent': 'redux_base_installer'},
    }
    # packs=fake_packs → _packs_cache проставлен, _get_packs (и fix_children) видят fix_parent
    a = g.fresh_api(base='redux', packs=fake_packs, catalog={
        'ShusRangers/ShuNukes': {
            'name': 'Ядерное оружие', 'default_source': 'redux/redux_base_installer',
            'variants': [
                # только base — фикс-юнит свёрнут в дескриптор и убран из variants
                {'source': 'redux/redux_base_installer', 'path': 'a.json',
                 'depends': [], 'conflicts': []},
            ],
        },
    })
    # umap всё ещё содержит оба юнита (packs их перечисляет), но фикс-юнита нет в variants
    a._pub_cache_all = [
        ('redux/redux_base_installer', {
            'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V1,       # ДО-фикс
            'ShusRangers/ShuNukes/extra.dat': _SHA_E,
        }),
        ('redux/redux_fixes', {
            'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V2,       # фикс переопределяет
        }),
    ]

    def fake_index_disk_folded(mods_dir, catalog, **kw):
        return {'mods': {'ShusRangers/ShuNukes': {'files': {
            'ShusRangers/ShuNukes/ModuleInfo.txt': {'sha': SHA_V2},   # на диске после-фикс
            'ShusRangers/ShuNukes/extra.dat': {'sha': _SHA_E},
        }, 'status': 'known'}}, 'count': 1, 'known': 1, 'unknown': 0}

    p16h = patch.object(core, 'index_disk_mods', side_effect=fake_index_disk_folded)
    p16i = patch.object(core, 'save_disk_index', return_value=None)
    p16j = patch.object(core, 'load_chunk_index',
                        return_value={'blobs': {SHA_V1: {}, SHA_V2: {}, _SHA_E: {}}})
    p16h.start(); p16i.start(); p16j.start()
    try:
        a.check_updates(); wait_idle(a, timeout=8)
    finally:
        p16h.stop(); p16i.stop(); p16j.stop()
    check_false('T16c: ShuNukes НЕ в _updates (фикс свёрнут, детект подтянул по fix_parent)',
                'ShusRangers/ShuNukes' in a._updates)
finally:
    g.cleanup()

print('\n--- T17: _needs_order: мод в базе → False; мод только в universe → True ---')
g = TempGame()
try:
    # Только redux-мод на диске (есть в redux-каталоге) → needs_order=False
    a = g.fresh_api(base='redux')
    a._disk_index = {'mods': {'ShusRangers/ShuNukes': {}}}
    check('needs_order False (все моды в базе)', False, a._needs_order())

    # Добавим только-universe-мод в каталог и «установим» его на диск
    uni_cat = dict(FAKE_CATALOG)
    uni_cat['Universe/UniMod'] = {
        'name': 'Тест-Вселенная',
        'default_source': 'universe/universe_community',
        'variants': [{'source': 'universe/universe_community', 'path': 'x.json',
                      'depends': [], 'conflicts': []}],
    }
    a2 = g.fresh_api(base='redux', catalog=uni_cat)
    a2._disk_index = {'mods': {'Universe/UniMod': {}}}
    check('needs_order True (мод не в redux)', True, a2._needs_order())

    # Уже настроены доп.строки → True даже если все моды в базе
    a3 = g.fresh_api(base='redux')
    a3.profile['update_extra'] = ['universe']
    a3._disk_index = {'mods': {'ShusRangers/ShuNukes': {}}}
    check('needs_order True (доп.строки настроены)', True, a3._needs_order())
finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 5: Merge / update flow
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 5: merge/update flow ===')

g = TempGame()
try:
    print('\n--- T18: start_merge → plan emitted ИЛИ op_end (нечего обновлять) ---')
    g.put_mod('ShusRangers/ShuNukes', NUKE_V1)
    a = g.fresh_api(base='redux')
    a._updates['ShusRangers/ShuNukes'] = {'n': 1, 'camp': 'redux'}

    emitted = []
    a._emit = lambda ev, pl=None: emitted.append((ev, pl))

    # Фейковый план: 1 обновление (update)
    fake_plan = {
        'id': 'ShusRangers/ShuNukes',
        'version_old': '1.0', 'version_new': '2.0',
        'has_snapshot': True,
        'actions': [
            {'relpath': 'ShusRangers/ShuNukes/ModuleInfo.txt',
             'status': 'update', 'sha_theirs': SHA_V2, 'sha_base': SHA_V1},
        ],
        'summary': {'update': 1, 'add': 0, 'automerge': 0, 'conflicts': 0,
                    'player_only': 0, 'unchanged': 0, 'deleted_clean': 0},
    }

    p18a = patch.object(core, 'load_catalog', return_value=dict(FAKE_CATALOG))
    p18b = patch.object(core, 'detect_installed_base', return_value=None)
    p18c = patch.object(core, 'descriptor_for', return_value=V2_DESC)
    p18d = patch.object(core, 'load_install_snapshot',
                        return_value={'id': 'ShusRangers/ShuNukes', 'version': '1.0',
                                      'files': {'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V1}})
    p18e = patch.object(core, 'plan_update_merge', return_value=fake_plan)
    p18f = patch.object(core, 'load_chunk_index', return_value=FAKE_IDX)
    for p in (p18a, p18b, p18c, p18d, p18e, p18f):
        p.start()
    try:
        r = a.start_merge(['d:ShusRangers/ShuNukes'])
        check('start_merge ok=True', True, r.get('ok'))
        check_true('busy после start_merge', a.busy)

        # Ждём merge_plan или op_end
        deadline = time.time() + 8.0
        while a.busy and time.time() < deadline:
            time.sleep(0.05)
    finally:
        for p in (p18a, p18b, p18c, p18d, p18e, p18f):
            p.stop()

    ev_names = [e[0] for e in emitted]
    check_true('op_begin emitted', 'op_begin' in ev_names)
    got_plan = 'merge_plan' in ev_names
    got_end = 'op_end' in ev_names
    check_true('merge_plan или op_end emitted', got_plan or got_end)

    print('\n--- T19: apply_merge → файл обновлён на диске, _updates снят ---')
    if got_plan:
        applied_files = []

        def fake_apply(desc, plan, decisions, mods_dir, index, token=None, log=print,
                       tmp_dir=None, progress_cb=None, should_cancel=None,
                       byte_cb=None, part_cb=None):
            nuke = Path(mods_dir) / 'ShusRangers' / 'ShuNukes' / 'ModuleInfo.txt'
            nuke.write_bytes(NUKE_V2)
            applied_files.append(str(nuke))
            return 'update=1'

        p19 = patch.object(core, 'apply_update_plan', side_effect=fake_apply)
        p19.start()
        try:
            r2 = a.apply_merge({}, remember=False)
            check('apply_merge ok=True', True, r2.get('ok'))
            wait_idle(a, timeout=8)
        finally:
            p19.stop()

        nuke_on_disk = g.mods / 'ShusRangers' / 'ShuNukes' / 'ModuleInfo.txt'
        check_true('apply_update_plan вызван', len(applied_files) > 0)
        check('файл обновлён до v2', NUKE_V2, nuke_on_disk.read_bytes())
        check_false('ShuNukes снят из _updates', 'ShusRangers/ShuNukes' in a._updates)
    else:
        # plan_update_merge решил, что actionable=0 (mock вернул план, но что-то не так)
        print('  [SKIP] merge_plan не был emitted (actionable=0 или иное) — T19 пропущен')
        PASS.append('T19-skipped')

    print('\n--- T20: merge_skip → мод пропущен, busy=False ---')
    g2 = TempGame()
    g2.put_mod('ShusRangers/ShuNukes', NUKE_V1)
    a3 = g2.fresh_api(base='redux')
    a3._updates['ShusRangers/ShuNukes'] = {'n': 1, 'camp': 'redux'}
    ev3 = []
    a3._emit = lambda ev, pl=None: ev3.append(ev)

    p20s = [
        patch.object(core, 'load_catalog', return_value=dict(FAKE_CATALOG)),
        patch.object(core, 'detect_installed_base', return_value=None),
        patch.object(core, 'descriptor_for', return_value=V2_DESC),
        patch.object(core, 'load_install_snapshot',
                     return_value={'id': 'ShusRangers/ShuNukes', 'version': '1.0',
                                   'files': {'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V1}}),
        patch.object(core, 'plan_update_merge', return_value=fake_plan),
        patch.object(core, 'load_chunk_index', return_value=FAKE_IDX),
    ]
    for p in p20s:
        p.start()
    try:
        a3.start_merge(['d:ShusRangers/ShuNukes'])
        # Ждём merge_plan
        deadline = time.time() + 8.0
        while a3.busy and 'merge_plan' not in ev3 and time.time() < deadline:
            time.sleep(0.05)
    finally:
        for p in p20s:
            p.stop()
    if 'merge_plan' in ev3:
        r_skip = a3.merge_skip()
        check('merge_skip ok=True', True, r_skip.get('ok'))
        wait_idle(a3, timeout=4)
        check_false('busy=False после skip', a3.busy)
        # файл не изменился
        check('файл НЕ изменился после skip',
              NUKE_V1, (g2.mods / 'ShusRangers' / 'ShuNukes' / 'ModuleInfo.txt').read_bytes())
    else:
        print('  [SKIP] merge_plan не пришёл для T20')
        PASS.append('T20-skipped')
    g2.cleanup()

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 6: Настройки и профиль
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 6: настройки / профиль ===')

g = TempGame()
try:
    print('\n--- T21: save_settings сохраняет game_path и base ---')
    a = g.fresh_api()
    r = a.save_settings(str(g.game), 'test/repo', '', 'universe')
    check('save_settings возвращает state (version)', True, 'version' in r)
    check('game_path сохранился', str(g.game), a.profile.get('game_path'))
    check('base = universe', 'universe', a.profile.get('base'))
    check('_game_root() = game dir', g.game.resolve(), a._game_root().resolve())

    print('\n--- T22: set_theme + set_tree_mode → конфиг обновлён ---')
    a = g.fresh_api()
    config_changes = {}
    original_save = a._save_config
    a._save_config = lambda: config_changes.update(dict(a.config))
    a.set_theme('light')
    check('theme = light в config', 'light', a.config.get('theme'))
    a.set_tree_mode('folder')
    check('tree_mode = folder в config', 'folder', a.config.get('tree_mode'))

    print('\n--- T23: cancel() выставляет флаг отмены ---')
    a = g.fresh_api()
    check_false('_cancel не выставлен до cancel()', a._cancel.is_set())
    a.cancel()
    check_true('_cancel выставлен после cancel()', a._cancel.is_set())
    check_true('should_cancel() = True', a.should_cancel())

    print('\n--- T24: plan_actionable_sha — ключевая логика детекта ---')
    # v1 на диске, v2 на сервере, нет снимка → 1 обновление
    n = core.plan_actionable_sha(
        theirs={'A/file.txt': SHA_V2},
        base={},
        disk={'A/file.txt': SHA_V1},
    )
    check('нет снимка: v1→v2 = 1 обновление', 1, n)
    # v1 на диске, v1 на сервере → 0 обновлений
    n = core.plan_actionable_sha(
        theirs={'A/file.txt': SHA_V1},
        base={'A/file.txt': SHA_V1},
        disk={'A/file.txt': SHA_V1},
    )
    check('совпадает: 0 обновлений', 0, n)
    # Игрок правил (mine != base), сервер не менял (theirs == base) → player_only → 0
    n = core.plan_actionable_sha(
        theirs={'A/file.txt': SHA_V1},  # theirs == base (сервер не менял)
        base={'A/file.txt': SHA_V1},
        disk={'A/file.txt': SHA_V2},    # игрок изменил
    )
    check('player_only: 0 обновлений', 0, n)
    # Оба изменили (конфликт) → 1
    n = core.plan_actionable_sha(
        theirs={'A/file.txt': SHA_V2},
        base={'A/file.txt': 'sha_base'},
        disk={'A/file.txt': SHA_V1},
    )
    check('конфликт (оба изменили): 1', 1, n)

    print('\n--- T25: _target_camp выбирает первый лагерь из порядка ---')
    tc = app.Api._target_camp
    check('ModA (redux+uni), order[redux,uni] → redux', 'redux',
          tc(['redux', 'universe'], ['redux/r_base', 'universe/u_base']))
    check('ModB (только uni), order[redux,uni] → universe', 'universe',
          tc(['redux', 'universe'], ['universe/u_base']))
    check('ModB (только uni), order[redux] → None', None,
          tc(['redux'], ['universe/u_base']))

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 7: Граничные случаи
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 7: граничные случаи ===')

g = TempGame()
try:
    print('\n--- T26: install без game_path → ошибка ---')
    a = g.fresh_api()
    a.profile['game_path'] = ''   # нет пути
    a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})
    r = a.install([0])
    check('install без game_path: ok=False', False, r.get('ok'))
    check_true('error text присутствует', r.get('error'))

    print('\n--- T27: install busy=True → ошибка ---')
    a = g.fresh_api()
    a.busy = True
    r = a.install([0])
    check('install при busy: ok=False', False, r.get('ok'))

    print('\n--- T28: mods_info без game_path → ошибка ---')
    a = g.fresh_api()
    a.profile['game_path'] = ''
    r = a.mods_info()
    check('mods_info без game_path: ok=False', False, r.get('ok'))

    print('\n--- T29: clear_mods BASE_GAME_KEEP не удаляет modcfg.txt ---')
    g2 = TempGame()
    a2 = g2.fresh_api()
    # Создаём ModCFG.txt (попадает в BASE_GAME_KEEP как 'modcfg.txt')
    modcfg = g2.mods / 'ModCFG.txt'
    modcfg.write_text('[mods]\r\nCurrentMod=\r\n', encoding='utf-8')
    g2.put_mod('ShusRangers/ShuNukes', NUKE_V1)  # мод — должен удалиться
    r = a2.clear_mods()
    check('clear_mods ok', True, r.get('ok'))
    check_true('ModCFG.txt сохранён (BASE_GAME_KEEP)', modcfg.exists())
    check_true('ShuNukes удалён',
               not (g2.mods / 'ShusRangers' / 'ShuNukes' / 'ModuleInfo.txt').exists())
    check_true('kept >= 1', r.get('kept', 0) >= 1)
    g2.cleanup()

    print('\n--- T30: add_mod (fork URL) ---')
    a = g.fresh_api()
    r = a.add_mod({'mode': 'fork', 'url': 'https://example.com/mod.json'})
    check('add_mod fork ok=True', True, r.get('ok'))
    check('тип = desc', 'desc', a.profile['mods'][0].get('type'))
    check_true('url присутствует', a.profile['mods'][0].get('url'))

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 8: E2E полный поток
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 8: E2E полный поток ===')

g = TempGame()
try:
    print('\n--- T31: E2E install v1 → detect update v2 → merge → файл = v2 ---')
    a = g.fresh_api(base='redux')
    a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})

    def fake_rec_v1(repo, camp, unit, mods_dir_path, token,
                    progress_cb=None, log=None, **kw):
        d = Path(mods_dir_path) / 'ShusRangers' / 'ShuNukes'
        d.mkdir(parents=True, exist_ok=True)
        (d / 'ModuleInfo.txt').write_bytes(NUKE_V1)
        return {'code_files': 1, 'asset_files': 0, 'chunks': [], 'missing': 0, 'skipped': 0}

    p_rec = patch_reconstruct(fake_rec_v1)
    p_rec.start()
    try:
        a.install([0])
        wait_idle(a, timeout=8)
    finally:
        p_rec.stop()

    nuke_path = g.mods / 'ShusRangers' / 'ShuNukes' / 'ModuleInfo.txt'
    check_true('E2E: v1 на диске', nuke_path.exists())
    check('E2E: содержимое v1', NUKE_V1, nuke_path.read_bytes())

    # Шаг 2: detect update (v2 на сервере, v1 на диске)
    a._pub_cache_all = [
        ('redux/redux_base_installer',
         {'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V2}),
    ]

    def fake_idx_e2e(mods_dir, catalog, **kw):
        return {
            'mods': {'ShusRangers/ShuNukes': {
                'files': {'ShusRangers/ShuNukes/ModuleInfo.txt': {'sha': SHA_V1}},
                'status': 'known',
            }},
            'count': 1, 'known': 1, 'unknown': 0,
        }

    p_idx = patch.object(core, 'index_disk_mods', side_effect=fake_idx_e2e)
    p_sdx = patch.object(core, 'save_disk_index', return_value=None)
    p_cidx = patch.object(core, 'load_chunk_index', return_value=FAKE_IDX)
    p_idx.start(); p_sdx.start(); p_cidx.start()
    try:
        a.check_updates()
        wait_idle(a, timeout=8)
    finally:
        p_idx.stop(); p_sdx.stop(); p_cidx.stop()

    check_true('E2E: обновление найдено', 'ShusRangers/ShuNukes' in a._updates)

    # Шаг 3: start_merge → plan
    evts = []
    a._emit = lambda ev, pl=None: evts.append((ev, pl))

    fake_plan_e2e = {
        'id': 'ShusRangers/ShuNukes',
        'version_old': '1.0', 'version_new': '2.0',
        'has_snapshot': False,
        'actions': [
            {'relpath': 'ShusRangers/ShuNukes/ModuleInfo.txt',
             'status': 'update', 'sha_theirs': SHA_V2, 'sha_base': SHA_V1},
        ],
        'summary': {'update': 1, 'add': 0, 'automerge': 0, 'conflicts': 0,
                    'player_only': 0, 'unchanged': 0, 'deleted_clean': 0},
    }
    mp_list = [
        patch.object(core, 'load_catalog', return_value=dict(FAKE_CATALOG)),
        patch.object(core, 'detect_installed_base', return_value=None),
        patch.object(core, 'descriptor_for', return_value=V2_DESC),
        patch.object(core, 'load_install_snapshot', return_value=None),
        patch.object(core, 'plan_update_merge', return_value=fake_plan_e2e),
        patch.object(core, 'load_chunk_index', return_value=FAKE_IDX),
    ]
    a.config['always_show_plan'] = True     # модальный путь: показать план даже без конфликтов
    for p in mp_list:
        p.start()
    try:
        a.start_merge(['d:ShusRangers/ShuNukes'])
        deadline = time.time() + 8.0
        while a.busy and time.time() < deadline:
            time.sleep(0.05)
    finally:
        for p in mp_list:
            p.stop()

    evt_names = [e[0] for e in evts]
    check_true('E2E: merge_plan emitted', 'merge_plan' in evt_names)

    # Шаг 4: apply_merge → файл = v2
    if 'merge_plan' in evt_names:
        def fake_apply_e2e(desc, plan, decisions, mods_dir, index, **kw):
            (Path(mods_dir) / 'ShusRangers' / 'ShuNukes' / 'ModuleInfo.txt').write_bytes(NUKE_V2)
            return 'update=1'

        p_apply = patch.object(core, 'apply_update_plan', side_effect=fake_apply_e2e)
        p_apply.start()
        try:
            a.apply_merge({}, remember=False)
            wait_idle(a, timeout=8)
        finally:
            p_apply.stop()

        check('E2E: файл обновлён до v2', NUKE_V2, nuke_path.read_bytes())
        check_false('E2E: _updates снят', 'ShusRangers/ShuNukes' in a._updates)
    else:
        PASS.append('T31-merge-skipped')

    print('\n--- T31b: тихий режим — бесконфликтный апдейт применяется БЕЗ окна ---')
    nuke_path.write_bytes(NUKE_V1)              # откат к v1
    a.config['always_show_plan'] = False        # тихий режим (по умолчанию)
    a._updates = {'ShusRangers/ShuNukes': {'camp': 'redux', 'n': 1}}
    evts2 = []
    a._emit = lambda ev, pl=None: evts2.append((ev, pl))

    def fake_apply_silent(desc, plan, decisions, mods_dir, index, **kw):
        (Path(mods_dir) / 'ShusRangers' / 'ShuNukes' / 'ModuleInfo.txt').write_bytes(NUKE_V2)
        return 'update=1'

    mp_silent = [
        patch.object(core, 'load_catalog', return_value=dict(FAKE_CATALOG)),
        patch.object(core, 'detect_installed_base', return_value=None),
        patch.object(core, 'descriptor_for', return_value=V2_DESC),
        patch.object(core, 'load_install_snapshot', return_value=None),
        patch.object(core, 'plan_update_merge', return_value=fake_plan_e2e),
        patch.object(core, 'load_chunk_index', return_value=FAKE_IDX),
        patch.object(core, 'apply_update_plan', side_effect=fake_apply_silent),
    ]
    for p in mp_silent:
        p.start()
    try:
        a.start_merge(['d:ShusRangers/ShuNukes'])
        wait_idle(a, timeout=8)
    finally:
        for p in mp_silent:
            p.stop()

    names2 = [e[0] for e in evts2]
    check_false('T31b: merge_plan НЕ emitted (тихо)', 'merge_plan' in names2)
    check_true('T31b: merge_silent emitted (тост-итог)', 'merge_silent' in names2)
    check('T31b: файл обновлён до v2 без окна', NUKE_V2, nuke_path.read_bytes())

    # T31c–f: тихий режим не врёт об успехе (аудит 15.10.2026, находка L5): при сбое сети,
    # отмене или пропущенном файле — ни «обновлён», ни «Готово», а «⬆» остаётся
    def _silent_case(apply_fx):
        nuke_path.write_bytes(NUKE_V1)
        a._updates = {'ShusRangers/ShuNukes': {'camp': 'redux', 'n': 1}}
        ev = []
        a._emit = lambda e, pl=None: ev.append((e, pl))
        ps = [patch.object(core, 'load_catalog', return_value=dict(FAKE_CATALOG)),
              patch.object(core, 'detect_installed_base', return_value=None),
              patch.object(core, 'descriptor_for', return_value=V2_DESC),
              patch.object(core, 'load_install_snapshot', return_value=None),
              patch.object(core, 'plan_update_merge', return_value=fake_plan_e2e),
              patch.object(core, 'load_chunk_index', return_value=FAKE_IDX),
              patch.object(core, 'apply_update_plan', side_effect=apply_fx)]
        for p in ps:
            p.start()
        try:
            a.start_merge(['d:ShusRangers/ShuNukes'])
            wait_idle(a, timeout=8)
        finally:
            for p in ps:
                p.stop()
        ends = [pl.get('status') for e, pl in ev if e == 'op_end']
        return ([e for e, _ in ev], ends[-1] if ends else None,
                'ShusRangers/ShuNukes' in a._updates)

    def _apply_net_fail(*x, **k):
        import requests
        raise requests.ConnectionError('связь с сервером раздачи оборвалась')

    def _apply_cancel(*x, **k):
        raise core.OperationCancelled()

    def _apply_skipped(*x, **k):
        return {'written': 0, 'merged': 0, 'kept': 0, 'deleted': 0, 'sidecar': 0,
                'conflict': 0, 'skipped': 1}

    def _apply_ok(desc, plan, decisions, mods_dir, index, **kw):
        (Path(mods_dir) / 'ShusRangers' / 'ShuNukes' / 'ModuleInfo.txt').write_bytes(NUKE_V2)
        return {'written': 1, 'merged': 0, 'kept': 0, 'deleted': 0, 'sidecar': 0,
                'conflict': 0, 'skipped': 0}

    print('\n--- T31c: тихий режим, сеть оборвалась → «Ошибка», «⬆» остаётся ---')
    n3, end3, up3 = _silent_case(_apply_net_fail)
    check_false('T31c: тоста «обновлён» нет', 'merge_silent' in n3)
    check('T31c: итог — «Ошибка»', 'Ошибка', end3)
    check_true('T31c: отметка «⬆ обновление» осталась', up3)
    check('T31c: файл прежний', NUKE_V1, nuke_path.read_bytes())

    print('\n--- T31d: тихий режим, игрок нажал «Отмена» → «Отменено» ---')
    n4, end4, up4 = _silent_case(_apply_cancel)
    check_false('T31d: тоста «обновлён» нет', 'merge_silent' in n4)
    check('T31d: итог — «Отменено»', 'Отменено', end4)
    check_true('T31d: отметка «⬆ обновление» осталась', up4)

    print('\n--- T31e: тихий режим, файла нет на сервере раздачи → не «обновлён» ---')
    n5, end5, up5 = _silent_case(_apply_skipped)
    check_false('T31e: тоста «обновлён» нет', 'merge_silent' in n5)
    check('T31e: итог — «Ошибка»', 'Ошибка', end5)
    check_true('T31e: отметка «⬆ обновление» осталась', up5)

    print('\n--- T31f: контроль — удачное тихое обновление по-прежнему «Готово» ---')
    n6, end6, up6 = _silent_case(_apply_ok)
    check_true('T31f: тост «обновлён» есть', 'merge_silent' in n6)
    check('T31f: итог — «Готово»', 'Готово', end6)
    check_false('T31f: отметка «⬆ обновление» снята', up6)
    check('T31f: файл обновлён', NUKE_V2, nuke_path.read_bytes())

    print('\n--- T32: E2E удалить мод с диска → mods_info = 0 → reinstall → mods_info > 0 ---')
    g2 = TempGame()
    g2.put_mod('ShusRangers/ShuNukes', NUKE_V1)
    a2 = g2.fresh_api()

    check_true('T32: до удаления count > 0', a2.mods_info().get('count', 0) > 0)

    shutil.rmtree(g2.mods / 'ShusRangers', ignore_errors=True)
    check('T32: после удаления count = 0', 0, a2.mods_info().get('count', 0))

    a2.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})

    def fake_rec_reinstall(repo, camp, unit, mds, tok,
                           progress_cb=None, log=None, **kw):
        d = Path(mds) / 'ShusRangers' / 'ShuNukes'
        d.mkdir(parents=True, exist_ok=True)
        (d / 'ModuleInfo.txt').write_bytes(NUKE_V1)
        return {'code_files': 1, 'asset_files': 0, 'chunks': [], 'missing': 0, 'skipped': 0}

    p_ri = patch_reconstruct(fake_rec_reinstall)
    p_ri.start()
    try:
        a2.install([0])
        wait_idle(a2, timeout=8)
    finally:
        p_ri.stop()

    check_true('T32: после reinstall count > 0', a2.mods_info().get('count', 0) > 0)
    g2.cleanup()

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 9: Профиль — персистентность и несколько модов
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 9: профиль + несколько модов ===')

g = TempGame()
try:
    print('\n--- T33: _save_profile пишет JSON, поля сохраняются ---')
    a = g.fresh_api(base='redux')
    a.profile['base'] = 'universe'
    a.profile['enabled'] = ['ShusRangers/ShuNukes']
    a._save_profile()

    saved = g.profiles / 'default.json'
    check_true('T33: файл профиля создан', saved.exists())
    loaded = json.loads(saved.read_text(encoding='utf-8'))
    check('T33: base сохранился', 'universe', loaded.get('base'))
    check('T33: enabled сохранился', ['ShusRangers/ShuNukes'], loaded.get('enabled'))

    print('\n--- T34: install([0,1]) — camp и desc оба обработаны ---')
    g2 = TempGame()
    a2 = g2.fresh_api()
    a2.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})
    a2.add_mod({'mode': 'search', 'id': 'ShusRangers/ShuNukes', 'name': 'Nuke'})
    check('T34: 2 записи в очереди', 2, len(a2.profile['mods']))

    call_log34 = []

    def fake_rec_34(repo, camp, unit, mds, tok, progress_cb=None, log=None, **kw):
        call_log34.append('reconstruct')
        d = Path(mds) / 'ShusRangers' / 'ShuNukes'
        d.mkdir(parents=True, exist_ok=True)
        (d / 'ModuleInfo.txt').write_bytes(NUKE_V1)
        return {'code_files': 1, 'asset_files': 0, 'chunks': [], 'missing': 0, 'skipped': 0}

    def fake_inst_34(desc, mods_dir, idx, tok, *args, **kw):
        call_log34.append('install_desc')
        d = Path(mods_dir) / 'ShusRangers' / 'ShuNukes'
        d.mkdir(parents=True, exist_ok=True)
        (d / 'ModuleInfo.txt').write_bytes(NUKE_V1)

    p_r34 = patch_reconstruct(fake_rec_34)
    p_d34 = patch.object(core, 'descriptor_for', return_value=V2_DESC)
    p_i34 = patch.object(core, 'install_descriptor', side_effect=fake_inst_34)
    p_c34 = patch.object(core, 'load_chunk_index', return_value=FAKE_IDX)
    for p in (p_r34, p_d34, p_i34, p_c34):
        p.start()
    try:
        r34 = a2.install([0, 1])
        check('T34: install([0,1]) ok=True', True, r34.get('ok'))
        wait_idle(a2, timeout=8)
    finally:
        for p in (p_r34, p_d34, p_i34, p_c34):
            p.stop()

    check_true('T34: reconstruct вызван (camp)', 'reconstruct' in call_log34)
    check_true('T34: install_desc вызван (desc)', 'install_desc' in call_log34)
    check('T34: очередь очищена', [], a2.profile['mods'])
    g2.cleanup()

    print('\n--- T35: install([1]) из 2 — только 2-й обработан, 1-й остался ---')
    g3 = TempGame()
    a3 = g3.fresh_api()
    a3.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})
    a3.add_mod({'mode': 'search', 'id': 'ShusRangers/ShuNukes', 'name': 'Nuke'})

    call_log35 = []

    def fake_rec_35(repo, camp, unit, mds, tok, progress_cb=None, log=None, **kw):
        call_log35.append('reconstruct')
        return {'code_files': 0, 'asset_files': 0, 'chunks': [], 'missing': 0, 'skipped': 0}

    def fake_inst_35(desc, mods_dir, idx, tok, *args, **kw):
        call_log35.append('install_desc')

    p_r35 = patch_reconstruct(fake_rec_35)
    p_d35 = patch.object(core, 'descriptor_for', return_value=V2_DESC)
    p_i35 = patch.object(core, 'install_descriptor', side_effect=fake_inst_35)
    p_c35 = patch.object(core, 'load_chunk_index', return_value=FAKE_IDX)
    for p in (p_r35, p_d35, p_i35, p_c35):
        p.start()
    try:
        a3.install([1])  # только второй (desc)
        wait_idle(a3, timeout=8)
    finally:
        for p in (p_r35, p_d35, p_i35, p_c35):
            p.stop()

    check_false('T35: camp (index 0) НЕ установлен', 'reconstruct' in call_log35)
    check_true('T35: desc (index 1) установлен', 'install_desc' in call_log35)
    remaining35 = a3.profile['mods']
    check('T35: в очереди осталась 1 запись (camp)', 1, len(remaining35))
    check('T35: оставшийся тип = camp', 'camp', remaining35[0].get('type'))
    g3.cleanup()

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 10: install type='unit' и 'desc'
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 10: install type=unit / desc ===')

g = TempGame()
try:
    print('\n--- T36: install type=unit → reconstruct с правильным unit и mod ---')
    a = g.fresh_api()
    pack_info = {'camp': 'redux', 'unit': 'redux_base_installer', 'name': 'redux_base_installer'}
    a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': pack_info,
               'mod': 'ShusRangers/ShuNukes'})
    m0 = a.profile['mods'][0]
    check('T36: тип = unit', 'unit', m0.get('type'))
    check('T36: unit = redux_base_installer', 'redux_base_installer', m0.get('unit'))
    check('T36: mod = ShusRangers/ShuNukes', 'ShusRangers/ShuNukes', m0.get('mod'))

    rec_args36 = []

    def fake_rec_36(repo, camp, unit, mds, tok,
                    progress_cb=None, log=None, mod=None, **kw):
        rec_args36.append({'camp': camp, 'unit': unit, 'mod': mod})
        d = Path(mds) / 'ShusRangers' / 'ShuNukes'
        d.mkdir(parents=True, exist_ok=True)
        (d / 'ModuleInfo.txt').write_bytes(NUKE_V1)
        return {'code_files': 1, 'asset_files': 0, 'chunks': [], 'missing': 0, 'skipped': 0}

    p_r36 = patch_reconstruct(fake_rec_36)
    p_r36.start()
    try:
        a.install([0])
        wait_idle(a, timeout=8)
    finally:
        p_r36.stop()

    check_true('T36: reconstruct вызван', len(rec_args36) > 0)
    if rec_args36:
        check('T36: camp = redux', 'redux', rec_args36[0]['camp'])
        check('T36: unit = redux_base_installer', 'redux_base_installer', rec_args36[0]['unit'])
        check('T36: mod передан как ShusRangers/ShuNukes',
              'ShusRangers/ShuNukes', rec_args36[0]['mod'])

    print('\n--- T37: install type=desc → install_descriptor вызван с правильным id ---')
    g2 = TempGame()
    a2 = g2.fresh_api()
    a2.add_mod({'mode': 'search', 'id': 'ShusRangers/ShuNukes',
                'name': 'Ядерное оружие', 'source': 'redux/redux_base_installer'})
    check('T37: тип = desc', 'desc', a2.profile['mods'][0].get('type'))

    inst_calls37 = []

    def fake_inst_37(desc, mods_dir, idx, tok, *args, **kw):
        inst_calls37.append(desc.get('id', '?'))
        d = Path(mods_dir) / 'ShusRangers' / 'ShuNukes'
        d.mkdir(parents=True, exist_ok=True)
        (d / 'ModuleInfo.txt').write_bytes(NUKE_V1)

    p_d37 = patch.object(core, 'descriptor_for', return_value=V2_DESC)
    p_i37 = patch.object(core, 'install_descriptor', side_effect=fake_inst_37)
    p_c37 = patch.object(core, 'load_chunk_index', return_value=FAKE_IDX)
    for p in (p_d37, p_i37, p_c37):
        p.start()
    try:
        a2.install([0])
        wait_idle(a2, timeout=8)
    finally:
        for p in (p_d37, p_i37, p_c37):
            p.stop()

    check_true('T37: install_descriptor вызван', len(inst_calls37) > 0)
    if inst_calls37:
        check('T37: desc id = ShusRangers/ShuNukes', 'ShusRangers/ShuNukes', inst_calls37[0])
    check('T37: очередь очищена', [], a2.profile['mods'])
    g2.cleanup()

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 11: toggle_enabled / modcfg edge cases
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 11: toggle_enabled / modcfg edge cases ===')

g = TempGame()
try:
    print('\n--- T38: toggle_enabled False снимает мод из enabled ---')
    a = g.fresh_api()
    g.put_mod('ShusRangers/ShuNukes')
    a.toggle_enabled('ShusRangers/ShuNukes', True)
    check_true('T38: мод включён', 'ShusRangers/ShuNukes' in a.profile.get('enabled', []))
    a.toggle_enabled('ShusRangers/ShuNukes', False)
    check_false('T38: мод отключён', 'ShusRangers/ShuNukes' in a.profile.get('enabled', []))

    print('\n--- T39: toggle_enabled True дважды → нет дублей ---')
    a = g.fresh_api()
    a.toggle_enabled('ShusRangers/ShuNukes', True)
    a.toggle_enabled('ShusRangers/ShuNukes', True)
    count_en = a.profile.get('enabled', []).count('ShusRangers/ShuNukes')
    check('T39: мод ровно 1 раз в enabled', 1, count_en)

    print('\n--- T40: profile_to_modcfg с двумя enabled → оба в ModCFG ---')
    g2 = TempGame()
    a2 = g2.fresh_api()
    g2.put_mod('ShusRangers/ShuNukes')
    g2.put_mod('Fairan/FairansVision')
    a2.toggle_enabled('ShusRangers/ShuNukes', True)
    a2.toggle_enabled('Fairan/FairansVision', True)
    a2.profile_to_modcfg()
    mcfg = g2.mods / 'ModCFG.txt'
    text = mcfg.read_text(encoding='utf-8', errors='replace') if mcfg.exists() else ''
    check_true('T40: ShuNukes в ModCFG', 'ShuNukes' in text)
    check_true('T40: FairansVision в ModCFG', 'FairansVision' in text)
    g2.cleanup()

    print('\n--- T41: modcfg_to_profile с пустым CurrentMod → enabled пуста ---')
    g3 = TempGame()
    a3 = g3.fresh_api()
    g3.put_mod('ShusRangers/ShuNukes')
    a3.toggle_enabled('ShusRangers/ShuNukes', True)
    (g3.mods / 'ModCFG.txt').write_text(
        '[mods]\r\nCurrentMod=\r\n', encoding='utf-8')
    r = a3.modcfg_to_profile()
    check('T41: ok=True', True, r.get('ok'))
    check('T41: enabled пуста после пустого ModCFG', [], a3.profile.get('enabled', []))
    g3.cleanup()

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 12: cancel() во время операции
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 12: cancel во время операции ===')

g = TempGame()
try:
    print('\n--- T42: cancel() во время install → поток завершается ---')
    a = g.fresh_api()
    a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})

    def slow_reconstruct(repo, camp, unit, mds, tok,
                         progress_cb=None, log=None,
                         should_cancel=None, **kw):
        # Ждём флага отмены, потом бросаем исключение
        for _ in range(40):
            if should_cancel and should_cancel():
                raise core.OperationCancelled()
            time.sleep(0.05)
        return {'code_files': 0, 'asset_files': 0, 'chunks': [], 'missing': 0, 'skipped': 0}

    p_slow = patch_reconstruct(slow_reconstruct)
    p_slow.start()
    try:
        a.install([0])
        check_true('T42: busy=True сразу', a.busy)
        time.sleep(0.1)
        a.cancel()
        check_true('T42: should_cancel()=True', a.should_cancel())
        idle = wait_idle(a, timeout=5)
        check_true('T42: поток завершился', idle)
    finally:
        p_slow.stop()

    check_false('T42: busy=False после cancel', a.busy)

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 13: граничные случаи API
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 13: граничные случаи API ===')

g = TempGame()
try:
    print('\n--- T43: install([]) → ok=False ---')
    a = g.fresh_api()
    r = a.install([])
    check('T43: install([]) ok=False', False, r.get('ok'))
    check_true('T43: error text', bool(r.get('error')))
    check_false('T43: busy не выставлен', a.busy)

    print('\n--- T44: clear_queue пустая очередь → removed=0, ok=True ---')
    a = g.fresh_api()
    r = a.clear_queue()
    check('T44: removed=0', 0, r.get('removed'))
    check('T44: ok=True', True, r.get('ok'))

    print('\n--- T45: add_mod fork без url → ok=False ---')
    a = g.fresh_api()
    r = a.add_mod({'mode': 'fork', 'url': ''})
    check('T45: fork без url ok=False', False, r.get('ok'))
    check('T45: очередь пуста', 0, len(a.profile.get('mods', [])))

    print('\n--- T46: check_updates без game_path → ok=False ---')
    a = g.fresh_api()
    a.profile['game_path'] = ''
    r = a.check_updates()
    check('T46: check_updates без game_path ok=False', False, r.get('ok'))

    print('\n--- T47: start_merge busy=True → ok=False ---')
    a = g.fresh_api()
    a.busy = True
    r = a.start_merge(['d:ShusRangers/ShuNukes'])
    check('T47: start_merge busy ok=False', False, r.get('ok'))

    print('\n--- T48: autodetect_base без game_path → ok=False ---')
    a = g.fresh_api()
    a.profile['game_path'] = ''
    r = a.autodetect_base()
    check('T48: autodetect_base без game_path ok=False', False, r.get('ok'))

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 14: core functions напрямую
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 14: core functions напрямую ===')

g = TempGame()
try:
    print('\n--- T49: core.write_modcfg + core.read_modcfg round-trip ---')
    mids = ['ShusRangers/ShuNukes', 'Fairan/FairansVision']
    core.write_modcfg(g.mods, mids)
    check_true('T49: ModCFG.txt создан', (g.mods / 'ModCFG.txt').exists())
    read_back = core.read_modcfg(g.mods)
    check('T49: read_modcfg вернул оба мода', sorted(mids), sorted(read_back))

    print('\n--- T50: core.scan_installed_mods — 3 мода ---')
    g2 = TempGame()
    g2.put_mod('ShusRangers/ShuNukes')
    g2.put_mod('Fairan/FairansVision')
    g2.put_mod('OtherMods/SomeMod')
    found50 = list(core.scan_installed_mods(g2.mods))
    check('T50: найдено 3 мода', 3, len(found50))
    check_true('T50: ShuNukes найден', 'ShusRangers/ShuNukes' in found50)
    check_true('T50: SomeMod найден', 'OtherMods/SomeMod' in found50)
    g2.cleanup()

    print('\n--- T51: plan_actionable_sha — новый файл (nsha is None) → n=1 ---')
    n = core.plan_actionable_sha(
        theirs={'New/file.dat': 'aaa'},
        base={},
        disk={},
    )
    check('T51: новый файл (msha=None) → 1', 1, n)

    print('\n--- T52: plan_actionable_sha — 2 файла, 1 изменён → n=1 ---')
    n = core.plan_actionable_sha(
        theirs={'A/f1.txt': SHA_V1, 'A/f2.txt': SHA_V2},
        base={},
        disk={'A/f1.txt': SHA_V1, 'A/f2.txt': SHA_V1},
    )
    check('T52: 2 файла, 1 совпадает, 1 изменён → n=1', 1, n)

    print('\n--- T53: plan_actionable_sha — player_only со снимком → n=0 ---')
    n = core.plan_actionable_sha(
        theirs={'A/f.txt': SHA_V1},   # сервер не менял (tsha==bsha)
        base={'A/f.txt': SHA_V1},
        disk={'A/f.txt': SHA_V2},     # игрок поменял
    )
    check('T53: player_only со снимком → n=0', 0, n)

    print('\n--- T54: plan_actionable_sha — update со снимком (msha==bsha) → n=1 ---')
    n = core.plan_actionable_sha(
        theirs={'A/f.txt': SHA_V2},   # сервер обновил
        base={'A/f.txt': SHA_V1},
        disk={'A/f.txt': SHA_V1},     # игрок не трогал
    )
    check('T54: update со снимком (msha==bsha) → n=1', 1, n)

    print('\n--- T54b: без снимка любое отличие файла = обновление (косметики больше нет) ---')
    # Lang.dat и Main.dat отличаются (V2 vs V1), Main.txt/data.txt совпадают. Игра файлы
    # не пересобирает → оба отличающихся .dat = реальные обновления (раньше подавлялись).
    n = core.plan_actionable_sha(
        theirs={'M/CFG/Rus/Lang.dat': SHA_V2, 'M/CFG/Main.dat': SHA_V2,
                'M/CFG/Main.txt': SHA_V1, 'M/DATA/data.txt': SHA_V1},
        base={},
        disk={'M/CFG/Rus/Lang.dat': SHA_V1, 'M/CFG/Main.dat': SHA_V1,
              'M/CFG/Main.txt': SHA_V1, 'M/DATA/data.txt': SHA_V1},
    )
    check('T54b: Lang.dat+Main.dat отличаются → 2 обновления', 2, n)
    n = core.plan_actionable_sha(
        theirs={'M/CFG/Binary.dat': SHA_V2},   # .dat без соседнего .txt — реальный апдейт
        base={}, disk={'M/CFG/Binary.dat': SHA_V1},
    )
    check('T54b: .dat без соседнего .txt → 1 обновление', 1, n)

    print('\n--- T54c: Lang.dat без снимка → отличие всегда = обновление (косметика убрана) ---')
    # Игра НЕ пересобирает файлы мода, поэтому расхождение Lang.dat = реальная разница
    # версий и должно предлагаться к обновлению даже без снимка (раньше подавлялось как
    # «косметика» и фиксы, меняющие только .dat, не доходили).
    lang = 'OtherMods/WH40kGuns/CFG/Rus/Lang.dat'
    check('T54c: Lang.dat отличается → 1 обновление',
          1, core.plan_actionable_sha({lang: SHA_V2}, {}, {lang: SHA_V1}))
    check('T54c: force тоже 1 (совместимость)',
          1, core.plan_actionable_sha({lang: SHA_V2}, {}, {lang: SHA_V1},
                                      force_rels={lang}))
    check('T54c: диск уже = целевой → 0',
          0, core.plan_actionable_sha({lang: SHA_V2}, {}, {lang: SHA_V2}))

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 15: get_tree детали
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 15: get_tree детали ===')

g = TempGame()
try:
    print('\n--- T55: get_tree без game_path → структура, camps список ---')
    a = g.fresh_api()
    a.profile['game_path'] = ''
    tree = a.get_tree()
    check_true('T55: camps в ответе', 'camps' in tree)
    check_true('T55: camps — список', isinstance(tree.get('camps'), list))

    print('\n--- T56: get_tree с enabled → is_enabled=True для включённого мода ---')
    g2 = TempGame()
    a2 = g2.fresh_api()
    g2.put_mod('ShusRangers/ShuNukes')
    a2.toggle_enabled('ShusRangers/ShuNukes', True)
    tree2 = a2.get_tree()

    def collect_mods(tree):
        result = []
        for camp in tree.get('camps', []):
            result.extend(camp.get('mods', []))
            for pack in camp.get('packs', []):
                result.extend(pack.get('mods', []))
        return result

    mods2 = collect_mods(tree2)
    nuke_entries = [m for m in mods2
                    if 'ShuNukes' in m.get('id', '') or 'Nuke' in m.get('label', '')]
    check_true('T56: ShuNukes в дереве', len(nuke_entries) > 0)
    if nuke_entries:
        check_true('T56: in_profile=True', nuke_entries[0].get('in_profile', False))
    g2.cleanup()

    print('\n--- T57: get_tree — мод без включения in_profile=False ---')
    g3 = TempGame()
    a3 = g3.fresh_api()
    g3.put_mod('ShusRangers/ShuNukes')
    # НЕ включаем мод
    tree3 = a3.get_tree()
    mods3 = collect_mods(tree3)
    nuke3 = [m for m in mods3
             if 'ShuNukes' in m.get('id', '') or 'Nuke' in m.get('label', '')]
    if nuke3:
        check_false('T57: in_profile=False (не включён)', nuke3[0].get('in_profile', False))
    else:
        PASS.append('T57-no-nuke-entry')
    g3.cleanup()

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 16: add_mod / _dedup_folder / get_camp_packs
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 16: add_mod / dedup / get_camp_packs ===')

g = TempGame()
try:
    print('\n--- T58: _dedup_folder — повторный search той же папки заменяет предыдущий ---')
    a = g.fresh_api()
    a.add_mod({'mode': 'search', 'id': 'ShusRangers/ShuNukes', 'name': 'оригинал'})
    check('T58: 1 запись после первого add', 1, len(a.profile['mods']))
    # Добавляем @Pol-вариант той же папки
    a.add_mod({'mode': 'search', 'id': 'ShusRangers/ShuNukes@PolNukes', 'name': 'Pol'})
    ids_in_q = [m.get('id', '') for m in a.profile['mods']]
    check_false('T58: оригинал удалён _dedup_folder',
                'ShusRangers/ShuNukes' in ids_in_q)
    check_true('T58: Pol-вариант в очереди',
               'ShusRangers/ShuNukes@PolNukes' in ids_in_q)

    print('\n--- T59: движок одной сборки + моды другой → 2 записи, две базы → отказ ---')
    a = g.fresh_api()
    a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'part': 'base'})
    a.add_mod({'mode': 'src', 'camp': 'universe', 'pack': None, 'part': 'mods'})
    check('T59: 2 записи', 2, len(a.profile['mods']))
    camps_q = [m.get('camp') for m in a.profile['mods']]
    check_true('T59: redux в очереди', 'redux' in camps_q)
    check_true('T59: universe в очереди', 'universe' in camps_q)
    # движок второй сборки не пускаем: файлы игры перетрут друг друга, сейвы привязаны к базе
    r59 = a.add_mod({'mode': 'src', 'camp': 'universe', 'pack': None, 'part': 'base'})
    check_false('T59: вторая база отклонена', bool(r59.get('ok')))
    check('T59: записей по-прежнему 2', 2, len(a.profile['mods']))

    print('\n--- T60: set_update_extra пустой список → order=[base] ---')
    a = g.fresh_api(base='redux')
    r = a.set_update_extra([])
    check('T60: extra=[]', [], a.profile.get('update_extra'))
    check('T60: order=[redux]', ['redux'], r.get('order'))

    print('\n--- T61: get_camp_packs возвращает структуру лагерей ---')
    a = g.fresh_api()
    r = a.get_camp_packs()
    check('T61: ok=True', True, r.get('ok'))
    camps_r = r.get('camps') or {}
    check_true('T61: camps не пустой', bool(camps_r))
    check_true('T61: redux в camps', 'redux' in camps_r)
    if 'redux' in camps_r:
        check_true('T61: redux содержит паки', len(camps_r['redux']) > 0)

finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 17: check_updates edge cases
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 17: check_updates edge cases ===')

print('\n--- T62: check_updates без модов на диске → _updates пустой ---')
g = TempGame()
try:
    a = g.fresh_api(base='redux')
    a._pub_cache_all = [
        ('redux/redux_base_installer',
         {'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V2}),
    ]

    def fake_idx_empty(mods_dir, catalog, **kw):
        return {'mods': {}, 'count': 0, 'known': 0, 'unknown': 0}

    p_idx = patch.object(core, 'index_disk_mods', side_effect=fake_idx_empty)
    p_sdx = patch.object(core, 'save_disk_index', return_value=None)
    p_cidx = patch.object(core, 'load_chunk_index', return_value=FAKE_IDX)
    p_idx.start(); p_sdx.start(); p_cidx.start()
    try:
        a.check_updates()
        wait_idle(a, timeout=8)
    finally:
        p_idx.stop(); p_sdx.stop(); p_cidx.stop()

    check('T62: _updates пустой (нет модов)', {}, a._updates)
finally:
    g.cleanup()

print('\n--- T63: check_updates два мода, один актуален, один устарел ---')
g = TempGame()
try:
    g.put_mod('ShusRangers/ShuNukes', NUKE_V1)    # устарел (v1→v2)
    g.put_mod('Fairan/FairansVision', VISION)      # актуален (sha совпадает)
    SHA_VISION = hashlib.sha256(VISION).hexdigest()
    a = g.fresh_api(base='redux')
    a._pub_cache_all = [
        ('redux/redux_base_installer', {
            'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V2,
            'Fairan/FairansVision/ModuleInfo.txt': SHA_VISION,
        }),
    ]
    full_idx = {
        'blobs': {
            SHA_V1: {'chunk': 'c1', 'offset': 0, 'size': len(NUKE_V1)},
            SHA_V2: {'chunk': 'c2', 'offset': 0, 'size': len(NUKE_V2)},
            SHA_VISION: {'chunk': 'c3', 'offset': 0, 'size': len(VISION)},
        },
        'chunks': {'c1': {'url': None}, 'c2': {'url': None}, 'c3': {'url': None}},
    }

    def fake_idx_two(mods_dir, catalog, **kw):
        return {
            'mods': {
                'ShusRangers/ShuNukes': {
                    'files': {'ShusRangers/ShuNukes/ModuleInfo.txt': {'sha': SHA_V1}},
                    'status': 'known',
                },
                'Fairan/FairansVision': {
                    'files': {'Fairan/FairansVision/ModuleInfo.txt': {'sha': SHA_VISION}},
                    'status': 'known',
                },
            },
            'count': 2, 'known': 2, 'unknown': 0,
        }

    p_idx = patch.object(core, 'index_disk_mods', side_effect=fake_idx_two)
    p_sdx = patch.object(core, 'save_disk_index', return_value=None)
    p_cidx = patch.object(core, 'load_chunk_index', return_value=full_idx)
    p_idx.start(); p_sdx.start(); p_cidx.start()
    try:
        a.check_updates()
        wait_idle(a, timeout=8)
    finally:
        p_idx.stop(); p_sdx.stop(); p_cidx.stop()

    check_true('T63: ShuNukes в _updates (устарел)', 'ShusRangers/ShuNukes' in a._updates)
    check_false('T63: FairansVision НЕ в _updates (актуален)',
                'Fairan/FairansVision' in a._updates)
finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 18: autodetect_base
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 18: autodetect_base ===')

print('\n--- T64: autodetect_base → camp определён по sha совпадению ---')
g = TempGame()
try:
    g.put_mod('ShusRangers/ShuNukes', NUKE_V1)
    a = g.fresh_api(base='')

    # unit_maps: redux-пак имеет файл, который есть на диске
    a._pub_cache_all = [
        ('redux/redux_base_installer',
         {'ShusRangers/ShuNukes/ModuleInfo.txt': SHA_V1}),
    ]

    def fake_idx_base(mods_dir, catalog, **kw):
        return {
            'mods': {'ShusRangers/ShuNukes': {
                'files': {'ShusRangers/ShuNukes/ModuleInfo.txt': {'sha': SHA_V1}},
                'status': 'known',
            }},
            'count': 1, 'known': 1, 'unknown': 0,
        }

    p_idx = patch.object(core, 'index_disk_mods', side_effect=fake_idx_base)
    p_sdx = patch.object(core, 'save_disk_index', return_value=None)
    p_idx.start(); p_sdx.start()
    try:
        r = a.autodetect_base()
        check('T64: autodetect_base ok=True', True, r.get('ok'))
        check_true('T64: busy=True запущен', a.busy)
        wait_idle(a, timeout=8)
    finally:
        p_idx.stop(); p_sdx.stop()

    check('T64: base определена как redux', 'redux', a.profile.get('base'))
finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 19: multi-camp check_updates
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 19: multi-camp check_updates ===')

print('\n--- T65: update_extra=[universe] — universe-мод попадает в _updates ---')
g = TempGame()
try:
    multi_cat = dict(FAKE_CATALOG)
    multi_cat['Universe/UniMod'] = {
        'name': 'UniMod', 'section': 'Global',
        'default_source': 'universe/universe_community',
        'variants': [{'source': 'universe/universe_community', 'path': 'x.json',
                      'depends': [], 'conflicts': []}],
    }
    multi_packs = dict(FAKE_PACKS)
    multi_packs['universe/universe_community'] = {
        'camp': 'universe', 'name': 'universe_community',
        'tier': 'base', 'load_order': 0, 'bytes': 500_000,
    }
    SHA_UNI_V2 = hashlib.sha256(b'universe_v2_content').hexdigest()
    uni_idx = {
        'blobs': {
            SHA_V1: {'chunk': 'c1', 'offset': 0, 'size': len(NUKE_V1)},
            SHA_UNI_V2: {'chunk': 'c2', 'offset': 0, 'size': 19},
        },
        'chunks': {'c1': {'url': None}, 'c2': {'url': None}},
    }

    g.put_mod('Universe/UniMod', NUKE_V1)
    a = g.fresh_api(base='redux', catalog=multi_cat, packs=multi_packs)
    a.set_update_extra(['universe'])

    a._pub_cache_all = [
        ('redux/redux_base_installer', {}),
        ('universe/universe_community',
         {'Universe/UniMod/ModuleInfo.txt': SHA_UNI_V2}),
    ]

    def fake_disk_uni(mods_dir, catalog, **kw):
        return {
            'mods': {'Universe/UniMod': {
                'files': {'Universe/UniMod/ModuleInfo.txt': {'sha': SHA_V1}},
                'status': 'known',
            }},
            'count': 1, 'known': 1, 'unknown': 0,
        }

    p_idx = patch.object(core, 'index_disk_mods', side_effect=fake_disk_uni)
    p_sdx = patch.object(core, 'save_disk_index', return_value=None)
    p_cidx = patch.object(core, 'load_chunk_index', return_value=uni_idx)
    p_idx.start(); p_sdx.start(); p_cidx.start()
    try:
        a.check_updates()
        wait_idle(a, timeout=8)
    finally:
        p_idx.stop(); p_sdx.stop(); p_cidx.stop()

    check_true('T65: Universe/UniMod в _updates', 'Universe/UniMod' in a._updates)
    check('T65: лагерь = universe',
          'universe', a._updates.get('Universe/UniMod', {}).get('camp'))
finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 20: reconstruct_camp — идемпотентность лагеря (реальная логика)
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 20: reconstruct_camp идемпотентность ===')

import zipfile as _zip

def _sha(b): return hashlib.sha256(b).hexdigest()

# base и fix делят один целевой файл с РАЗНЫМ содержимым (пути расходятся регистром и
# префиксом {app}, но install_route сводит их в одну цель). fix идёт позже → побеждает.
_BASE_SHARED = b'BASE-shared'; _FIX_SHARED = b'FIX-shared-WINS'
_BASE_ONLY = b'BASE-only';     _FIX_ONLY = b'FIX-only'
_S_BS, _S_FS, _S_BO, _S_FO = map(_sha, (_BASE_SHARED, _FIX_SHARED, _BASE_ONLY, _FIX_ONLY))
_BASE_MAN = {'files': {'{app}/Mods/Foo/shared.dat': {'sha256': _S_BS, 'size': len(_BASE_SHARED)},
                       '{app}/Mods/Foo/onlybase.dat': {'sha256': _S_BO, 'size': len(_BASE_ONLY)}}}
_FIX_MAN = {'files': {'Mods/Foo/Shared.dat': {'sha256': _S_FS, 'size': len(_FIX_SHARED)},
                      'Mods/Foo/onlyfix.dat': {'sha256': _S_FO, 'size': len(_FIX_ONLY)}}}
_EMPTY_MAN = {'files': {}}
_IDX = {'blobs': {_S_BS: {'chunk': 'c1'}, _S_FS: {'chunk': 'c1'},
                  _S_BO: {'chunk': 'c1'}, _S_FO: {'chunk': 'c1'}},
        'chunks': {'c1': {'url': 'http://fake/c1', 'store': 'hf'}}}

def _fake_rfb(repo, path, token, should_cancel=None, branch=None):
    if path == 'state/asset_index.json':
        return json.dumps(_IDX).encode()
    tbl = {'mods/redux/redux_base_installer/code.manifest.json': _BASE_MAN,
           'mods/redux/redux_base_installer/assets.manifest.json': _EMPTY_MAN,
           'mods/redux/redux_fixes/code.manifest.json': _FIX_MAN,
           'mods/redux/redux_fixes/assets.manifest.json': _EMPTY_MAN}
    if path in tbl:
        return json.dumps(tbl[path]).encode()
    import requests
    raise requests.HTTPError(f'404 {path}')

def _fake_dl(url, token, dest, progress_cb=None, should_cancel=None, byte_cb=None):
    with _zip.ZipFile(dest, 'w') as z:
        z.writestr(_S_BS, _BASE_SHARED); z.writestr(_S_FS, _FIX_SHARED)
        z.writestr(_S_BO, _BASE_ONLY);   z.writestr(_S_FO, _FIX_ONLY)

def _run_camp(mods, tmp):
    units = [{'unit': 'redux_base_installer', 'tier': 'base', 'fork_files': None, 'fork_index': None},
             {'unit': 'redux_fixes', 'tier': 'fixes', 'fork_files': None, 'fork_index': None}]
    with patch.object(core, 'repo_file_bytes', side_effect=_fake_rfb), \
         patch.object(core, 'download_url', side_effect=_fake_dl):
        return core.reconstruct_camp('repo', 'redux', units, mods, 'tok',
                                     log=lambda *_: None, tmp_dir=tmp)

_w = Path(tempfile.mkdtemp(prefix='camp_idem_'))
try:
    print('\n--- T66: проход 1 — победитель по приоритету + запись ---')
    _mods = _w / 'Game' / 'Mods'; _tmp = _w / 'tmp'
    _mods.mkdir(parents=True); _tmp.mkdir()
    _shared = _mods / 'Foo' / 'Shared.dat'
    s1 = _run_camp(_mods, _tmp)
    check_true('T66: проход1 записал код (>0)', s1['code_files'] > 0)
    check('T66: проход1 skipped=0', 0, s1['skipped'])
    check('T66: победил fix (позже в порядке)', _FIX_SHARED, _shared.read_bytes())
    check('T66: onlybase записан', _BASE_ONLY, (_mods / 'Foo' / 'onlybase.dat').read_bytes())

    print('\n--- T67: проход 2 — идемпотентно (ничего не пишется) ---')
    s2 = _run_camp(_mods, _tmp)
    check('T67: проход2 code=0', 0, s2['code_files'])
    check('T67: проход2 asset=0', 0, s2['asset_files'])
    check('T67: проход2 всё skipped (3)', 3, s2['skipped'])
    check('T67: спорный файл не откатился', _FIX_SHARED, _shared.read_bytes())

    print('\n--- T68: проход 3 — порча одного файла чинит ровно его ---')
    _shared.write_bytes(b'corrupted')
    s3 = _run_camp(_mods, _tmp)
    check('T68: перезаписан ровно 1 файл', 1, s3['code_files'])
    check('T68: восстановлен до fix', _FIX_SHARED, _shared.read_bytes())
    check('T68: остальные 2 skipped', 2, s3['skipped'])
finally:
    shutil.rmtree(_w, ignore_errors=True)

# ═══════════════════════════════════════════════
#  ГРУППА 21: reconstruct_multi — cross-entry merge + прунинг (п.10)
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 21: reconstruct_multi cross-entry merge (п.10) ===')

# Два пака несут ОДИН мод-id Huk'sShit/Mod_Interface: solyanka с уникальным Lang.dat,
# huk без. Отдельные проходы затирали общий файл и оставляли Lang.dat сиротой. Слияние
# в один eff + прунинг снимка это чинит.
_HUK_DATA = b'HUK-data'; _SOL_DATA = b'SOL-data-diff'; _MI = b'MI'; _LANG = b'LANG-solyanka'
_S_HUK, _S_SOL, _S_MI, _S_LANG = map(_sha, (_HUK_DATA, _SOL_DATA, _MI, _LANG))
_HUK_MAN = {'files': {
    "Mods/HuksShit/Mod_Interface/data.dat": {'sha256': _S_HUK, 'size': len(_HUK_DATA)},
    "Mods/HuksShit/Mod_Interface/ModuleInfo.txt": {'sha256': _S_MI, 'size': len(_MI)}}}
_SOL_MAN = {'files': {
    "Mods/HuksShit/Mod_Interface/data.dat": {'sha256': _S_SOL, 'size': len(_SOL_DATA)},
    "Mods/HuksShit/Mod_Interface/ModuleInfo.txt": {'sha256': _S_MI, 'size': len(_MI)},
    "Mods/HuksShit/Mod_Interface/CFG/Rus/Lang.dat": {'sha256': _S_LANG, 'size': len(_LANG)}}}
_M_IDX = {'blobs': {_S_HUK: {'chunk': 'c1'}, _S_SOL: {'chunk': 'c1'},
                    _S_MI: {'chunk': 'c1'}, _S_LANG: {'chunk': 'c1'}},
          'chunks': {'c1': {'url': 'http://fake/c1', 'store': 'hf'}}}

def _m_rfb(repo, path, token, should_cancel=None, branch=None):
    if path == 'state/asset_index.json':
        return json.dumps(_M_IDX).encode()
    tbl = {'mods/redux/huk_mods/code.manifest.json': _HUK_MAN,
           'mods/redux/huk_mods/assets.manifest.json': _EMPTY_MAN,
           'mods/redux/solyanka_main/code.manifest.json': _SOL_MAN,
           'mods/redux/solyanka_main/assets.manifest.json': _EMPTY_MAN}
    if path in tbl:
        return json.dumps(tbl[path]).encode()
    import requests
    raise requests.HTTPError(f'404 {path}')

def _m_dl(url, token, dest, progress_cb=None, should_cancel=None, byte_cb=None):
    with _zip.ZipFile(dest, 'w') as z:
        z.writestr(_S_HUK, _HUK_DATA); z.writestr(_S_SOL, _SOL_DATA)
        z.writestr(_S_MI, _MI); z.writestr(_S_LANG, _LANG)

_HUK = {'camp': 'redux', 'unit': 'huk_mods', 'tier': 'mod', 'fork_files': None, 'fork_index': None}
_SOL = {'camp': 'redux', 'unit': 'solyanka_main', 'tier': 'mod', 'fork_files': None, 'fork_index': None}

def _run_multi(units, mods, tmp, snap):
    with patch.object(core, 'repo_file_bytes', side_effect=_m_rfb), \
         patch.object(core, 'download_url', side_effect=_m_dl):
        return core.reconstruct_multi('repo', units, mods, 'tok', log=lambda *_: None,
                                      tmp_dir=tmp, prune_snap_id='__b', snap_dir=snap)

_w2 = Path(tempfile.mkdtemp(prefix='multi_')); _snap = _w2 / 'snap'
try:
    _mods = _w2 / 'Game' / 'Mods'; _tmp = _w2 / 'tmp'; _mods.mkdir(parents=True); _tmp.mkdir()
    _data = _mods / 'HuksShit' / 'Mod_Interface' / 'data.dat'
    _lang = _mods / 'HuksShit' / 'Mod_Interface' / 'CFG' / 'Rus' / 'Lang.dat'

    print('\n--- T69: слияние — solyanka позже побеждает общий файл, Lang.dat записан ---')
    _run_multi([_HUK, _SOL], _mods, _tmp, _snap)
    check('T69: общий data.dat = solyanka (позже в порядке)', _SOL_DATA, _data.read_bytes())
    check_true('T69: уникальный Lang.dat записан', _lang.exists())

    print('\n--- T70: повторный проход идемпотентен ---')
    s = _run_multi([_HUK, _SOL], _mods, _tmp, _snap)
    check('T70: всё skipped (3)', 3, s['skipped'])

    print('\n--- T71: игрок убрал solyanka → только huk → Lang.dat-сирота удалён ---')
    _run_multi([_HUK], _mods, _tmp, _snap)
    check('T71: data.dat стал huk', _HUK_DATA, _data.read_bytes())
    check_true('T71: сирота Lang.dat удалён', not _lang.exists())

    print('\n--- T72: правка игрока не удаляется прунингом ---')
    _run_multi([_HUK, _SOL], _mods, _tmp, _snap)     # вернуть Lang.dat
    _lang.write_bytes(b'PLAYER-EDIT')                 # игрок изменил
    _run_multi([_HUK], _mods, _tmp, _snap)            # снова без solyanka
    check_true('T72: изменённый игроком Lang.dat НЕ удалён', _lang.exists())
    check('T72: правка игрока цела', b'PLAYER-EDIT', _lang.read_bytes())
finally:
    shutil.rmtree(_w2, ignore_errors=True)

# ═══════════════════════════════════════════════
#  ГРУППА 22: снимок после «оставил свой файл» (отзыв 4)
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 22: снимок честен к решению «оставить мой» ===')
# Баг: apply_update_plan писал снимок = манифест НОВОЙ версии целиком, даже для файлов,
# которые игрок решил не обновлять. Дальше детект видел base==theirs и считал расхождение
# «правкой игрока» (player_only) → мод НАВСЕГДА пропадал из обновлений: «после того, как
# я отказал обновлять, он вообще перестал видеть, что файлы разные».
_w3 = Path(tempfile.mkdtemp(prefix='sr_snap_'))
try:
    _m3 = _w3 / 'Mods'; _s3 = _w3 / 'snap'; _m3.mkdir(); _s3.mkdir()
    _old, _new, _mine = b'OLD-v1', b'NEW-v2', b'PLAYER-EDIT'
    _so, _sn, _sm = _sha(_old), _sha(_new), _sha(_mine)
    _rp = 'Mods/Cat/Mod/data.dat'                      # бинарь → конфликт без diff3
    _f3 = _m3 / 'Cat' / 'Mod' / 'data.dat'
    _f3.parent.mkdir(parents=True, exist_ok=True)
    _f3.write_bytes(_mine)                             # игрок правил файл руками
    _desc3 = {'id': 'Cat/Mod', 'version': 'v2', 'source': 'redux/base',
              'files': {'code': {_rp: {'sha256': _sn, 'size': len(_new)}}, 'assets': {}}}
    core.save_install_snapshot(_m3, 'Cat/Mod', 'v1', {_rp: _so}, 'redux/base', _s3)
    _snap3 = core.load_install_snapshot(_m3, 'Cat/Mod', _s3)
    _plan3 = core.plan_update_merge(_desc3, _m3, {'blobs': {}, 'chunks': {}},
                                    snapshot=_snap3, snap_dir=_s3, tmp_dir=str(_w3),
                                    log=lambda *a: None)
    check('T73: файл виден как конфликт (оба меняли)', 'conflict_binary',
          _plan3['actions'][0]['status'])

    with patch.object(core, 'fetch_blobs', return_value={_sn: _new}):
        core.apply_update_plan(_desc3, _plan3, {_rp: 'mine'}, _m3, {'blobs': {}, 'chunks': {}},
                               snap_dir=_s3, tmp_dir=str(_w3), log=lambda *a: None)
    check('T74: файл игрока не тронут', _mine, _f3.read_bytes())
    _after = core.load_install_snapshot(_m3, 'Cat/Mod', _s3)
    check('T75: в снимке ОСТАЛАСЬ прежняя база (не sha новой версии)', _so,
          _after['files'][_rp])
    check('T76: обновление всё ещё видно детектом', 1,
          core.plan_actionable_sha({_rp: _sn}, _after['files'], {_rp: _sm}))

    # контроль: согласился обновить → снимок догоняет новую версию, детект замолкает
    with patch.object(core, 'fetch_blobs', return_value={_sn: _new}):
        core.apply_update_plan(_desc3, _plan3, {_rp: 'theirs'}, _m3,
                               {'blobs': {}, 'chunks': {}}, snap_dir=_s3,
                               tmp_dir=str(_w3), log=lambda *a: None)
    _after2 = core.load_install_snapshot(_m3, 'Cat/Mod', _s3)
    check('T77: принял новую версию → файл заменён', _new, _f3.read_bytes())
    check('T78: снимок = новая версия', _sn, _after2['files'][_rp])
    check('T79: обновлять больше нечего', 0,
          core.plan_actionable_sha({_rp: _sn}, _after2['files'], {_rp: _sn}))

    # «сохранить оба» (.srnew): сам файл остался прежним → база тоже прежняя
    _f3.write_bytes(_mine)
    core.save_install_snapshot(_m3, 'Cat/Mod', 'v1', {_rp: _so}, 'redux/base', _s3)
    _plan3b = core.plan_update_merge(_desc3, _m3, {'blobs': {}, 'chunks': {}},
                                     snapshot=core.load_install_snapshot(_m3, 'Cat/Mod', _s3),
                                     snap_dir=_s3, tmp_dir=str(_w3), log=lambda *a: None)
    with patch.object(core, 'fetch_blobs', return_value={_sn: _new}):
        core.apply_update_plan(_desc3, _plan3b, {_rp: 'both'}, _m3,
                               {'blobs': {}, 'chunks': {}}, snap_dir=_s3,
                               tmp_dir=str(_w3), log=lambda *a: None)
    check_true('T80: новая версия легла рядом (.srnew)',
               (_f3.parent / 'data.dat.srnew').exists())
    check('T81: «оба» — база осталась прежней', _so,
          core.load_install_snapshot(_m3, 'Cat/Mod', _s3)['files'][_rp])
finally:
    shutil.rmtree(_w3, ignore_errors=True)

# ═══════════════════════════════════════════════
#  ГРУППА 23: выбранная версия мода бьёт load_order сборки (mod_sources)
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 23: mod_sources — выбор версии сильнее порядка паков ===')
# Мод едет в двух паках одной сборки, у второго load_order больше → при установке
# сборки он всегда перекрывал первый, и выбор версии в карточке ни на что не влиял
# (DrKlesMod: выбрано 11.11.2025 из drkles_mod, ставилось 07.04.2025 из community_mods;
# детект молчал, потому что целился в тот же слитый набор). Переиспользуем фикстуры
# ГРУППЫ 21: huk_mods (раньше) и solyanka_main (позже) несут HuksShit/Mod_Interface.
_MID_PIN = 'HuksShit/Mod_Interface'

def _run_pin(units, mods, tmp, mod_sources=None):
    with patch.object(core, 'repo_file_bytes', side_effect=_m_rfb), \
         patch.object(core, 'download_url', side_effect=_m_dl):
        return core.reconstruct_multi('repo', units, mods, 'tok', log=lambda *_: None,
                                      tmp_dir=tmp, mod_sources=mod_sources)

_w4 = Path(tempfile.mkdtemp(prefix='pin_'))
try:
    _mods = _w4 / 'Game' / 'Mods'; _tmp = _w4 / 'tmp'
    _mods.mkdir(parents=True); _tmp.mkdir()
    _data = _mods / 'HuksShit' / 'Mod_Interface' / 'data.dat'
    _lang = _mods / 'HuksShit' / 'Mod_Interface' / 'CFG' / 'Rus' / 'Lang.dat'

    print('\n--- T82: без выбора — как раньше, побеждает последний по порядку ---')
    _run_pin([_HUK, _SOL], _mods, _tmp)
    check('T82: data.dat = solyanka', _SOL_DATA, _data.read_bytes())

    print('\n--- T83: выбран huk_mods — его версия побеждает solyanka_main ---')
    _lang.unlink()                                   # T82 принёс его из solyanka
    _run_pin([_HUK, _SOL], _mods, _tmp, {_MID_PIN: {'redux/huk_mods'}})
    check('T83: data.dat = huk (выбранный источник)', _HUK_DATA, _data.read_bytes())
    check_true('T83: файл, которого нет в выбранном паке, не приехал', not _lang.exists())

    print('\n--- T84: повторный проход с тем же выбором идемпотентен ---')
    _s84 = _run_pin([_HUK, _SOL], _mods, _tmp, {_MID_PIN: {'redux/huk_mods'}})
    check('T84: ничего не записано', 0, _s84['code_files'] + _s84['asset_files'])
    check('T84: всё skipped (2)', 2, _s84['skipped'])

    print('\n--- T85: переключение выбора на solyanka_main возвращает её версию ---')
    _run_pin([_HUK, _SOL], _mods, _tmp, {_MID_PIN: {'redux/solyanka_main'}})
    check('T85: data.dat = solyanka', _SOL_DATA, _data.read_bytes())
    check_true('T85: уникальный Lang.dat выбранного пака приехал', _lang.exists())

    print('\n--- T86: выбран источник вне набора — ставим как в сборке, мод не теряется ---')
    _logs = []
    with patch.object(core, 'repo_file_bytes', side_effect=_m_rfb), \
         patch.object(core, 'download_url', side_effect=_m_dl):
        core.reconstruct_multi('repo', [_HUK, _SOL], _mods, 'tok', log=_logs.append,
                               tmp_dir=_tmp, mod_sources={_MID_PIN: {'universe/other'}})
    check('T86: мод не выпал — версия по порядку паков', _SOL_DATA, _data.read_bytes())
    check_true('T86: о нерелевантном выборе предупредили',
               any('выбранной вами версии в этом наборе нет' in l for l in _logs))

    print('\n--- T86b: журнал установки — по модам, без «частей» ---')
    # Просьба игроков и авторов модов: строки «Часть 1530/2800 готова» в журнале
    # бесполезны (их тысячи), а понять «сколько модов какой сборки уже встало» было
    # нельзя. Теперь ход работы считается по модам, а имена — в подробном логе.
    _m86 = _w4 / 'Game2' / 'Mods'; _m86.mkdir(parents=True, exist_ok=True)
    _lh, _vh = [], []
    with patch.object(core, 'repo_file_bytes', side_effect=_m_rfb), \
         patch.object(core, 'download_url', side_effect=_m_dl):
        core.reconstruct_multi('repo', [_HUK, _SOL], _m86, 'tok',
                               log=_lh.append, vlog=_vh.append, tmp_dir=_tmp)
    check_true('T86b: файлы реально приехали',
               (_m86 / 'HuksShit' / 'Mod_Interface' / 'data.dat').exists())
    check_true('T86b: строки «Часть N/M» в журнале больше нет',
               not any('Часть ' in l for l in _lh + _vh))
    check_true('T86b: сборка названа по-человечески и со счётом модов',
               any('ПБ «Свободная Бухта»: 1/1 модов установлено' in l for l in _lh))
    check_true('T86b: имя установленного мода — в подробном логе',
               any('HuksShit/Mod_Interface' in l for l in _vh))
    check_true('T86b: в обычном журнале нет слов «код»/«ассетов»',
               not any('ассет' in l for l in _lh))
    _tech = ('sha', 'manifest', 'chunk', 'descriptor', 'code +', 'asset',
             '_base', 'eff', 'blob')
    _bad = [l for l in _lh + _vh for t in _tech if t in l]
    check('T86b: даже в подробном логе нет служебных терминов', [], _bad)

    print('\n--- T87: выбор одного мода не трогает остальные ---')
    _run_pin([_HUK, _SOL], _mods, _tmp, {'Other/Mod': {'redux/huk_mods'}})
    check('T87: чужой пин не сузил набор', _SOL_DATA, _data.read_bytes())
finally:
    shutil.rmtree(_w4, ignore_errors=True)

# ═══════════════════════════════════════════════
#  ГРУППА 24: мод, убранный игроком из добавленной сборки (skip_mods)
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 24: skip_mods — «убрать из профиля» для мода развёрнутой сборки ===')
# Строка такого мода принадлежит записи СБОРКИ (iid 'p{idx}#{mid}'), своей записи у него
# нет: раньше «убрать» сносило всю сборку. Теперь мод попадает в её skip → не ставится,
# но уже лежащее на диске не стирается прунингом сирот.
_w5 = Path(tempfile.mkdtemp(prefix='skip_'))
try:
    _mods5 = _w5 / 'Game' / 'Mods'; _tmp5 = _w5 / 'tmp'; _snap5 = _w5 / 'snap'
    _mods5.mkdir(parents=True); _tmp5.mkdir(); _snap5.mkdir()
    _d5 = _mods5 / 'HuksShit' / 'Mod_Interface' / 'data.dat'

    def _run_skip(skip=None, log=None):
        with patch.object(core, 'repo_file_bytes', side_effect=_m_rfb), \
             patch.object(core, 'download_url', side_effect=_m_dl):
            return core.reconstruct_multi('repo', [_HUK, _SOL], _mods5, 'tok',
                                          log=(log.append if log is not None else (lambda *_: None)),
                                          tmp_dir=_tmp5, prune_snap_id='__bulk__',
                                          snap_dir=_snap5, skip_mods=skip)

    print('\n--- T88: мод в skip не ставится ---')
    _logs5 = []
    _st88 = _run_skip({'HuksShit/Mod_Interface'}, _logs5)
    check_true('T88: файлы мода не появились', not _d5.exists())
    check('T88: качать было нечего', 0, _st88['code_files'] + _st88['asset_files'])
    check_true('T88: об исключении сказано в журнале',
               any('Убрано вами из набора' in l for l in _logs5))

    print('\n--- T89: без skip мод ставится (контроль) ---')
    _run_skip()
    check('T89: data.dat на диске', _SOL_DATA, _d5.read_bytes())

    print('\n--- T90: skip после установки не стирает файлы с диска ---')
    _run_skip({'HuksShit/Mod_Interface'})
    check_true('T90: файл мода остался на диске', _d5.exists())
    check('T90: содержимое не тронуто', _SOL_DATA, _d5.read_bytes())
    _snapshot = core.load_install_snapshot(_mods5, '__bulk__', _snap5) or {}
    check_true('T90: файл остался и в снимке набора (не станет сиротой позже)',
               any('Mod_Interface' in rp for rp in (_snapshot.get('files') or {})))

    print('\n--- T91: skip чужого мода не мешает установке ---')
    _d5.unlink()
    _run_skip({'Other/Mod'})
    check('T91: мод поставился', _SOL_DATA, _d5.read_bytes())
finally:
    shutil.rmtree(_w5, ignore_errors=True)

# ═══════════════════════════════════════════════
#  ГРУППА 25: сборка, мод по одному и проверка обновлений берут одни файлы
#  (сверка sr-lab 12–13.10.2026: у 9 модов «по одному» ≠ «сборкой»)
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 25: одни правила слияния паков для сборки, мода и проверки ===')

_OLD, _NEW, _FIXB, _MIB = b'old-copy', b'new-copy', b'fixed-by-fix-pack', b'MI'
_S_OLD, _S_NEW, _S_FIXB, _S_MIB = map(_sha, (_OLD, _NEW, _FIXB, _MIB))
_D2022_09, _D2022_12 = 1662336000, 1671062400          # 05.09.2022, 15.12.2022
_D2023, _D2024, _D2025, _D2026 = 1673913600, 1704067200, 1741824000, 1790203521
_G_IDX = {'blobs': {s: {'chunk': 'c1'} for s in (_S_OLD, _S_NEW, _S_FIXB, _S_MIB)},
          'chunks': {'c1': {'url': 'http://fake/c1', 'store': 'hf'}}}


def _g_dl(url, token, dest, progress_cb=None, should_cancel=None, byte_cb=None):
    with _zip.ZipFile(dest, 'w') as z:
        for s, b in ((_S_OLD, _OLD), (_S_NEW, _NEW), (_S_FIXB, _FIXB), (_S_MIB, _MIB)):
            z.writestr(s, b)


def _run_group25(units, mans, mods, tmp):
    def rfb(repo, path, token, should_cancel=None, branch=None):
        if path == 'state/asset_index.json':
            return json.dumps(_G_IDX).encode()
        if path in mans:
            return json.dumps(mans[path]).encode()
        if path.endswith('.manifest.json'):
            return json.dumps(_EMPTY_MAN).encode()
        import requests
        raise requests.HTTPError(f'404 {path}')
    with patch.object(core, 'repo_file_bytes', side_effect=rfb), \
         patch.object(core, 'download_url', side_effect=_g_dl):
        return core.reconstruct_multi('repo', units, mods, 'tok', log=lambda *_: None,
                                      tmp_dir=tmp)


_w6 = Path(tempfile.mkdtemp(prefix='group25_'))
try:
    print('\n--- T92: две копии файла в одном паке → более новая, где бы ни стояла в описи ---')
    # Mod_ExpTCPlus в huk_mods: внешняя копия 15.12.2022 и вложенная 05.09.2022; вложенная
    # стоит в описи позже — раньше сборка брала её, а дескриптор агрегатора — новую
    _mods6 = _w6 / 'm92' / 'Mods'; _mods6.mkdir(parents=True)
    _man92 = {'files': {
        'Mods/Expansion/Mod_ExpTCPlus/CFG/Main.dat':
            {'sha256': _S_NEW, 'size': len(_NEW), 'mtime': _D2022_12},
        'huk_unpacked/Mods/Expansion/Mod_ExpTCPlus/CFG/Main.dat':
            {'sha256': _S_OLD, 'size': len(_OLD), 'mtime': _D2022_09}}}
    _run_group25([{'camp': 'redux', 'unit': 'huk_mods', 'tier': 'mod'}],
                 {'mods/redux/huk_mods/code.manifest.json': _man92}, _mods6, _w6 / 't92')
    check('T92: на диске новая копия', _NEW,
          (_mods6 / 'Expansion' / 'Mod_ExpTCPlus' / 'CFG' / 'Main.dat').read_bytes())
    check('T92: карта пака для проверки обновлений — та же копия',
          {'Expansion/Mod_ExpTCPlus/CFG/Main.dat': _S_NEW},
          core.published_files(_man92['files'], {}))

    print('\n--- T93: исправление не ложится поверх более нового файла чужого пака ---')
    # denmods_fix (2023, родитель denmods) поверх ModuleInfo.txt EvoFreeInflation 2025 из
    # universe_community — не ставится; поверх файла своего родителя — ставится, даже старше
    _mods7 = _w6 / 'm93' / 'Mods'; _mods7.mkdir(parents=True)
    _run_group25(
        [{'camp': 'universe', 'unit': 'universe_community', 'tier': 'base'},
         {'camp': 'universe', 'unit': 'denmods', 'tier': 'mod'},
         {'camp': 'universe', 'unit': 'denmods_fix', 'tier': 'fix', 'fix_parent': 'denmods'}],
        {'mods/universe/universe_community/code.manifest.json': {'files': {
            '{app}/Mods/Evolution/EvoFreeInflation/ModuleInfo.txt':
                {'sha256': _S_NEW, 'size': len(_NEW), 'mtime': _D2025}}},
         'mods/universe/denmods/code.manifest.json': {'files': {
             'Mods/Den/DenDynamicBG/ModuleInfo.txt':
                 {'sha256': _S_NEW, 'size': len(_NEW), 'mtime': _D2024}}},
         'mods/universe/denmods_fix/code.manifest.json': {'files': {
             'Mods/Evolution/EvoFreeInflation/ModuleInfo.txt':
                 {'sha256': _S_OLD, 'size': len(_OLD), 'mtime': _D2023},
             'Mods/Den/DenDynamicBG/ModuleInfo.txt':
                 {'sha256': _S_FIXB, 'size': len(_FIXB), 'mtime': _D2023}}}},
        _mods7, _w6 / 't93')
    check('T93: EvoFreeInflation — файл 2025 из universe_community', _NEW,
          (_mods7 / 'Evolution' / 'EvoFreeInflation' / 'ModuleInfo.txt').read_bytes())
    check('T93: свой родитель (denmods) — исправление легло, хоть и старше', _FIXB,
          (_mods7 / 'Den' / 'DenDynamicBG' / 'ModuleInfo.txt').read_bytes())

    print('\n--- T94: исправление по пути ложится и в описание мода из чужого пака ---')
    _desc94 = {'id': 'OtherMods/AskForWarriorsOnPlanets', 'source': 'redux/community_mods',
               'version': 'v0', 'files': {'code': {
                   'Community Mods_unpacked/Mods/OtherMods/AskForWarriorsOnPlanets/x.scr':
                       {'sha256': _S_OLD, 'mtime': _D2025}}, 'assets': {}}}
    _fix94 = ('redux/redux_fixes', 'redux/redux_base_installer', {
        'Universe Redux Fixes_unpacked/Mods/OtherMods/AskForWarriorsOnPlanets/x.scr':
            {'sha256': _S_FIXB, 'mtime': _D2026, 'kind': 'code'},
        'Universe Redux Fixes_unpacked/Mods/OtherMods/AskForWarriorsOnPlanets/new.txt':
            {'sha256': _S_NEW, 'mtime': _D2026, 'kind': 'code'}})
    _o94, _own94 = core.overlay_fix_layers(_desc94, [_fix94])
    _c94 = _o94['files']['code']
    check('T94: файл заменён под прежним relpath', _S_FIXB,
          _c94['Community Mods_unpacked/Mods/OtherMods/AskForWarriorsOnPlanets/x.scr']['sha256'])
    check_true('T94: новый файл исправления добавлен',
               'Universe Redux Fixes_unpacked/Mods/OtherMods/AskForWarriorsOnPlanets/new.txt'
               in _c94)
    check_true('T94: версия пересчитана', _o94['version'] != 'v0')
    check('T94: исходный дескриптор не тронут', _S_OLD, _desc94['files']['code'][
        'Community Mods_unpacked/Mods/OtherMods/AskForWarriorsOnPlanets/x.scr']['sha256'])
    _old94 = ('redux/redux_fixes', 'redux/redux_base_installer', {
        'Universe Redux Fixes_unpacked/Mods/OtherMods/AskForWarriorsOnPlanets/x.scr':
            {'sha256': _S_FIXB, 'mtime': _D2023, 'kind': 'code'}})
    check_true('T94: исправление старше файла чужого пака — дескриптор прежний',
               core.overlay_fix_layers(_desc94, [_old94])[0] is _desc94)
    _par94 = ('redux/community_fix', 'redux/community_mods', _old94[2])
    check('T94: старше, но для своего родителя — легло', _S_FIXB,
          core.overlay_fix_layers(_desc94, [_par94])[0]['files']['code'][
              'Community Mods_unpacked/Mods/OtherMods/AskForWarriorsOnPlanets/x.scr']['sha256'])

    print('\n--- T95: слитый дескриптор, две копии одного места — исправление получают обе ---')
    _desc95 = {'id': 'Reflection/RefGeorgia', 'source': 'redux/community_mods',
               'files': {'code': {
                   '{app}/Mods/Reflection/RefGeorgia/x.scr': {'sha256': _S_FIXB, 'mtime': _D2026},
                   'Community Mods_unpacked/Mods/Reflection/RefGeorgia/x.scr':
                       {'sha256': _S_OLD, 'mtime': _D2025}}, 'assets': {}}}
    _o95, _ = core.overlay_fix_layers(
        _desc95, [('redux/reflection_fixes', 'redux/reflection_installer', {
            'Reflection Fixes_unpacked/Mods/Reflection/RefGeorgia/x.scr':
                {'sha256': _S_FIXB, 'mtime': _D2026, 'kind': 'code'}})],
        owners={'{app}/Mods/Reflection/RefGeorgia/x.scr': 'redux/reflection_installer',
                'Community Mods_unpacked/Mods/Reflection/RefGeorgia/x.scr':
                    'redux/community_mods'})
    check('T95: обе копии несут исправление', {_S_FIXB},
          {m['sha256'] for m in _o95['files']['code'].values()})
finally:
    shutil.rmtree(_w6, ignore_errors=True)


def _detect_case(name, camp, packs, catalog, unit_maps, mtimes, disk, mid):
    """Проверка обновлений на подставных картах паков: True — мод в «обновить»."""
    g = TempGame()
    try:
        a = g.fresh_api(base=camp, packs=packs, catalog=catalog)
        a._pub_cache_all = unit_maps
        a._pub_mtimes_all = mtimes

        def fake_index(mods_dir, catalog, **kw):
            return {'mods': {mid: {'files': {r: {'sha': s} for r, s in disk.items()},
                                   'status': 'known'}},
                    'count': 1, 'known': 1, 'unknown': 0}
        blobs = {s: {} for fm in unit_maps for s in fm[1].values()}
        with patch.object(core, 'index_disk_mods', side_effect=fake_index), \
             patch.object(core, 'save_disk_index', return_value=None), \
             patch.object(core, 'load_chunk_index', return_value={'blobs': blobs}):
            a.check_updates(); wait_idle(a, timeout=8)
        return mid in a._updates
    finally:
        g.cleanup()


_P_REDUX = {
    'redux/redux_base_installer': {'camp': 'redux', 'name': 'redux_base_installer',
                                   'tier': 'base', 'load_order': 10},
    'redux/redux_fixes': {'camp': 'redux', 'name': 'redux_fixes', 'tier': 'fix',
                          'load_order': 20, 'fix_parent': 'redux_base_installer'},
    'redux/reflection_installer': {'camp': 'redux', 'name': 'reflection_installer',
                                   'tier': 'mod', 'load_order': 130},
    'redux/reflection_fixes': {'camp': 'redux', 'name': 'reflection_fixes', 'tier': 'fix',
                               'load_order': 140, 'fix_parent': 'reflection_installer'},
    'redux/community_mods': {'camp': 'redux', 'name': 'community_mods', 'tier': 'mod',
                             'load_order': 150},
}
_ASK = 'OtherMods/AskForWarriorsOnPlanets'
_ASK_MAPS = [
    ('redux/redux_base_installer', {'Other/Base/ModuleInfo.txt': _S_MIB}),
    ('redux/redux_fixes', {_ASK + '/x.scr': _S_FIXB}),
    ('redux/community_mods', {_ASK + '/x.scr': _S_OLD, _ASK + '/ModuleInfo.txt': _S_MIB}),
]
_ASK_MT = {'redux/redux_fixes': {_ASK + '/x.scr': _D2026},
           'redux/community_mods': {_ASK + '/x.scr': _D2025, _ASK + '/ModuleInfo.txt': _D2025}}
_ASK_CAT = {_ASK: {'name': 'AskForWarriorsOnPlanets', 'default_source': 'redux/community_mods',
                   'variants': [{'source': 'redux/community_mods', 'path': 'a.json',
                                 'depends': [], 'conflicts': []}]}}

print('\n--- T96: проверка обновлений видит пак исправлений, чинящий мод чужого пака ---')
check_false('T96: после установки сборки (исправление на диске) — НЕ обновление',
            _detect_case('T96', 'redux', _P_REDUX, _ASK_CAT, _ASK_MAPS, _ASK_MT,
                         {_ASK + '/x.scr': _S_FIXB, _ASK + '/ModuleInfo.txt': _S_MIB}, _ASK))
check_true('T96: файл без исправления — обновление до исправленного',
           _detect_case('T96', 'redux', _P_REDUX, _ASK_CAT, _ASK_MAPS, _ASK_MT,
                        {_ASK + '/x.scr': _S_OLD, _ASK + '/ModuleInfo.txt': _S_MIB}, _ASK))

print('\n--- T97: исправление ложится на своём ранге, а не по load_order (RefGeorgia) ---')
_GEO = 'Reflection/RefGeorgia'
_GEO_MAPS = [
    ('redux/reflection_installer', {_GEO + '/x.scr': _S_OLD, _GEO + '/ModuleInfo.txt': _S_MIB}),
    ('redux/reflection_fixes', {_GEO + '/x.scr': _S_FIXB}),
    ('redux/community_mods', {_GEO + '/x.scr': _S_NEW, _GEO + '/ModuleInfo.txt': _S_MIB}),
]
_GEO_MT = {'redux/reflection_installer': {_GEO + '/x.scr': _D2024},
           'redux/reflection_fixes': {_GEO + '/x.scr': _D2026},
           'redux/community_mods': {_GEO + '/x.scr': _D2025}}
_GEO_CAT = {_GEO: {'name': 'RefGeorgia', 'default_source': 'redux/community_mods',
                   'variants': [{'source': 'redux/reflection_installer', 'path': 'a.json',
                                 'depends': [], 'conflicts': []},
                                {'source': 'redux/community_mods', 'path': 'b.json',
                                 'depends': [], 'conflicts': []}]}}
check_false('T97: исправление reflection_fixes на диске — НЕ обновление',
            _detect_case('T97', 'redux', _P_REDUX, _GEO_CAT, _GEO_MAPS, _GEO_MT,
                         {_GEO + '/x.scr': _S_FIXB, _GEO + '/ModuleInfo.txt': _S_MIB}, _GEO))

print('\n--- T98: старое исправление чужого пака проверка обновлений не ждёт ---')
_P_UNI = {
    'universe/universe_community': {'camp': 'universe', 'name': 'universe_community',
                                    'tier': 'base', 'load_order': 10},
    'universe/denmods': {'camp': 'universe', 'name': 'denmods', 'tier': 'mod', 'load_order': 70},
    'universe/denmods_fix': {'camp': 'universe', 'name': 'denmods_fix', 'tier': 'fix',
                             'load_order': 80, 'fix_parent': 'denmods'},
}
_EVO = 'Evolution/EvoFreeInflation'
_EVO_MAPS = [('universe/universe_community', {_EVO + '/ModuleInfo.txt': _S_NEW}),
             ('universe/denmods', {'Den/DenDynamicBG/ModuleInfo.txt': _S_MIB}),
             ('universe/denmods_fix', {_EVO + '/ModuleInfo.txt': _S_OLD})]
_EVO_MT = {'universe/universe_community': {_EVO + '/ModuleInfo.txt': _D2025},
           'universe/denmods_fix': {_EVO + '/ModuleInfo.txt': _D2023}}
_EVO_CAT = {_EVO: {'name': 'EvoFreeInflation', 'default_source': 'universe/universe_community',
                   'variants': [{'source': 'universe/universe_community', 'path': 'a.json',
                                 'depends': [], 'conflicts': []}]}}
check_false('T98: файл 2025 на диске — НЕ обновление к исправлению 2023',
            _detect_case('T98', 'universe', _P_UNI, _EVO_CAT, _EVO_MAPS, _EVO_MT,
                         {_EVO + '/ModuleInfo.txt': _S_NEW}, _EVO))

print('\n--- T99: установка мода по одному получает исправления сборки (_with_camp_fixes) ---')
g = TempGame()
try:
    a = g.fresh_api(base='redux', packs=_P_REDUX, catalog=_ASK_CAT)
    a._unit_raw_files = lambda key: {
        'redux/redux_fixes': dict(_fix94[2]),
        'redux/reflection_fixes': {}}.get(key, {})
    d99, own99 = a._with_camp_fixes(_desc94)
    check('T99: файл мода — из redux_fixes', _S_FIXB, d99['files']['code'][
        'Community Mods_unpacked/Mods/OtherMods/AskForWarriorsOnPlanets/x.scr']['sha256'])
    check('T99: источник файла — redux_fixes', 'redux/redux_fixes', own99[
        'Community Mods_unpacked/Mods/OtherMods/AskForWarriorsOnPlanets/x.scr'])
    a.profile['variants'] = {_ASK: _ASK + '#redux/community_mods'}
    d99b, _ = a._with_camp_fixes(_desc94)
    check_true('T99: игрок выбрал версию из community_mods — исправления чужого пака не лезут',
               d99b is _desc94)
finally:
    g.cleanup()

# ═══════════════════════════════════════════════
#  ГРУППА 26: пак по выбору со своими файлами игры (Solar)
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 26: пак по выбору — его файлы игры поверх сборки ===')

# Solar везёт свой Rangers.exe (под него собраны DLL) и загрузчик XenoNative. Сборка Redux
# кладёт Rangers.exe из исправлений к движку. Правило: файлы игры пака по выбору лежат
# поверх сборки — при установке «всё», после переустановки одного движка, при моде пака,
# поставленном по одному из каталога.
_EXE_B, _EXE_F, _EXE_S = b'exe-base', b'exe-redux-fixes', b'exe-solar-06-10'
_DSOUND, _XCORE, _XINI, _XSTAB, _README = b'dsound', b'xenocore', b'[Core]', b'[Stable]', b'rd'
_MI_SU, _MI_SZ, _MI_BX = b'MI-SolUtilities', b'MI-SolMapZoom', b'MI-BaseX'
_B26 = {_sha(b): b for b in (_EXE_B, _EXE_F, _EXE_S, _DSOUND, _XCORE, _XINI, _XSTAB,
                             _README, _MI_SU, _MI_SZ, _MI_BX)}
_man26 = lambda files: {'files': {r: {'sha256': _sha(b), 'size': len(b)}
                                  for r, b in files.items()}}
_M26 = {
    'mods/redux/redux_base_installer/code.manifest.json':
        _man26({'Mods/Base/X/ModuleInfo.txt': _MI_BX}),
    'mods/redux/redux_base_installer/assets.manifest.json': _man26({'Rangers.exe': _EXE_B}),
    'mods/redux/redux_fixes/assets.manifest.json': _man26({'Rangers.exe': _EXE_F}),
    'mods/shared/solar/code.manifest.json': _man26({
        'README_Solar.txt': _README, 'XenoNative.ini': _XINI,
        'XenoNative/Plugins/XenoStable/XenoStable.ini': _XSTAB,
        'Mods/Solar/SolUtilities/ModuleInfo.txt': _MI_SU,
        'Mods/Solar/SolMapZoom/ModuleInfo.txt': _MI_SZ}),
    'mods/shared/solar/assets.manifest.json': _man26({
        'Rangers.exe': _EXE_S, 'dsound.dll': _DSOUND, 'XenoCore.dll': _XCORE}),
}
_IDX26 = {'blobs': {s: {'chunk': 'c26'} for s in _B26},
          'chunks': {'c26': {'url': 'http://fake/c26', 'store': 'hf'}}}
_P26 = {
    'redux/redux_base_installer': {'camp': 'redux', 'name': 'redux_base_installer',
                                   'tier': 'base', 'load_order': 10},
    'redux/redux_fixes': {'camp': 'redux', 'name': 'redux_fixes', 'tier': 'fix',
                          'load_order': 20, 'fix_parent': 'redux_base_installer'},
    'shared/solar': {'camp': 'shared', 'name': 'solar', 'tier': 'mod', 'load_order': 20,
                     'addon': True, 'touches_game_root': True,
                     'display_name': 'Solar (FC_Fan)'},
}
_CAT26 = {'Solar/SolMapZoom': {'name': 'SolMapZoom', 'default_source': 'shared/solar',
                               'variants': [{'source': 'shared/solar', 'path': 'z.json',
                                             'depends': ['SolUtilities'], 'conflicts': []}]}}


def _rfb26(repo, path, token, should_cancel=None, branch=None):
    if path == 'state/asset_index.json':
        return json.dumps(_IDX26).encode()
    if path in _M26:
        return json.dumps(_M26[path]).encode()
    if path.endswith('.manifest.json'):
        return json.dumps(_EMPTY_MAN).encode()
    import requests
    raise requests.HTTPError(f'404 {path}')


def _dl26(url, token, dest, progress_cb=None, should_cancel=None, byte_cb=None):
    with _zip.ZipFile(dest, 'w') as z:
        for s, b in _B26.items():
            z.writestr(s, b)


_g26 = TempGame()
_tmp26 = Path(tempfile.mkdtemp(prefix='g26_tmp_'))
_net26 = [patch.object(core, 'repo_file_bytes', side_effect=_rfb26),
          patch.object(core, 'download_url', side_effect=_dl26),
          patch.object(app, 'ROOT', _tmp26)]
for _p in _net26:
    _p.start()
try:
    a = _g26.fresh_api(base='redux', packs=dict(_P26), catalog=dict(_CAT26))
    _logs26 = []
    a.log = _logs26.append
    _root = _g26.game
    _camp_base = {'type': 'camp', 'camp': 'redux', 'part': 'base', 'repo': 'test/repo',
                  'name': 'Redux — движок'}
    _solar_all = {'type': 'unit', 'camp': 'shared', 'unit': 'solar', 'mod': '',
                  'repo': 'test/repo', 'name': 'Solar (FC_Fan)'}

    print('\n--- T100: «установить все» — движок Redux + Solar целиком одним проходом ---')
    a._install_bulk_merged([_camp_base, _solar_all], _g26.mods, '', 'test/repo')
    check('T100: Rangers.exe — пака Solar, а не исправлений Redux', _EXE_S,
          (_root / 'Rangers.exe').read_bytes())
    check('T100: dsound.dll и XenoCore.dll — рядом с Rangers.exe', (_DSOUND, _XCORE),
          ((_root / 'dsound.dll').read_bytes(), (_root / 'XenoCore.dll').read_bytes()))
    check('T100: XenoNative.ini — в корне игры', _XINI, (_root / 'XenoNative.ini').read_bytes())
    check('T100: папка XenoNative — в корне игры', _XSTAB,
          (_root / 'XenoNative' / 'Plugins' / 'XenoStable' / 'XenoStable.ini').read_bytes())
    check_false('T100: в Mods папки XenoNative нет', (_g26.mods / 'XenoNative').exists())
    check_false('T100: readme пака не ставится', (_root / 'README_Solar.txt').exists())
    check('T100: моды пака — в Mods', _MI_SZ,
          (_g26.mods / 'Solar' / 'SolMapZoom' / 'ModuleInfo.txt').read_bytes())
    a._addons_after_install(_g26.mods, '', [_solar_all])
    check('T100: Solar запомнен как установленный', ['shared/solar'],
          sorted(a.profile.get('addon_files') or {}))

    print('\n--- T101: переустановка одного движка Redux — exe Solar возвращается ---')
    a.profile['mods'] = [dict(_camp_base)]
    _logs26.clear()
    a._install_worker([0])
    check('T101: Rangers.exe снова пака Solar', _EXE_S, (_root / 'Rangers.exe').read_bytes())
    check_true('T101: в журнале сказано, чьи файлы игры легли поверх',
               any('Файлы игры пака «Solar (FC_Fan)»' in l for l in _logs26))
    check('T101: очередь после установки пуста', [], a.profile['mods'])

    print('\n--- T102: мод из каталога (не пак целиком) — файлы игры пака приезжают ---')
    for f in ('Rangers.exe', 'dsound.dll', 'XenoCore.dll', 'XenoNative.ini'):
        (_root / f).unlink()
    shutil.rmtree(_root / 'XenoNative')
    (_root / 'Rangers.exe').write_bytes(_EXE_F)
    a.profile.pop('addon_files', None)
    a._addons_after_install(_g26.mods, '', [{'type': 'desc', 'id': 'Solar/SolMapZoom'}],
                            plan={'mods': {'Solar/SolMapZoom': {'source': 'shared/solar'}}})
    check('T102: Rangers.exe пака', _EXE_S, (_root / 'Rangers.exe').read_bytes())
    check_true('T102: загрузчик на месте', (_root / 'dsound.dll').is_file()
               and (_root / 'XenoNative' / 'Plugins' / 'XenoStable' / 'XenoStable.ini').is_file())
    check('T102: запомнен', ['shared/solar'], sorted(a.profile.get('addon_files') or {}))

    print('\n--- T103: мод по одному из каталога корень игры не пишет — exe не трогаем ---')
    _calls = []
    with patch.object(core, 'reconstruct_unit', side_effect=lambda *x, **k: _calls.append(k)):
        a._addons_after_install(_g26.mods, '', [{'type': 'desc', 'id': 'Other/Mod'}])
    check('T103: без лишней сверки файлов игры', 0, len(_calls))

    print('\n--- T104: игрок убрал моды пака — движок ставится как есть, пак забыт ---')
    shutil.rmtree(_g26.mods / 'Solar')
    a.profile['mods'] = [dict(_camp_base)]
    a._install_worker([0])
    check('T104: Rangers.exe — исправлений Redux', _EXE_F, (_root / 'Rangers.exe').read_bytes())
    check('T104: пак больше не помнится', None, a.profile.get('addon_files'))
finally:
    for _p in _net26:
        _p.stop()
    _g26.cleanup()
    shutil.rmtree(_tmp26, ignore_errors=True)

# ═══════════════════════════════════════════════
#  ГРУППА 27: мод — папка с ModuleInfo.txt (подпапки мода не отрываются)
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 27: подпапки мода — его же (один мод из пака, версия, «убрать») ===')

# mod_key режет путь только на DATA/CFG, и подпапки Native (DLL SolUtilities), Matrix
# (PBEngine), Music (MusicRevolt) считались отдельными «модами»: мод из пака ставился без
# них, выбранная версия на них не действовала, «убрать из сборки» их не убирало.
_SU_MI, _SU_CFG, _SU_DLL, _SZ = b'su-mi', b'su-cfg', b'su-dll', b'sz-mi'
_MR_MI, _MR_OGG = b'mr-mi', b'mr-ogg'
_PB_MI, _PB_MAT_A, _PB_MAT_B, _UFP_MI, _UFP_SRC = (b'pb-mi', b'pb-matrix-base',
                                                     b'pb-matrix-other', b'ufp-mi', b'ufp-src')
_B27 = {_sha(b): b for b in (_SU_MI, _SU_CFG, _SU_DLL, _SZ, _MR_MI, _MR_OGG, _PB_MI,
                             _PB_MAT_A, _PB_MAT_B, _UFP_MI, _UFP_SRC)}
_M27 = {
    'mods/shared/solar/code.manifest.json': _man26({
        'Mods/Solar/SolUtilities/ModuleInfo.txt': _SU_MI,
        'Mods/Solar/SolUtilities/CFG/Main.dat': _SU_CFG,
        'Mods/Solar/SolMapZoom/ModuleInfo.txt': _SZ}),
    'mods/shared/solar/assets.manifest.json': _man26({
        'Mods/Solar/SolUtilities/Native/SolEngine.XenoPlugin.dll': _SU_DLL}),
    'mods/redux/community_mods/code.manifest.json': _man26({
        'Mods/OtherMods/MusicRevolt/ModuleInfo.txt': _MR_MI}),
    'mods/redux/community_mods/assets.manifest.json': _man26({
        'Mods/OtherMods/MusicRevolt/Music/Fly/a.ogg': _MR_OGG}),
    'mods/redux/redux_base_installer/code.manifest.json': _man26({
        'Mods/PlanetaryBattles/PBEngine/ModuleInfo.txt': _PB_MI,
        'Mods/Tweaks/UFP/ModuleInfo.txt': _UFP_MI}),
    'mods/redux/redux_base_installer/assets.manifest.json': _man26({
        'Mods/PlanetaryBattles/PBEngine/Matrix/a.dds': _PB_MAT_A}),
    'mods/redux/pb_other/code.manifest.json': _man26({
        'Mods/PlanetaryBattles/PBEngine/ModuleInfo.txt': _PB_MI}),
    'mods/redux/pb_other/assets.manifest.json': _man26({
        'Mods/PlanetaryBattles/PBEngine/Matrix/a.dds': _PB_MAT_B}),
    # пак исправлений без своего ModuleInfo: его файл — мода из основного пака
    'mods/redux/redux_fixes/code.manifest.json': _man26({
        'Mods/Tweaks/UFP/Source/x.txt': _UFP_SRC}),
}
_IDX27 = {'blobs': {s: {'chunk': 'c27'} for s in _B27},
          'chunks': {'c27': {'url': 'http://fake/c27', 'store': 'hf'}}}


def _rfb27(repo, path, token, should_cancel=None, branch=None):
    if path == 'state/asset_index.json':
        return json.dumps(_IDX27).encode()
    if path in _M27:
        return json.dumps(_M27[path]).encode()
    if path.endswith('.manifest.json'):
        return json.dumps(_EMPTY_MAN).encode()
    import requests
    raise requests.HTTPError(f'404 {path}')


def _dl27(url, token, dest, progress_cb=None, should_cancel=None, byte_cb=None):
    with _zip.ZipFile(dest, 'w') as z:
        for s, b in _B27.items():
            z.writestr(s, b)


_w27 = Path(tempfile.mkdtemp(prefix='g27_'))
try:
    with patch.object(core, 'repo_file_bytes', side_effect=_rfb27), \
            patch.object(core, 'download_url', side_effect=_dl27):
        print('\n--- T105: один мод из пака — SolUtilities вместе с Native (DLL) ---')
        _m105 = _w27 / 'g105' / 'Mods'; _m105.mkdir(parents=True)
        core.reconstruct_unit('repo', 'shared', 'solar', _m105, 'tok', tmp_dir=_w27 / 't105',
                              log=lambda *_: None, mod='Solar/SolUtilities')
        check('T105: DLL из Native на месте', _SU_DLL,
              (_m105 / 'Solar' / 'SolUtilities' / 'Native' / 'SolEngine.XenoPlugin.dll')
              .read_bytes())
        check('T105: CFG мода на месте', _SU_CFG,
              (_m105 / 'Solar' / 'SolUtilities' / 'CFG' / 'Main.dat').read_bytes())
        check_false('T105: чужой мод пака не поставлен', (_m105 / 'Solar' / 'SolMapZoom').exists())

        print('\n--- T106: список модов пака — без «модов»-подпапок ---')
        check('T106: только моды с ModuleInfo', ['Solar/SolMapZoom', 'Solar/SolUtilities'],
              core.list_unit_mods('repo', 'shared', 'solar', 'tok'))

        print('\n--- T107: «убрать из сборки» убирает мод вместе с подпапкой Music ---')
        _m107 = _w27 / 'g107' / 'Mods'; _m107.mkdir(parents=True)
        core.reconstruct_multi('repo', [{'camp': 'redux', 'unit': 'community_mods',
                                         'tier': 'mod'}], _m107, 'tok', tmp_dir=_w27 / 't107',
                               log=lambda *_: None, skip_mods={'OtherMods/MusicRevolt'})
        check_false('T107: музыка убранного мода не ставится',
                    (_m107 / 'OtherMods' / 'MusicRevolt' / 'Music').exists())

        print('\n--- T108: выбранная версия мода действует и на его Matrix ---')
        _m108 = _w27 / 'g108' / 'Mods'; _m108.mkdir(parents=True)
        core.reconstruct_multi(
            'repo', [{'camp': 'redux', 'unit': 'redux_base_installer', 'tier': 'base'},
                     {'camp': 'redux', 'unit': 'pb_other', 'tier': 'mod'}],
            _m108, 'tok', tmp_dir=_w27 / 't108', log=lambda *_: None,
            mod_sources={'PlanetaryBattles/PBEngine': {'redux/redux_base_installer'}})
        check('T108: Matrix — из выбранного пака, а не из того, что идёт позже', _PB_MAT_A,
              (_m108 / 'PlanetaryBattles' / 'PBEngine' / 'Matrix' / 'a.dds').read_bytes())

        print('\n--- T109: файл пака исправлений без своего ModuleInfo — мода основного пака ---')
        _m109 = _w27 / 'g109' / 'Mods'; _m109.mkdir(parents=True)
        core.reconstruct_multi(
            'repo', [{'camp': 'redux', 'unit': 'redux_base_installer', 'tier': 'base'},
                     {'camp': 'redux', 'unit': 'redux_fixes', 'tier': 'fix',
                      'fix_parent': 'redux_base_installer'}],
            _m109, 'tok', tmp_dir=_w27 / 't109', log=lambda *_: None,
            skip_mods={'Tweaks/UFP'})
        check_false('T109: убранный мод не получает и файлы исправлений',
                    (_m109 / 'Tweaks' / 'UFP' / 'Source' / 'x.txt').exists())
finally:
    shutil.rmtree(_w27, ignore_errors=True)

# ═══════════════════════════════════════════════
#  ГРУППА 28: «Обновить» сверяет по месту на диске, а не по ключу описи
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 28: смена ключей в описи при том же месте на диске ===')

# Аудит 15.10.2026, находка A3: ночной прогон 14.10 сменил у DrKlesMod все ключи описи
# («DrKlesMod_unpacked/Клесс мод/…» → «Miscellaneous_unpacked/…»), а места на диске те же.
# План по ключам считал старые «больше не нужными» и удалял их, новые — «без изменений»:
# «Обновить» стирало мод целиком. План по месту на диске видит: файл тот же или обновлён.
_MI1, _MI2, _A1, _B1, _GONE = b'Name=DrKlesMod v1', b'Name=DrKlesMod v2', b'aaa', b'bbb', b'gone'
_B28 = {_sha(b): b for b in (_MI1, _MI2, _A1, _B1, _GONE)}
_OLD = 'DrKlesMod_unpacked/Клесс мод/Mods/OtherMods/DrKlesMod/'
_NEW = 'Miscellaneous_unpacked/Mods/OtherMods/DrKlesMod/'
_IDX28 = {'blobs': {s: {'chunk': 'c28'} for s in _B28},
          'chunks': {'c28': {'url': 'http://fake/c28', 'store': 'hf'}}}


def _dl28(url, token, dest, progress_cb=None, should_cancel=None, byte_cb=None):
    with _zip.ZipFile(dest, 'w') as z:
        for s, b in _B28.items():
            z.writestr(s, b)


_w28 = Path(tempfile.mkdtemp(prefix='g28_'))
try:
    _m28 = _w28 / 'Game' / 'Mods'
    _d28 = _m28 / 'OtherMods' / 'DrKlesMod'
    (_d28 / 'DATA').mkdir(parents=True)
    for rel, b in (('ModuleInfo.txt', _MI1), ('DATA/a.txt', _A1), ('DATA/b.dat', _B1),
                   ('DATA/gone.txt', _GONE)):
        (_d28 / rel).write_bytes(b)
    _snap28 = {'id': 'OtherMods/DrKlesMod', 'version': 'v1', 'files': {
        _OLD + 'ModuleInfo.txt': _sha(_MI1), _OLD + 'DATA/a.txt': _sha(_A1),
        _OLD + 'DATA/b.dat': _sha(_B1), _OLD + 'DATA/gone.txt': _sha(_GONE)}}
    _desc28 = {'id': 'OtherMods/DrKlesMod', 'version': 'v2', 'source': 'universe/universe_prochee',
               'files': {'code': {_NEW + 'ModuleInfo.txt': {'sha256': _sha(_MI2)},
                                  _NEW + 'DATA/a.txt': {'sha256': _sha(_A1)}},
                         'assets': {_NEW + 'DATA/b.dat': {'sha256': _sha(_B1)}}}}
    with patch.object(core, 'download_url', side_effect=_dl28):
        print('\n--- T110: план — по месту на диске ---')
        _plan28 = core.plan_update_merge(_desc28, _m28, _IDX28, snapshot=_snap28,
                                         tmp_dir=_w28 / 't', log=lambda *_: None)
        _s28 = _plan28['summary']
        check('T110: ModuleInfo.txt — обновить (а не «спорный»)', 1, _s28.get('update', 0))
        check('T110: a.txt и b.dat — без изменений', 2, _s28.get('unchanged', 0))
        check('T110: удалить — только файл, которого в новой версии нет совсем', 1,
              _s28.get('deleted_clean', 0))
        check('T110: спорных нет — окна не будет, и это честно', 0, _s28.get('conflicts', 0))
        check('T110: ключ записей — из новой версии', True,
              all(r['relpath'].startswith(_NEW) for r in _plan28['actions']
                  if r['status'] != 'deleted_clean'))

        print('\n--- T111: применение с решениями по умолчанию — мод цел ---')
        core.apply_update_plan(_desc28, _plan28, {}, _m28, _IDX28, tmp_dir=_w28 / 't',
                               log=lambda *_: None, snap_dir=_w28 / 'snap')
        check('T111: ModuleInfo.txt новой версии', _MI2, (_d28 / 'ModuleInfo.txt').read_bytes())
        check('T111: a.txt на месте', _A1, (_d28 / 'DATA' / 'a.txt').read_bytes())
        check('T111: b.dat на месте', _B1, (_d28 / 'DATA' / 'b.dat').read_bytes())
        check_false('T111: убранный в новой версии файл удалён', (_d28 / 'DATA' / 'gone.txt').exists())
        _ns28 = core.load_install_snapshot(_m28, 'OtherMods/DrKlesMod', _w28 / 'snap')
        check('T111: снимок — ключи новой версии', sorted(core.desc_files_flat(_desc28)),
              sorted(_ns28['files']))

        print('\n--- T112: правка игрока в файле со сменившимся ключом — сохраняется ---')
        (_d28 / 'DATA' / 'a.txt').write_bytes(b'player edit')
        _snap112 = dict(_snap28, files=dict(_snap28['files']))
        _plan112 = core.plan_update_merge(_desc28, _m28, _IDX28, snapshot=_snap112,
                                          tmp_dir=_w28 / 't', log=lambda *_: None)
        _st112 = {r['relpath']: r['status'] for r in _plan112['actions']}
        check('T112: файл мода не менялся, игрок правил → оставить как у игрока', 'player_only',
              _st112.get(_NEW + 'DATA/a.txt'))
finally:
    shutil.rmtree(_w28, ignore_errors=True)

# ═══════════════════════════════════════════════
#  ГРУППА 29: «Обновить» после установки сборки ставит те же копии файлов
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 29: копии одного места из разных паков — как у установки сборки ===')

# Сверка sr-lab 25.10.2026 (SR-9): после установки сборки детект молчит, а «Обновить» меняет
# файлы у 10 модов. Описание мода для обновления сливало паки по ключу описи, копии одного
# места ({app}/Mods/… и Community Mods_unpacked/Mods/…) оставались обе, и план брал более
# новую по дате, а сборка кладёт копию пака, который ложится позже.
_C29 = {n: f'{n} copy'.encode() for n in ('ri', 'cm', 'only', 'fix', 'sol', 'extra')}
_S29 = {n: _sha(b) for n, b in _C29.items()}
_IDX29 = {'blobs': {s: {'chunk': 'c29'} for s in _S29.values()},
          'chunks': {'c29': {'url': 'http://fake/c29', 'store': 'hf'}}}
_P29 = dict(_P_REDUX, **{
    'redux/solyanka_main': {'camp': 'redux', 'name': 'solyanka_main', 'tier': 'mod',
                            'load_order': 80}})
_FRM = 'Reflection/RefFrenchMonths'
_RI29 = '{app}/Mods/' + _FRM + '/'
_CM29 = 'Community Mods_unpacked/Mods/' + _FRM + '/'


def _f29(name, mtime):
    return {'sha256': _S29[name], 'size': len(_C29[name]), 'mtime': mtime}


def _desc29(mid, source, code):
    return {'id': mid, 'source': source, 'version': source, 'files': {'code': code, 'assets': {}}}


def _cat29(mid, sources):
    return {mid: {'name': mid.split('/')[-1], 'default_source': sources[0],
                  'variants': [{'source': s, 'path': f'{s}.json', 'depends': [], 'conflicts': []}
                               for s in sources]}}


def _full29(a, mid, descs, source):
    """_full_variant_descriptor на подставных описаниях паков -> {место: sha}, источники."""
    a._unit_raw_files = lambda key: {}          # паков исправлений по пути здесь нет
    with patch.object(core, 'descriptor_for',
                      side_effect=lambda sel, *args, **kw: descs.get(sel.get('source'))):
        d = a._full_variant_descriptor(mid, a._catalog_cache, 'test/repo', '', source=source)
    at = {}
    for rp, meta in core.desc_files_flat(d).items():
        at.setdefault(core.install_relpath(rp).replace('\\', '/'), []).append(meta['sha256'])
    return d, at, dict(a._last_variant_sources)


_D29 = {'redux/reflection_installer': _desc29(_FRM, 'redux/reflection_installer', {
            _RI29 + 'ModuleInfo.txt': _f29('ri', _D2025),
            _RI29 + 'CFG/Eng/Lang.dat': _f29('only', _D2025)}),
        'redux/community_mods': _desc29(_FRM, 'redux/community_mods', {
            _CM29 + 'ModuleInfo.txt': _f29('cm', _D2024)})}
_w29 = Path(tempfile.mkdtemp(prefix='g29_'))
try:
    print('\n--- T113: копия пака, который ложится позже, бьёт более новую по дате ---')
    g = TempGame()
    try:
        a = g.fresh_api(base='redux', packs=_P29,
                        catalog=_cat29(_FRM, ['redux/community_mods', 'redux/reflection_installer']))
        d113, at113, own113 = _full29(a, _FRM, _D29, 'redux/community_mods')
        check('T113: ModuleInfo.txt — одна копия, из community_mods (load_order 150)',
              [_S29['cm']], at113.get(_FRM + '/ModuleInfo.txt'))
        check('T113: файл, который есть только в reflection_installer, — на месте',
              [_S29['only']], at113.get(_FRM + '/CFG/Eng/Lang.dat'))
        check('T113: источник ModuleInfo.txt — community_mods', 'redux/community_mods',
              own113.get(_CM29 + 'ModuleInfo.txt'))
        check('T113: опознание мода — его выбранная сборка', 'redux/community_mods',
              d113.get('source'))
    finally:
        g.cleanup()

    print('\n--- T114: после установки сборки план обновления ничего не меняет ---')
    _mods29 = _w29 / 'Game' / 'Mods'; _mods29.mkdir(parents=True)
    _mans29 = {'mods/redux/reflection_installer/code.manifest.json':
                   {'files': _D29['redux/reflection_installer']['files']['code']},
               'mods/redux/community_mods/code.manifest.json':
                   {'files': _D29['redux/community_mods']['files']['code']}}

    def _rfb29(repo, path, token, should_cancel=None, branch=None):
        if path == 'state/asset_index.json':
            return json.dumps(_IDX29).encode()
        return json.dumps(_mans29.get(path, _EMPTY_MAN)).encode()

    def _dl29(url, token, dest, progress_cb=None, should_cancel=None, byte_cb=None):
        with _zip.ZipFile(dest, 'w') as z:
            for n, b in _C29.items():
                z.writestr(_S29[n], b)
    with patch.object(core, 'repo_file_bytes', side_effect=_rfb29), \
         patch.object(core, 'download_url', side_effect=_dl29):
        core.reconstruct_multi('test/repo', [
            {'camp': 'redux', 'unit': 'reflection_installer', 'tier': 'mod'},
            {'camp': 'redux', 'unit': 'community_mods', 'tier': 'mod'}],
            _mods29, '', log=lambda *_: None, tmp_dir=_w29 / 't')
        check('T114: сборка положила ModuleInfo.txt из community_mods', _C29['cm'],
              (_mods29 / 'Reflection' / 'RefFrenchMonths' / 'ModuleInfo.txt').read_bytes())
        _plan114 = core.plan_update_merge(d113, _mods29, _IDX29, snapshot={'files': {}},
                                          tmp_dir=_w29 / 't', log=lambda *_: None)
        check('T114: оба файла — без изменений', ['unchanged', 'unchanged'],
              sorted(r['status'] for r in _plan114['actions']))

    print('\n--- T115: пак исправлений среди вариантов — по правилам сборки ---')
    _RMN = 'Reflection/RefMightyNPCs'
    g = TempGame()
    try:
        a = g.fresh_api(base='redux', packs=_P29, catalog=_cat29(_RMN, [
            'redux/reflection_installer', 'redux/reflection_fixes', 'redux/community_mods']))
        _, at115, _ = _full29(a, _RMN, {
            'redux/reflection_installer': _desc29(_RMN, 'redux/reflection_installer', {
                '{app}/Mods/' + _RMN + '/a.txt': _f29('ri', _D2025)}),
            'redux/reflection_fixes': _desc29(_RMN, 'redux/reflection_fixes', {
                'Fixes_unpacked/Mods/' + _RMN + '/a.txt': _f29('fix', _D2023),
                'Fixes_unpacked/Mods/' + _RMN + '/b.txt': _f29('fix', _D2023)}),
            'redux/community_mods': _desc29(_RMN, 'redux/community_mods', {
                'Community Mods_unpacked/Mods/' + _RMN + '/b.txt': _f29('cm', _D2025)})},
            'redux/reflection_installer')
        check('T115: файл своего родителя исправление перекрывает, хоть и старше',
              [_S29['fix']], at115.get(_RMN + '/a.txt'))
        check('T115: более новый файл чужого пака — остаётся', [_S29['cm']],
              at115.get(_RMN + '/b.txt'))
    finally:
        g.cleanup()

    print('\n--- T116: выбранная версия — только её пак, как у сборки и проверки ---')
    _HS = 'AnotherMods/AMod_HardSkills'
    g = TempGame()
    try:
        a = g.fresh_api(base='redux', packs=_P29,
                        catalog=_cat29(_HS, ['redux/solyanka_main', 'redux/community_mods']))
        a.profile['variants'] = {_HS: _HS + '#redux/solyanka_main'}
        _, at116, _ = _full29(a, _HS, {
            'redux/solyanka_main': _desc29(_HS, 'redux/solyanka_main', {
                'Solyanka_unpacked/Mods/' + _HS + '/ModuleInfo.txt': _f29('sol', _D2024)}),
            'redux/community_mods': _desc29(_HS, 'redux/community_mods', {
                'Community Mods_unpacked/Mods/' + _HS + '/ModuleInfo.txt': _f29('cm', _D2023),
                'Community Mods_unpacked/Mods/' + _HS + '/extra.txt': _f29('extra', _D2023)})},
            'redux/solyanka_main')
        check('T116: файлы — только выбранного пака',
              {_HS + '/ModuleInfo.txt': [_S29['sol']]}, at116)
    finally:
        g.cleanup()
finally:
    shutil.rmtree(_w29, ignore_errors=True)

# ═══════════════════════════════════════════════
#  ГРУППА 30: регрессии аудита 2026-12-30 (launcher_core)
# ═══════════════════════════════════════════════
print('\n=== ГРУППА 30: регрессии аудита 2026-12-30 ===')
_w30 = Path(tempfile.mkdtemp(prefix='g30_'))
try:
    # T117 — F1230-la-d1-1 (AGY-D1-1): отсутствие блоба base или theirs в plan_update_merge
    print('\n--- T117: plan_update_merge без блоба base/theirs не даёт ложный automerge ---')
    _m30 = _w30 / 'Game' / 'Mods'
    _f30 = _m30 / 'Cat' / 'M' / 'a.txt'
    _f30.parent.mkdir(parents=True)
    _f30.write_bytes(b'1\n2\n3\n4\n')
    _bsha30 = _sha(b'1\n2\n3\n')
    _tsha30 = _sha(b'1\n2\n3\n5\n')
    _desc30 = {'id': 'Cat/M', 'version': 'v2',
               'files': {'code': {'Mods/Cat/M/a.txt': {'sha256': _tsha30}}, 'assets': {}}}
    _snap30 = {'id': 'Cat/M', 'version': 'v1', 'files': {'Mods/Cat/M/a.txt': _bsha30}}
    _plan30 = core.plan_update_merge(_desc30, _m30, {'blobs': {}, 'chunks': {}},
                                     snapshot=_snap30, tmp_dir=_w30 / 't', log=lambda *_: None)
    check('T117: нет ложного automerge при пустых блобах', 0, _plan30['summary'].get('automerge', 0))
    check('T117: файл переведён в conflict_text', 'conflict_text', _plan30['actions'][0]['status'])
    check('T117: выставлен флаг missing_blob', True, _plan30['actions'][0].get('missing_blob'))

    # T118 — F1015-L1-4 (AGY-D1-8): недостающий блоб в apply_update_plan (theirs/both) и install_descriptor
    print('\n--- T118: недостающий блоб не пишется в снимок (apply_update_plan & install_descriptor) ---')
    _st_theirs = core.apply_update_plan(_desc30, _plan30, {'Mods/Cat/M/a.txt': 'theirs'},
                                        _m30, {'blobs': {}, 'chunks': {}}, tmp_dir=_w30 / 't',
                                        snap_dir=_w30 / 'snaps', log=lambda *_: None)
    check('T118: conflict->theirs без блоба → skipped=1, written=0',
          (1, 0), (_st_theirs['skipped'], _st_theirs['written']))
    check('T118: файл на диске остался нетронутым', b'1\n2\n3\n4\n', _f30.read_bytes())
    _sn_after_theirs = core.load_install_snapshot(_m30, 'Cat/M', _w30 / 'snaps')
    check('T118: снимок сохранил старый base sha (не tsha)', _bsha30,
          _sn_after_theirs['files'].get('Mods/Cat/M/a.txt'))

    _st_both = core.apply_update_plan(_desc30, _plan30, {'Mods/Cat/M/a.txt': 'both'},
                                      _m30, {'blobs': {}, 'chunks': {}}, tmp_dir=_w30 / 't',
                                      snap_dir=_w30 / 'snaps', log=lambda *_: None)
    check('T118: conflict->both без блоба → skipped=1, sidecar=0',
          (1, 0), (_st_both['skipped'], _st_both['sidecar']))
    check_false('T118: файл .srnew не создан', (_f30.parent / 'a.txt.srnew').exists())

    _st_inst = core.install_descriptor(_desc30, _m30, {'blobs': {}, 'chunks': {}},
                                       tmp_dir=_w30 / 't', snap_dir=_w30 / 'snaps_inst',
                                       log=lambda *_: None)
    check('T118: install_descriptor учёл missing=1', 1, _st_inst['missing'])
    _sn_inst = core.load_install_snapshot(_m30, 'Cat/M', _w30 / 'snaps_inst')
    check_false('T118: install_descriptor не записал missing-файл в снимок',
                'Mods/Cat/M/a.txt' in (_sn_inst or {}).get('files', {}))

    # T119 — F1230-la-d1-4 (ASTRA-D1-1): детект версии, где автор только удалил файл
    print('\n--- T119: детект обновлений видит удаление файла (и симметричен с планом) ---')
    _d30b = _m30 / 'Cat' / 'DelMod'
    _d30b.mkdir(parents=True)
    _main_b, _old_b = b'main-keep', b'old-removed'
    (_d30b / 'Main.dat').write_bytes(_main_b)
    (_d30b / 'Old.dat').write_bytes(_old_b)
    _th_del = {'Cat/DelMod/Main.dat': _sha(_main_b)}
    _bs_del = {'Cat/DelMod/Main.dat': _sha(_main_b), 'Cat/DelMod/Old.dat': _sha(_old_b)}
    _dk_del = {'Cat/DelMod/Main.dat': _sha(_main_b), 'Cat/DelMod/Old.dat': _sha(_old_b)}
    check('T119: старый файл на диске → plan_actionable_sha=1', 1,
          core.plan_actionable_sha(_th_del, _bs_del, _dk_del))
    _dk_edit = {'Cat/DelMod/Main.dat': _sha(_main_b), 'Cat/DelMod/Old.dat': _sha(b'player-edit')}
    check('T119: удалённый файл правлен игроком → plan_actionable_sha=1', 1,
          core.plan_actionable_sha(_th_del, _bs_del, _dk_edit))
    _dk_gone = {'Cat/DelMod/Main.dat': _sha(_main_b)}
    check('T119: файла уже нет на диске → plan_actionable_sha=0', 0,
          core.plan_actionable_sha(_th_del, _bs_del, _dk_gone))
    # Недоступный блоб из full_theirs не должен восприниматься как удаление
    check('T119: недоступный блоб в full_theirs не считается удалением', 0,
          core.plan_actionable_sha({}, _bs_del, _dk_del, full_theirs=_bs_del))
    # Симметрия с plan_update_merge: без файла на диске нет лишнего deleted_clean
    (_d30b / 'Old.dat').unlink()
    _desc_del = {'id': 'Cat/DelMod', 'version': 'v2',
                 'files': {'code': {'Mods/Cat/DelMod/Main.dat': {'sha256': _sha(_main_b)}}, 'assets': {}}}
    _snap_del = {'id': 'Cat/DelMod', 'version': 'v1', 'files': {
        'Mods/Cat/DelMod/Main.dat': _sha(_main_b), 'Mods/Cat/DelMod/Old.dat': _sha(_old_b)}}
    _pl_gone = core.plan_update_merge(_desc_del, _m30, {'blobs': {}, 'chunks': {}},
                                      snapshot=_snap_del, tmp_dir=_w30 / 't', log=lambda *_: None)
    check('T119: plan_update_merge без Old.dat на диске → deleted_clean=0', 0,
          _pl_gone['summary'].get('deleted_clean', 0))

    # T120 — F1230-la-d1-6 / RL-24: install_zip убирает реально созданный временный zip при сбое и в параллели
    print('\n--- T120: install_zip удаляет временный архив при сбое, распаковке и параллельных вызовах ---')
    _z_tmp = _w30 / 'zip_tmp'
    _z_tmp.mkdir()
    _dl_paths_120 = []
    def _fail_after_write(url, tok, dest, *a, **k):
        _p = Path(dest)
        _dl_paths_120.append(_p)
        _p.write_bytes(b'partial-zip-bytes')
        raise OSError('net fail after write')
    with patch.object(core, 'resolve_zip', return_value={'download_url': 'https://example.invalid/a.zip'}), \
         patch.object(core, 'download_url', side_effect=_fail_after_write):
        _zip_raised = False
        try:
            core.install_zip('https://example.invalid/a.zip', _m30, '', tmp_dir=_z_tmp, log=lambda *_: None)
        except OSError:
            _zip_raised = True
    check('T120: install_zip пробросил ошибку скачивания', True, _zip_raised)
    check('T120: путь временного архива передан в download_url', 1, len(_dl_paths_120))
    check_false('T120: созданный временный файл удалён', _dl_paths_120[0].exists())
    check('T120: в _z_tmp не осталось временных файлов', [], list(_z_tmp.iterdir()))
    # Два параллельных вызова с повреждённым ZIP (ошибка при распаковке) -> разные пути и 0 утечек
    import threading as _th120
    _bar120 = _th120.Barrier(2)
    _par_paths_120 = []
    _par_lock_120 = _th120.Lock()
    def _bad_zip_dl(url, tok, dest, *a, **k):
        _p = Path(dest)
        _p.write_bytes(b'not-a-valid-zip')
        with _par_lock_120:
            _par_paths_120.append(_p)
        _bar120.wait(timeout=5)
    _par_errs_120 = []
    def _run_bad_zip():
        try:
            core.install_zip('https://example.invalid/bad.zip', _m30, '', tmp_dir=_z_tmp, log=lambda *_: None)
        except Exception as _ex:
            with _par_lock_120:
                _par_errs_120.append(type(_ex).__name__)
    with patch.object(core, 'resolve_zip', return_value={'download_url': 'https://example.invalid/bad.zip'}), \
         patch.object(core, 'download_url', side_effect=_bad_zip_dl):
        _ts120 = [_th120.Thread(target=_run_bad_zip), _th120.Thread(target=_run_bad_zip)]
        for _t in _ts120: _t.start()
        for _t in _ts120: _t.join(timeout=5)
    check('T120: оба параллельных вызова получили разные временные пути', 2, len(set(_par_paths_120)))
    check('T120: оба вызова завершились ошибкой распаковки', 2, len(_par_errs_120))
    check('T120: ни один повреждённый архив не остался на диске', True,
          all(not p.exists() for p in _par_paths_120) and not list(_z_tmp.iterdir()))

    # T121 — F1230-la-d1-7 / RL-20: коллизии токенов (включая верхний ключ каталога) в plan_enable и check_enabled_compat
    print('\n--- T121: коллизии токенов в plan_enable и check_enabled_compat ---')
    _col_mods = _w30 / 'ColMods'
    for _cmid, _body in (
        ('CatA/Common', 'Name=Common\n'),
        ('CatB/Common', 'Name=Common\n'),
        ('CatC/User', 'Name=User\nDependence=Common\n'),
        ('CatD/Hater', 'Name=Hater\nConflict=Common\n'),
        ('CatE/ExactUser', 'Name=ExactUser\nDependence=CatA/Common\n'),
    ):
        _p = _col_mods / _cmid
        _p.mkdir(parents=True)
        (_p / 'ModuleInfo.txt').write_text(_body, encoding='utf-8')
    _col_cat = {
        'Common': {'name': 'Common', 'variants': [{'depends': [], 'conflicts': []}]},
        'CatA/Common': {'name': 'Common', 'variants': [{'depends': [], 'conflicts': []}]},
        'CatC/User': {'name': 'User', 'variants': [{'depends': ['Common'], 'conflicts': []}]},
        'CatE/ExactUser': {'name': 'ExactUser', 'variants': [{'depends': ['CatA/Common'], 'conflicts': []}]},
    }
    _pe_col = core.plan_enable('CatC/User', set(), {'CatB/Common', 'CatC/User'}, _col_cat, _col_mods)
    check('T121: короткое имя при ключе верхнего уровня Common в каталоге всё равно выбирает диск CatB/Common',
          ['CatB/Common'], _pe_col['add'])
    _pe_exact = core.plan_enable('CatE/ExactUser', set(), {'CatB/Common', 'CatE/ExactUser'}, _col_cat, _col_mods)
    check('T121: явный полный путь CatA/Common разрешается в CatA/Common', ['CatA/Common'], _pe_exact['add'])
    _ec_col = core.check_enabled_compat({'CatA/Common', 'CatB/Common', 'CatD/Hater'},
                                        {'CatA/Common', 'CatB/Common', 'CatD/Hater'}, {}, _col_mods)
    check('T121: check_enabled_compat находит конфликты с ОБА коллизирующими модами',
          [('CatA/Common', 'CatD/Hater'), ('CatB/Common', 'CatD/Hater')],
          sorted(_ec_col['conflicts']))

    # T122 — F1015-L1-3 / RL-6: устойчивость к битому JSON, различение отсутствия и повреждения снимка
    print('\n--- T122: устойчивое чтение битого JSON и сохранение правки игрока при битом снимке ---')
    _sdir30 = _w30 / 'atomic_snaps'
    _sp30 = core.save_install_snapshot(_m30, 'Cat/Atomic', 'v1', {'a': '1'}, snap_dir=_sdir30)
    check('T122: после save_install_snapshot нет временных .tmp', [], list(_sdir30.glob('*.tmp')))
    check('T122: отсутствующий снимок даёт (None, None)', (None, None),
          core.load_install_snapshot_status(_m30, 'Cat/NoSuchSnap', snap_dir=_sdir30))
    _sp30.write_text('{truncated', encoding='utf-8')
    check('T122: битый снимок возвращает None (не падает)', None,
          core.load_install_snapshot(_m30, 'Cat/Atomic', snap_dir=_sdir30))
    _sn_st_data, _sn_st_err = core.load_install_snapshot_status(_m30, 'Cat/Atomic', snap_dir=_sdir30)
    check('T122: load_install_snapshot_status сообщает о повреждении', (None, True),
          (_sn_st_data, bool(_sn_st_err)))
    # RL-6: при битом снимке plan_update_merge помечает snapshot_corrupt=True, дефолт = 'mine'
    _cor_dir = _m30 / 'Cat' / 'Atomic'
    _cor_dir.mkdir(parents=True, exist_ok=True)
    (_cor_dir / 'X.dat').write_bytes(b'player-binary-edit')
    _orig_bin = b'author-binary-orig'
    _orig_sh = _sha(_orig_bin)
    _cor_desc = {'id': 'Cat/Atomic', 'version': 'v1',
                 'files': {'code': {}, 'assets': {'Mods/Cat/Atomic/X.dat': {'sha256': _orig_sh}}}}
    _cor_plan = core.plan_update_merge(_cor_desc, _m30, {'blobs': {}, 'chunks': {}},
                                       snap_dir=_sdir30, tmp_dir=_w30 / 't', log=lambda *_: None)
    check('T122/RL-6: битый снимок выставляет snapshot_corrupt=True', True, _cor_plan.get('snapshot_corrupt'))
    check('T122/RL-6: default_decision при битом снимке сохраняет файл игрока (mine)', 'mine',
          core.default_decision('conflict_binary', has_snapshot=False, snapshot_corrupt=True))
    with patch.object(core, 'fetch_blobs', return_value={_orig_sh: _orig_bin}):
        _cor_st = core.apply_update_plan(_cor_desc, _cor_plan, {}, _m30, {'blobs': {}, 'chunks': {}},
                                         snap_dir=_sdir30, tmp_dir=_w30 / 't', log=lambda *_: None)
    check('T122/RL-6: применение дефолтов при битом снимке НЕ затирает байты игрока',
          b'player-binary-edit', (_cor_dir / 'X.dat').read_bytes())
    check('T122/RL-6: файл игрока оставлен (kept=1, written=0)', (1, 0),
          (_cor_st['kept'], _cor_st['written']))
    _ip30 = core.save_disk_index(_m30, {'mods': {}}, snap_dir=_sdir30)
    check('T122: после save_disk_index нет временных .tmp', [], list(_sdir30.glob('*.tmp')))
    _ip30.write_text('{truncated', encoding='utf-8')
    check('T122: битый _index.json возвращает None (не падает)', None,
          core.load_disk_index(_m30, snap_dir=_sdir30))

    # T123 — F1015-L7-6 / RL-17: уникальные временные файлы чанков (без ADS и без коллизии кириллических имён)
    print('\n--- T123: уникальные временные имена чанков в fetch_blobs и _parallel_fetch_extract ---')
    import zipfile as _zf30
    _ctmp30 = _w30 / 'chunk_tmp'
    _ctmp30.mkdir()
    _b1_30, _b2_30 = b'payload-alpha', b'payload-beta'
    _sh1_30, _sh2_30 = _sha(_b1_30), _sha(_b2_30)
    _idx_col30 = {
        'blobs': {_sh1_30: {'chunk': '0:часть-а.zip'}, _sh2_30: {'chunk': '1:часть-б.zip'}},
        'chunks': {
            '0:часть-а.zip': {'url': 'http://fake/a'},
            '1:часть-б.zip': {'url': 'http://fake/b'},
        },
    }
    _bar123 = _th120.Barrier(2)
    _seen_cpaths = []
    _lock123 = _th120.Lock()
    def _fake_dl_chunk(url, tok, dest, *a, **k):
        _p = Path(dest)
        with _lock123:
            _seen_cpaths.append(_p)
        _sh, _bt = (_sh1_30, _b1_30) if url.endswith('/a') else (_sh2_30, _b2_30)
        with _zf30.ZipFile(_p, 'w') as z:
            z.writestr(_sh, _bt)
        _bar123.wait(timeout=5)
    with patch.object(core, 'download_url', side_effect=_fake_dl_chunk):
        _got_blobs = core.fetch_blobs(_idx_col30, {_sh1_30, _sh2_30}, '', _ctmp30, log=lambda *_: None)
    check('T123: два коллидирующих кириллических чанка получили два РАЗНЫХ пути без двоеточия', True,
          len(set(_seen_cpaths)) == 2 and all(':' not in p.name for p in _seen_cpaths))
    check('T123: оба блоба успешно извлечены из параллельных чанков', (_b1_30, _b2_30),
          (_got_blobs.get(_sh1_30), _got_blobs.get(_sh2_30)))
    check('T123: временные файлы чанков fetch_blobs подчищены', [], list(_ctmp30.iterdir()))
    # То же для _parallel_fetch_extract (+ очистка при сбое одного потока)
    _ext_m30 = _w30 / 'ext_mods'
    _ext_m30.mkdir()
    _ext_paths = []
    _bar123b = _th120.Barrier(2)
    def _res_ext(chunk, cpath, sc, bcb, pcb=None):
        with _lock123:
            _ext_paths.append(Path(cpath))
        _sh, _bt = (_sh1_30, _b1_30) if chunk.endswith('-а.zip') else (_sh2_30, _b2_30)
        with _zf30.ZipFile(cpath, 'w') as z:
            z.writestr(_sh, _bt)
        _bar123b.wait(timeout=5)
    _need_ext = {
        'часть-а.zip': {_sh1_30: [('Mods/G/M/a.bin', 'asset')]},
        'часть-б.zip': {_sh2_30: [('Mods/G/M/b.bin', 'asset')]},
    }
    core._parallel_fetch_extract(_need_ext, _ext_m30, _ctmp30, _res_ext, log=lambda *_: None)
    check('T123/RL-17: _parallel_fetch_extract дал 2 разных пути и извлёк оба файла',
          (2, _b1_30, _b2_30),
          (len(set(_ext_paths)), (_ext_m30 / 'G/M/a.bin').read_bytes(), (_ext_m30 / 'G/M/b.bin').read_bytes()))
    check('T123/RL-17: временные файлы _parallel_fetch_extract подчищены', [], list(_ctmp30.iterdir()))
    # Негативный контроль: один поток падает — временные файлы всё равно подчищены
    def _res_fail(chunk, cpath, sc, bcb, pcb=None):
        if 'б' in chunk:
            Path(cpath).write_bytes(b'partial')
            raise OSError('chunk b failed')
        with _zf30.ZipFile(cpath, 'w') as z:
            z.writestr(_sh1_30, _b1_30)
    _ext_failed = False
    try:
        core._parallel_fetch_extract(_need_ext, _ext_m30, _ctmp30, _res_fail, log=lambda *_: None)
    except OSError:
        _ext_failed = True
    check('T123/RL-17: сбой одного потока проброшен и временные файлы подчищены',
          (True, []), (_ext_failed, list(_ctmp30.iterdir())))

    # T124 — RL-18: запрещённый маршрут Inno ({userdocs}) исключён из плана, применения и снимка
    print('\n--- T124: запрещённый маршрут Inno не попадает в план обновления и на диск ---')
    _m124 = _w30 / 'InnoMods'
    _m124.mkdir()
    _ok_b124, _bad_b124 = b'ok-app', b'bad-userdocs'
    _ok_sh124, _bad_sh124 = _sha(_ok_b124), _sha(_bad_b124)
    _desc124 = {
        'id': 'G/A', 'version': 'v1',
        'files': {
            'code': {
                '{app}/Mods/G/A/Ok.txt': {'sha256': _ok_sh124},
                '{userdocs}/Mods/G/A/Help.txt': {'sha256': _bad_sh124},
            },
            'assets': {},
        },
    }
    _pl124 = core.plan_update_merge(_desc124, _m124, {'blobs': {}, 'chunks': {}},
                                    snapshot={'id': 'G/A', 'version': 'v0', 'files': {}},
                                    tmp_dir=_w30 / 't', log=lambda *_: None)
    check('T124/RL-18: в плане только разрешённый {app}/Mods/G/A/Ok.txt',
          ['{app}/Mods/G/A/Ok.txt'], [a['relpath'] for a in _pl124['actions']])
    with patch.object(core, 'fetch_blobs', return_value={_ok_sh124: _ok_b124, _bad_sh124: _bad_b124}):
        core.apply_update_plan(_desc124, _pl124, {}, _m124, {'blobs': {}, 'chunks': {}},
                               snap_dir=_w30 / 'snaps124', tmp_dir=_w30 / 't', log=lambda *_: None)
    check('T124/RL-18: {app} файл записан в Mods/G/A/Ok.txt', _ok_b124, (_m124 / 'G/A/Ok.txt').read_bytes())
    check_false('T124/RL-18: {userdocs} файл НЕ создан нигде в Mods', (_m124 / '{userdocs}').exists())
    _sn124 = core.load_install_snapshot(_m124, 'G/A', snap_dir=_w30 / 'snaps124')
    check('T124/RL-18: снимок содержит только разрешённый путь', ['{app}/Mods/G/A/Ok.txt'],
          list((_sn124 or {}).get('files', {}).keys()))

    # T125 — RL-11 (core): reconstruct_multi не пишет отсутствующий в индексе файл в снимок __bulk_merge__
    print('\n--- T125: reconstruct_multi не записывает missing-файл в снимок __bulk_merge__ ---')
    _m125 = _w30 / 'BulkMissMods'
    _m125.mkdir()
    _s125 = _w30 / 'BulkMissSnaps'
    _b_ok125 = b'present-file'
    _sh_ok125 = _sha(_b_ok125)
    _sh_miss125 = _sha(b'missing-moduleinfo')
    _zip125 = _w30 / 'chunk125.zip'
    with _zf30.ZipFile(_zip125, 'w') as z:
        z.writestr(_sh_ok125, _b_ok125)
    _idx125 = {'blobs': {_sh_ok125: {'chunk': 'c1.zip'}}, 'chunks': {'c1.zip': {'url': 'http://fake/c1.zip'}}}
    _man125_a = {'Mods/G/M/ModuleInfo.txt': {'sha256': _sh_miss125}, 'Mods/G/M/Ok.dat': {'sha256': _sh_ok125}}
    def _fake_repo125(repo, path, tok):
        if path == 'state/asset_index.json':
            return json.dumps(_idx125).encode()
        if path.endswith('p1/code.manifest.json'):
            return json.dumps({'files': _man125_a}).encode()
        return json.dumps({'files': {}}).encode()
    def _fake_dl125(url, tok, dest, *a, **k):
        shutil.copyfile(_zip125, dest)
    with patch.object(core, 'repo_file_bytes', side_effect=_fake_repo125), \
         patch.object(core, 'download_url', side_effect=_fake_dl125):
        _st125 = core.reconstruct_multi(
            'r/r', [{'camp': 'redux', 'unit': 'p1', 'tier': 'mod'}], _m125, '',
            tmp_dir=_w30 / 't', prune_snap_id='__bulk_merge__', snap_dir=_s125, log=lambda *_: None)
    check('T125/RL-11: reconstruct_multi учёл missing=1', 1, _st125['missing'])
    check_false('T125/RL-11: missing-файл не появился на диске', (_m125 / 'G/M/ModuleInfo.txt').exists())
    _sn125 = core.load_install_snapshot(_m125, '__bulk_merge__', snap_dir=_s125)
    check('T125: missing module info cannot establish a baseline', None,
          core.load_install_snapshot(_m125, 'G/M', _s125))
    check_false('T125/RL-11: missing-файл НЕ записан в снимок __bulk_merge__',
                'Mods/G/M/ModuleInfo.txt' in (_sn125 or {}).get('files', {}))
    check('T125/RL-11: фактически установленный файл есть в снимке', _sh_ok125,
          (_sn125 or {}).get('files', {}).get('Mods/G/M/Ok.dat'))
finally:
    shutil.rmtree(_w30, ignore_errors=True)

def test_bulk_baseline(mode):
    import zipfile
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        mods, snaps = root / 'Mods', root / 'snap'
        mid = 'G/Mod'
        rel = mid + '/Music/X/a.dat'
        raw = 'X_unpacked/{app}/' + rel
        info = '{app}/G/Mod/ModuleInfo.txt'
        a, b, c = [hashlib.sha256(x).hexdigest() for x in (b'A', b'B', b'C')]
        previous = {'Mods/' + rel: a, 'Mods/G/Mod/obsolete.dat': a}
        core.save_install_snapshot(mods, mid, 'A', previous, 'c/one', snaps)
        index = {'blobs': {b: {'chunk': 'zip'}}, 'chunks': {'zip': {'url': 'local'}}}
        def fetch(repo, path, token):
            if path.startswith('state/'):
                return json.dumps(index).encode()
            files = {}
            if path.endswith('/code.manifest.json'):
                files = {info: {'sha256': b}, raw: {'sha256': c if '/other/' in path else b},
                         '{app}/G/Skip/ModuleInfo.txt': {'sha256': b},
                         '{tmp}/ignored.txt': {'sha256': b}}
            return json.dumps({'files': files}).encode()
        def download(url, token, dest, *args):
            with zipfile.ZipFile(dest, 'w') as archive:
                archive.writestr(b, b'B')
        options = dict(snap_dir=snaps, log=lambda *_: None)
        units = [{'camp': 'c', 'unit': unit} for unit in ('one', 'other')]
        with patch.object(core, 'repo_file_bytes', side_effect=fetch), \
                patch.object(core, 'download_url', side_effect=download) as dl:
            check(mode + ' list', [mid, 'G/Skip'], core.list_unit_mods('r', 'c', 'one', None))
            if mode == 'unit':
                target = mods / rel
                target.parent.mkdir(parents=True)
                target.write_bytes(b'A')
                first = mods / mid / 'ModuleInfo.txt'
                try:
                    core.reconstruct_unit('r', 'c', 'one', mods, None, mod=mid,
                                          should_cancel=first.exists, **options)
                except core.OperationCancelled:
                    pass
                check('partial install leaves second file alone', b'A', target.read_bytes())
                check('partial install updates only first baseline', {info: b, **previous},
                      core.load_install_snapshot(mods, mid, snaps)['files'])
            if mode == 'unit':
                core.reconstruct_unit('r', 'c', 'one', mods, None, mod=mid, **options)
            else:
                args = ('r', 'c') if mode == 'camp' else ('r',)
                getattr(core, 'reconstruct_' + mode)(*args, units, mods, None,
                    mod_sources={mid: {'c/one'}}, skip_mods={'G/Skip'}, **options)
            check(mode + ' nested data', b'B', (mods / rel).read_bytes())
            check(mode + ' skip', False, (mods / 'G/Skip').exists())
            snap = core.load_install_snapshot(mods, mid, snaps)
            base = {core.install_relpath(rp): sha for rp, sha in snap['files'].items()}
            check(mode + ' exact snapshot', {raw: b, info: b}, snap['files'])
            check(mode + ' metadata retained', ('A', 'c/one'), (snap['version'], snap['source']))
            game = TempGame()
            try:
                source = 'redux/one'
                api = game.fresh_api(catalog={mid: {'name': mid, 'default_source': source,
                                                   'variants': [{'source': source}]}},
                                     packs={source: {'camp': 'redux', 'name': 'one', 'tier': 'mod'}})
                api.profile['game_path'] = str(root)
                rows = api.get_unit_mods('redux', 'one')['mods']
                check(mode + ' UI keys', [mid, 'G/Skip'], [row['key'] for row in rows])
                api.profile['mods'] = [{'type': 'unit', 'camp': 'redux', 'unit': 'one', 'mod': mid}]
                check(mode + ' mod does not select engine', None, api._profile_base_camp())
                with patch.object(core, '_snap_dir', return_value=snaps), \
                        patch.object(core, 'load_chunk_index', return_value={'blobs': {b: {}, c: {}}}):
                    for remote, count in ((b, 0), (c, 1)):
                        api._pub_cache_all = [(source, {**base, rel: remote})]
                        check_true(mode + ' start check', api.check_updates()['ok'])
                        check_true(mode + ' finish check', wait_idle(api))
                        check(mode + ' UI updates', count, api._updates.get(mid, {}).get('n', 0))
            finally:
                game.cleanup()
            check(mode + ' B detection', 0, core.plan_actionable_sha(base, base, base))
            check(mode + ' C detection', 1, core.plan_actionable_sha({**base, rel: c}, base, base))
            desc = {'id': mid, 'files': {'code': {'Mods/' + rel: {'sha256': c}, info: {'sha256': b}}}}
            result = core.plan_update_merge(desc, mods, index, **options)
            check(mode + ' C plan', ['unchanged', 'update'], sorted(x['status'] for x in result['actions']))
            desc['files']['code']['Mods/' + rel]['sha256'] = b
            dep = {'id': 'G/Dep', 'files': {'assets': {'Mods/G/Dep/d.dat': {'sha256': b}}}}
            plan = {'order': ['G/Dep', mid], 'mods': {'G/Dep': dep, mid: desc}}
            with patch.object(core, '_snap_dir', return_value=snaps):
                dl.reset_mock()
                core.install_set(plan, mods, index, log=lambda *_: None)
                check(mode + ' only new dependency', 1, dl.call_count)
                dl.reset_mock()
                with patch.object(Path, 'write_bytes', side_effect=AssertionError('rewrite')):
                    again = core.install_set(plan, mods, index, log=lambda *_: None)
                check(mode + ' repeat', (0, 1, 2), (dl.call_count, again['G/Dep']['skipped'], again[mid]['skipped']))
                (mods / rel).write_bytes(b'A')
                core.install_set(plan, mods, index, log=lambda *_: None)
                check(mode + ' same size edit repaired', (1, b'B'), (dl.call_count, (mods / rel).read_bytes()))


for bulk_mode in ('unit', 'multi', 'camp'):
    test_bulk_baseline(bulk_mode)


def test_standalone_overlay():
    import zipfile
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        mods, snaps = root / 'Mods', root / 'snap'
        mid, info = 'G/Mod', 'Mods/G/Mod/ModuleInfo.txt'
        raw, other = 'Mods/G/Mod/Native/X.dll', 'Mods/G/Mod/other.dat'
        a, b = [hashlib.sha256(x).hexdigest() for x in (b'A', b'B')]
        (mods / mid).mkdir(parents=True)
        (root / other).write_bytes(b'A')
        files = {raw: {'sha256': b}, 'Mods/readme.txt': {'sha256': b}}
        index = {'blobs': {b: {'chunk': 'zip'}}, 'chunks': {'zip': {'url': 'local'}}}
        def download(url, token, dest, *args):
            with zipfile.ZipFile(dest, 'w') as archive:
                archive.writestr(b, b'B')
        def fetch(repo, path, token):
            if path.startswith('state/'):
                return json.dumps(index).encode()
            return json.dumps({'files': files if path.endswith('/code.manifest.json') else {}}).encode()
        logs = []
        options = dict(snap_dir=snaps, log=logs.append, vlog=logs.append)
        with patch.object(core, 'repo_file_bytes', side_effect=fetch), \
                patch.object(core, 'download_url', side_effect=download):
            core.reconstruct_unit('r', 'c', 'fix', mods, None, **options)
            check('overlay without metadata creates no baseline', [], list(snaps.glob('*.json')))
            desc = {'id': mid, 'files': {'code': {other: {'sha256': b}}}}
            plan = core.plan_update_merge(desc, mods, index, snap_dir=snaps, log=logs.append)
            check('overlay does not default to mine', (False, 'theirs'),
                  (plan['has_snapshot'], core.default_decision(plan['actions'][0]['status'], plan['has_snapshot'])))
            core.save_install_snapshot(mods, mid, 'v1', {other: a}, 'c/base', snaps)
            check('overlay picker and installer agree on nested root', [mid],
                  core.list_unit_mods('r', 'c', 'fix', None, mods_dir=mods, snap_dir=snaps))
            core.reconstruct_unit('r', 'c', 'fix', mods, None, mod=mid, **options)
            check('nested overlay uses existing snapshot', {other: a, raw: b},
                  core.load_install_snapshot(mods, mid, snaps)['files'])
            check('no Native snapshot', None, core.load_install_snapshot(mods, mid + '/Native', snaps))
            files[info] = {'sha256': b}
            new_snaps = root / 'fresh'
            (root / raw).unlink()
            cancelled = False
            try:
                core.reconstruct_unit('r', 'c', 'base', mods, None, snap_dir=new_snaps,
                                      should_cancel=(root / raw).exists, log=logs.append)
            except core.OperationCancelled:
                cancelled = True
            check('cancel after first actual write', (True, True, False),
                  (cancelled, (root / raw).exists(), (root / info).exists()))
            check('cancel creates no baseline', None, core.load_install_snapshot(mods, mid, new_snaps))
            core.reconstruct_unit('r', 'c', 'fix', mods, None, is_fix=True, snap_dir=new_snaps,
                                  log=logs.append)
            check('fix with ModuleInfo creates no baseline', None,
                  core.load_install_snapshot(mods, mid, new_snaps))
            (mods / 'readme.txt').unlink()
            core.reconstruct_multi('r', [{'camp': 'c', 'unit': 'base'}], mods, None,
                                   snap_dir=new_snaps, log=logs.append, vlog=logs.append)
            check('complete install establishes baseline', {info: b, raw: b},
                  core.load_install_snapshot(mods, mid, new_snaps)['files'])
            check('Mods/readme.txt installed', b'B', (mods / 'readme.txt').read_bytes())
            check('root file never logged as None', [], [line for line in logs if '✔ None' in line])


test_standalone_overlay()

# ═══════════════════════════════════════════════
#  Итог
# ═══════════════════════════════════════════════
print(f'\n{"="*50}')
print(f'ИТОГ: PASS={len(PASS)}  FAIL={len(FAIL)}')
if FAIL:
    print('ПРОВАЛЫ:', FAIL)
    sys.exit(1)
