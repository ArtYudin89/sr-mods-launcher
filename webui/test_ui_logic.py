"""Уровень-1 ассерты: гоняем реальные методы Api как кнопки, сверяем ОЖИДАНИЕ vs ФАКТ.
Песочница: профиль/конфиг НЕ пишем на диск (стабим _save_*), сеть не трогаем (стабим
worker'ы и inject-им фейковый каталог/packs). Запуск: python test_ui_logic.py"""
import json, sys, types, threading, time
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile
sys.path.insert(0, r'C:\claude_sandbox\sr-mods-launcher\webui')
import app

PASS = []; FAIL = []
def check(name, expect, actual):
    ok = expect == actual
    (PASS if ok else FAIL).append(name)
    mark = 'OK ' if ok else 'FAIL'
    print(f'[{mark}] {name}\n      ожидание: {expect!r}\n      факт:     {actual!r}')

def fresh_api(base='redux', extra=None):
    a = app.Api.__new__(app.Api)               # без __init__ (не читаем диск)
    a.busy = False
    a._cancel = threading.Event()
    a._paused = threading.Event()
    a._chunk_prog = {}; a._chunk_lock = threading.Lock()
    a._updates = {}
    a._camps_idx = None
    a.profile = {'name': 't', 'game_path': '', 'mods': [], 'enabled': [],
                 'base': base, 'update_extra': list(extra or [])}
    a._save_profile = lambda: None
    a._save_config = lambda: None
    a.log = lambda *x: None
    a._emit = lambda *x, **k: None
    # фейковый каталог: ModA(redux+universe), ModB(universe), ModC(original)
    a._catalog_cache = {
        'Cat/ModA': {'name': 'ModA', 'default_source': 'redux/redux_base_installer',
                     'variants': [{'source': 'redux/redux_base_installer'},
                                  {'source': 'universe/universe_community'}]},
        'Cat/ModB': {'name': 'ModB', 'default_source': 'universe/universe_community',
                     'variants': [{'source': 'universe/universe_community'}]},
        'Cat/ModC': {'name': 'ModC', 'default_source': 'original/original_installer',
                     'variants': [{'source': 'original/original_installer'}]},
    }
    a._packs_cache = {
        'redux/redux_base_installer': {'camp': 'redux', 'name': 'redux_base_installer', 'tier': 'base'},
        'universe/universe_community': {'camp': 'universe', 'name': 'universe_community', 'tier': 'base'},
        'original/original_installer': {'camp': 'original', 'name': 'original_installer', 'tier': 'base'},
    }
    a._token = lambda: None
    return a

print('=== _update_order (строка1=база, дедуп, фильтр невалидных) ===')
a = fresh_api('redux', ['original', 'redux', 'bogus', 'universe'])
check('order: база+валидные, без дублей/мусора', ['redux', 'original', 'universe'], a._update_order())
check('order: пустая база → []', [], fresh_api('', ['original'])._update_order())

print('\n=== _target_camp (первый лагерь порядка, где мод есть) ===')
tc = app.Api._target_camp
check('ModA (redux+uni), order[redux,uni] → redux', 'redux',
      tc(['redux', 'universe'], ['redux/redux_base_installer', 'universe/universe_community']))
check('ModB (только uni), order[redux,uni] → universe', 'universe',
      tc(['redux', 'universe'], ['universe/universe_community']))
check('ModB (только uni), order[redux] → None (не проверяем)', None,
      tc(['redux'], ['universe/universe_community']))
check('ModC (только original), order[uni,original] → original', 'original',
      tc(['universe', 'original'], ['original/original_installer']))

print('\n=== set_update_extra (строку базы не берём, дедуп, порядок) ===')
a = fresh_api('redux')
r = a.set_update_extra(['original', 'universe', 'redux'])
check('extra сохранён без базы', ['original', 'universe'], a.profile['update_extra'])
check('order из set_update_extra', ['redux', 'original', 'universe'], r['order'])
# защитный кейс: строка вместо списка (сериализация) не должна «раскрошиться» в буквы
a2 = fresh_api('redux')
a2.set_update_extra('original')
check('строка вместо списка → пусто (буквы не лагеря)', [], a2.profile['update_extra'])

print('\n=== _detect_base_camp (по sha base-паков) ===')
umaps = [('redux/redux_base_installer', {'a': 'H1', 'b': 'H2'}),
         ('universe/universe_community', {'a': 'H1', 'c': 'H9'})]
a = fresh_api('redux')
check('диск={a:H1,b:H2} → redux (match 2)', 'redux',
      a._detect_base_camp(umaps, {'a': 'H1', 'b': 'H2'}))
check('диск={a:H1,c:H9} → universe (match 2)', 'universe',
      a._detect_base_camp(umaps, {'a': 'H1', 'c': 'H9'}))
check('пустой диск → None', None, a._detect_base_camp(umaps, {}))

print('\n=== _camp_member_mids (вход для разворота пресета / фолбэка) ===')
a = fresh_api('redux')
check('redux-члены', {'Cat/ModA'}, a._camp_member_mids('redux'))
check('universe-члены', {'Cat/ModA', 'Cat/ModB'}, a._camp_member_mids('universe'))
a._catalog_cache = {}
check('каталог пуст → пусто (тогда build_rows покажет заглушку)', set(), a._camp_member_mids('redux'))

print('\n=== add_mod: дедуп записи лагеря (повторный клик пресета) ===')
a = fresh_api('redux')
a._repo = lambda: 'x/y'
r1 = a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})
r2 = a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'mod': ''})
check('1-й клик добавил запись camp', 1, sum(1 for m in a.profile['mods'] if m.get('type') == 'camp'))
check('2-й клик → dup, без дубля', True, bool(r2.get('dup')))
check('всего записей camp по-прежнему 1', 1, sum(1 for m in a.profile['mods'] if m.get('type') == 'camp'))

print('\n=== check_updates(extra): персист порядка ДО фона (контракт фикса refresh_remote) ===')
a = fresh_api('redux')
a._game_root = lambda: r'C:\fake'
a._check_updates_worker = lambda: None          # не трогаем сеть/диск
r = a.check_updates(['original'])
check('check_updates(extra) сохранил порядок', ['redux', 'original'], a._update_order())
# затем внутренний вызов refresh_remote → check_updates() БЕЗ extra не должен стирать порядок
a.busy = False
a.check_updates()
check('check_updates() без extra НЕ стёр порядок', ['redux', 'original'], a._update_order())

print('\n=== _needs_order (пропуск окна порядка, если всё в базе) ===')
a = fresh_api('redux')                              # ModA есть в redux, ModB только universe, ModC только original
a._disk_index = {'mods': {'Cat/ModA': {}}}          # на диске только ModA (есть в базе redux)
check('только ModA (в базе) → окно НЕ нужно', False, a._needs_order())
a._disk_index = {'mods': {'Cat/ModA': {}, 'Cat/ModB': {}}}   # ModB только в universe
check('есть ModB (не в базе redux) → окно нужно', True, a._needs_order())
a2 = fresh_api('redux', ['original'])               # уже настроены доп.строки
a2._disk_index = {'mods': {'Cat/ModA': {}}}
check('настроены доп.строки → окно нужно', True, a2._needs_order())
a3 = fresh_api('redux'); a3._disk_index = None
check('нет индекса диска → окно не навязываем', False, a3._needs_order())

print('\n=== clear_queue (отменить ВСЕ добавления) ===')
a = fresh_api('redux'); a._repo = lambda: 'x/y'
a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'part': 'base'})
a.add_mod({'mode': 'src', 'camp': 'universe', 'pack': None, 'part': 'mods'})
r = a.clear_queue()
check('clear_queue вернул число удалённых', 2, r['removed'])
check('очередь пуста', [], a.profile['mods'])

print('\n=== set_ui_scale / set_text_scale / set_contrast: клампинг диапазонов ===')
a = fresh_api('redux'); a.config = {}
check('scale 200 → 160 (макс)', 160, a.set_ui_scale(200))
check('scale 50 → 80 (мин)', 80, a.set_ui_scale(50))
check('scale "x" → 100 (дефолт)', 100, a.set_ui_scale('x'))
check('text 999 → 170 (макс)', 170, a.set_text_scale(999))
check('text 10 → 80 (мин)', 80, a.set_text_scale(10))
check('text "y" → 100 (дефолт)', 100, a.set_text_scale('y'))
check('contrast 999 → 150 (макс)', 150, a.set_contrast(999))
check('contrast 90 → 100 (мин)', 100, a.set_contrast(90))
check('contrast "abc" → 100 (дефолт)', 100, a.set_contrast('abc'))

print('\n=== _serialize_plan_detailed: точный источник (пак/форк) + стороны мой↔обновление ===')
from pathlib import Path
a = fresh_api('redux')
a._mods_dir = lambda: Path(r'C:\nonexistent_test_dir_zzz')     # диск-stat всегда падает → ('', None)
a._dev_date = lambda mid: 1600000000
a._forks = lambda: []                                          # → fork_date '' (атрибуцию не ломает)
a._last_fork_files = {'Mods/ModX/b.dat'}                       # b.dat пришёл из форка → хотфикс
a._last_fork_sources = {'Mods/ModX/b.dat': 'ArtYudin89/sr-mods-hotfixes'}
a._last_variant_sources = {'Mods/ModX/a.dat': 'redux/redux_fixes',
                           'Mods/ModX/c.dat': 'redux/redux_base_installer',
                           'Mods/ModX/e.dat': 'redux/redux_base_installer'}
desc = {'id': 'Cat/ModX', 'source': 'redux/redux_fixes', 'version': '2',
        'files': {'code': {'Mods/ModX/a.dat': {'sha256': 'A', 'size': 100, 'mtime': 1650646800},
                           'Mods/ModX/b.dat': {'sha256': 'B', 'size': 200}},
                  'assets': {}}}
plan = {'source': 'redux/redux_fixes', 'version_old': '1', 'version_new': '2',
        'summary': {'update': 2, 'player_only': 1, 'deleted_clean': 1, 'unchanged': 1, 'conflicts': 0},
        'actions': [
            {'relpath': 'Mods/ModX/a.dat', 'status': 'update'},        # пак redux_fixes, есть моё+новое
            {'relpath': 'Mods/ModX/b.dat', 'status': 'update'},        # хотфикс-репо
            {'relpath': 'Mods/ModX/c.dat', 'status': 'player_only'},   # база redux, только моё
            {'relpath': 'Mods/ModX/e.dat', 'status': 'deleted_clean'}, # удаление, только моё
            {'relpath': 'Mods/ModX/d.dat', 'status': 'unchanged'},     # не в списке, только счётчик
        ]}
det = a._serialize_plan_detailed(('disk', 'Cat/ModX'), desc, plan)
byname = {f['path'].split('/')[-1].split('\\')[-1]: f for f in det['files']}
check('в списке 4 изменяемых файла (unchanged исключён)', 4, len(det['files']))
check('unchanged посчитан отдельно', 1, det['unchanged'])
check('a.dat → kind разработчик', 'developer', byname['a.dat']['source'])
check('a.dat → точный пак redux_fixes', 'redux/redux_fixes', byname['a.dat']['source_detail'])
check('a.dat → новое: размер из манифеста', 100, byname['a.dat']['their']['size'])
check('a.dat → новое: РЕАЛЬНАЯ дата файла (per-file mtime 2022)',
      True, '2022' in byname['a.dat']['their']['date'])
check('b.dat → хотфикс без per-file mtime и без даты форк-репо: правая ячейка НЕ пустая '
      '(фолбэк на dev_date родительского мода — не «—»)',
      True, bool(byname['b.dat']['their']['date']))
check('b.dat → фолбэк-дата = дата родительского мода (dev_date 2020)',
      True, '2020' in byname['b.dat']['their']['date'])
check('a.dat → есть сторона «моё» (update)', True, byname['a.dat']['mine'] is not None)
check('b.dat → kind хотфикс', 'hotfix', byname['b.dat']['source'])
check('b.dat → точный форк-репо', 'ArtYudin89/sr-mods-hotfixes', byname['b.dat']['source_detail'])
check('b.dat → новое: размер 200', 200, byname['b.dat']['their']['size'])
check('c.dat (player_only) → пак-установщик redux', 'redux/redux_base_installer', byname['c.dat']['source_detail'])
check('c.dat → нет стороны «обновление»', None, byname['c.dat']['their'])
check('c.dat → есть сторона «моё»', True, byname['c.dat']['mine'] is not None)
check('e.dat (deleted) → нет стороны «обновление»', None, byname['e.dat']['their'])
check('has_forks=True (были форк-файлы)', True, det['has_forks'])

print('\n=== preview_update_plan: защита от занятости/паков ===')
a = fresh_api('redux'); a.busy = True
r = a.preview_update_plan('d:Cat/ModX')
check('busy → отказ', False, r['ok'])
a = fresh_api('redux'); a.busy = False; a._previewing = False
a._require_game = lambda: 'нет игры'
r = a.preview_update_plan('d:Cat/ModX')
check('нет папки игры → отказ', False, r['ok'])

print('\n=== _overlay_theirs: форк по install-rel + base-id fallback (баг ShuDomiks) ===')
# Pol/Shu @-вариант: форк-хотфикс записан под base-id (Cat/Mod), desc['id'] несёт @-суффикс
# (Cat/Mod@Pol), а raw-корень форка ('Fork_unpacked/Mods/…') ≠ корню основного
# ('{app}/Mods/…'). Форк ОБЯЗАН перекрыть файл по install-rel (не плодить фантом-дубль) и
# найтись по base-id — иначе хотфикс не доставляется, а детект форсит его → вечный бейдж.
import launcher_core as _core
a = fresh_api('redux')
a._repo = lambda: 'main/repo'; a._token = lambda: None
a._forks = lambda: [{'repo': 'fork/repo', 'token': None}]
_fork_cat = {'Cat/Mod': {'default_source': 'redux/redux_fixes'}}   # ТОЛЬКО base-id, без @
a._catalog_for = lambda repo, tok: _fork_cat
a._index_for = lambda repo, tok, desc=None: {
    'blobs': {'BBB': {'chunk': 'c'}, 'CCC': {'chunk': 'c'}}, 'chunks': {'c': {'url': 'x'}}}
_fork_desc = {'id': 'Cat/Mod', 'files': {
    'code': {'Fork_unpacked/Mods/Cat/Mod/x.scr': {'sha256': 'BBB', 'size': 9}},
    'assets': {'Fork_unpacked/Mods/Cat/Mod/new.dat': {'sha256': 'CCC', 'size': 3}}}}
_odf, _olci = _core.descriptor_for, _core.load_chunk_index
_core.descriptor_for = lambda sel, catalog=None, repo=None, token=None: _fork_desc
_core.load_chunk_index = lambda desc=None, url=None, repo=None, token=None: {'blobs': {}, 'chunks': {}}
_main_desc = {'id': 'Cat/Mod@Pol', 'source': 'redux/redux_base_installer', 'files': {
    'code': {'{app}/Mods/Cat/Mod/x.scr': {'sha256': 'AAA', 'size': 9}},
    'assets': {'{app}/Mods/Cat/Mod/keep.dat': {'sha256': 'KEEP', 'size': 1}}}}
_merged, _idx = a._overlay_theirs(_main_desc, 'redux/redux_base_installer')
_core.descriptor_for, _core.load_chunk_index = _odf, _olci
_flat = {r: m['sha256'] for k in ('code', 'assets') for r, m in _merged['files'][k].items()}
check('форк найден по base-id для @-варианта (overlaid)', True, _merged.get('overlaid') is True)
check('x.scr перекрыт форком по install-rel (sha BBB)', 'BBB', _flat.get('{app}/Mods/Cat/Mod/x.scr'))
check('нет фантом-дубля по raw-пути форка', False, 'Fork_unpacked/Mods/Cat/Mod/x.scr' in _flat)
check('новый файл форка добавлен (new.dat=CCC)', 'CCC', _flat.get('Fork_unpacked/Mods/Cat/Mod/new.dat'))
check('несвязанный файл основного цел (keep.dat)', 'KEEP', _flat.get('{app}/Mods/Cat/Mod/keep.dat'))
check('идентичность мода сохранена (@-ключ)', 'Cat/Mod@Pol', _merged.get('id'))
check('preview пометит перекрытый файл hotfix (raw основного в _last_fork_files)',
      True, '{app}/Mods/Cat/Mod/x.scr' in a._last_fork_files)

print('\n=== 🔒 «не обновлять» (отзыв 1): пометка, детект, массовое обновление ===')
a = fresh_api('redux'); a.config = {'mod_meta': {}}
a._updates = {'Cat/ModA': {'n': 3, 'camp': 'redux'}}
a.set_mod_frozen('Cat/ModA', True)
check('пометка сохранилась в mod_meta', True, a.config['mod_meta']['Cat/ModA']['frozen'])
check('_is_frozen видит пометку', True, a._is_frozen('Cat/ModA'))
check('бейдж «обновление» снят сразу', False, 'Cat/ModA' in a._updates)
check('соседний мод не задет', False, a._is_frozen('Cat/ModB'))
a.set_mod_frozen('Cat/ModA', False)
check('снятие пометки чистит запись', {}, a.config['mod_meta'])

a = fresh_api('redux'); a.config = {'mod_meta': {}}
a.set_mods_frozen(['Cat/ModA', 'Cat/ModB'], True)
check('массовая заморозка', [True, True],
      [a._is_frozen('Cat/ModA'), a._is_frozen('Cat/ModB')])

# скрытый мод: сам по себе обновляется, но настройка «скрытые не обновлять» его замораживает
a = fresh_api('redux'); a.config = {'mod_meta': {'Cat/ModA': {'hidden': True}}}
check('скрытый по умолчанию ОБНОВЛЯЕТСЯ', False, a._is_frozen('Cat/ModA'))
a.set_freeze_hidden(True)
check('с настройкой freeze_hidden скрытый заморожен', True, a._is_frozen('Cat/ModA'))
check('нескрытый мод настройкой не затронут', False, a._is_frozen('Cat/ModB'))

# «Обновить все» по замороженной строке: явный отказ вместо тихого ничего
a = fresh_api('redux'); a.config = {'mod_meta': {'Cat/ModA': {'frozen': True}}}
a._require_game = lambda: None
r = a.start_merge(['d:Cat/ModA'])
check('обновление замороженного отклонено', False, r['ok'])
check('в тексте объяснено про 🔒', True, 'не обновлять' in r['error'])

# окно конфликтов: «Больше не предлагать» = пропустить + пометить 🔒
def _pending(a, mid):
    a._pending_merge = {'target': ('disk', mid), 'desc': {'id': mid},
                        'plan': {'id': mid, 'actions': [], 'summary': {}}, 'index': {}}
    a._merge_next = lambda: None

a = fresh_api('redux'); a.config = {'mod_meta': {}}
_pending(a, 'Cat/ModA'); a.merge_skip()
check('обычный «Пропустить» не морозит мод', False, a._is_frozen('Cat/ModA'))
_pending(a, 'Cat/ModA'); a.merge_skip(True)
check('«Больше не предлагать» ставит 🔒', True, a._is_frozen('Cat/ModA'))

print('\n=== ⏸ пауза операции (отзыв 3) ===')
a = fresh_api('redux')
check('по умолчанию не на паузе', False, a.is_paused())
check('should_cancel без паузы возвращает сразу', False, a.should_cancel())
a.set_paused(True)
check('is_paused после нажатия', True, a.is_paused())
_res = []
_t = threading.Thread(target=lambda: _res.append(a.should_cancel()), daemon=True)
_t.start(); _t.join(0.6)
check('на паузе should_cancel НЕ возвращает управление', True, _t.is_alive())
a.set_paused(False)
_t.join(1.5)
check('после «Продолжить» операция едет дальше', [False], _res)
a.set_paused(True); a._cancel.set()
_t2 = threading.Thread(target=lambda: _res.append(a.should_cancel()), daemon=True)
_t2.start(); _t2.join(1.0)
check('отмена пробивает паузу', False, _t2.is_alive())

print('\n=== плавный прогресс частей (отзыв 3: «не видно прогресс скачивания») ===')
a = fresh_api('redux')
a._dl_bytes = 0; a._pack_ctx = 'тест'
_ev = []
a._emit = lambda e, d=None: _ev.append((e, d))
a._part_progress(1, 4)                       # 1 часть из 4 готова → 25%
check('после первой части 25%', 25, _ev[-1][1]['pct'])
time.sleep(0.25)                             # обойти троттлинг эмитов
a._chunk_progress('c2', 5, 10)               # вторая часть скачана наполовину
check('доля внутри части учтена (37%)', 38, _ev[-1][1]['pct'])
time.sleep(0.25)
a._chunk_progress('c2', 10, 10)              # часть докачана, счётчик распаковки ещё не пришёл
check('докачанная часть сохраняет прогресс', 50, _ev[-1][1]['pct'])
a._part_progress(2, 4)
check('счётчик распаковки не удваивает прогресс', 50, _ev[-1][1]['pct'])

print('\n=== «Откуда установлен» в карточке (отзыв 5) ===')
a = fresh_api('redux'); a.config = {'mod_meta': {}}
a._packs_cache['redux/redux_base_installer']['display_name'] = 'Universe Redux — установщик'
a._packs_cache['redux/redux_base_installer']['load_order'] = 10
a._packs_cache['redux/redux_fixes'] = {'camp': 'redux', 'name': 'redux_fixes', 'tier': 'fix',
                                       'fix_parent': 'redux_base_installer', 'load_order': 20,
                                       'display_name': 'Universe Redux — фиксы'}
a._fixparent = {'redux_fixes': 'redux_base_installer'}
a._pub_cache_all = [('redux/redux_base_installer', {'Cat/ModA/a.dat': 'A'}),
                    ('redux/redux_fixes', {'Cat/ModA/a.dat': 'B'})]
si = a._source_info('Cat/ModA')
check('сборка определена', 'redux', si['camp'])
check('паки в порядке установки', ['Universe Redux — установщик', 'Universe Redux — фиксы'],
      [p['title'] for p in si['packs']])
check('роли паков подписаны', ['основа', 'фиксы'], [p['role'] for p in si['packs']])
a._pub_cache_all = [('redux/redux_base_installer', {'Cat/ModA/a.dat': 'A'}),
                    ('redux/redux_fixes', {'Cat/ModB/b.dat': 'B'})]
si = a._source_info('Cat/ModA')
check('фикс-пак без файлов этого мода не показывается', ['redux_base_installer'],
      [p['unit'] for p in si['packs']])

print('\n=== база нужна и модам, набранным поштучно (Rangers.exe с ними не едет) ===')
import launcher_core as lc
PK = {'redux/redux_base_installer': {'camp': 'redux', 'name': 'redux_base_installer',
                                     'tier': 'base', 'update_required': True}}
# уровень ядра: extra_playable/extra_base
check('только поштучные моды, базы нет → предупредить', True,
      lc.check_pack_compatibility([], PK, extra_playable=True)['missing_base'])
check('поштучные + база на диске → молчим', False,
      lc.check_pack_compatibility([], PK, installed_base='redux_base_installer',
                                  extra_playable=True)['missing_base'])
check('поштучные + база в наборе иначе (сборка/_base) → молчим', False,
      lc.check_pack_compatibility([], PK, extra_playable=True,
                                  extra_base=True)['missing_base'])
check('поштучные + base-пак целиком → молчим', False,
      lc.check_pack_compatibility(['redux/redux_base_installer'], PK,
                                  extra_playable=True)['missing_base'])
check('пустой профиль → не придираемся', False,
      lc.check_pack_compatibility([], PK)['missing_base'])

def compat_texts(mods):
    a = fresh_api('redux')
    a._names = {}
    a.config = {}
    a._mods_dir = lambda: Path(r'C:\nonexistent_test_dir_zzz')   # базы на диске нет
    a._repo = lambda: 'x/y'
    a.profile['mods'] = mods
    return ' | '.join(i['text'] for i in a.check_compat()['items'] if i['level'] == 'warn')

warn = lambda mods: 'Rangers.exe' in compat_texts(mods)
check('профиль из одних каталожных модов → предупреждение есть', True,
      warn([{'type': 'desc', 'id': 'Cat/ModA'}]))
check('профиль из одного мода пака → тоже (пак приехал без базовых файлов)', True,
      warn([{'type': 'unit', 'camp': 'redux', 'unit': 'redux_base_installer',
             'mod': 'Cat/ModA'}]))
check('добавлена вся сборка → предупреждения нет', False,
      warn([{'type': 'desc', 'id': 'Cat/ModA'}, {'type': 'camp', 'camp': 'redux'}]))
check('добавлены базовые файлы игры (_base) → предупреждения нет', False,
      warn([{'type': 'desc', 'id': 'Cat/ModA'},
            {'type': 'unit', 'camp': 'redux', 'unit': 'redux_base_installer',
             'mod': '_base'}]))
check('добавлен base-пак целиком → предупреждения нет', False,
      warn([{'type': 'desc', 'id': 'Cat/ModA'},
            {'type': 'unit', 'camp': 'redux', 'unit': 'redux_base_installer', 'mod': ''}]))

print('\n=== «Базовые файлы игры»: имя в UI и маршрут установки ===')
a = fresh_api('redux'); a._repo = lambda: 'x/y'
app.core.list_unit_mods = lambda repo, camp, unit, tok, *, mods_dir=None: ['_base', 'Cat/ModA']
rows = a.get_unit_mods('redux', 'redux_base_installer')['mods']
check('служебный ключ сохранён', '_base', rows[0]['key'])
check('в списке — человеческое имя', app.BASE_MOD_LABEL, rows[0]['name'])
check('есть пояснение, что это вне Mods', True, 'вне папки Mods' in rows[0]['desc'])
a.add_mod({'mode': 'src', 'camp': 'redux',
           'pack': {'camp': 'redux', 'unit': 'redux_base_installer', 'name': 'Redux'},
           'mod': '_base'})
check('в профиле запись названа по-человечески', app.BASE_MOD_LABEL,
      a.profile['mods'][0]['name'])
# маршрут: '_base' НЕ мод каталога — уходит в bulk (reconstruct_unit), а не в resolve_set
a._token = lambda: None
a._resolve_set_worker()
ps = a._pending_set
check('_base не ушёл в резолв каталога (иначе молча терялся)', 0,
      len((ps['plan'] or {}).get('order', [])))
check('_base поедет через bulk-ветку', ['_base'], [m.get('mod') for m in ps['bulk']])
# строка в дереве профиля: служебный ключ не должен утечь в подпись ни в одном режиме
a._names = {}
check('_name_of не лезет за ModuleInfo к псевдо-моду', app.BASE_MOD_SHORT,
      a._name_of('_base'))

print('\n=== «вся сборка» разделена на движок и моды ===')
def packs_full():
    """Паки трёх сборок: база + фикс к базе + мод + фикс к моду."""
    return {
        'redux/redux_base_installer': {'camp': 'redux', 'name': 'redux_base_installer',
                                       'tier': 'base', 'load_order': 10, 'bytes': 100},
        'redux/redux_fixes': {'camp': 'redux', 'name': 'redux_fixes', 'tier': 'fix',
                              'fix_parent': 'redux_base_installer', 'load_order': 20,
                              'bytes': 10},
        'redux/some_mods': {'camp': 'redux', 'name': 'some_mods', 'tier': 'mod',
                            'load_order': 50, 'bytes': 30},
        'redux/some_mods_fix': {'camp': 'redux', 'name': 'some_mods_fix', 'tier': 'fix',
                                'fix_parent': 'some_mods', 'load_order': 60, 'bytes': 5},
        'universe/universe_community': {'camp': 'universe', 'name': 'universe_community',
                                        'tier': 'base', 'load_order': 10, 'bytes': 100},
    }

a = fresh_api('redux'); a._repo = lambda: 'x/y'; a._packs_cache = packs_full()
pk = a._packs_cache
names = lambda part: sorted(p['name'] for p in a._camp_part_packs('redux', pk, part))
check('часть «движок» = база + фиксы К БАЗЕ',
      ['redux_base_installer', 'redux_fixes'], names(app.PART_BASE))
check('часть «моды» = моды + фиксы К МОДАМ',
      ['some_mods', 'some_mods_fix'], names(app.PART_MODS))
check('часть «all» (старые профили) = все паки сборки',
      ['redux_base_installer', 'redux_fixes', 'some_mods', 'some_mods_fix'],
      names(app.PART_ALL))
# порядок установки: база → моды → фиксы модов → фиксы базы (tier в packs.json = 'fix',
# сравнение только с 'fixes' делало ветку мёртвой и роняло фиксы в ранг обычного мода)
check('фикс базы ставится ПОСЛЕ модов (ранг 3)', 3,
      a._unit_install_rank(pk['redux/redux_fixes'], pk))
check('фикс мода — ранг 2 (после модов, до фиксов базы)', 2,
      a._unit_install_rank(pk['redux/some_mods_fix'], pk))
check('размер части считается по её пакам', 110, a._item_bytes(
    {'type': 'camp', 'camp': 'redux', 'part': app.PART_BASE}))

print('\n=== запрет второй базы (движки разных сборок не смешиваем) ===')
a = fresh_api('redux'); a._repo = lambda: 'x/y'; a._packs_cache = packs_full()
r1 = a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'part': 'base'})
check('движок redux добавлен', True, bool(r1.get('ok')))
r2 = a.add_mod({'mode': 'src', 'camp': 'universe', 'pack': None, 'part': 'base'})
check('движок universe ОТКЛОНЁН', False, bool(r2.get('ok')))
check('в отказе названа занявшая сборка', True, 'Свободная Бухта' in (r2.get('error') or ''))
r3 = a.add_mod({'mode': 'src', 'camp': 'universe', 'pack': None, 'part': 'mods'})
check('моды universe поверх базы redux — можно', True, bool(r3.get('ok')))
r4 = a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'part': 'base'})
check('повторный движок той же сборки → dup, без дубля', True, bool(r4.get('dup')))
check('в профиле ровно 2 записи', 2, len(a.profile['mods']))
# та же защита на пути «пак целиком» и «только базовые файлы пака»
r5 = a.add_mod({'mode': 'src', 'camp': 'universe',
                'pack': {'camp': 'universe', 'unit': 'universe_community', 'name': 'U'},
                'mod': ''})
check('base-пак другой сборки целиком — отказ', False, bool(r5.get('ok')))
r6 = a.add_mod({'mode': 'src', 'camp': 'universe',
                'pack': {'camp': 'universe', 'unit': 'universe_community', 'name': 'U'},
                'mod': '_base'})
check('«базовые файлы» другой сборки — отказ', False, bool(r6.get('ok')))
# профиль без движка: база добавляется свободно
a2 = fresh_api('redux'); a2._repo = lambda: 'x/y'; a2._packs_cache = packs_full()
a2.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'part': 'mods'})
check('моды не занимают базу', None, a2._profile_base_camp())
check('после модов redux движок universe разрешён', True,
      bool(a2.add_mod({'mode': 'src', 'camp': 'universe', 'pack': None,
                       'part': 'base'}).get('ok')))

print('\n=== строки профиля: видно, что именно добавлено ===')
a = fresh_api('redux'); a._repo = lambda: 'x/y'; a._packs_cache = packs_full()
a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'part': 'base'})
check('имя записи движка содержит сборку', True,
      'Свободная Бухта' in a.profile['mods'][0]['name'])
a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'part': 'mods'})
check('имя записи модов отличается от записи движка', 2,
      len({m['name'] for m in a.profile['mods']}))
# заглушка (каталог не загрузился) больше не безымянная
a._catalog_cache = {}
a.config = {'mod_meta': {}}
a._names = {}
a._mods_dir = lambda: Path(r'C:\nonexistent_test_dir_zzz')
a._disk_index = {'mods': {}}
a._pub_cache_all = None
a._warm_variant_labels = lambda: None      # прогрев лезет в сеть/диск
a._lazy_load_catalog = lambda: None
tree = a.get_tree()
labels = [n['label'] for c in tree['camps'] for n in c['mods']]
check('движок — отдельная строка с понятным именем', True,
      any(l == app.PART_TITLES[app.PART_BASE] for l in labels))
check('заглушка модов названа со сборкой', True,
      any('Свободная Бухта' in l for l in labels))
check('безымянного «★ вся сборка» больше нет', False, any(l == '★ вся сборка' for l in labels))

print('\n=== установленный движок виден в списке (после установки очередь пустеет) ===')
def tree_rows(prof_extra, base_files=None):
    a = fresh_api('redux'); a._repo = lambda: 'x/y'; a._packs_cache = packs_full()
    a.config = {'mod_meta': {}}; a._names = {}; a._pub_cache_all = None
    a._catalog_cache = {}; a._disk_index = {'mods': {}}
    a._mods_dir = lambda: Path(r'C:\nonexistent_test_dir_zzz')
    a._warm_variant_labels = lambda: None
    a._lazy_load_catalog = lambda: None
    a.profile['mods'] = list(prof_extra)
    if base_files:
        a.profile['base_files'] = base_files
    t = a.get_tree()
    return [(n['label'], n['status']) for c in t['camps'] for n in c['mods']]

bf = {'camp': 'redux', 'unit': 'redux_base_installer', 'date': '2026-07-29T22:40:01'}
rows_after = tree_rows([], bf)                       # как после установки: очередь пуста
line = [r for r in rows_after if r[0] == app.PART_TITLES[app.PART_BASE]]
check('строка движка есть и после установки', 1, len(line))
check('и помечена установленной', True, bool(line and 'установлен' in line[0][1]))
# пока запись движка ещё в очереди — дубля быть не должно
rows_q = tree_rows([{'type': 'camp', 'camp': 'redux', 'part': 'base', 'name': 'X'}], bf)
check('в очереди — ровно одна строка движка', 1,
      len([r for r in rows_q if r[0] == app.PART_TITLES[app.PART_BASE]]))
check('и она в статусе очереди', True,
      any('добавлен' in r[1] for r in rows_q if r[0] == app.PART_TITLES[app.PART_BASE]))
# движок не ставили — строки нет
check('без установленной базы строки нет', 0,
      len([r for r in tree_rows([]) if r[0] == app.PART_TITLES[app.PART_BASE]]))
# факт установки записывается при установке base-пака
a = fresh_api('redux'); a._packs_cache = packs_full()
a._mark_base_installed('redux', 'redux_base_installer')
check('запомнены сборка и юнит движка', ('redux', 'redux_base_installer'),
      (a.profile['base_files']['camp'], a.profile['base_files']['unit']))
check('installed_base тоже проставлен', 'redux_base_installer',
      a.profile.get('installed_base'))

print('\n=== _pinned_sources (явный выбор версии сужает источники мода) ===')
# Мод в двух паках одной сборки: авторская раздача (load_order меньше) и копия внутри
# сборника (больше). Без сужения сборник всегда перекрывал выбор игрока.
def api_pin(variants):
    a = fresh_api('redux')
    a.profile['variants'] = dict(variants)
    a._catalog_cache = {
        'Other/DrKlesMod': {'name': 'DrKlesMod', 'default_source': 'redux/drkles_mod',
                            'variants': [{'source': 'redux/drkles_mod'},
                                         {'source': 'redux/community_mods'}]},
        'Shus/ShuDomiks': {'name': 'ShuDomiks',
                           'default_source': 'redux/redux_base_installer',
                           'variants': [{'source': 'redux/redux_base_installer'}]},
        'Shus/ShuDomiks@Pol': {'name': 'PolDomiks',
                               'default_source': 'redux/redux_base_installer',
                               'variants': [{'source': 'redux/redux_base_installer'}]},
    }
    a._packs_cache = {
        'redux/drkles_mod': {'camp': 'redux', 'name': 'drkles_mod', 'tier': 'mod'},
        'redux/community_mods': {'camp': 'redux', 'name': 'community_mods', 'tier': 'mod'},
        'redux/redux_base_installer': {'camp': 'redux', 'name': 'redux_base_installer',
                                       'tier': 'base'},
        'redux/redux_fixes': {'camp': 'redux', 'name': 'redux_fixes', 'tier': 'fix',
                              'fix_parent': 'redux_base_installer'},
    }
    return a

check('без выбора — пинов нет', {}, api_pin({})._pinned_sources())
check('выбран источник → мод прибит к нему', {'Other/DrKlesMod': {'redux/drkles_mod'}},
      api_pin({'Other/DrKlesMod':
               'Other/DrKlesMod#redux/drkles_mod'})._pinned_sources())
check('переключение на сборник прибивает к сборнику',
      {'Other/DrKlesMod': {'redux/community_mods'}},
      api_pin({'Other/DrKlesMod':
               'Other/DrKlesMod#redux/community_mods'})._pinned_sources())
# фикс-пак — оверлей сборки, а не альтернативная версия: он обязан остаться в наборе
check('фикс-дети выбранного источника не отсекаются',
      {'Shus/ShuDomiks': {'redux/redux_base_installer', 'redux/redux_fixes'}},
      api_pin({'Shus/ShuDomiks':
               'Shus/ShuDomiks#redux/redux_base_installer'})._pinned_sources())
# '@'-варианты (Pol/Shu) — каталожный ключ, выбор живёт внутри одного юнита
check('@-вариант не создаёт пин', {},
      api_pin({'Shus/ShuDomiks': 'Shus/ShuDomiks@Pol'})._pinned_sources())
check('мусорный ключ выбора игнорируется', {},
      api_pin({'Other/DrKlesMod': 'Other/Nope#redux/nowhere'})._pinned_sources())

print('\n=== get_camp_choices (быстрый старт: сборки целиком) ===')
a = fresh_api('redux'); a._repo = lambda: 'x/y'
r = a.get_camp_choices()
check('сборки перечислены', ['universe', 'redux', 'original'], [c['camp'] for c in r['camps']])
check('счётчик модов из каталога', {'redux': 1, 'universe': 2, 'original': 1},
      {c['camp']: c['mods'] for c in r['camps']})
check('у каждой сборки есть движок', [True, True, True], [c['has_base'] for c in r['camps']])
check('ничего не набрано → in_profile пусто', [False, False, False],
      [c['in_profile'] for c in r['camps']])
check('движка в профиле нет', None, r['base_camp'])
# набрали сборку целиком (две записи, как это делает быстрый старт) → отмечена
a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'part': 'base'})
a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'part': 'mods'})
r2 = a.get_camp_choices()
check('набранная сборка помечена «уже в профиле»', {'redux'},
      {c['camp'] for c in r2['camps'] if c['in_profile']})
check('движок профиля виден фронту', 'redux', r2['base_camp'])
# половина сборки (только моды) — ещё не «целиком»
a3 = fresh_api('redux'); a3._repo = lambda: 'x/y'
a3.add_mod({'mode': 'src', 'camp': 'universe', 'pack': None, 'part': 'mods'})
check('только моды сборки → ещё не «уже в профиле»', set(),
      {c['camp'] for c in a3.get_camp_choices()['camps'] if c['in_profile']})
# каталог ещё грузится: счётчик None, но список сборок отдаём сразу
a4 = fresh_api('redux'); a4._repo = lambda: 'x/y'; a4._catalog_cache = None
check('каталог не прогрет → счётчик None, не ошибка', [None, None, None],
      [c['mods'] for c in a4.get_camp_choices()['camps']])

print('\n=== моды из поставки игры: пометка stock (отзыв «это родные моды из стима») ===')
check('SR2LoadingScreen — из комплекта', True, app._is_base_game_path('Tweaks/SR2LoadingScreen'))
check('вложенный файл тоже', True, app._is_base_game_path('Tweaks/SR2LoadingScreen/CFG/x.dat'))
check('регистр не важен', True, app._is_base_game_path('tweaks/leodomikshipsupdate30'))
check('обычный мод — нет', False, app._is_base_game_path('Tweaks/MyOwnMod'))
a = fresh_api('redux'); a._repo = lambda: 'x/y'; a._packs_cache = packs_full()
a.config = {'mod_meta': {}}; a._names = {}; a._pub_cache_all = None
a._catalog_cache = {}; a._disk_index = {'mods': {}}
a._mods_dir = lambda: Path(r'C:\nonexistent_test_dir_zzz')
a._warm_variant_labels = lambda: None; a._lazy_load_catalog = lambda: None
a._sections = {}; a._descs = {}
a._disk_mods = lambda: {'Tweaks/SR2LoadingScreen': '', 'Tweaks/MyOwnMod': ''}
nodes = {n['label']: n for c in a.get_tree()['camps']
         for n in c['mods'] + [x for p in c['packs'] for x in p['mods']]}
check('узел мода из комплекта помечен', True, nodes['SR2LoadingScreen']['stock'])
check('обычный мод не помечен', False, nodes['MyOwnMod']['stock'])

print('\n=== «убрать из профиля» для мода развёрнутой сборки (skip, не снос сборки) ===')
# жалоба тестера: выделяю несколько модов сборки → диалог «уберётся 1 позиция», а из
# списка исчезают ВСЕ моды (удалялась сама запись camp, к которой они принадлежат)
def skip_api():
    a = fresh_api('redux'); a._repo = lambda: 'x/y'; a._packs_cache = packs_full()
    a.profile['mods'] = [{'type': 'camp', 'camp': 'redux', 'part': 'mods', 'name': 'ПБ — моды'},
                         {'type': 'desc', 'id': 'Cat/ModB', 'name': 'ModB'}]
    a._camp_member_mids = lambda camp: ({'Cat/ModA', 'Cat/ModB', 'Cat/ModC'}
                                        if camp == 'redux' else set())
    return a

a = skip_api()
drop, skip = a._parse_rows(['p0#Cat/ModA', 'p0#Cat/ModC', 'p1'])
check('строки модов сборки не удаляют её запись', {1}, drop)
check('они уходят в skip записи сборки', {0: {'Cat/ModA', 'Cat/ModC'}}, skip)
pv = a.remove_preview(['p0#Cat/ModA', 'p0#Cat/ModC'])
check('превью: записей к удалению нет', 0, pv['record_count'])
check('превью: модов к исключению — 2', 2, pv['skip_count'])
pv2 = a.remove_preview(['p0'])
check('превью самой сборки: 1 запись', 1, pv2['record_count'])
check('…и честно сказано, сколько модов исчезнет', 3, pv2['lost_count'])

a = skip_api()
r = a.remove_rows(['p0#Cat/ModA'])
check('remove_rows: записи не удалялись', 0, r['removed'])
check('remove_rows: мод исключён', 1, r['skipped'])
check('запись сборки на месте', 2, len(a.profile['mods']))
check('skip записан в запись сборки', ['Cat/ModA'], a.profile['mods'][0]['skip'])
check('мод выпал из набора сборки', {'Cat/ModA'}, a._camp_skips())
b = skip_api()
b.remove_rows(['p0#Cat/ModB'])            # ModB добавлен ещё и отдельной desc-записью
check('явное добавление мода сильнее skip сборки', set(), b._camp_skips())
check('restore возвращает исключённые', 1, a.restore_camp_skips()['restored'])
check('после возврата набор снова полный', set(), a._camp_skips())

# две сборки в профиле: мод убран только из одной → он всё равно приедет из второй
a = skip_api()
a.profile['mods'].append({'type': 'camp', 'camp': 'universe', 'part': 'mods'})
a._camp_member_mids = lambda camp: {'Cat/ModA', 'Cat/ModB', 'Cat/ModC'}
a.remove_rows(['p0#Cat/ModA'])
check('исключён в одной сборке из двух → остаётся', set(), a._camp_skips())
a.remove_rows(['p2#Cat/ModA'])
check('исключён в обеих → выпадает', {'Cat/ModA'}, a._camp_skips())

# ═══════════════════════════════════════════════
#  Журнал человеческим языком: сводка по сборкам, итог обновления, счёт по модам
# ═══════════════════════════════════════════════
def check_true(name, actual):
    check(name, True, bool(actual))

print('\n--- журнал: сводка «сколько модов какой сборки стоит» ---')
a = fresh_api()
_log, _vlog = [], []
a.log = _log.append; a.vlog = _vlog.append
_idx = {'mods': {'Cat/ModA': {}, 'Cat/ModB': {}, 'Cat/ModC': {}, 'Cat/Sam': {}}}
a._log_camp_census(_idx, a._catalog_cache,
                   {'Cat/ModA': 'redux', 'Cat/ModB': 'universe',
                    'Cat/ModC': 'universe', 'Cat/Sam': None})
check_true('сводка: строка по redux со счётом «сколько из скольких»',
           any('ПБ «Свободная Бухта»: 1/1 модов установлено' in l for l in _log))
check_true('сводка: universe считает оба своих мода',
           any('Space Rangers Universe (Community): 2/2 модов установлено' in l for l in _log))
check_true('сводка: мод не из каталога назван отдельно и без жаргона',
           any(l.startswith('Не опознано: 1 мод') for l in _log))
check_true('сводка: имена модов — в подробный лог',
           any('Cat/ModA' in l for l in _vlog))
check_true('в обычном логе имён модов нет (они только в подробном)',
           not any('Cat/ModA' in l for l in _log))

print('\n--- журнал: итог применённых обновлений ---')
a = fresh_api()
_log, _vlog = [], []
a.log = _log.append; a.vlog = _vlog.append
a._merge_total = 3
a._merge_applied = {'redux': ['Cat/ModA', 'Cat/ModC']}
a._log_merge_summary()
check_true('итог: «обновлено N из M»', any('обновлено 2 из 3' in l for l in _log))
check_true('итог: строка по сборке',
           any('ПБ «Свободная Бухта»: обновлено 2 мода' in l for l in _log))
del _log[:]
a._log_merge_summary()
check('итог печатается один раз на серию', [], _log)

print('\n--- журнал: результат обновления мода словами, а не словарём ---')
_ph = app.Api._stats_phrase({'written': 2, 'merged': 1, 'kept': 17, 'deleted': 0,
                             'sidecar': 0, 'conflict': 0, 'skipped': 0})
check_true('в строке нет фигурных скобок словаря', '{' not in _ph)
check_true('сказано, сколько файлов обновлено', 'обновлено файлов — 2' in _ph)
check_true('сказано про правки игрока', 'ваши правки' in _ph)
check_true('нули не упоминаются', 'удалено' not in _ph)
check('пустой итог объясняется словами', 'менять было нечего', app.Api._stats_phrase({}))
check('чужой формат не роняет журнал', 'update=1', app.Api._stats_phrase('update=1'))
_full = app.Api._stats_phrase({'written': 1}, full=True)
check_true('подробный итог перечисляет и нулевые действия', 'удалено лишних — 0' in _full)
check_true('и тоже без словаря', '{' not in _full and 'written' not in _full)

print('\n--- журнал: счётчик модов по сборкам (core.ModProgress) ---')
import launcher_core as core
_log, _vlog = [], []
prog = core.ModProgress(_log.append, _vlog.append)
prog.plan({f'Cat/M{i}': ('redux', 2, 2) for i in range(20)})
check_true('стартовая строка: 0 из 20',
           any('ПБ «Свободная Бухта»: 0/20 модов установлено' in l for l in _log))
for i in range(20):
    prog.file_written(f'Mods/Cat/M{i}/a.dat')
    prog.file_written(f'Mods/Cat/M{i}/b.dat')
prog.finish()
check_true('финальная строка: 20 из 20',
           any('ПБ «Свободная Бухта»: 20/20 модов установлено' in l for l in _log))
check_true('строк счётчика немного (не по файлу на строку)', len(_log) <= 5)
check('имена всех готовых модов — в подробном логе', 20, len(_vlog))
_log2, _vlog2 = [], []
prog2 = core.ModProgress(_log2.append, _vlog2.append)
prog2.plan({'Cat/A': ('redux', 3, 0), 'Cat/B': ('original', 1, 1)})
check_true('уже стоящие моды сразу зачтены как готовые',
           any('ПБ «Свободная Бухта»: 1/1 модов установлено' in l for l in _log2))
check_true('вторая сборка считается отдельно',
           any('Original: 0/1 модов установлено' in l for l in _log2))

print('\n=== пак по выбору со своими файлами игры (Solar, addon) ===')
def packs_addon():
    pk = packs_full()
    pk['shared/polaria_backgrounds'] = {'camp': 'shared', 'name': 'polaria_backgrounds',
                                        'tier': 'assets', 'load_order': 10, 'bytes': 7}
    pk['shared/solar'] = {'camp': 'shared', 'name': 'solar', 'tier': 'mod', 'load_order': 20,
                          'bytes': 19, 'addon': True, 'touches_game_root': True,
                          'display_name': 'Solar (FC_Fan)'}
    # пак по выбору внутри настоящей сборки: в её установку тоже не входит
    pk['redux/redux_addon'] = {'camp': 'redux', 'name': 'redux_addon', 'tier': 'mod',
                               'load_order': 999, 'bytes': 1, 'addon': True}
    return pk

a = fresh_api('redux'); a._repo = lambda: 'x/y'; a._packs_cache = packs_addon()
pk = a._packs_cache
check('пак по выбору ложится поверх исправлений к движку (ранг 4)', 4,
      a._unit_install_rank(pk['shared/solar'], pk))
check('и выше фикса базы (3)', True,
      a._unit_install_rank(pk['shared/solar'], pk) > a._unit_install_rank(pk['redux/redux_fixes'], pk))
names = lambda part: sorted(p['name'] for p in a._camp_part_packs('redux', pk, part))
check('«вся сборка» не берёт пак по выбору своей сборки',
      ['redux_base_installer', 'redux_fixes', 'some_mods', 'some_mods_fix'], names(app.PART_ALL))
check('«все моды сборки» — тоже', ['some_mods', 'some_mods_fix'], names(app.PART_MODS))
check('размер «всей сборки» без пака по выбору', 145,
      a._item_bytes({'type': 'camp', 'camp': 'redux', 'part': app.PART_ALL}))
r = a.get_camp_choices()
check('быстрый старт: ни shared, ни паков по выбору', ['universe', 'redux'],
      [c['camp'] for c in r['camps']])
cp = core.camp_packs(pk)
check('пак по выбору виден в списке паков каждой сборки', True,
      all(any(e['unit'] == 'solar' for e in cp[c]) for c in ('redux', 'universe')))
check('в списке паков у него пометки «по выбору» и «патчит игру»', (True, True),
      next((e['addon'], e['game_root']) for e in cp['redux'] if e['unit'] == 'solar'))

# файлы игры пака по выбору — не «вторая база»: движок сборки в профиле остаётся
a = fresh_api('redux'); a._repo = lambda: 'x/y'; a._packs_cache = packs_addon()
a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'part': 'base'})
r1 = a.add_mod({'mode': 'src', 'camp': 'universe',
                'pack': {'camp': 'shared', 'unit': 'solar', 'name': 'Solar (FC_Fan)'},
                'mod': app.BASE_MOD})
check('файлы игры Solar при движке redux — добавлены', True, bool(r1.get('ok')))
check('движок профиля по-прежнему redux', 'redux', a._profile_base_camp())
check('запись движка redux не выкинута', 2, len(a.profile['mods']))
check('имя записи — файлы игры пака, не «Базовые файлы игры»',
      'Solar (FC_Fan) — ' + app.ADDON_FILES_LABEL, a.profile['mods'][1]['name'])
a.add_mod({'mode': 'src', 'camp': 'redux',
           'pack': {'camp': 'shared', 'unit': 'solar', 'name': 'Solar (FC_Fan)'},
           'mod': app.BASE_MOD})
check('повтор файлов игры того же пака не плодит записи', 2, len(a.profile['mods']))
r2 = a.add_mod({'mode': 'src', 'camp': 'redux',
                'pack': {'camp': 'redux', 'unit': 'redux_base_installer',
                         'name': 'База'}, 'mod': app.BASE_MOD})
check('«Базовые файлы игры» движка добавлены', True, bool(r2.get('ok')))
check('и не выкинули файлы игры пака по выбору', True,
      any(m.get('unit') == 'solar' and m.get('mod') == app.BASE_MOD
          for m in a.profile['mods']))
# пак по выбору целиком при пустом профиле — подсказка сборки не «shared»
a = fresh_api('redux'); a._repo = lambda: 'x/y'; a._packs_cache = packs_addon()
a.add_mod({'mode': 'src', 'camp': 'redux', 'pack': None, 'part': 'mods'})
a.add_mod({'mode': 'src', 'camp': 'redux',
           'pack': {'camp': 'shared', 'unit': 'solar', 'name': 'Solar (FC_Fan)'}, 'mod': ''})
check('подсказка сборки набора не сбита паком shared', 'redux', a._profile_camp_hint())

# какие записи очереди тянут файлы игры пака и какие могут переписать корень игры
a = fresh_api('redux'); a._repo = lambda: 'x/y'; a._packs_cache = packs_addon()
a._catalog_cache = dict(a._catalog_cache)
a._catalog_cache['Solar/SolMapZoom'] = {'name': 'SolMapZoom', 'default_source': 'shared/solar',
                                        'variants': [{'source': 'shared/solar'}]}
ak = lambda m: a._addon_key_of(m, pk)
check('пак целиком → его ключ', 'shared/solar',
      ak({'type': 'unit', 'camp': 'shared', 'unit': 'solar', 'mod': ''}))
check('мод пака по одному → тоже', 'shared/solar',
      ak({'type': 'unit', 'camp': 'shared', 'unit': 'solar', 'mod': 'Solar/SolMapZoom'}))
check('мод из каталога (источник по умолчанию) → тоже', 'shared/solar',
      ak({'type': 'desc', 'id': 'Solar/SolMapZoom'}))
check('обычный пак → нет', None,
      ak({'type': 'unit', 'camp': 'redux', 'unit': 'some_mods', 'mod': ''}))
check('сборка → нет', None, ak({'type': 'camp', 'camp': 'redux', 'part': 'all'}))
check('форк по ссылке → нет', None, ak({'type': 'desc', 'id': '', 'url': 'http://x/y.json'}))
wr = app.Api._writes_game_root
check('корень игры пишут: сборка, пак, файлы игры пака',
      (True, True, True),
      (wr({'type': 'camp'}), wr({'type': 'unit', 'mod': ''}),
       wr({'type': 'unit', 'mod': app.BASE_MOD})))
check('не пишут: мод из каталога и мод пака по одному', (False, False),
      (wr({'type': 'desc', 'id': 'X/Y'}), wr({'type': 'unit', 'mod': 'X/Y'})))

# в списке модов пака его файлы игры названы своими словами
a = fresh_api('redux'); a._repo = lambda: 'x/y'; a._packs_cache = packs_addon()
a._token = lambda: ''
_orig_lum = core.list_unit_mods
core.list_unit_mods = lambda repo, camp, unit, tok, *, mods_dir=None: [app.BASE_MOD, 'Solar/SolMapZoom']
try:
    um = a.get_unit_mods('shared', 'solar')['mods']
    check('у пака по выбору «_base» — файлы игры пака', app.ADDON_FILES_TITLE, um[0]['name'])
    um2 = a.get_unit_mods('redux', 'redux_base_installer')['mods']
    check('у движка — как раньше', app.BASE_MOD_LABEL, um2[0]['name'])
finally:
    core.list_unit_mods = _orig_lum

print('\n=== Вид интерфейса и состояние запуска ===')
a = fresh_api()
a.config = {}
a.set_side_collapsed(True, False)
a.set_simple_view(True)
a.set_side_collapsed(False, True)
check('положение панели хранится отдельно для двух видов',
      {'side_collapsed': True, 'simple_view': True, 'simple_side_collapsed': False}, a.config)
with TemporaryDirectory() as scratch:
    config_file = Path(scratch) / 'config.json'
    del a._save_config
    with patch.object(app, 'CONFIG_FILE', config_file):
        check('классический интерфейс сохраняется', True, a.set_interface_mode('classic'))
        check('неизвестный интерфейс отклоняется', False, a.set_interface_mode('unknown'))
        saved = json.loads(config_file.read_text(encoding='utf-8'))
        check('интерфейс на диске сохраняется отдельно от упрощённого вида',
              ('classic', True), (saved['interface_mode'], saved['simple_view']))
        with patch.object(a, '_save_config', side_effect=OSError('read-only')):
            check('ошибка сохранения сообщается в интерфейс', False, a.set_interface_mode('remaster'))
        check('при ошибке сохраняется действующий интерфейс', 'classic', a.config['interface_mode'])
    a._save_config = lambda: None
with TemporaryDirectory() as scratch:
    exe = Path(scratch) / 'Rangers.exe'
    exe.touch()
    a.profile['game_path'] = str(exe.parent)
    a._game_launch_lock = threading.Lock()
    other = str(exe.parent / 'other' / exe.name)
    process = types.SimpleNamespace(info={'name': 'rangers.EXE'}, pid=17)
    with patch.object(app.psutil, 'process_iter', return_value=[process]), \
            patch.object(app.psutil, 'Process') as open_process, \
            patch.object(app.subprocess, 'Popen') as launch:
        open_process.return_value.exe.return_value = other
        check('одноимённый процесс из другой папки не засчитывается', False, a.get_game_status()['running'])
        launch.return_value.poll.return_value = None
        check('запуск возвращает состояние процесса', True, a.launch_game()['running'])
        open_process.return_value.exe.return_value = str(exe)
        check('процесс из выбранной папки засчитывается', True, a.get_game_status()['running'])
        check('повторный запуск запущенной игры не создаёт процесс', True, a.launch_game()['already_running'])
        check('число запусков', 1, launch.call_count)

print('\n=== Архив автора: проверка SHA-256, конфликт и повторная установка ===')
with TemporaryDirectory() as scratch:
    root = Path(scratch)
    archive = root / 'release.zip'
    with ZipFile(archive, 'w') as output:
        output.writestr('Mods/XenoMods/Example/ModuleInfo.txt', 'mod')
        output.writestr('dsound.dll', b'loader')
        output.writestr('LICENSE', 'author notice')
    digest = core.file_sha256(archive)
    mods = root / 'game' / 'Mods'
    mod = mods / 'XenoMods' / 'Example' / 'ModuleInfo.txt'
    loader = mods.parent / 'dsound.dll'
    loader.parent.mkdir()
    for expected_sha, existing in [('0' * 64, b'loader'), (digest, b'Solar loader')]:
        loader.write_bytes(existing)
        try:
            core.install_verified_zip(archive, mods, expected_sha, lambda: False, docs_dir='XenoMods')
            rejected = False
        except ValueError:
            rejected = True
        check('при ошибке архив отклонён до записи модов', (True, False, existing),
              (rejected, mod.exists(), loader.read_bytes()))
    loader.unlink()
    try:
        core.install_verified_zip(archive, mods, digest, mod.exists, docs_dir='XenoMods')
        cancelled = False
    except core.OperationCancelled:
        cancelled = True
    check('при отмене записанные этой попыткой файлы удалены', (True, False, False),
          (cancelled, mod.exists(), loader.exists()))
    check('чистая установка, включая уведомление автора', 3,
          core.install_verified_zip(archive, mods, digest, lambda: False, docs_dir='XenoMods'))
    check('повтор использует совпадающие файлы', 0,
          core.install_verified_zip(archive, mods, digest, lambda: False, docs_dir='XenoMods'))
    check('уведомление автора сохранено', 'author notice', (mods / 'XenoMods' / 'LICENSE').read_text())

print('\n=== Регистр имени файла между базой, фиксом и диском (Reflection/RefNews) ===')
a_ci = fresh_api()
a_ci._packs_cache = {
    'redux/reflection_installer': {'camp': 'redux', 'tier': 'mod', 'load_order': 130, 'fix_parent': None},
    'redux/reflection_fixes': {'camp': 'redux', 'tier': 'fix', 'load_order': 140, 'fix_parent': 'reflection_installer'},
}
a_ci._token = lambda: ''
a_ci._get_packs = lambda tok=None: a_ci._packs_cache
a_ci._pub_mtimes_all = {
    'redux/reflection_installer': {'Reflection/RefNews/DATA/Script/mod_RefNews.scr': 100},
    'redux/reflection_fixes': {'Reflection/RefNews/DATA/Script/Mod_RefNews.scr': 200},
}
umap_ci = {
    'redux/reflection_installer': {
        'Reflection/RefNews/ModuleInfo.txt': 'MI',
        'Reflection/RefNews/DATA/Script/mod_RefNews.scr': 'OLD_SHA',
    },
    'redux/reflection_fixes': {
        'Reflection/RefNews/DATA/Script/Mod_RefNews.scr': 'NEW_SHA',
    },
}
merged_ci = a_ci._merged_camp_files(
    'Reflection/RefNews', umap_ci, {'redux/reflection_installer', 'redux/reflection_fixes'}
)
check('фикс с другим регистром заменяет базовый файл, а не плодит дубль',
      2, len(merged_ci))
check('в слитом наборе лежит версия фикса',
      'NEW_SHA', next(v for k, v in merged_ci.items() if k.lower().endswith('mod_refnews.scr')))
disk_ci = {
    'Reflection/RefNews/ModuleInfo.txt': 'MI',
    'Reflection/RefNews/DATA/Script/mod_RefNews.scr': 'NEW_SHA',
}
check('plan_actionable_sha сопоставляет диск без учёта регистра — 0 ложных обновлений',
      0, core.plan_actionable_sha(merged_ci, {}, disk_ci))
disk_ci_old = {
    'Reflection/RefNews/ModuleInfo.txt': 'MI',
    'Reflection/RefNews/DATA/Script/mod_RefNews.scr': 'OLD_SHA',
}
check('plan_actionable_sha видит реальное обновление при разном регистре',
      1, core.plan_actionable_sha(merged_ci, {}, disk_ci_old))
check('plan_actionable_sha учитывает снимок без учёта регистра (player_only не обновление)',
      0, core.plan_actionable_sha(
          {'Reflection/RefNews/DATA/Script/Mod_RefNews.scr': 'OLD_SHA'},
          {'Reflection/RefNews/DATA/Script/mod_RefNews.scr': 'OLD_SHA'},
          {'Reflection/RefNews/DATA/Script/MOD_REFNEWS.SCR': 'PLAYER_SHA'},
      ))

print('=== Universe Mercs ===')
import universe_mercs as mercs
merc_api = fresh_api('universe', [])
merc_api.config = {}
merc_api.profile['mods'] = []
merc_api._catalog_cache = core.ModCatalog({
    'mods': {mercs.MODS[0]: {'name': 'ShuMercs'}},
    'author_packs': {'universe_mercs': {'mods': list(mercs.MODS), 'revision': 'main'}}})
results = merc_api.get_all_mods()['mods']
check('Старый ShuMercs и набор Whisky доступны отдельно',
      ['author:universe_mercs', mercs.MODS[0]], [row['id'] for row in results])
check('Все четыре имени доступны для поиска', True,
      all(mid.split('/')[-1] in results[0]['desc'] for mid in mercs.MODS))
check('Нельзя подменить ревизию из интерфейса', False,
      merc_api.install_universe_mercs('0' * 40)['ok'])
with TemporaryDirectory() as game:
    merc_api.profile['game_path'] = game
    mods = Path(game) / 'Mods'
    dll = mods / mercs.MODS[0] / 'DATA/Script/ShuMercs_Renovation.dll'
    dll.parent.mkdir(parents=True)
    for mid in mercs.MODS:
        (mods / mid).mkdir(parents=True, exist_ok=True)
        (mods / mid / 'ModuleInfo.txt').touch()
    check('Старый ShuMercs обновляется как раньше', False, merc_api._is_frozen(mercs.MODS[0]))
    dll.touch()
    check('Комплект Whisky участвует в проверке', False,
          any(merc_api._is_frozen(mid) for mid in mercs.MODS))
    with patch.object(threading, 'Thread'):
        check('Обычное обновление принимает комплект', True,
              merc_api.start_merge(['d:' + mid for mid in mercs.MODS])['ok'])
        check('Для четырёх модов одна загрузка', [('mercs', mods)], merc_api._merge_queue)

print('=== Регрессии аудита 2026-12-30 ===')
import json
import tempfile
# F1230-la-d6-1 (ASTRA-D6-1): сброс _fix_files_cache при обновлении каталога
a_fix = fresh_api('redux', [])
a_fix._packs_cache = {
    'redux/reflection_installer': {'camp': 'redux', 'name': 'reflection_installer', 'tier': 'mod', 'load_order': 10},
    'redux/reflection_fixes': {'camp': 'redux', 'name': 'reflection_fixes', 'tier': 'fix',
                               'fix_parent': 'reflection_installer', 'load_order': 20},
}
a_fix._get_packs = lambda tok=None: a_fix._packs_cache
_fix_ver = {'sha': '1' * 64}
a_fix._unit_raw_files = lambda key: {'Mods/Reflection/RefNisper/CacheData.dat': {'sha256': _fix_ver['sha'], 'mtime': 10}}
layers_v1 = a_fix._camp_fix_layers('redux', 'Reflection/RefNisper')
check('ASTRA-D6-1: кэш фиксов загрузил v1', '1' * 64,
      layers_v1[0][2]['Mods/Reflection/RefNisper/CacheData.dat']['sha256'])
_fix_ver['sha'] = '2' * 64
a_fix._invalidate_remote_cache()
a_fix._packs_cache = {
    'redux/reflection_installer': {'camp': 'redux', 'name': 'reflection_installer', 'tier': 'mod', 'load_order': 10},
    'redux/reflection_fixes': {'camp': 'redux', 'name': 'reflection_fixes', 'tier': 'fix',
                               'fix_parent': 'reflection_installer', 'load_order': 20},
}
layers_v2 = a_fix._camp_fix_layers('redux', 'Reflection/RefNisper')
check('ASTRA-D6-1: после _invalidate_remote_cache план берёт v2, а не кэш v1', '2' * 64,
      layers_v2[0][2]['Mods/Reflection/RefNisper/CacheData.dat']['sha256'])

# F1230-la-d2-2 (ASTRA-D2-1): честный статус при отказе всех или части пунктов установки
def _mk_inst_api(mods_list):
    a_i = fresh_api('redux', [])
    a_i.profile['mods'] = list(mods_list)
    a_i.config = {'profiles': ['default'], 'last_profile': 'default'}
    a_i.busy = True
    a_i._cancel = threading.Event()
    a_i._paused = threading.Event()
    a_i._dl_bytes = 0
    a_i._events = []
    a_i._emit = lambda ev, pl=None: a_i._events.append((ev, pl))
    a_i._save_profile = lambda: None
    a_i._addons_after_install = lambda *a, **k: None
    a_i._mods_dir = lambda: Path(tempfile.gettempdir()) / 'sr_inst_test'
    return a_i

# 1) _install_worker: 0 успехов, 2 ошибки -> статус 'Ошибка', error=True
ai_all_fail = _mk_inst_api([{'type': 'unit', 'name': 'P1'}, {'type': 'unit', 'name': 'P2'}])
ai_all_fail._install_one = lambda *a, **k: (_ for _ in ()).throw(OSError('disk full'))
ai_all_fail._install_worker([0, 1])
end_ev = [pl for ev, pl in ai_all_fail._events if ev == 'op_end'][-1]
check('ASTRA-D2-1: _install_worker 0 успехов → статус Ошибка', 'Ошибка', end_ev['status'])
check('ASTRA-D2-1: _install_worker 0 успехов → error=True', True, end_ev.get('error'))
check('ASTRA-D2-1: _install_worker 0 успехов → пункты остались в очереди', 2, len(ai_all_fail.profile['mods']))
check('ASTRA-D2-1: _install_worker 0 успехов → busy сброшен', False, ai_all_fail.busy)

# 2) _install_worker: 1 успех, 1 ошибка -> 'Завершено с ошибками', error=True
ai_part = _mk_inst_api([{'type': 'unit', 'name': 'OK'}, {'type': 'unit', 'name': 'BAD'}])
def _part_one(m, *a, **k):
    if m['name'] == 'BAD':
        raise OSError('perm denied')
ai_part._install_one = _part_one
ai_part._install_worker([0, 1])
end_part = [pl for ev, pl in ai_part._events if ev == 'op_end'][-1]
check('ASTRA-D2-1: _install_worker частичный сбой → Завершено с ошибками', 'Завершено с ошибками', end_part['status'])
check('ASTRA-D2-1: _install_worker частичный сбой → error=True', True, end_part.get('error'))
check('ASTRA-D2-1: _install_worker частичный сбой → в очереди остался только BAD',
      ['BAD'], [m['name'] for m in ai_part.profile['mods']])

# 3) _install_set_worker: 0 успехов (bulk fail) -> статус 'Ошибка', error=True
ai_set = _mk_inst_api([{'type': 'unit', 'name': 'U1'}, {'type': 'unit', 'name': 'U2'}])
ai_set._install_bulk_merged = lambda *a, **k: (_ for _ in ()).throw(OSError('write fail'))
ai_set._install_set_worker({'repo': 'r', 'tok': '', 'plan': None, 'bulk': list(ai_set.profile['mods'])})
end_set = [pl for ev, pl in ai_set._events if ev == 'op_end'][-1]
check('ASTRA-D2-1: _install_set_worker 0 успехов → статус Ошибка', 'Ошибка', end_set['status'])
check('ASTRA-D2-1: _install_set_worker 0 успехов → error=True', True, end_set.get('error'))
check('ASTRA-D2-1: _install_set_worker 0 успехов → оба пункта остались в очереди', 2, len(ai_set.profile['mods']))

# F1230-la-d2-3 (ASTRA-D2-2) + F1230-la-d2-7 (AGY-D2-5) + F1015-L1-6 (AGY-D2-12):
# профили, сброс кэшей, delete_profile неактивного, валидация имени, clear_mods
with TemporaryDirectory() as ptmp:
    pt = Path(ptmp)
    g1, g2 = pt / 'Game1', pt / 'Game2'
    (g1 / 'Mods' / 'Cat' / 'ModA').mkdir(parents=True)
    (g1 / 'Mods' / 'Cat' / 'ModA' / 'ModuleInfo.txt').write_text('Name=ModA\n', encoding='utf-8')
    (g2 / 'Mods').mkdir(parents=True)
    pdir = pt / 'profiles'
    pdir.mkdir()
    cfile = pt / 'launcher_config.json'
    with patch.object(app, 'PROFILES_DIR', pdir), patch.object(app, 'CONFIG_FILE', cfile):
        ap = fresh_api('redux', [])
        ap.busy = False
        ap.current_profile = 'default'
        ap.config = {'profiles': ['default', 'other'], 'last_profile': 'default', 'repo': 'r', 'forks': []}
        ap.profile = {'name': 'default', 'game_path': str(g1), 'mods': [], 'enabled': [], 'base': 'redux',
                      'base_files': {'camp': 'redux'}, 'installed_base': 'redux_base',
                      'addon_files': {'redux/solar': {'name': 'Solar'}}}
        ap._save_profile = app.Api._save_profile.__get__(ap, app.Api)
        ap._save_config = app.Api._save_config.__get__(ap, app.Api)
        ap._save_profile()
        (pdir / 'other.json').write_text(json.dumps({
            'name': 'other', 'game_path': str(g2), 'mods': [], 'enabled': [], 'base': 'universe'
        }), encoding='utf-8')
        ap._disk_index = {'mods': {'Cat/ModA': {'status': 'known'}}}
        ap._updates = {'Cat/ModA': {'camp': 'redux', 'n': 1}}
        ap._mercs_pending = ('root', 'manifest')
        ap._fix_files_cache = {'redux/fixes': {'a': {}}}
        ap.get_state = lambda: {'current_profile': ap.current_profile, 'game_path': ap.profile.get('game_path', ''),
                                'profiles': list(ap.config['profiles'])}

        # F1015-L1-6: запрещённые символы и зарезервированные имена Windows в new_profile
        for bad_name in ('', '   ', 'a:b', 'a/b', 'a\\b', 'a*b', 'a?b', 'a"b', 'a<b', 'a>b', 'a|b', '..', 'foo..bar', 'CON', 'aux.txt', 'dot.'):
            res_bad = ap.new_profile(bad_name)
            check(f'AGY-D2-12: new_profile отклоняет {bad_name!r}', False, res_bad['ok'])
        check('AGY-D2-12: список профилей не испорчен невалидными именами',
              ['default', 'other'], ap.config['profiles'])

        # switch_profile сбрасывает кэши прежней игры
        ap.switch_profile('other')
        check('ASTRA-D2-2: switch_profile сбрасывает _updates', {}, ap._updates)
        check('ASTRA-D2-2: switch_profile сбрасывает _disk_index', None, ap._disk_index)
        check('ASTRA-D2-2: switch_profile сбрасывает _mercs_pending', None, ap._mercs_pending)
        check('ASTRA-D2-2: switch_profile сбрасывает _fix_files_cache', {}, ap._fix_files_cache)

        # delete_profile неактивного профиля НЕ переключает текущий профиль
        res_new = ap.new_profile('temp_prof')
        check('AGY-D2-12: валидное имя профиля создаётся', True, res_new['ok'])
        ap.switch_profile('other')
        ap._updates = {'KeepMe': {'n': 1}}
        res_del_inact = ap.delete_profile('temp_prof')
        check('AGY-D2-5: delete_profile неактивного ok=True', True, res_del_inact['ok'])
        check('AGY-D2-5: delete_profile неактивного оставляет текущий профиль other', 'other', ap.current_profile)
        check('AGY-D2-5: delete_profile неактивного не трогает кэш текущего', {'KeepMe': {'n': 1}}, ap._updates)

        # delete_profile активного профиля переключает на default и сбрасывает кэши
        res_del_act = ap.delete_profile('other')
        check('AGY-D2-5: delete_profile активного переключает на default', 'default', ap.current_profile)
        check('ASTRA-D2-2: delete_profile активного сбрасывает _updates', {}, ap._updates)

        # clear_mods сбрасывает кэши, снимки, _index.json и base_files/addon_files
        ap._disk_index = {'mods': {'Cat/ModA': {}}}
        ap._updates = {'Cat/ModA': {'n': 1}}
        ap._mercs_pending = ('r', 'm')
        core.save_install_snapshot(g1 / 'Mods', 'Cat/ModA', 'v1', {'Mods/Cat/ModA/ModuleInfo.txt': 'a'})
        core.save_disk_index(g1 / 'Mods', {'mods': {}})
        ap._emit = lambda *a: None
        res_clr = ap.clear_mods()
        check('AGY-D2-5: clear_mods ok=True', True, res_clr['ok'])
        check('AGY-D2-5: clear_mods сбросил _disk_index', None, ap._disk_index)
        check('AGY-D2-5: clear_mods сбросил _updates', {}, ap._updates)
        check('AGY-D2-5: clear_mods сбросил _mercs_pending', None, ap._mercs_pending)
        check('AGY-D2-5: clear_mods очистил base_files', False, 'base_files' in ap.profile)
        check('AGY-D2-5: clear_mods очистил addon_files', False, 'addon_files' in ap.profile)
        check('AGY-D2-5: clear_mods удалил снимок мода', None, core.load_install_snapshot(g1 / 'Mods', 'Cat/ModA'))
        check('AGY-D2-5: clear_mods удалил _index.json', None, core.load_disk_index(g1 / 'Mods'))

# F1230-la-d2-4 (AGY-D2-1): _fork_commit_date передаёт 3 аргумента в unit_remote_updated
a_fd = fresh_api('redux', [])
a_fd.config = {'forks': [{'repo': 'org/fork', 'token': 'tok123'}]}
_fd_calls = []
def _fake_uru(repo, camp, token):
    _fd_calls.append((repo, camp, token))
    return '2026-12-30T10:00:00Z'
with patch.object(core, 'unit_remote_updated', side_effect=_fake_uru):
    got_dt = a_fd._fork_commit_date()
check('AGY-D2-1: _fork_commit_date возвращает дату коммита форка', '2026-12-30T10:00:00Z', got_dt)
check('AGY-D2-1: unit_remote_updated вызван с 3 аргументами', [('org/fork', None, 'tok123')], _fd_calls)

# F1230-la-d3-2 (ASTRA-D3-1): pick_game_folder не сохраняет путь; save_settings/set_forks блокируют при busy
a_set = fresh_api('redux', [])
a_set.busy = True
a_set.profile = {'name': 'default', 'game_path': 'C:/OldGame', 'base': 'redux', 'mods': []}
a_set.config = {'repo': 'old/repo', 'forks': [{'repo': 'old/fork', 'token': 't'}], 'profiles': ['default']}
a_set._save_profile = lambda: (_ for _ in ()).throw(AssertionError('save must not be called'))
a_set._save_config = lambda: (_ for _ in ()).throw(AssertionError('save_config must not be called'))
class _FakeWin:
    def create_file_dialog(self, *a, **k):
        return ['D:/NewGame']
with patch.object(app, '_WINDOW', _FakeWin()):
    picked = a_set.pick_game_folder()
check('ASTRA-D3-1: pick_game_folder возвращает выбранный путь', 'D:/NewGame', picked)
check('ASTRA-D3-1: pick_game_folder НЕ меняет profile[game_path]', 'C:/OldGame', a_set.profile['game_path'])
res_sf = a_set.set_forks([{'repo': 'new/fork', 'token': ''}])
check('ASTRA-D3-1: set_forks при busy=True возвращает busy=True', True, res_sf.get('busy'))
check('ASTRA-D3-1: set_forks при busy=True не меняет форки', ['old/fork'], [f['repo'] for f in a_set.config['forks']])
res_ss = a_set.save_settings('D:/NewGame', 'new/repo', None, 'universe', forks=[{'repo': 'new/fork', 'token': ''}])
check('ASTRA-D3-1: save_settings при busy=True возвращает busy=True', True, res_ss.get('busy'))
check('ASTRA-D3-1: save_settings при busy=True не меняет game_path и forks',
      ('C:/OldGame', ['old/fork']), (a_set.profile['game_path'], [f['repo'] for f in a_set.config['forks']]))

# F1219-L1-1 (AGY-D2-7): сбой чтения манифеста в _all_unit_maps не кэшируется навсегда и даёт partial
a_um = fresh_api('redux', [])
a_um.config = {'repo': 'test/repo'}
a_um._pub_cache_all = None
a_um._cancel = threading.Event()
a_um._paused = threading.Event()
a_um._packs_cache = {
    'redux/good_pack': {'camp': 'redux', 'name': 'good_pack', 'tier': 'mod'},
    'redux/bad_pack': {'camp': 'redux', 'name': 'bad_pack', 'tier': 'mod'},
}
a_um._get_packs = lambda tok=None: a_um._packs_cache
a_um._fork_unit_overlay = lambda c, u: (None, None)
_bad_fail = {'fail': True}
def _fake_load_man(repo, path, tok):
    if 'bad_pack' in path and _bad_fail['fail']:
        raise OSError('network timeout')
    if path.endswith('code.manifest.json'):
        return {'Mods/Cat/M/a.txt': {'sha256': 'a' * 64}}
    return {}
with patch.object(core, '_load_manifest', side_effect=_fake_load_man):
    maps1 = a_um._all_unit_maps()
    check('AGY-D2-7: сбой манифеста выставляет _pub_cache_all_incomplete=True', True, a_um._pub_cache_all_incomplete)
    check('AGY-D2-7: неполный результат НЕ кэшируется в _pub_cache_all', None, a_um._pub_cache_all)
    _bad_fail['fail'] = False
    maps2 = a_um._all_unit_maps()
    check('AGY-D2-7: повторный вызов после восстановления получает оба пака', 2, len(maps2))
    check('AGY-D2-7: после восстановления incomplete=False и кэш заполнен',
          (False, True), (a_um._pub_cache_all_incomplete, a_um._pub_cache_all is not None))

# F1015-fixL5-1 (AGY-D2-8): _apply_merge_worker гарантированно сбрасывает busy даже при сбое _save_profile,
# а res is None в _plan_merge_disk/_plan_merge_profile добавляется в _merge_failed
a_mg = fresh_api('redux', [{'type': 'desc', 'id': 'Cat/Mod1'}])
a_mg.config = {}
a_mg.busy = True
a_mg._cancel = threading.Event()
a_mg._paused = threading.Event()
a_mg._merge_queue = []
a_mg._merge_failed = []
a_mg._merge_cancelled = False
a_mg._updates = {'Cat/Mod1': {'camp': 'redux', 'n': 1}}
a_mg._events = []
a_mg._emit = lambda ev, pl=None: a_mg._events.append((ev, pl))
a_mg._save_profile = lambda: (_ for _ in ()).throw(PermissionError('locked'))
a_mg._mods_dir = lambda: Path(tempfile.gettempdir()) / 'sr_mg_test'
a_mg._download_dir = lambda: Path(tempfile.gettempdir())
pm_fake = {
    'desc': {'id': 'Cat/Mod1'},
    'plan': {'id': 'Cat/Mod1', 'version_new': 'v2', 'summary': {'update': 1}},
    'index': {},
    'target': ('profile', 0),
}
with patch.object(core, 'apply_update_plan', return_value={'written': 1, 'skipped': 0}):
    a_mg._apply_merge_worker(pm_fake, {})
mg_ends = [pl for ev, pl in a_mg._events if ev == 'op_end']
check('AGY-D2-8: при сбое _save_profile busy сброшен в False', False, a_mg.busy)
check('AGY-D2-8: при сбое _save_profile отправлен ровно 1 op_end со статусом Ошибка',
      [('Ошибка', True)], [(e['status'], bool(e.get('error'))) for e in mg_ends])

a_mg2 = fresh_api('redux', [])
a_mg2.config = {}
a_mg2.busy = True
a_mg2._cancel = threading.Event()
a_mg2._paused = threading.Event()
a_mg2._merge_queue = []
a_mg2._merge_failed = []
a_mg2._merge_cancelled = False
a_mg2._events = []
a_mg2._emit = lambda ev, pl=None: a_mg2._events.append((ev, pl))
a_mg2._resolve_disk_update = lambda mid: None
a_mg2._plan_merge_disk('Cat/MissingMod')
mg2_end = [pl for ev, pl in a_mg2._events if ev == 'op_end'][-1]
check('AGY-D2-8: пустой _resolve_disk_update завершает серию со статусом Ошибка', 'Ошибка', mg2_end['status'])
check('AGY-D2-8: после пустого _resolve_disk_update busy=False', False, a_mg2.busy)

# F1230-la-d3-1 (AGY-D3-2): requirements.txt и start_launcher.bat
_root_repo = Path(__file__).resolve().parents[1]
_req_txt = (_root_repo / 'requirements.txt').read_text(encoding='utf-8')
_bat_txt = (_root_repo / 'start_launcher.bat').read_text(encoding='utf-8')
check('AGY-D3-2: pywebview добавлен в requirements.txt', True, 'pywebview' in _req_txt.lower())
check('AGY-D3-2: start_launcher.bat запускает webui\\app.py', True, 'webui\\app.py' in _bat_txt)
check('AGY-D3-2: start_launcher.bat не запускает устаревший launcher.py', False, 'launcher.py' in _bat_txt)

print('=== Раунд 2: регрессионные и негативные тесты RL-1..RL-25 ===')
import hashlib
import os
import stat

def _r2_sha(b):
    return hashlib.sha256(b).hexdigest()

# RL-1 + RL-21: три контроля — тайм-аут описи исправлений/ассетов, восстановление, настоящее удаление
with TemporaryDirectory() as r1_tmp:
    r1_root = Path(r1_tmp) / 'Game'
    r1_mods = r1_root / 'Mods'
    r1_mod = r1_mods / 'G' / 'A'
    r1_mod.mkdir(parents=True)
    mi_b = b'Name=A\n'
    x_b = b'fix-payload'
    mi_sh, x_sh = _r2_sha(mi_b), _r2_sha(x_b)
    (r1_mod / 'ModuleInfo.txt').write_bytes(mi_b)
    (r1_mod / 'X.dat').write_bytes(x_b)
    r1_snaps = Path(r1_tmp) / 'snaps'
    core.save_install_snapshot(
        r1_mods, 'G/A', 'v1',
        {'Mods/G/A/ModuleInfo.txt': mi_sh, 'Mods/G/A/X.dat': x_sh},
        snap_dir=r1_snaps,
    )
    a_r1 = fresh_api('redux', [])
    a_r1.config = {'repo': 'r/r', 'forks': [], 'profiles': ['default'], 'last_profile': 'default'}
    a_r1.profile = {'name': 'default', 'game_path': str(r1_root), 'mods': [], 'enabled': [], 'base': 'redux'}
    a_r1.busy = False
    a_r1._cancel = threading.Event()
    a_r1._paused = threading.Event()
    a_r1._pub_cache_all = None
    a_r1._pub_cache = {}
    a_r1._pub_mtimes_all = {}
    a_r1._idx_by_repo = {}
    a_r1._cat_by_repo = {}
    a_r1._fork_man_cache = {}
    a_r1._fix_files_cache = {}
    a_r1._unit_man_cache = {}
    a_r1._disk_index = None
    a_r1._failed_units = set()
    a_r1._fixparent = {}
    a_r1._remote_gen = 0
    a_r1._pub_cache_all_incomplete = False
    a_r1._events = []
    a_r1._emit = lambda ev, pl=None: a_r1._events.append((ev, pl))
    a_r1._save_profile = lambda: None
    a_r1._download_dir = lambda: Path(r1_tmp)
    a_r1._packs_cache = {
        'redux/main': {'camp': 'redux', 'name': 'main', 'tier': 'mod', 'load_order': 10},
        'redux/fix': {'camp': 'redux', 'name': 'fix', 'tier': 'fix', 'fix_parent': 'main', 'load_order': 20},
    }
    a_r1._get_packs = lambda tok=None: a_r1._packs_cache
    a_r1._catalog_cache = {
        'G/A': {'name': 'A', 'default_source': 'redux/main', 'variants': [{'source': 'redux/main'}]}
    }
    r1_state = {'fix_fail': True, 'asset_fail': False, 'deleted': False}
    def _r1_load_man(repo, path, tok):
        if 'redux/fix/' in path:
            if r1_state['fix_fail']:
                raise OSError('fix manifest timeout')
            if path.endswith('code.manifest.json') and not r1_state['deleted']:
                return {'Mods/G/A/X.dat': {'sha256': x_sh}}
            return {}
        if 'redux/main/' in path:
            if path.endswith('assets.manifest.json') and r1_state['asset_fail']:
                raise OSError('assets manifest timeout')
            if path.endswith('code.manifest.json'):
                return {'Mods/G/A/ModuleInfo.txt': {'sha256': mi_sh}}
            return {}
        return {}
    r1_main_desc = {'id': 'G/A', 'source': 'redux/main', 'version': 'v1',
                    'files': {'code': {'Mods/G/A/ModuleInfo.txt': {'sha256': mi_sh}}, 'assets': {}}}
    with patch.object(core, '_load_manifest', side_effect=_r1_load_man), \
         patch.object(core, 'load_chunk_index', return_value={'blobs': {mi_sh: {'chunk': 'c'}, x_sh: {'chunk': 'c'}}, 'chunks': {}}), \
         patch.object(core, 'descriptor_for', return_value=r1_main_desc), \
         patch.object(core, '_snap_dir', return_value=r1_snaps):
        # Контроль 1a: тайм-аут описи исправлений -> G/A НЕ попадает в _updates, X.dat не удаляется
        a_r1._events.clear()
        a_r1._check_updates_worker()
        r1_end = [pl for ev, pl in a_r1._events if ev == 'op_end'][-1]
        check('RL-1: тайм-аут описи фиксов -> частичный итог error=True', True, r1_end.get('error'))
        check('RL-1: тайм-аут описи фиксов -> G/A не попал в _updates', False, 'G/A' in a_r1._updates)
        # Попытка обновить G/A при недоступной описи фиксов прерывается ДО удаления X.dat
        a_r1._events.clear()
        a_r1._merge_queue, a_r1._merge_failed, a_r1._merge_cancelled = [], [], False
        a_r1._merge_applied, a_r1._merge_total = {}, 1
        a_r1._plan_merge_disk('G/A')
        r1_mg_end = [pl for ev, pl in a_r1._events if ev == 'op_end'][-1]
        check('RL-1: обновление при сбое описи фиксов завершено ошибкой', True, r1_mg_end.get('error'))
        check('RL-1: установленный файл X.dat уцелел на диске', True, (r1_mod / 'X.dat').is_file())

        # Контроль 1b: сбой только assets.manifest.json основного пака -> G/A не попал в _updates
        r1_state['fix_fail'] = False
        r1_state['asset_fail'] = True
        a_r1._unit_man_cache = {}
        a_r1._pub_cache_all = None
        a_r1._events.clear()
        a_r1._check_updates_worker()
        check('RL-1: сбой только assets.manifest.json -> G/A не попал в _updates', False, 'G/A' in a_r1._updates)

        # Контроль 2: восстановление связи -> 0 обновлений, error=False, X.dat на месте
        r1_state['asset_fail'] = False
        a_r1._events.clear()
        a_r1._check_updates_worker()
        r1_rec = [pl for ev, pl in a_r1._events if ev == 'op_end'][-1]
        check('RL-1: после восстановления связи 0 обновлений и error=False', ({}, False),
              (a_r1._updates, bool(r1_rec.get('error'))))
        check('RL-1: после восстановления X.dat на месте', x_b, (r1_mod / 'X.dat').read_bytes())

        # Контроль 3: настоящее удаление файла автором -> детект n=1, удаление, текст тоста RL-21, повторно 0
        r1_state['deleted'] = True
        a_r1._invalidate_remote_cache()
        a_r1._packs_cache = {
            'redux/main': {'camp': 'redux', 'name': 'main', 'tier': 'mod', 'load_order': 10},
            'redux/fix': {'camp': 'redux', 'name': 'fix', 'tier': 'fix', 'fix_parent': 'main', 'load_order': 20},
        }
        a_r1._catalog_cache = {
            'G/A': {'name': 'A', 'default_source': 'redux/main', 'variants': [{'source': 'redux/main'}]}
        }
        a_r1._events.clear()
        a_r1._check_updates_worker()
        check('RL-1: настоящее удаление автором обнаружено (n=1)', 1, (a_r1._updates.get('G/A') or {}).get('n'))
        desc_d, plan_d, idx_d = a_r1._resolve_disk_update('G/A')
        check('RL-1: план настоящего удаления имеет deleted_clean=1', 1, plan_d['summary'].get('deleted_clean'))
        a_r1._events.clear()
        a_r1._merge_queue, a_r1._merge_failed, a_r1._merge_cancelled = [], [], False
        a_r1._merge_applied, a_r1._merge_total, a_r1._silent_updates = {}, 1, []
        a_r1._apply_merge_worker({'desc': desc_d, 'plan': plan_d, 'index': idx_d, 'target': ('disk', 'G/A')}, {}, silent=True)
        check('RL-1: настоящее удаление стерло X.dat', False, (r1_mod / 'X.dat').exists())
        sil_evs = [pl for ev, pl in a_r1._events if ev == 'merge_silent']
        check('RL-21: merge_silent сообщает об удалённом файле вместо «без изменений»',
              'удалено 1 файл', sil_evs[-1]['sub'] if sil_evs else '')
        a_r1._events.clear()
        a_r1._check_updates_worker()
        check('RL-1: повторная проверка после настоящего удаления дала 0', {}, a_r1._updates)

# RL-2: скрытые сбои установки (нет дескриптора, пустой индекс/missing в desc/unit/camp/install_set)
with TemporaryDirectory() as r2_tmp:
    r2_root = Path(r2_tmp) / 'Game'
    r2_mods = r2_root / 'Mods'
    r2_mods.mkdir(parents=True)
    # 2a) _overlay вернул (None, None) -> пункт остаётся в очереди, статус Ошибка
    a_r2a = _mk_inst_api([{'type': 'desc', 'id': 'G/Missing', 'name': 'Missing'}])
    a_r2a._mods_dir = lambda: r2_mods
    a_r2a._download_dir = lambda: Path(r2_tmp)
    a_r2a._overlay = lambda mid, src=None: (None, None)
    a_r2a._install_worker([0])
    e2a = [pl for ev, pl in a_r2a._events if ev == 'op_end'][-1]
    check('RL-2: _overlay=(None,None) -> Ошибка и пункт остался в очереди',
          ('Ошибка', True, 1), (e2a['status'], bool(e2a.get('error')), len(a_r2a.profile['mods'])))

    # 2b) install_set с 2 модами: 1-й ok, 2-й missing=1 -> удаляется только 1-й, статус Завершено с ошибками
    m_ok = {'type': 'desc', 'id': 'G/Ok', 'name': 'Ok'}
    m_miss = {'type': 'desc', 'id': 'G/Miss', 'name': 'Miss'}
    a_r2b = _mk_inst_api([m_ok, m_miss])
    a_r2b._mods_dir = lambda: r2_mods
    a_r2b._download_dir = lambda: Path(r2_tmp)
    a_r2b._overlay_plan = lambda plan: {'blobs': {}, 'chunks': {}}
    a_r2b._with_camp_fixes = lambda d, s=None, o=None, strict=False: (d, {})
    r2_plan = {
        'order': ['G/Ok', 'G/Miss'],
        'mods': {
            'G/Ok': {'id': 'G/Ok', 'version': 'v1', 'files': {'code': {}, 'assets': {}}},
            'G/Miss': {'id': 'G/Miss', 'version': 'v1', 'files': {'code': {}, 'assets': {}}},
        },
    }
    with patch.object(core, 'install_set', return_value={
        'G/Ok': {'missing': 0, 'code_files': 1},
        'G/Miss': {'missing': 1, 'code_files': 0},
    }):
        a_r2b._install_set_worker({'repo': 'r', 'tok': '', 'plan': r2_plan, 'bulk': []})
    e2b = [pl for ev, pl in a_r2b._events if ev == 'op_end'][-1]
    check('RL-2: install_set частичный missing -> Завершено с ошибками и остался только G/Miss',
          ('Завершено с ошибками', True, ['G/Miss']),
          (e2b['status'], bool(e2b.get('error')), [m['id'] for m in a_r2b.profile['mods']]))

    # 2c) одиночный desc с missing=1 -> Ошибка, пункт остался в очереди
    a_r2c = _mk_inst_api([{'type': 'desc', 'id': 'G/EmptyIdx', 'name': 'EmptyIdx'}])
    a_r2c._mods_dir = lambda: r2_mods
    a_r2c._download_dir = lambda: Path(r2_tmp)
    a_r2c._overlay = lambda mid, src=None: (
        {'id': mid, 'version': 'v1', 'files': {'code': {'Mods/G/EmptyIdx/a.txt': {'sha256': 'a' * 64}}, 'assets': {}}},
        {'blobs': {}, 'chunks': {}},
    )
    a_r2c._with_camp_fixes = lambda d, s=None, o=None, strict=False: (d, {})
    a_r2c._install_worker([0])
    e2c = [pl for ev, pl in a_r2c._events if ev == 'op_end'][-1]
    check('RL-2: пустой индекс в desc -> Ошибка и пункт остался в очереди',
          ('Ошибка', True, 1), (e2c['status'], bool(e2c.get('error')), len(a_r2c.profile['mods'])))

# RL-4 + RL-19 + RL-5 + RL-7 + RL-8: профили на Windows, частичный clear_mods, _disk_names, _mods_dir без mkdir
with TemporaryDirectory() as r4_tmp:
    r4 = Path(r4_tmp)
    g_a, g_b = r4 / 'GameA', r4 / 'GameB'
    (g_a / 'Mods' / 'G' / 'A').mkdir(parents=True)
    (g_a / 'Mods' / 'G' / 'A' / 'ModuleInfo.txt').write_text('Name=ModOne\n', encoding='utf-8')
    (g_a / 'Mods' / 'G' / 'A' / 'X.dat').write_bytes(b'ro-file')
    (g_a / 'Mods' / 'G' / 'A' / 'Y.dat').write_bytes(b'del-file')
    (g_b / 'Mods' / 'G' / 'A').mkdir(parents=True)
    (g_b / 'Mods' / 'G' / 'A' / 'ModuleInfo.txt').write_text('Name=ModOther\n', encoding='utf-8')
    g_empty = r4 / 'GameEmpty'
    (g_empty / 'Mods').mkdir(parents=True)
    pdir4 = r4 / 'profiles'
    pdir4.mkdir()
    cfile4 = r4 / 'launcher_config.json'
    snaps4 = r4 / 'snaps_a'
    with patch.object(app, 'PROFILES_DIR', pdir4), patch.object(app, 'CONFIG_FILE', cfile4):
        a4 = fresh_api('redux', [])
        a4.busy = False
        a4.current_profile = 'default'
        a4.config = {'profiles': ['default', 'Second'], 'last_profile': 'default', 'repo': 'r', 'forks': []}
        a4.profile = {'name': 'default', 'game_path': str(g_a), 'mods': [{'type': 'desc', 'id': 'G/A', 'update_available': True, 'last_downloaded': '2026-01-01'}],
                      'enabled': [], 'base': 'redux', 'base_files': {'camp': 'redux'},
                      'installed_base': 'redux_base', 'addon_files': {'redux/add': {'name': 'Add'}}}
        a4._save_profile = app.Api._save_profile.__get__(a4, app.Api)
        a4._save_config = app.Api._save_config.__get__(a4, app.Api)
        a4._catalog_cache = {
            'G/A': {'name': 'ModOne', 'variants': [{'source': 'redux/m'}]},
            'G/A@Other': {'name': 'ModOther', 'variants': [{'source': 'universe/m'}]},
        }
        a4._save_profile()
        (pdir4 / 'Second.json').write_text(json.dumps({
            'name': 'Second', 'game_path': str(g_b), 'mods': [], 'enabled': [], 'base': 'universe'
        }), encoding='utf-8')
        a4.get_state = lambda: {'current_profile': a4.current_profile, 'game_path': a4.profile.get('game_path', ''),
                                'profiles': list(a4.config['profiles'])}

        # RL-4: Default не создаётся и не удаляет default.json
        check('RL-4: new_profile("Default") отклонён', False, a4.new_profile('Default')['ok'])
        check('RL-4: delete_profile("Default") отклонён', False, a4.delete_profile('Default')['ok'])
        check('RL-4: default.json цел на диске', True, (pdir4 / 'default.json').is_file())

        # RL-4 + RL-19: import_profile("test..foo.json") санитизирует ".." и проходит _validate_profile_name
        imp_src = r4 / 'test..foo.json'
        imp_src.write_text(json.dumps({'name': 'default', 'enabled': ['G/A']}), encoding='utf-8')
        class _ImpWin:
            def create_file_dialog(self, *a, **k):
                return [str(imp_src)]
        with patch.object(app, '_WINDOW', _ImpWin()):
            r_imp = a4.import_profile()
        check('RL-4: import_profile("test..foo.json") ok=True', True, r_imp['ok'])
        check('RL-4: импортированное имя проходит _validate_profile_name', (r_imp['name'], None),
              app._validate_profile_name(r_imp['name']))

        # RL-19: delete_profile при отказе unlink оставляет профиль в списке
        (pdir4 / 'Alpha.json').write_text(json.dumps({'name': 'Alpha', 'enabled': ['G/Old']}), encoding='utf-8')
        a4.config['profiles'].append('Alpha')
        _orig_unlink = Path.unlink
        def _deny_alpha_unlink(self_p, *a, **k):
            if self_p.name.lower() == 'alpha.json':
                raise PermissionError('read-only')
            return _orig_unlink(self_p, *a, **k)
        with patch.object(Path, 'unlink', _deny_alpha_unlink):
            r_del_ro = a4.delete_profile('Alpha')
        check('RL-19: отказ unlink в delete_profile возвращает ok=False', False, r_del_ro['ok'])
        check('RL-19: профиль Alpha остался в списке config[profiles]', True, 'Alpha' in a4.config['profiles'])

        # RL-7: _disk_names сбрасывается при switch_profile -> _installed_variant_key видит новый вариант
        check('RL-7: в GameA _installed_variant_key -> G/A', 'G/A', a4._installed_variant_key('G/A'))
        a4.switch_profile('Second')
        check('RL-7: после switch_profile _installed_variant_key -> G/A@Other', 'G/A@Other',
              a4._installed_variant_key('G/A'))
        a4.switch_profile('default')

        # RL-8: save_settings с несуществующим путём НЕ создаёт каталог на диске
        missing_game = r4 / 'NoSuchGame' / 'Sub'
        a4.save_settings(str(missing_game), 'r', None, 'redux')
        check('RL-8: save_settings НЕ создаёт отсутствующую папку игры', False, missing_game.exists())
        check('RL-8: _require_game сообщает о недоступности отсутствующей папки', True,
              a4._require_game() is not None)

        # RL-7: смена пути на пустую игру внутри профиля очищает base_files/addon_files/update_available
        a4.profile['base_files'] = {'camp': 'redux'}
        a4.profile['installed_base'] = 'redux_base'
        a4.profile['addon_files'] = {'redux/add': {'name': 'Add'}}
        a4.profile['mods'] = [{'type': 'desc', 'id': 'G/A', 'update_available': True, 'last_downloaded': '2026-01-01'}]
        a4.save_settings(str(g_empty), 'r', None, 'redux')
        check('RL-7: смена пути очистила base_files/installed_base/addon_files',
              (False, False, False),
              ('base_files' in a4.profile, 'installed_base' in a4.profile, 'addon_files' in a4.profile))
        check('RL-7: смена пути сбросила update_available и last_downloaded у пунктов',
              (False, None), (a4.profile['mods'][0]['update_available'], a4.profile['mods'][0]['last_downloaded']))

        # RL-5: частичный clear_mods (X.dat read-only) сохраняет снимок уцелевшего X.dat
        a4.save_settings(str(g_a), 'r', None, 'redux')
        core.save_install_snapshot(
            g_a / 'Mods', 'G/A', 'v1',
            {'Mods/G/A/X.dat': _r2_sha(b'ro-file'), 'Mods/G/A/Y.dat': _r2_sha(b'del-file')},
            snap_dir=snaps4,
        )
        core.save_disk_index(g_a / 'Mods', {'mods': {}}, snap_dir=snaps4)
        ro_x = g_a / 'Mods' / 'G' / 'A' / 'X.dat'
        os.chmod(ro_x, stat.S_IREAD)
        try:
            with patch.object(core, '_snap_dir', return_value=snaps4):
                r_clr_part = a4.clear_mods()
            check('RL-5: частичный clear_mods возвращает ok=False, partial=True, failed=1',
                  (False, True, 1), (r_clr_part['ok'], bool(r_clr_part.get('partial')), r_clr_part.get('failed')))
            check('RL-5: уцелевший X.dat остался на диске', True, ro_x.is_file())
            sn_after = core.load_install_snapshot(g_a / 'Mods', 'G/A', snap_dir=snaps4)
            check('RL-5: снимок сохранил запись для уцелевшего X.dat и убрал удалённый Y.dat',
                  ['Mods/G/A/X.dat'], list((sn_after or {}).get('files', {}).keys()))
        finally:
            os.chmod(ro_x, stat.S_IWRITE)

        # RL-5: отсутствующая папка Mods тоже очищает снимки и base_files профиля
        g_nomods = r4 / 'GameNoMods'
        g_nomods.mkdir()
        snaps_nm = r4 / 'snaps_nm'
        core.save_install_snapshot(g_nomods / 'Mods', 'G/Old', 'v1', {'Mods/G/Old/a.txt': 'a' * 64}, snap_dir=snaps_nm)
        a4.profile['game_path'] = str(g_nomods)
        a4.profile['base_files'] = {'camp': 'redux'}
        with patch.object(core, '_snap_dir', return_value=snaps_nm):
            r_clr_nm = a4.clear_mods()
        check('RL-5: clear_mods без папки Mods очистил снимок и base_files',
              (True, None, False),
              (r_clr_nm['ok'], core.load_install_snapshot(g_nomods / 'Mods', 'G/Old', snap_dir=snaps_nm),
               'base_files' in a4.profile))

# RL-9: устаревший фоновый прогрев источника A не перетирает кэш после смены источника на B
a_r9 = fresh_api('redux', [])
a_r9.config = {'repo': 'org/sourceA', 'forks': []}
a_r9.profile = {'name': 'default', 'game_path': 'C:/Game', 'mods': [], 'enabled': [], 'base': 'redux'}
a_r9.busy = False
a_r9._cancel = threading.Event()
a_r9._paused = threading.Event()
a_r9._warming_labels = False
a_r9._warm_labels_tries = 0
a_r9._pub_cache_all = None
a_r9._remote_gen = 0
a_r9._disk_index = {'mods': {'G/A': {'files': {}}}}
a_r9._events = []
a_r9._emit = lambda ev, pl=None: a_r9._events.append((ev, pl))
a_r9._packs_cache = {'redux/p': {'camp': 'redux', 'name': 'p', 'tier': 'mod'}}
a_r9._get_packs = lambda tok=None: {'redux/p': {'camp': 'redux', 'name': 'p', 'tier': 'mod'}}
a_r9._fork_unit_overlay = lambda c, u: (None, None)
ev9_entered = threading.Event()
ev9_release = threading.Event()
def _r9_load_man(repo, path, tok):
    if repo == 'org/sourceA' and path.endswith('code.manifest.json'):
        ev9_entered.set()
        ev9_release.wait(timeout=5)
        return {'Mods/G/A/f.txt': {'sha256': 'a' * 64}}
    if repo == 'org/sourceB' and path.endswith('code.manifest.json'):
        return {'Mods/G/A/f.txt': {'sha256': 'b' * 64}}
    return {}
with patch.object(core, '_load_manifest', side_effect=_r9_load_man):
    a_r9._warm_variant_labels()
    check('RL-9: фоновый прогрев A дошёл до чтения описи', True, ev9_entered.wait(timeout=5))
    a_r9.config['repo'] = 'org/sourceB'
    a_r9._invalidate_remote_cache()
    ev9_release.set()
    time.sleep(0.15)
    check('RL-9: устаревший ответ A не заполнил _pub_cache_all', None, a_r9._pub_cache_all)
    maps_b = dict(a_r9._all_unit_maps())
    check('RL-9: после сброса _all_unit_maps вернул SHA источника B', 'b' * 64,
          maps_b.get('redux/p', {}).get('G/A/f.txt'))

# RL-10: временный сбой описи форка не кэшируется как {} и помечает проверку частичной
with TemporaryDirectory() as r10_tmp:
    r10_root = Path(r10_tmp) / 'Game'
    (r10_root / 'Mods' / 'G' / 'A').mkdir(parents=True)
    mi10 = b'Name=A\n'
    sh_old10, sh_new10 = _r2_sha(mi10), _r2_sha(b'fork-fix')
    (r10_root / 'Mods' / 'G' / 'A' / 'ModuleInfo.txt').write_bytes(mi10)
    a10 = fresh_api('redux', [])
    a10.config = {'repo': 'main/repo', 'forks': [{'repo': 'fork/repo', 'token': ''}], 'profiles': ['default']}
    a10.profile = {'name': 'default', 'game_path': str(r10_root), 'mods': [], 'enabled': [], 'base': 'redux'}
    a10.busy = False
    a10._cancel = threading.Event()
    a10._paused = threading.Event()
    a10._pub_cache_all = None
    a10._pub_cache = {}
    a10._pub_mtimes_all = {}
    a10._idx_by_repo = {}
    a10._cat_by_repo = {}
    a10._fork_man_cache = {}
    a10._fix_files_cache = {}
    a10._unit_man_cache = {}
    a10._disk_index = None
    a10._failed_units = set()
    a10._fixparent = {}
    a10._remote_gen = 0
    a10._pub_cache_all_incomplete = False
    a10._events = []
    a10._emit = lambda ev, pl=None: a10._events.append((ev, pl))
    a10._save_profile = lambda: None
    a10._packs_cache = {'redux/p': {'camp': 'redux', 'name': 'p', 'tier': 'mod'}}
    a10._get_packs = lambda tok=None: a10._packs_cache
    a10._catalog_cache = {'G/A': {'name': 'A', 'default_source': 'redux/p', 'variants': [{'source': 'redux/p'}]}}
    f10_fail = {'fail': True, 'calls': 0}
    def _r10_man(repo, path, tok):
        if repo == 'fork/repo' and path.endswith('code.manifest.json'):
            f10_fail['calls'] += 1
            if f10_fail['fail']:
                raise OSError('fork timeout')
            return {'Mods/G/A/ModuleInfo.txt': {'sha256': sh_new10}}
        if repo == 'main/repo' and path.endswith('code.manifest.json'):
            return {'Mods/G/A/ModuleInfo.txt': {'sha256': sh_old10}}
        return {}
    with patch.object(core, '_load_manifest', side_effect=_r10_man), \
         patch.object(core, 'load_chunk_index', return_value={'blobs': {sh_old10: {'chunk': 'c'}, sh_new10: {'chunk': 'c'}}, 'chunks': {}}), \
         patch.object(core, '_snap_dir', return_value=Path(r10_tmp) / 'sn'):
        a10._check_updates_worker()
        e10_1 = [pl for ev, pl in a10._events if ev == 'op_end'][-1]
        check('RL-10: при сбое описи форка первая проверка частичная (error=True)', True, e10_1.get('error'))
        f10_fail['fail'] = False
        a10._events.clear()
        a10._check_updates_worker()
        e10_2 = [pl for ev, pl in a10._events if ev == 'op_end'][-1]
        check('RL-10: вторая проверка без сброса кэша повторила запрос к форку и нашла обновление',
              (2, True, False), (f10_fail['calls'], 'G/A' in a10._updates, bool(e10_2.get('error'))))

# RL-11 (app): _mark_base_installed не вызывается до успеха reconstruct_camp
a11 = fresh_api('redux', [])
a11.profile = {'name': 'default', 'game_path': 'C:/Game', 'mods': [], 'enabled': []}
a11._packs_cache = {'redux/base': {'camp': 'redux', 'name': 'base', 'tier': 'base', 'load_order': 1}}
a11._get_packs = lambda tok=None: a11._packs_cache
a11._fork_unit_overlay = lambda c, u: (None, None)
a11._download_dir = lambda: Path(tempfile.gettempdir())
a11._cancel = threading.Event()
a11._paused = threading.Event()
with patch.object(core, 'reconstruct_camp', side_effect=OSError('write fail')):
    _r11_err = False
    try:
        a11._install_one({'type': 'camp', 'repo': 'r/r', 'camp': 'redux', 'part': app.PART_BASE},
                         Path(tempfile.gettempdir()), '')
    except OSError:
        _r11_err = True
check('RL-11: при OSError в reconstruct_camp installed_base и base_files не записаны',
      (True, False, False), (_r11_err, 'installed_base' in a11.profile, 'base_files' in a11.profile))

# RL-12: отказ финального _save_profile в _install_worker / _install_set_worker -> РОВНО 1 op_end Ошибка
for _lbl12, _is_set in (('install', False), ('install_set', True)):
    a12 = _mk_inst_api([{'type': 'unit', 'name': 'U1'}])
    a12._install_one = lambda *a, **k: {'ok': True}
    _save_cnt12 = {'n': 0}
    def _save_fail_2nd():
        _save_cnt12['n'] += 1
        if _save_cnt12['n'] >= 2:
            raise PermissionError('default.json locked')
    a12._save_profile = _save_fail_2nd
    if _is_set:
        a12._install_set_worker({'repo': 'r', 'tok': '', 'plan': None, 'bulk': list(a12.profile['mods'])})
    else:
        a12._install_worker([0])
    ends12 = [pl for ev, pl in a12._events if ev == 'op_end']
    check(f'RL-12 ({_lbl12}): ровно 1 op_end со статусом Ошибка, без 3-й попытки сохранения',
          ([('Ошибка', True)], 2, False),
          ([(e['status'], bool(e.get('error'))) for e in ends12], _save_cnt12['n'], a12.busy))

# RL-13: отказ _save_profile в _apply_merge_worker не добавляет мод в _merge_applied и откатывает память
a13 = fresh_api('redux', [])
a13.profile['mods'] = [{'type': 'desc', 'id': 'G/M1', 'installed_version': 'v1', 'update_available': True}]
a13.config = {}
a13.busy = True
a13._cancel = threading.Event()
a13._paused = threading.Event()
a13._merge_queue, a13._merge_failed, a13._merge_cancelled = [], [], False
a13._merge_applied, a13._merge_total = {}, 1
a13._updates = {'G/M1': {'camp': 'redux', 'n': 1}}
a13._events = []
a13._emit = lambda ev, pl=None: a13._events.append((ev, pl))
a13._save_profile = lambda: (_ for _ in ()).throw(PermissionError('locked'))
a13._mods_dir = lambda: Path(tempfile.gettempdir()) / 'sr_r13'
a13._download_dir = lambda: Path(tempfile.gettempdir())
pm13 = {'desc': {'id': 'G/M1'}, 'plan': {'id': 'G/M1', 'version_new': 'v2', 'summary': {'update': 1}},
        'index': {}, 'target': ('profile', 0)}
with patch.object(core, 'apply_update_plan', return_value={'written': 1, 'skipped': 0}):
    a13._apply_merge_worker(pm13, {})
check('RL-13: при отказе _save_profile _merge_applied пуст, _updates сохранил мод, поля откатаны',
      ({}, True, 'v1', True, False),
      (a13._merge_applied, 'G/M1' in a13._updates, a13.profile['mods'][0]['installed_version'],
       a13.profile['mods'][0]['update_available'], a13.busy))

# RL-14: 500 синхронных пропусков в start_merge без RecursionError + исключение до try в _apply_merge_worker
with TemporaryDirectory() as r14_tmp:
    a14 = fresh_api('redux', [])
    a14.config = {}
    a14.profile = {'name': 'default', 'game_path': r14_tmp, 'mods': [], 'enabled': []}
    a14.busy = False
    a14._cancel = threading.Event()
    a14._paused = threading.Event()
    a14._events = []
    ev14_done = threading.Event()
    def _emit14(ev, pl=None):
        a14._events.append((ev, pl))
        if ev == 'op_end':
            ev14_done.set()
    a14._emit = _emit14
    a14._resolve_disk_update = lambda mid: None
    r14 = a14.start_merge([f'd:G/M{i}' for i in range(500)])
    check('RL-14: start_merge(500) принят и завершён без RecursionError',
          (True, True, False, 0),
          (r14['ok'], ev14_done.wait(timeout=10), a14.busy, len(a14._merge_queue)))
    ends14 = [pl for ev, pl in a14._events if ev == 'op_end']
    check('RL-14: после 500 пропусков 1 op_end Ошибка', [('Ошибка', True)],
          [(e['status'], bool(e.get('error'))) for e in ends14])
    # Исключение в _mods_dir() в самом начале _apply_merge_worker не оставляет busy=True
    a14b = fresh_api('redux', [])
    a14b.busy = True
    a14b._cancel = threading.Event()
    a14b._paused = threading.Event()
    a14b._merge_queue, a14b._merge_failed, a14b._merge_cancelled = [], [], False
    a14b._events = []
    a14b._emit = lambda ev, pl=None: a14b._events.append((ev, pl))
    a14b._mods_dir = lambda: (_ for _ in ()).throw(RuntimeError('boom before apply'))
    a14b._apply_merge_worker({}, {})
    check('RL-14: исключение до apply_update_plan сбрасывает busy и шлёт op_end',
          (False, 1), (a14b.busy, len([pl for ev, pl in a14b._events if ev == 'op_end'])))

# RL-15: два одновременных вызова install синхронизированных на выходе из _require_game -> принят ровно 1
with TemporaryDirectory() as r15_tmp:
    a15 = fresh_api('redux', [{'type': 'unit', 'name': 'U1'}])
    a15.config = {}
    a15.profile = {'name': 'default', 'game_path': r15_tmp, 'mods': [{'type': 'unit', 'name': 'U1'}], 'enabled': []}
    a15.busy = False
    a15._cancel = threading.Event()
    a15._paused = threading.Event()
    a15._events = []
    a15._emit = lambda ev, pl=None: a15._events.append((ev, pl))
    bar15 = threading.Barrier(2)
    orig_req15 = app.Api._require_game.__get__(a15, app.Api)
    def _sync_req15():
        res = orig_req15()
        bar15.wait(timeout=5)
        return res
    a15._require_game = _sync_req15
    rel15 = threading.Event()
    a15._install_worker = lambda idx: rel15.wait(timeout=5)
    out15 = []
    t15 = [threading.Thread(target=lambda: out15.append(a15.install([0]))) for _ in range(2)]
    for t in t15: t.start()
    for t in t15: t.join(timeout=5)
    rel15.set()
    check('RL-15: из двух одновременных install принят ровно 1 и отправлен 1 op_begin',
          (1, 1),
          (sum(1 for r in out15 if r.get('ok')), len([e for e, _ in a15._events if e == 'op_begin'])))

# RL-16: ошибка записи launcher_config.json откатывает уже сохранённый профиль и память
with TemporaryDirectory() as r16_tmp:
    r16 = Path(r16_tmp)
    pdir16 = r16 / 'profiles'
    pdir16.mkdir()
    cfile16 = r16 / 'launcher_config.json'
    g_old16, g_new16 = r16 / 'OldGame', r16 / 'NewGame'
    g_old16.mkdir(); g_new16.mkdir()
    with patch.object(app, 'PROFILES_DIR', pdir16), patch.object(app, 'CONFIG_FILE', cfile16):
        a16 = fresh_api('redux', [])
        a16.busy = False
        a16.current_profile = 'default'
        a16.config = {'profiles': ['default'], 'last_profile': 'default', 'repo': 'old/repo',
                      'forks': [{'repo': 'old/fork', 'token': 'tok'}]}
        a16.profile = {'name': 'default', 'game_path': str(g_old16), 'mods': [], 'enabled': [], 'base': 'redux'}
        a16._save_profile = app.Api._save_profile.__get__(a16, app.Api)
        a16._save_config = app.Api._save_config.__get__(a16, app.Api)
        a16._save_profile()
        _orig_replace16 = os.replace
        def _deny_cfg_replace(src, dst):
            if Path(dst).name == 'launcher_config.json':
                raise PermissionError('config locked')
            return _orig_replace16(src, dst)
        with patch.object(os, 'replace', side_effect=_deny_cfg_replace):
            res16 = a16.save_settings(str(g_new16), 'new/repo', None, 'universe',
                                      forks=[{'repo': 'f1', 'token': ''}, {'repo': 'f2', 'token': ''}])
        disk_prof16 = json.loads((pdir16 / 'default.json').read_text(encoding='utf-8'))
        disk_cfg16 = json.loads(cfile16.read_text(encoding='utf-8'))
        check('RL-16: ошибка записи конфига возвращает ok=False', False, res16.get('ok'))
        check('RL-16: профиль на диске откачен к прежнему пути', str(g_old16), disk_prof16['game_path'])
        check('RL-16: конфиг на диске и в памяти сохранили прежние repo и forks',
              ('old/repo', ['old/fork'], str(g_old16), 'old/repo', ['old/fork']),
              (disk_cfg16['repo'], [f['repo'] for f in disk_cfg16['forks']],
               a16.profile['game_path'], a16.config['repo'], [f['repo'] for f in a16.config['forks']]))

# RL-23: profile_to_modcfg не сообщает missing для мода с другим регистром на диске
with TemporaryDirectory() as r23_tmp:
    r23_root = Path(r23_tmp) / 'Game'
    (r23_root / 'Mods' / 'G' / 'A').mkdir(parents=True)
    (r23_root / 'Mods' / 'G' / 'A' / 'ModuleInfo.txt').write_text('Name=A\nPriority=10\n', encoding='utf-8')
    a23 = fresh_api('redux', [])
    a23.profile = {'name': 'default', 'game_path': str(r23_root), 'mods': [], 'enabled': ['g/a']}
    r23 = a23.profile_to_modcfg()
    check('RL-23: profile_to_modcfg не помечает g/a как missing при G/A на диске',
          (True, []), (r23['ok'], r23['missing']))

# RL-25: switch_profile при busy=True возвращает явный отказ (ok=False, busy=True)
a25 = fresh_api('redux', [])
a25.busy = True
a25.current_profile = 'old'
a25.config = {'profiles': ['old', 'next'], 'last_profile': 'old'}
a25.get_state = lambda: {'current_profile': a25.current_profile, 'profiles': ['old', 'next']}
r25 = a25.switch_profile('next')
check('RL-25: switch_profile при busy=True возвращает ok=False, busy=True и прежний профиль',
      (False, True, 'old'), (r25.get('ok'), r25.get('busy'), r25.get('current_profile')))

# ═══ Контрольные тесты раунда 2 (R2-1 .. R2-5) ═══
# R2-1: сбой state/packs.json при пустом кэше не кэширует {} и прерывает strict-путь
a_r21 = fresh_api('redux', [])
a_r21._packs_cache = None
a_r21._remote_gen = 1
a_r21._repo = lambda: 'owner/repo'
a_r21._token = lambda: None
with patch.object(core, '_fetch_json', side_effect=RuntimeError('packs timeout')):
    try:
        a_r21._get_packs_strict(None)
        r21_raised = False
    except RuntimeError:
        r21_raised = True
    r21_soft = a_r21._get_packs(None)
check('R2-1: _get_packs_strict пробрасывает сбой и не кэширует отказ в _packs_cache',
      (True, None, {}), (r21_raised, a_r21._packs_cache, r21_soft))

# R2-2: _install_one(desc) при сбое описи исправлений падает (strict=True) и не удаляет файлы
with TemporaryDirectory() as r22_tmp:
    a_r22 = fresh_api('redux', [])
    a_r22._packs_cache = {'redux/fix': {'camp': 'redux', 'name': 'fix', 'tier': 'fix', 'load_order': 20}}
    a_r22._overlay = lambda mid, src=None: ({'id': 'G/A', 'source': 'redux/main', 'files': {'code': {'Mods/G/A/ModuleInfo.txt': {'sha256': 'aa'}}, 'assets': {}}}, {})
    a_r22._camp_fix_layers = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('fix manifest timeout'))
    try:
        a_r22._install_one({'type': 'desc', 'id': 'G/A', 'source': 'redux/main'}, Path(r22_tmp), None)
        r22_raised = False
    except RuntimeError:
        r22_raised = True
    check('R2-2: _install_one(desc) прерывается при сбое описи исправлений', True, r22_raised)

# R2-3: опоздавший ответ load_packs прежнего поколения _remote_gen не перезаписывает _packs_cache
a_r23 = fresh_api('redux', [])
a_r23._packs_cache = None
a_r23._fixparent = {}
a_r23._remote_gen = 1
a_r23._repo = lambda: 'owner/repoA'
def _stale_packs(ref, repo=None, token=None, strict=False):
    a_r23._remote_gen = 2
    return {'redux/main': {'camp': 'redux', 'name': 'main', 'tier': 'mod', 'fix_parent': 'base'}}
with patch.object(core, 'load_packs', side_effect=_stale_packs):
    a_r23._get_packs(None)
check('R2-3: опоздавший ответ packs.json не попадает в _packs_cache и _fixparent нового поколения',
      (None, {}), (a_r23._packs_cache, a_r23._fixparent))

# R2-4: resolve_set отделяет missing_requested и _install_set_worker даёт Ошибка при отсутствующем моде
plan_r24 = core.resolve_set([{'id': 'G/Gone'}], {}, 'owner/repo')
check('R2-4: resolve_set возвращает missing_requested для отсутствующего выбранного мода',
      ['G/Gone'], plan_r24.get('missing_requested'))
with TemporaryDirectory() as r24_tmp:
    a_r24 = fresh_api('redux', [{'type': 'desc', 'id': 'G/Gone'}])
    a_r24.busy = True
    a_r24._cancel = threading.Event()
    a_r24._paused = threading.Event()
    a_r24._events = []
    a_r24._emit = lambda ev, pl=None: a_r24._events.append((ev, pl))
    a_r24.profile = {'name': 'default', 'game_path': r24_tmp, 'mods': [{'type': 'desc', 'id': 'G/Gone'}], 'enabled': []}
    a_r24._ensure_mods_dir = lambda: Path(r24_tmp) / 'Mods'
    a_r24._install_set_worker({'plan': plan_r24, 'bulk': [], 'repo': 'owner/repo', 'tok': None})
    r24_end = [pl for ev, pl in a_r24._events if ev == 'op_end']
    check('R2-4: _install_set_worker при единственном missing_requested даёт Ошибка и оставляет очередь',
          ('Ошибка', True, 1),
          (r24_end[-1]['status'], r24_end[-1].get('error'), len(a_r24.profile['mods'])))

# R2-5: clear_mods при PermissionError на чтении снимка сохраняет снимок и регистрирует failed_snapshots
with TemporaryDirectory() as r25_tmp:
    r25_root = Path(r25_tmp) / 'Game'
    r25_mods = r25_root / 'Mods'
    (r25_mods / 'G' / 'A').mkdir(parents=True)
    locked_f = r25_mods / 'G' / 'A' / 'X.dat'
    locked_f.write_bytes(b'data')
    sdir25 = core._snap_dir(r25_mods)
    sdir25.mkdir(parents=True, exist_ok=True)
    snap25 = sdir25 / 'G__A.json'
    snap25.write_text(json.dumps({'id': 'G/A', 'files': {'Mods/G/A/X.dat': 'aa'}}), encoding='utf-8')
    a_r25 = fresh_api('redux', [])
    a_r25.busy = False
    a_r25.profile = {'name': 'default', 'game_path': str(r25_root), 'mods': [], 'enabled': []}
    _orig_unlink25 = Path.unlink
    _orig_read25 = Path.read_text
    def _deny_x_unlink(self, *a, **kw):
        if self.name == 'X.dat':
            raise PermissionError('file locked')
        return _orig_unlink25(self, *a, **kw)
    def _deny_snap_read(self, *a, **kw):
        if self.name == 'G__A.json':
            raise PermissionError('snap locked')
        return _orig_read25(self, *a, **kw)
    with patch.object(Path, 'unlink', _deny_x_unlink), patch.object(Path, 'read_text', _deny_snap_read):
        res25 = a_r25.clear_mods()
    check('R2-5: clear_mods при PermissionError на чтении снимка сохраняет файл снимка и пишет failed_snapshots',
          (True, ['G__A.json']), (snap25.exists(), res25.get('failed_snapshots')))

def test_close_while_paused():
    api = fresh_api()
    entered = threading.Event()
    finished = threading.Event()
    with TemporaryDirectory() as base, patch.dict(app.os.environ, LOCALAPPDATA=base):
        tmp = api._download_dir()
        def fetch(chunk, path, cancel, *args):
            api._paused.set()
            entered.set()
            app.core._check_cancel(cancel)
        def worker():
            try:
                app.core._parallel_fetch_extract({str(i): {} for i in range(12)}, tmp, tmp,
                    fetch, print, should_cancel=api.should_cancel, workers=1)
            except app.core.OperationCancelled:
                finished.set()
        api._start_worker(worker)
        check('close: active download', True, entered.wait(3))
        api._on_closing()
        api._finish_close()
        check('close: unpaused and cancelled', (False, True), (api.is_paused(), api.should_cancel()))
        check('close: workers stopped', (True, False, False),
              (finished.is_set(), any(t.is_alive() for t in api._workers), tmp.exists()))
        api._start_worker(lambda: finished.clear())
        check('close: no new worker', True, finished.is_set())


test_close_while_paused()


def test_close_with_pending_gui_callback():
    api = fresh_api()
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    window = types.SimpleNamespace(destroy=closed.set)

    def pending_callback():
        entered.set()
        release.wait(5)

    api._start_worker(pending_callback)
    check('close: pending GUI callback', True, entered.wait(3))
    try:
        check('close: keep event loop running', False, api._on_closing(window))
        check('close: repeated request', False, api._on_closing(window))
        check('close: wait for callback', False, closed.is_set())
    finally:
        release.set()
    check('close: close after callback', True, closed.wait(3))
    check('close: allow final close', None, api._on_closing(window))
    api._finish_close()


test_close_with_pending_gui_callback()


def test_close_during_warmup():
    api = fresh_api()
    api._pub_cache_all = None
    api._warming_labels = False
    api._warm_labels_tries = 0
    api._game_root = lambda: 'game'
    api._disk_index = {'mods': {'G/A': {}}}
    api._all_unit_maps = lambda: setattr(api, '_pub_cache_all', [])
    del api._emit
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    def evaluate(script):
        entered.set()
        release.wait(5)
    window = types.SimpleNamespace(destroy=closed.set, evaluate_js=evaluate)
    with patch.object(app, '_WINDOW', window), patch.object(app, '_CLOSE_GRACE_SECONDS', 0.02):
        try:
            api._warm_variant_labels()
            check('warmup: JS entered', True, entered.wait(2))
            check('warmup: managed', 1, len(api._workers))
            check('warmup: defer closing', False, api._on_closing(window))
            check('warmup: keep GUI for JS past grace period', False, closed.wait(0.1))
        finally:
            release.set()
        check('warmup: closed after JS', True, closed.wait(2))
        api._finish_close()


def test_close_during_network_wait():
    api = fresh_api()
    release, closed = threading.Event(), threading.Event()
    window = types.SimpleNamespace(destroy=closed.set)
    with patch.object(app, '_CLOSE_GRACE_SECONDS', 0.02):
        api._start_worker(release.wait, (5,))
        try:
            check('network: close requested', False, api._on_closing(window))
            check('network: bounded window wait', True, closed.wait(1))
            check('network: destroy allowed during cleanup', None, api._on_closing(window))
        finally:
            release.set()
        api._finish_close()


test_close_during_warmup()
test_close_during_network_wait()

print(f'\n===== ИТОГ: PASS={len(PASS)}  FAIL={len(FAIL)} =====')
if FAIL:
    print('ПРОВАЛЫ:', FAIL); sys.exit(1)
