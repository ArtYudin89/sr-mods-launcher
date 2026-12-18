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
app.core.list_unit_mods = lambda repo, camp, unit, tok: ['_base', 'Cat/ModA']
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
core.list_unit_mods = lambda repo, camp, unit, tok: [app.BASE_MOD, 'Solar/SolMapZoom']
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

print(f'\n===== ИТОГ: PASS={len(PASS)}  FAIL={len(FAIL)} =====')
if FAIL:
    print('ПРОВАЛЫ:', FAIL); sys.exit(1)
