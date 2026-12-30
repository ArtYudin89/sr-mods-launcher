#!/usr/bin/env python3
"""SR Mods Launcher — новый интерфейс (pywebview).

Тонкая обёртка: весь движок остаётся в launcher_core (сеть/HF/манифесты/merge/
роутинг). Здесь — мост между HTML-фронтом (web/) и ядром: класс Api, методы
которого вызываются из JavaScript, плюс перенесённая из старого GUI «склейка»
(конфиг, профили, пути, сборка дерева, установка, ModCFG).

Запуск:  python webui/app.py
Старый tkinter-лаунчер (launcher.py) остаётся рабочим до полной готовности нового.
"""
import copy
import json
import os
import re
import subprocess
import sys
import threading
import time
import tempfile
from datetime import datetime
from pathlib import Path

import psutil
import requests
import webview

# Пути: в dev — относительно репозитория; в frozen (.exe) — ресурсы из бандла
# (_MEIPASS), а конфиг/профили/Mods-фолбэк рядом с .exe (туда можно писать).
FROZEN = getattr(sys, 'frozen', False)
if FROZEN:
    BUNDLE = Path(getattr(sys, '_MEIPASS', Path(sys.executable).parent))
    ROOT = Path(sys.executable).resolve().parent          # рядом с exe (запись)
else:
    BUNDLE = Path(__file__).resolve().parent
    ROOT = Path(__file__).resolve().parent.parent         # корень репозитория
    sys.path.insert(0, str(ROOT))                         # чтобы найти launcher_core
import launcher_core as core  # noqa: E402
import universe_mercs  # noqa: E402

WEB_DIR = BUNDLE / 'web'


def _user_documents():
    """Реальная папка «Документы» пользователя (учитывает локализацию и перенос в
    OneDrive — так же, как их видит сама игра). Фолбэк — ~/Documents."""
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r'Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders') as k:
            val, _ = winreg.QueryValueEx(k, 'Personal')
            p = Path(os.path.expandvars(val))
            if str(p):
                return p
    except Exception:
        pass
    return Path(os.path.expanduser('~')) / 'Documents'


# Данные лаунчера (конфиг, профили) — в Документы\SpaceRangersHD\Launcher, рядом с
# сейвами/логами игры (а не возле .exe, который может лежать в Program Files без прав
# на запись). DATA_DIR создаётся; при первом запуске переносим старые файлы из папки exe.
DATA_DIR = _user_documents() / 'SpaceRangersHD' / 'Launcher'
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    DATA_DIR = ROOT                                   # крайний фолбэк — рядом с exe
CONFIG_FILE = DATA_DIR / 'launcher_config.json'
PROFILES_DIR = DATA_DIR / 'profiles'


def _migrate_legacy_data():
    """Один раз перенести старые launcher_config.json/profiles из папки рядом с exe
    (ROOT) в новый DATA_DIR, если в новом месте их ещё нет."""
    if DATA_DIR == ROOT:
        return
    try:
        import shutil
        old_cfg = ROOT / 'launcher_config.json'
        if old_cfg.exists() and not CONFIG_FILE.exists():
            shutil.copy2(old_cfg, CONFIG_FILE)
        old_prof = ROOT / 'profiles'
        if old_prof.is_dir() and not PROFILES_DIR.exists():
            shutil.copytree(old_prof, PROFILES_DIR)
    except Exception as e:
        print('migrate legacy data error:', e)


_migrate_legacy_data()

# Встроенный токен/репо для «тестовых» сборок RWT (release with tests). Файл
# embedded_secrets.py НЕ коммитится (.gitignore) и кладётся только при RWT-сборке
# для тестеров; если его нет/пуст — обычная сборка (токен вводится вручную).
try:
    import embedded_secrets as _sec  # type: ignore
    EMBEDDED_TOKEN = (getattr(_sec, 'GITHUB_TOKEN', '') or '').strip()
    EMBEDDED_REPO = (getattr(_sec, 'REPO', '') or '').strip()
except Exception:
    EMBEDDED_TOKEN = EMBEDDED_REPO = ''
IS_RWT = bool(EMBEDDED_TOKEN)
LAUNCHER_REPO = 'ArtYudin89/sr-mods-launcher'
LAUNCHER_RELEASES = f'https://github.com/{LAUNCHER_REPO}/releases'

# Версия лаунчера. Проверка самообновления сравнивает её с state/launcher_release.json
# из репозитория ({version, url?, notes?}). url можно оставить пустым — тогда показ без
# ссылки на скачивание (просто «доступна новая версия»).
# ВНИМАНИЕ: при релизе выставить реальный следующий номер (текущий публичный > 0.13.1).
LAUNCHER_VERSION = '0.32.2'
RELEASE_REF = 'state/launcher_release.json'
# Use the published archive and digest together. The archive includes native game files.
XENOMODS_VERSION = '1.1.0'
XENOMODS_RELEASE_URL = ('https://github.com/Xenomorphchyma/XenoMods/releases/download/'
                       f'v{XENOMODS_VERSION}/XenoMods-{XENOMODS_VERSION}.zip')
XENOMODS_SHA256 = '3785eb433c4776fe477ba79219b10b29081f0a186ea61636d274504834dfd0fb'
# Ссылка на полную справку в репозитории (ИНСТРУКЦИЯ-ПРОСТАЯ.md, имя в percent-encoding —
# кириллица в пути; так браузер откроет её без ручного кодирования).
HELP_URL = ('https://github.com/ArtYudin89/sr-mods-launcher/blob/master/'
            '%D0%98%D0%9D%D0%A1%D0%A2%D0%A0%D0%A3%D0%9A%D0%A6%D0%98%D0%AF-'
            '%D0%9F%D0%A0%D0%9E%D0%A1%D0%A2%D0%90%D0%AF.md')


def _ver_tuple(v):
    out = []
    for part in str(v or '').split('.'):
        num = ''.join(ch for ch in part if ch.isdigit())
        out.append(int(num) if num else 0)
    return tuple(out)

DEFAULT_CONFIG = {
    'last_profile': 'default', 'profiles': ['default'], 'github_token': '',
    'repo': EMBEDDED_REPO or 'ArtYudin89/sr-mods-aggregator',
    # Дополнительные репозитории-форки, накладываются ПОВЕРХ основного по приоритету
    # (первый = высший). Каждый: {'repo':'owner/name', 'token':''}. Форк не добавляет
    # новые моды (мод обязан быть в основном), а переопределяет/дополняет ФАЙЛЫ модов.
    'forks': [],
    # по умолчанию (при первом запуске) — группировка «По разделам» и имена «как в игре»;
    # сохранённый конфиг пользователя накладывается поверх и эти значения не трогает.
    'tree_mode': 'section', 'name_mode': 'module', 'theme': 'dark', 'log_verbose': False,
    # Обучающий тур по интерфейсу: показывается автоматически один раз (при первом
    # запуске), затем флаг ставится в True. Повторно вызывается из шапки/справки.
    'tutorial_done': False,
    # Левая панель (фильтры/отображение) свёрнута — запоминается между запусками.
    'rail_collapsed': False,
    # «Тихий режим» обновления (по умолчанию ВКЛ): бесконфликтный апдейт применяется
    # автоматически, без окна — только тост-итог; окно всплывает лишь когда есть
    # конфликты (нужно решение игрока). Редактор может выключить → окно-план всегда.
    'always_show_plan': False,
    # Пользовательские метаданные модов (глобально, по mid; переживают смену профиля):
    # {mid: {'hidden': bool, 'tags': [str], 'note': str}}. Скрытие убирает мод из списка
    # (пока не включён «показать скрытые»); теги — свои метки-фильтры; note — личная заметка.
    # frozen — «не обновлять этот мод»: детект обновлений его пропускает, массовое
    # обновление не трогает (игрок правил мод руками / доволен текущей версией).
    'mod_meta': {},
    'show_hidden': False,        # показывать ли скрытые моды в списке
    'freeze_hidden': False,      # считать скрытые моды замороженными (не обновлять)
    'desc_in_list': False,       # показывать полное описание прямо в строке (иначе только (i))
    # Доступность/адаптация под разные экраны (HD/FullHD): масштаб всего интерфейса
    # (проценты; применяется как CSS zoom) и уровень контраста текста/линий (проценты;
    # 100 = как в теме, выше — сильнее разница с фоном). Оба живут поверх тёмной/светлой темы.
    'ui_scale': 100,             # 80..160 — масштаб всего интерфейса (zoom)
    'text_scale': 100,           # 80..170 — размер только текста (множитель шрифтов)
    'contrast': 100,             # 100..150
}


# Фаза 4: подписи статусов плана обновления + опции решений конфликтов.
STATUS_LABELS = {
    'add': '➕ добавляется новый файл',
    'update': '⬆ заменяется новой версией',
    'automerge': '🔀 ваши правки сохранены (авто-слияние)',
    'player_only': '✋ ваш файл сохранён как есть',
    'unchanged': '· без изменений',
    'deleted_clean': '✓ больше не нужен новой версии',
    'conflict_text': '⚠ нужно решение (текст)',
    'conflict_binary': '⚠ нужно решение (файл)',
    'conflict_deleted': '⚠ мод удалил, у вас есть правки',
}
CONFLICT_OPTIONS = {
    'conflict_text': [('оставить мой', 'mine'), ('взять новый', 'theirs'),
                      ('сохранить оба (.srnew)', 'both')],
    'conflict_binary': [('оставить мой', 'mine'), ('взять новый', 'theirs'),
                        ('сохранить оба (.srnew)', 'both')],
    'conflict_deleted': [('оставить мой', 'keep'), ('удалить', 'delete')],
}
def _plF(n):
    """Русское склонение слова «файл» по числу: 1 файл, 2 файла, 5 файлов."""
    n = abs(int(n)); d100, d10 = n % 100, n % 10
    if 11 <= d100 <= 14:
        return 'файлов'
    return 'файл' if d10 == 1 else ('файла' if 2 <= d10 <= 4 else 'файлов')


ALL_CAMP = '★ вся сборка'
ALL_PACK = '★ весь пак'
CAMP_KEYS = ('universe', 'redux', 'original')     # известные сборки (порядок = дефолтный)
# Человеческие имена сборок (как в UI). Живут в core: их пишет и движок, когда
# рассказывает в журнале, сколько модов какой сборки уже установлено.
CAMP_TITLES = core.CAMP_TITLES
camp_title = core.camp_title


# Части сборки. Раньше был один пункт «вся сборка», который склеивал две разные
# операции — поставить движок и набрать моды, — и игрок не понимал, что именно едет.
# Теперь запись сборки несёт 'part': 'base' (base-пак + его фиксы: Rangers.exe, DATA,
# CFG) или 'mods' (все моды сборки). Записи БЕЗ 'part' — из профилей старых версий,
# трактуются как 'all' (прежнее поведение), чтобы не сломать сохранённые профили.
PART_BASE, PART_MODS, PART_ALL = 'base', 'mods', 'all'
PART_TITLES = {PART_BASE: 'Базовые файлы игры (движок + фиксы)',
               PART_MODS: 'Все моды сборки',
               PART_ALL: 'вся сборка'}

# Псевдо-мод пака: всё, что лежит ВНЕ папки Mods (core.mod_key даёт таким файлам ключ
# '_base') — Rangers.exe, DATA/, CFG/, matrix/, *.dll. Эти файлы приезжают только с
# base-паком/сборкой целиком; набранные поштучно моды их НЕ несут. В UI показываем
# человеческим именем, а не служебным ключом.
BASE_MOD = core.BASE_MOD
BASE_MOD_SHORT = 'Базовые файлы игры'             # короткий ярлык (строка дерева)
BASE_MOD_LABEL = 'Базовые файлы игры (Rangers.exe, DATA, CFG)'
# файлы игры пака по выбору (Solar: свой Rangers.exe и загрузчик) — поверх движка сборки
ADDON_FILES_LABEL = 'файлы игры пака (свой Rangers.exe и др.)'
ADDON_FILES_TITLE = 'Файлы игры пака (свой Rangers.exe и др.)'
ADDON_FILES_DESC = ('Файлы, которые пак кладёт в папку игры рядом с Rangers.exe (у Solar — '
                    'свой Rangers.exe, под который собраны его DLL, и загрузчик XenoNative). '
                    'Ложатся поверх движка сборки; без них моды пака не работают.')
BASE_MOD_DESC = ('Движок и общие файлы этой сборки — всё, что лежит вне папки Mods. '
                 'Нужны, если моды ставятся по отдельности, без полной сборки.')

# Базовые моды, поставляемые с игрой (инсталлятор кладёт их в Mods и сохраняет при
# переустановке через TempStorageFolder). При «Очистить Mods» их НЕ удаляем. Пути —
# относительно папки Mods, в нижнем регистре (сравнение без учёта регистра, posix).
BASE_GAME_KEEP = {
    'modcfg.txt',
    'tweaks/german', 'tweaks/spanish',
    'tweaks/leodomikshipsupdate15', 'tweaks/leodomikshipsupdate30',
    'tweaks/sr2loadingscreen', 'tweaks/sr2pqueststyle',
}


def _is_base_game_path(rel):
    """rel — путь относительно Mods (posix). True, если это базовый мод игры, его
    содержимое или родительская папка базового мода (напр. сам каталог Tweaks)."""
    rel = rel.replace('\\', '/').lower()
    for prot in BASE_GAME_KEEP:
        if rel == prot or rel.startswith(prot + '/'):
            return True                       # сам базовый мод или его файлы
        if prot.startswith(rel + '/'):
            return True                       # родительская папка (Tweaks) — не сносим
    return False

# Ссылку на нативное окно держим в МОДУЛЬНОЙ глобальной, НЕ как атрибут Api:
# pywebview сериализует js_api-объект, и .NET-окно в нём уводит в бесконечную
# рекурсию (...AccessibilityObject.Bounds.Empty.Empty...) → зависание во frozen.
_WINDOW = None
_CLOSE_GRACE_SECONDS = 3.0
_JS_CONDITION = threading.Condition()


def fmt_date(iso):
    if not iso:
        return ''
    try:
        return datetime.fromisoformat(iso).strftime('%d.%m.%Y %H:%M')
    except Exception:
        return iso


def load_json(path, default):
    try:
        if Path(path).exists():
            d = json.loads(Path(path).read_text(encoding='utf-8'))
            return {**default, **d} if isinstance(default, dict) else d
    except Exception as e:
        print('load error', path, e)
    return dict(default) if isinstance(default, dict) else default


_WIN_RESERVED_NAMES = {'con', 'prn', 'aux', 'nul'} | {
    f'{p}{n}' for p in ('com', 'lpt') for n in range(1, 10)
}


def _validate_profile_name(name):
    """Проверить имя профиля на пустоту и запрещённые символы пути Windows."""
    name = (name or '').strip()
    if not name:
        return None, 'Укажите имя профиля.'
    if ('..' in name or re.search(r'[\\/:*?"<>|\x00-\x1f]', name)
            or name.endswith('.') or name.split('.')[0].lower() in _WIN_RESERVED_NAMES):
        return None, 'Имя профиля содержит недопустимые символы.'
    return name, None


class Api:
    """Мост JS → Python. Каждый публичный метод доступен из window.pywebview.api."""

    def __init__(self):
        self.config = load_json(CONFIG_FILE, DEFAULT_CONFIG)
        # синхронизировать флаг подробного лога ядра с конфигом (по умолч. краткий);
        # без этого core.LOG_VERBOSE=True по умолчанию давал построчный лог при снятой галочке
        core.LOG_VERBOSE = bool(self.config.get('log_verbose', False))
        PROFILES_DIR.mkdir(exist_ok=True)
        self.current_profile = self.config.get('last_profile', 'default')
        self.profile = self._load_profile(self.current_profile)
        self.profile['mods'] = []          # очередь — сессионная (как в старом GUI)
        # рантайм-состояние
        self.busy = False
        self._op_lock = threading.Lock()
        self._game_launch_lock = threading.Lock()
        self._cancel = threading.Event()
        self._paused = threading.Event()   # ⏸ пауза операции (гейт в should_cancel)
        self._chunk_prog = {}              # chunk -> доля скачанного (плавная полоса)
        self._chunk_lock = threading.Lock()
        self._remote_gen = 0               # версия удалённого кэша (защита от устаревших фоновых ответов)
        self._catalog_cache = None
        self._packs_cache = None
        self._camps_idx = None             # (by_base, by_leaf) -> множества сборок мода
        self._cat_by_repo = {}             # repo -> catalog (кэш каталогов форков)
        self._idx_by_repo = {}             # repo -> chunk-index (кэш индексов форков)
        self._fork_man_cache = {}          # (repo,camp,unit,which) -> манифест форка
        self._fix_files_cache = {}         # source фикс-пака -> {relpath: meta}
        self._fork_date_cache = {}         # repo форка -> ISO-дата последнего коммита
        self._unit_man_cache = {}          # (camp,unit) -> (code_man, asset_man)
        self._pub_cache = {}               # camp -> {install_rel: sha} (опубликованные файлы)
        self._pub_cache_all = None         # [(source, {install_rel: sha})] по ВСЕМ сборкам
        self._pub_cache_all_incomplete = False
        self._failed_units = set()         # 'camp/unit', чьи описи/форки не загрузились в последнем проходе
        self._last_fork_overlay_failed = False
        self._pub_mtimes_all = {}          # source -> {install_rel: dev-дата} (те же карты)
        self._warming_labels = False       # идёт фоновый прогрев карт файлов для меток
        self._warm_labels_tries = 0        # попыток прогрева меток при запуске (ограничено)
        self._updates = {}                 # mid -> {changed, added} (найденные обновления)
        self._fixparent = {}
        self._sections = {}
        self._names = {}
        self._disk_names = {}
        self._descs = {}
        self._disk_index = None
        self._dl_bytes = 0
        self._dl_lock = threading.Lock()
        self._parts_done = self._parts_total = 0
        self._parts_anonymous_done = 0
        self._pack_ctx = ''
        try:
            self._disk_index = core.load_disk_index(self._mods_dir())
        except Exception:
            self._disk_index = None

    # ───────── инфраструктура ─────────
    def _emit(self, event, payload=None):
        """Отправить событие во фронт (window.__emit(event, data))."""
        if event == 'op_end':
            try:
                self._cleanup_downloads()
            except OSError:
                pass  # The temporary directory finalizer retries at process exit.
        with _JS_CONDITION:
            if not _WINDOW or getattr(self, '_closing', False):
                return
            self._pending_js = getattr(self, '_pending_js', 0) + 1
        try:
            _WINDOW.evaluate_js(
                f'window.__emit({json.dumps(event)}, {json.dumps(payload)})')
        except Exception:
            pass
        finally:
            with _JS_CONDITION:
                self._pending_js -= 1
                _JS_CONDITION.notify_all()

    def log(self, msg):
        self._emit('log', str(msg))

    def vlog(self, msg):
        """Технические подробности (пути, хеши, тексты ошибок, служебные термины).
        Отправляются во фронт ВСЕГДА, помеченными как verbose (v=True): фронт хранит
        их постоянно и лишь показывает/прячет по галочке «Подробный лог». Благодаря
        этому при включении галочки видны и ранее накопленные подробные записи, а не
        только новые."""
        self._emit('log', {'msg': str(msg), 'v': True})

    def _save_config(self):
        core._atomic_write_text(
            CONFIG_FILE, json.dumps(self.config, ensure_ascii=False, indent=2),
            encoding='utf-8')

    def _load_profile(self, name):
        p = PROFILES_DIR / f'{name}.json'
        default = {'name': name, 'game_path': '', 'mods': [], 'enabled': [],
                   'base': '', 'fork': '', 'created': datetime.now().isoformat()}
        return load_json(p, default)

    def _save_profile(self):
        self.profile['updated'] = datetime.now().isoformat()
        core._atomic_write_text(
            PROFILES_DIR / f'{self.profile["name"]}.json',
            json.dumps(self.profile, ensure_ascii=False, indent=2), encoding='utf-8')
        if self.profile['name'] not in self.config['profiles']:
            self.config['profiles'].append(self.profile['name'])
        self._save_config()

    def _token(self):
        return (self.config.get('github_token', '').strip()
                or os.environ.get('GH_TOKEN', '') or EMBEDDED_TOKEN)

    def _repo(self):
        return (self.config.get('repo', '').strip() or EMBEDDED_REPO
                or 'ArtYudin89/sr-mods-aggregator')

    # ───────── форки (дополнительные репозитории) ─────────
    def _forks(self):
        """Список форков из конфига: [{'repo','token'}], в порядке приоритета."""
        out = []
        for f in self.config.get('forks', []) or []:
            repo = (f.get('repo') or '').strip()
            if repo:
                out.append({'repo': repo, 'token': (f.get('token') or '').strip() or None})
        return out

    def _sources(self):
        """Источники в порядке приоритета (ВЫСШИЙ первым): форки + основной последним.
        Основной задаёт, какие моды вообще существуют; форки переопределяют файлы."""
        return self._forks() + [{'repo': self._repo(), 'token': self._token()}]

    def _lock(self):
        """Общая блокировка для резервирования операций и переключения профиля/настроек."""
        lk = self.__dict__.get('_op_lock')
        if lk is None:
            lk = self.__dict__['_op_lock'] = threading.Lock()
        return lk

    def _catalog_for(self, repo, token):
        """Каталог конкретного репо (с кэшем). Для основного — общий self._catalog_cache."""
        self._last_catalog_error = None
        gen = getattr(self, '_remote_gen', 0)
        if repo == self._repo():
            if self._catalog_cache is None:
                data = core.load_catalog('descriptors/catalog.json', repo, token) or {}
                if getattr(self, '_remote_gen', 0) == gen:
                    self._catalog_cache = data
                return data
            return self._catalog_cache
        cache = self.__dict__.setdefault('_cat_by_repo', {})
        if repo not in cache:
            try:
                data = core.load_catalog('descriptors/catalog.json', repo, token) or {}
            except core.OperationCancelled:
                raise
            except Exception as e:
                self._last_catalog_error = e
                self.log(f'⚠ репозиторий исправлений {repo}: каталог не загрузился ({e})')
                return {}
            if getattr(self, '_remote_gen', 0) == gen:
                cache[repo] = data
            return data
        return cache[repo]

    def _index_for(self, repo, token, desc=None):
        """chunk-index конкретного репо (с кэшем)."""
        gen = getattr(self, '_remote_gen', 0)
        cache = self.__dict__.setdefault('_idx_by_repo', {})
        if repo not in cache:
            data = core.load_chunk_index(desc=desc, repo=repo, token=token)
            if getattr(self, '_remote_gen', 0) == gen:
                cache[repo] = data
            return data
        return cache[repo]

    def _overlay(self, mod_id, source=None):
        """Эффективный дескриптор мода с наложением форков + объединённый индекс.
        Мод обязан быть в ОСНОВНОМ каталоге (форк не добавляет новые моды) — иначе
        (None, None). Без форков эквивалентно обычной установке по дескриптору."""
        sources = self._sources()
        main = sources[-1]
        main_cat = self._catalog_for(main['repo'], main['token'])
        if mod_id not in main_cat:
            return None, None              # нет в основном -> не ставим
        descs, indexes = [], []
        main_loaded = False
        for src in sources:
            repo, tok = src['repo'], src['token']
            cat = main_cat if src is main else self._catalog_for(repo, tok)
            if mod_id not in cat:
                continue                   # этот репо не содержит мод -> пропустить
            sel = {'id': mod_id}
            if src is main and source:
                sel['source'] = source
            try:
                d = core.descriptor_for(sel, cat, repo, tok)
            except Exception as e:
                self.log(f'⚠ {repo}: описание мода {mod_id} не загрузилось ({e})')
                d = None
            if not d:
                continue
            if src is main:
                main_loaded = True
            descs.append(d)
            try:
                indexes.append(self._index_for(repo, tok, desc=d))
            except Exception as e:
                self.log(f'⚠ {repo}: список файлов на сервере раздачи не загрузился ({e})')
        if not descs or not main_loaded:
            if descs and not main_loaded:
                self.log(f'⚠ Исправление {mod_id} пропущено: нет описания исходного пака.')
            return None, None
        return core.merge_descriptors(descs, log=self.log), core.merge_chunk_indexes(indexes)

    def _overlay_plan(self, plan):
        """Наложить форки на каждый мод плана набора (resolve_set). Мутирует
        plan['mods'] эффективными дескрипторами, возвращает объединённый chunk-index.
        Если форков нет — None (вызывающий грузит индекс как раньше)."""
        if not self._forks():
            return None
        indexes = []
        for mid, d in list(plan['mods'].items()):
            odesc, oidx = self._overlay(mid, d.get('source'))
            if odesc:
                plan['mods'][mid] = odesc
                if oidx:
                    indexes.append(oidx)
        return core.merge_chunk_indexes(indexes) if indexes else None

    def _overlay_theirs(self, desc, source, allow=True, strict=False):
        """Для merge: наложить форки НА ПЕРЕДАННЫЙ desc (не перерезолвя основной
        дескриптор!). -> (desc, index). Важно: `desc` уже может быть слиянием base+fixes
        варианта (_full_variant_descriptor) — если вместо этого перерезолвить основной по
        одному источнику (base_installer), теряется слияние fixes и файлы из *_fixes
        выглядят «правкой игрока» (disk≠theirs). Форки лишь ПЕРЕОПРЕДЕЛЯЮТ отдельные файлы
        поверх переданного набора. Без форков (или allow=False) — desc как есть + его индекс."""
        main_index = core.load_chunk_index(desc=desc, repo=self._repo(), token=self._token())
        mod_id = desc.get('id')
        # набор relpath'ов, пришедших из форков (для «Посмотреть план обновления»:
        # такие файлы помечаются источником «хотфикс»). Пишем в атрибут, а не в возврат,
        # чтобы не менять сигнатуру (читает только preview сразу после вызова).
        # _last_fork_sources: relpath → repo форка; _last_fork_dates: relpath → mtime-эпоха
        # (дата хотфикса из каталога форка — локальна и надёжна, без API коммитов).
        self._last_fork_files = set()
        self._last_fork_sources = {}
        self._last_fork_dates = {}
        if not (allow and self._forks() and mod_id):
            return desc, main_index
        # Pol/Shu @-варианты: форк-хотфикс может быть записан под base-id
        # (напр. ShusRangers/ShuDomiks), тогда как desc['id'] несёт @-суффикс
        # (…@PolDomiks). Ищем в каталоге форка И точный ключ, И base-id — иначе форк для
        # @-варианта не находится и хотфикс не доставляется (детект при этом форсит его по
        # юнит-манифесту → вечный ложный «⬆ обновление» с пустым планом). См. ShuDomiks.
        base_id = mod_id.split('@', 1)[0]
        fork_descs, fork_indexes, fork_repos, fork_mtimes = [], [], [], []
        for src in self._forks():                     # только форки, ВЫСШИЙ приоритет первым
            repo, tok = src['repo'], src['token']
            self._last_catalog_error = None
            cat = self._catalog_for(repo, tok)
            if strict and getattr(self, '_last_catalog_error', None) is not None:
                raise self._last_catalog_error
            fkey = mod_id if mod_id in cat else (base_id if base_id in cat else None)
            if not fkey:
                continue                              # форк не содержит этот мод
            try:
                d = core.descriptor_for({'id': fkey}, cat, repo, tok)
            except core.OperationCancelled:
                raise
            except Exception as e:
                self.log(f'⚠ репозиторий исправлений {repo}: описание мода {fkey} '
                         f'не загрузилось ({e})')
                if strict:
                    raise
                d = None
            if not d:
                if strict:
                    raise RuntimeError(f'не удалось загрузить описание мода {fkey} из {repo}')
                continue
            fork_descs.append(d); fork_repos.append(repo)
            try:
                fork_mtimes.append(int((cat.get(fkey) or {}).get('mtime') or 0) or None)
            except (TypeError, ValueError):
                fork_mtimes.append(None)
            try:
                fork_indexes.append(self._index_for(repo, tok, desc=d))
            except Exception as e:
                self.log(f'⚠ репозиторий исправлений {repo}: список файлов на сервере '
                         f'раздачи не загрузился ({e})')
        if not fork_descs:
            return desc, main_index
        # НАЛОЖЕНИЕ ПО каноническому маршруту (where, rel_lower), а НЕ по RAW-пути.
        files = {'code': dict((desc.get('files') or {}).get('code') or {}),
                 'assets': dict((desc.get('files') or {}).get('assets') or {})}
        main_by_ir = {}                               # _route_key -> (kind, raw) основного
        for kind in ('code', 'assets'):
            for raw in files[kind]:
                rk = core._route_key(raw)
                if rk is not None:
                    main_by_ir.setdefault(rk, (kind, raw))
        done_ir = set()                               # _route_key уже перекрыт (высший форк победил)
        for fd, frepo, fmt in zip(fork_descs, fork_repos, fork_mtimes):   # высший форк первым
            for kind in ('code', 'assets'):
                for fraw, fmeta in ((fd.get('files') or {}).get(kind) or {}).items():
                    ir = core._route_key(fraw)
                    if ir is None or ir in done_ir:
                        continue                      # отброшенный путь или более приоритетный форк уже занял файл
                    hit = main_by_ir.get(ir)
                    if 'base_sha256' in fmeta:
                        base = files[hit[0]][hit[1]] if hit else None
                        if not core.overlay_matches(fmeta, base, fraw, self.log):
                            continue
                    if hit:                            # перекрываем файл основного (raw основного)
                        hkind, hraw = hit
                        files[hkind][hraw] = fmeta
                        win_raw = hraw
                    else:                              # новый файл мода из форка
                        files[kind][fraw] = fmeta
                        main_by_ir[ir] = (kind, fraw)
                        win_raw = fraw
                    done_ir.add(ir)
                    self._last_fork_files.add(win_raw)
                    self._last_fork_sources.setdefault(win_raw, frepo)
                    if fmt:
                        self._last_fork_dates.setdefault(win_raw, fmt)
        if not done_ir:
            return desc, main_index
        merged = dict(desc)                           # идентичность/метаданные — из desc
        merged['files'] = files
        merged['version'] = core._fileset_version(files)
        merged['overlaid'] = True
        index = core.merge_chunk_indexes(fork_indexes + [main_index])
        return merged, index

    def _fork_manifest(self, repo, tok, camp, unit, which):
        """Манифест форка для пака camp/unit (which='code'|'assets').
        {} — штатное отсутствие (404, кэшируется); None — временный сбой чтения (НЕ кэшируется)."""
        gen = getattr(self, '_remote_gen', 0)
        key = (repo, camp, unit, which)
        cache = self.__dict__.setdefault('_fork_man_cache', {})
        if key in cache:
            return cache[key]
        path = f'mods/{camp}/{unit}/{which}.manifest.json'
        try:
            data = core._load_manifest(repo, path, tok) or {}
        except core.OperationCancelled:
            raise
        except Exception as e:
            self.vlog(f'⚠ репозиторий исправлений {repo}: не удалось прочитать {path} ({e})')
            return None
        if getattr(self, '_remote_gen', 0) == gen:
            cache[key] = data
        return data

    def _fork_unit_overlay(self, camp, unit):
        """Наложение форков на пак camp/unit для bulk-установки. Форк должен держать
        файлы под тем же путём пака (mods/camp/unit/*.manifest.json). Возвращает
        (fork_files {relpath:(sha,kind)}, fork_index) или (None, None) если форков/
        совпадений нет. Приоритет: высший форк выигрывает по совпавшему пути.
        При временном сбое чтения форка/исходной описи выставляет _last_fork_overlay_failed=True."""
        self._last_fork_overlay_failed = False
        forks = self._forks()
        if not forks:
            return None, None
        merged = {}
        merged_keys = set()
        indexes = []
        upstream = None
        upstream_failed = False
        failed = False

        for src in forks:                          # высший приоритет первым
            repo, tok = src['repo'], src['token']
            cm = self._fork_manifest(repo, tok, camp, unit, 'code')
            am = self._fork_manifest(repo, tok, camp, unit, 'assets')
            if cm is None or am is None:
                failed = True
            cm = cm or {}
            am = am or {}
            if not cm and not am:
                continue
            for kind, man in (('code', cm), ('asset', am)):
                for rp, meta in (man or {}).items():
                    rkey = core._route_key(rp)
                    if rkey is None:
                        continue
                    if 'base_sha256' in meta:
                        if upstream is None:
                            originals = {}
                            for track in ('code', 'assets'):
                                path = f'mods/{camp}/{unit}/{track}.manifest.json'
                                try:
                                    originals.update(core._load_manifest(self._repo(), path, self._token()) or {})
                                except core.OperationCancelled:
                                    raise
                                except Exception:
                                    upstream_failed = True
                                    failed = True
                                    self.log(f'⚠ Не удалось сверить {path} с исходным паком.')
                            upstream = {core._route_key(raw): (raw, data)
                                        for raw, data in core.best_copies(originals).items()
                                        if core._route_key(raw) is not None}
                        if upstream_failed:
                            continue
                        rp, base = upstream.get(rkey, (rp, None))
                        if not core.overlay_matches(meta, base, rp, self.log):
                            continue
                    if rkey not in merged_keys and rp not in merged:  # высший приоритет уже занял путь
                        merged_keys.add(rkey)
                        merged[rp] = (meta['sha256'], kind)
            try:
                indexes.append(self._index_for(repo, tok))
            except core.OperationCancelled:
                raise
            except Exception as e:
                failed = True
                self.log(f'⚠ репозиторий исправлений {repo}: список файлов на сервере '
                         f'раздачи не загрузился ({e})')
        self._last_fork_overlay_failed = failed
        if not merged:
            return None, None
        return merged, core.merge_chunk_indexes(indexes)

    def _unit_maps(self, camp):
        """Список (метка_юнита, {install_rel: sha}) для сборки (его юниты + shared,
        с наложением форков). Кэш на сессию. По юнитам (а не плоско) — чтобы детект
        мог подобрать лучший вариант мода, как делает обновление (pick_disk_variant)."""
        if camp in self._pub_cache:
            return self._pub_cache[camp]
        gen = getattr(self, '_remote_gen', 0)
        repo, tok = self._repo(), self._token()
        packs = self._get_packs(tok)
        units = [p for p in packs.values()
                 if p.get('camp') == camp or p.get('camp') == 'shared']
        out = []
        had_error = False
        for p in units:
            if self.should_cancel():
                raise core.OperationCancelled()
            c, u = p.get('camp'), p.get('name')
            unit_failed = False
            try:
                cm = core._load_manifest(repo, f'mods/{c}/{u}/code.manifest.json', tok)
            except core.OperationCancelled:
                raise
            except Exception:
                cm = {}
                unit_failed = True
                had_error = True
            try:
                am = core._load_manifest(repo, f'mods/{c}/{u}/assets.manifest.json', tok)
            except core.OperationCancelled:
                raise
            except Exception:
                am = {}
                unit_failed = True
                had_error = True
            self._last_fork_overlay_failed = False
            ff, _fidx = self._fork_unit_overlay(c, u)
            if getattr(self, '_last_fork_overlay_failed', False):
                had_error = True
            if not unit_failed:
                fmap = core.published_files(cm, am, ff)
                if fmap:
                    out.append((f'{c}/{u}', fmap))
        if not had_error and getattr(self, '_remote_gen', 0) == gen:
            self._pub_cache[camp] = out
        return out

    def _all_unit_maps(self):
        """Список (source='camp/unit', {install_rel: sha}) по ВСЕМ сборкам (+форки).
        Кэш на сессию. Детект ОБЯЗАН выбирать вариант среди ВСЕХ источников — как
        обновление (pick_disk_variant). Иначе кросс-лагерные моды вечно «нуждаются в
        обновлении»: genuine Shu* живут в universe/original, а redux_base несёт Pol*-
        контент под теми же путями ShusRangers/* → сверка с базовой сборкой всегда
        расходится, а обновление пишет другой вариант → они никогда не сходятся."""
        if self._pub_cache_all is not None:
            self._pub_cache_all_incomplete = False
            self._failed_units = set()
            return self._pub_cache_all
        gen = getattr(self, '_remote_gen', 0)
        repo, tok = self._repo(), self._token()
        packs = self._get_packs(tok)
        man_cache = self.__dict__.setdefault('_unit_man_cache', {})
        out = []
        mtimes = {}                              # source -> {install_rel: dev-дата}
        failed = []
        failed_set = set()
        for p in packs.values():
            if self.should_cancel():
                raise core.OperationCancelled()
            c, u = p.get('camp'), p.get('name')
            ukey = (c, u)
            src_key = f'{c}/{u}'
            unit_failed = False
            if ukey in man_cache and getattr(self, '_remote_gen', 0) == gen:
                cm, am = man_cache[ukey]
            else:
                try:
                    cm = core._load_manifest(repo, f'mods/{c}/{u}/code.manifest.json', tok)
                except core.OperationCancelled:
                    raise
                except Exception as e:
                    cm = {}
                    unit_failed = True
                    self.vlog(f'⚠ не удалось прочитать опись кода {c}/{u}: {e}')
                try:
                    am = core._load_manifest(repo, f'mods/{c}/{u}/assets.manifest.json', tok)
                except core.OperationCancelled:
                    raise
                except Exception as e:
                    am = {}
                    unit_failed = True
                    self.vlog(f'⚠ не удалось прочитать опись ассетов {c}/{u}: {e}')
                if not unit_failed and getattr(self, '_remote_gen', 0) == gen:
                    man_cache[ukey] = (cm, am)
            self._last_fork_overlay_failed = False
            ff, _fidx = self._fork_unit_overlay(c, u)
            fork_failed = bool(getattr(self, '_last_fork_overlay_failed', False))
            if unit_failed or fork_failed:
                failed.append(src_key)
                failed_set.add(src_key)
                continue
            pmeta = core.published_meta(cm, am, ff)
            if pmeta:
                out.append((src_key, {rel: sha for rel, (sha, _mt) in pmeta.items()}))
                mtimes[src_key] = {rel: mt for rel, (_sha, mt) in pmeta.items()}
        if getattr(self, '_remote_gen', 0) != gen:
            return out
        self._pub_mtimes_all = mtimes
        self._failed_units = failed_set
        self._pub_cache_all_incomplete = bool(failed)
        if failed:
            self.log(f'⚠ Не удалось прочитать описи части паков ({len(failed)}) — '
                     f'часть обновлений может быть не видна.')
            self.vlog('Не прочитаны описи паков: ' + ', '.join(failed))
        else:
            self._pub_cache_all = out
        return out

    def _warm_variant_labels(self):
        """Фоновая тёплая загрузка карт файлов сборок (_pub_cache_all), чтобы метки
        versions_differ-модов (Mod_Interface и т.п.) определялись по РЕАЛЬНО установленным
        байтам сразу при запуске, а не только после «Проверить обновления» (отзыв 18).
        Best-effort и молча: сетевые ошибки не показываем, попыток при запуске — не больше 2
        (чтобы не долбить сеть на каждый рендер при офлайне)."""
        if self._pub_cache_all is not None:
            return
        if not hasattr(self, '_warming_labels'):   # частично собранный Api (тесты) — не греем
            return
        if self._warming_labels:
            return
        if self.busy or self._game_root() is None:
            return
        if not (self._disk_index or {}).get('mods'):
            return                              # нечего сверять — на диске нет модов
        if self._warm_labels_tries >= 2:
            return
        gen = getattr(self, '_remote_gen', 0)
        self._warming_labels = True
        self._warming_gen = gen
        self._warm_labels_tries += 1

        def bg():
            try:
                self._all_unit_maps()           # заполняет self._pub_cache_all
            except Exception:
                pass
            finally:
                if getattr(self, '_warming_gen', None) == gen:
                    self._warming_labels = False
            if getattr(self, '_remote_gen', 0) == gen and self._pub_cache_all is not None:
                self._emit('tree_dirty')        # метки готовы → фронт перезапросит дерево
        self._start_worker(bg)

    def _detect_base_camp(self, unit_maps, disk_all):
        """Определить сборка установленной базы по sha: у какого base-пака (tier='base')
        больше всего файлов совпадает с тем, что лежит в Mods. Устойчиво к пересечению
        имён папок между сборками (Den/Solyanka/AnotherMods есть у redux И universe) и к
        добавлению/удалению паков со временем. -> 'redux'|'universe'|'original'|None.
        Критерий (match, cover) — как в подборе вариантов; match важнее (совпал контент)."""
        packs = self._get_packs(self._token())
        base_units = {f"{p['camp']}/{p['name']}": p['camp']
                      for p in packs.values() if p.get('tier') == 'base'}
        best_camp, best = None, (0, 0)
        for label, fmap in unit_maps:
            camp = base_units.get(label)
            if not camp or not fmap:
                continue
            cover = sum(1 for r in fmap if r in disk_all)
            match = sum(1 for r, s in fmap.items() if disk_all.get(r) == s)
            score = (match, cover)
            if score > best:
                best, best_camp = score, camp
        return best_camp

    def _merged_camp_files(self, mid, umap, sources):
        """Файлы мода mid, СЛИТЫЕ по всем источникам одной сборки (base-installer +
        *_fixes), приоритет — load_order пака (выше = позже = перекрывает base). Это тот
        же набор «theirs», что строит _full_variant_descriptor на пути обновления.
        Раньше детект брал ОДИН лучший по совпадению юнит (_best_unit_files) — обычно
        base-installer (больше файлов → выше cover) с ДО-фикс версией тех файлов, что
        *_fixes переопределяет. На диске эти файлы уже пропатчены → детект вечно видел
        ложное «⬆ обновление» (хотел откатить фиксы к базе), а обновление, целясь в слитый
        набор, находило «обновлять нечего» — бейдж возвращался на каждой проверке.
        Слияние здесь = слияние там → детект и апдейт целятся в ОДИН набор.
        Порядок — как у установки сборки (core.reconstruct_multi): база и паки модов, затем
        паки исправлений, каждый по (ранг, load_order); исправление не ложится поверх более
        нового файла чужого пака (core.fix_overrides). До 13.10.2026 порядок был только по
        load_order, и reflection_fixes (140) уступал community_mods (150) — после установки
        сборки RefGeorgia и RefLandingCost вечно звали «обновить» назад, без исправлений.
        sources — множество 'camp/unit' (логические источники одной сборки для mid).
        umap — {source: {install_rel: sha}}. -> {rel:sha}; {} если мода нет ни в одном."""
        packs = self._get_packs(self._token())
        mtimes = getattr(self, '_pub_mtimes_all', None) or {}

        def order(s):
            return self._install_order(s, packs)

        def is_fix(s):
            return core.is_fix_tier((packs.get(s) or {}).get('tier'))

        # Слияние по месту на диске без учёта регистра (как в published_meta,
        # overlay_fix_layers и _full_variant_descriptor): файл из фикса с другим
        # регистром имени (mod_RefNews.scr vs Mod_RefNews.scr) на Windows заменяет
        # базовый, а не добавляется вторым ключом.
        merged, owner = {}, {}                  # rel.lower() -> (rel, sha); rel.lower() -> (источник, dev-дата)
        mid_lo = mid.lower()
        mid_pref = mid_lo + '/'
        for s in sorted((s for s in sources if not is_fix(s)), key=order):
            smt = mtimes.get(s) or {}
            for r, sha in (umap.get(s) or {}).items():
                rk = r.replace('\\', '/').lower()
                if rk == mid_lo or rk.startswith(mid_pref):
                    merged[rk] = (r, sha)
                    owner[rk] = (s, smt.get(r))
        for s in sorted((s for s in sources if is_fix(s)), key=order):
            p = packs.get(s) or {}
            parent = f"{p.get('camp')}/{p['fix_parent']}" if p.get('fix_parent') else None
            smt = mtimes.get(s) or {}
            for r, sha in (umap.get(s) or {}).items():
                rk = r.replace('\\', '/').lower()
                if not (rk == mid_lo or rk.startswith(mid_pref)):
                    continue
                old = owner.get(rk)
                if old and not core.fix_overrides(parent, smt.get(r), old[0], old[1]):
                    continue                    # исправление старше файла другого пака
                merged[rk] = (r, sha)
                owner[rk] = (s, smt.get(r))
        return {r: sha for r, sha in merged.values()}

    def _camp_fix_sources(self, camp, mid, umap, only=None):
        """Паки исправлений сборки camp, у которых есть файлы в папке мода mid. Пак
        исправлений чинит по пути и моды ЧУЖИХ паков (redux_fixes — AskForWarriorsOnPlanets
        из community_mods), установка сборки такие файлы ставит — значит, их видит и цель
        проверки обновлений. only — явный выбор версии игрока (_pinned_sources): установка
        сборки берёт файлы такого мода только из выбранного, и здесь так же."""
        packs = self._get_packs(self._token())
        out = set()
        mid_lo = mid.lower()
        mid_pref = mid_lo + '/'
        for key, p in packs.items():
            if p.get('camp') != camp or not core.is_fix_tier(p.get('tier')):
                continue
            if only is not None and key not in only:
                continue
            if any(
                r.replace('\\', '/').lower() == mid_lo
                or r.replace('\\', '/').lower().startswith(mid_pref)
                for r in (umap.get(key) or {})
            ):
                out.add(key)
        return out

    def _unit_raw_files(self, key):
        """{relpath: meta + kind} пака 'сборка/пак' из его описей, с форками поверх (как у
        установки сборки) и по одной копии на место на диске (core.best_copies)."""
        c, u = key.split('/', 1)
        repo, tok = self._repo(), self._token()
        metas, main = {}, {}
        for kind in ('code', 'assets'):
            for rp, meta in core._load_manifest(repo, f'mods/{c}/{u}/{kind}.manifest.json',
                                                tok).items():
                metas[rp] = dict(meta, kind=kind)
                main[rp] = (meta['sha256'], kind)
        self._last_fork_overlay_failed = False
        ff, _fidx = self._fork_unit_overlay(c, u)
        if getattr(self, '_last_fork_overlay_failed', False):
            raise RuntimeError(f'не удалось загрузить исправления для {key}')
        forked = set()
        if ff:
            forked_rkeys = {rk for rk in (core._route_key(frp) for frp in ff) if rk is not None}
            for rp, (sha, kind) in core.overlay_manifest(main, ff).items():
                if rp in ff or core._route_key(rp) in forked_rkeys:
                    metas[rp] = {'sha256': sha, 'kind': 'assets' if kind == 'asset' else kind}
                    forked.add(rp)
        return core.best_copies(metas, forked)

    def _camp_fix_layers(self, camp, mid, only=None):
        """[(источник, его fix_parent 'сборка/пак', {relpath: meta})] — паки исправлений
        сборки camp с файлами в папке мода mid, в порядке установки сборки (ранг,
        load_order). Для core.overlay_fix_layers. Описи паков — кэш на сессию."""
        gen = getattr(self, '_remote_gen', 0)
        packs = self._get_packs(self._token())
        cache = self.__dict__.setdefault('_fix_files_cache', {})
        keys = [k for k, p in packs.items()
                if p.get('camp') == camp and core.is_fix_tier(p.get('tier'))
                and (only is None or k in only)]
        keys.sort(key=lambda k: self._install_order(k, packs))
        low = mid.lower()
        layers = []
        for key in keys:
            if key in cache and getattr(self, '_remote_gen', 0) == gen:
                raw_files = cache[key]
            else:
                raw_files = self._unit_raw_files(key)
                if getattr(self, '_remote_gen', 0) == gen:
                    cache[key] = raw_files
            mine = {}
            for rp, meta in raw_files.items():
                where, rel = core.install_route(rp)
                rl = (rel or '').replace('\\', '/').lower()
                if where == 'mods' and (rl == low or rl.startswith(low + '/')):
                    mine[rp] = meta
            if mine:
                fp = packs[key].get('fix_parent')
                layers.append((key, f'{camp}/{fp}' if fp else None, mine))
        return layers

    def _with_camp_fixes(self, desc, source=None, owners=None, strict=False):
        """Дескриптор мода + паки исправлений его сборки, которые кладут файлы в папку мода,
        — как при установке сборки целиком (core.overlay_fix_layers). Без этого установка по
        одному моду и обновление ставили файлы без исправлений сборки, а проверка обновлений
        после установки сборки звала их «обновить» назад (сверка sr-lab 12–13.10.2026).
        source — 'сборка/пак' варианта (по умолчанию desc['source']); owners —
        {relpath: источник} слитого дескриптора. -> (дескриптор, {relpath: источник}).
        strict=True (путь обновления): при сбое чтения описей исправлений пробрасываем ошибку,
        чтобы неполный дескриптор не привёл к ложному удалению установленных файлов."""
        owners = dict(owners or {})
        if not desc or not desc.get('files'):
            return desc, owners
        src = source or desc.get('source') or ''
        camp = src.split('/')[0]
        mid = (desc.get('id') or '').split('@', 1)[0]
        if not camp or not mid:
            return desc, owners
        try:
            packs = (self._get_packs_strict(self._token()) if strict
                     else self._get_packs(self._token()))
            layers = self._camp_fix_layers(camp, mid, only=self._pinned_sources(packs).get(mid))
        except core.OperationCancelled:
            raise
        except Exception as e:
            if strict:
                self.log(f'⚠ Не удалось прочитать описи исправлений ({e}) — '
                         f'обновление мода {mid} пропущено.')
                raise
            self.vlog(f'⚠ Не получилось прочитать паки исправлений сборки ({e}) — мод {mid} '
                      f'беру без них.')
            return desc, owners
        if not layers:
            return desc, owners
        out, owners = core.overlay_fix_layers(desc, layers, owners)
        if out is not desc:
            fixes = {key for key, _parent, _files in layers}
            used = sorted({owners[rp] for rp in core.desc_files_flat(out)
                           if owners.get(rp) in fixes})
            if used:
                self.vlog(f'{mid}: поверх ложатся исправления из '
                          + ', '.join(f'пака {s.split("/")[-1]}' for s in used)
                          + ' — так же, как при установке сборки целиком.')
        return out, owners

    def check_updates(self, extra=None):
        """Проверить обновления ПОФАЙЛОВОЙ сверкой: хеши файлов на диске (из индекса)
        против опубликованных манифестов (+форки). extra — подтверждённые доп.строки
        порядка сборок (из диалога). Запускается фоном."""
        with self._lock():
            if self.busy:
                return {'ok': False, 'error': 'Уже идёт операция.'}
            if extra is not None:
                self.set_update_extra(extra)
            if self._game_root() is None:
                return {'ok': False, 'error': 'Сначала укажите папку игры.'}
            self.busy = True
        self._cancel.clear()
        self._begin_op()
        self._emit('op_begin', {'name': 'Проверка обновлений'})
        self._start_worker(self._check_updates_worker)
        return {'ok': True}

    def _check_mercs(self, mods_dir):
        """One author request per explicit check, no requests for ordinary camp copies."""
        self._mercs_pending = None
        members = universe_mercs.managed(mods_dir)
        if not members:
            return members, {}, True
        blocked = sorted(mid for mid in members if self._is_frozen(mid))
        if blocked:
            self.log('Universe Mercs · 🔒 ' + ', '.join(blocked))
            return members, {}, True
        try:
            manifest = universe_mercs.latest(self.should_cancel)
            root = mods_dir.parent.resolve()
            pending, retired = universe_mercs.needed(root, manifest, self.should_cancel, self.log)
            if pending or retired:
                self._mercs_pending = (root, manifest)
                size = sum(spec[0] for spec in pending.values())
                self.log(f'Universe Mercs {manifest.version} · {len(pending)} ZIP · {size:,} B')
                return members, {mid: {'camp': 'Universe Mercs', 'version': manifest.version,
                                       'n': len(pending) + len(retired)} for mid in members}, True
            return members, {}, True
        except core.OperationCancelled:
            raise
        except Exception as exc:
            self.log(f'Universe Mercs: {exc}')
            return members, {}, False

    def _check_updates_worker(self):
        error = False
        try:
            mods_dir = self._mods_dir()
            mercs, author_updates, author_ok = self._check_mercs(mods_dir)
            for mid in mercs:
                self._updates.pop(mid, None)
            self._updates.update(author_updates)
            if mercs and set(core.scan_installed_mods(mods_dir)) <= mercs:
                self._updates = author_updates
                self._finish_mercs_check(author_updates, author_ok)
                return
            cat = self._catalog_for(self._repo(), self._token())
            self.log('Смотрю, какие моды стоят в игре…')
            self.vlog('Считаю отпечатки файлов в папке модов — по ним видно, что '
                      'изменилось. Заново считаю только новые и тронутые файлы.')
            idx = core.index_disk_mods(mods_dir, cat, prev_index=self._disk_index,
                                       log=self.log, progress_cb=self._progress,
                                       should_cancel=self.should_cancel)
            core.save_disk_index(mods_dir, idx)
            self._disk_index = idx
            unit_maps = self._all_unit_maps()
            # База сборки определяется НЕ по именам папок (Den/Solyanka/AnotherMods есть у
            # нескольких сборок — маркеры со временем протухают при добавлении/удалении
            # паков), а по sha: у какого base-пака (tier='base') максимум файлов совпадает
            # с диском. cover/match — тот же критерий, что и в подборе вариантов.
            if not (self.profile.get('base') or '').strip():
                # база не задана — определим по sha (флоу обычно спрашивает раньше)
                disk_all = {}
                for m in idx.get('mods', {}).values():
                    for rel, f in (m.get('files') or {}).items():
                        disk_all[rel] = f['sha']
                det = self._detect_base_camp(unit_maps, disk_all)
                if not det:
                    b = idx.get('base'); det = b.get('camp') if b else None
                if det:
                    self.profile['base'] = det; self._save_profile()
            # порядок сборок: строка 1 = база, далее доп.строки. Каждый мод проверяем по
            # ПЕРВОЙ сборке списка, где он есть, и только один раз (дедуп за один проход).
            order = self._update_order()
            if not order:
                if mercs:
                    self._updates = author_updates
                    self._finish_mercs_check(author_updates, author_ok)
                    return
                self.log('Не удалось понять, из какой сборки моды, — сравнивать не с чем.')
                self._finish_check('Не удалось определить базовую сборку.', error=True)
                return
            self.vlog('Сборки смотрю в таком порядке: '
                      + ' → '.join(camp_title(c) for c in order)
                      + '. Мод сверяю с первой сборкой списка, где он есть.')
            # источники по логическому id + его Pol/Shu-сиблингам (id@<Name>): дисковая
            # папка ShusRangers/X может нести genuine X ИЛИ X@PolX (redux_base кладёт
            # Pol-контент под тем же путём) — кандидаты ОБЯЗАНЫ включать сиблингов, иначе
            # на redux-сборке Pol-папка вечно «обновляется» к чужому genuine-варианту.
            src_by_base = {}
            for k, e in cat.items():
                bid = k.split('@', 1)[0]
                src_by_base.setdefault(bid, set()).update(
                    v['source'] for v in e.get('variants', []))
            # доступные на сервере блобы: файлы, которых нет на HF, скачать нельзя →
            # не считаем их обновлением (иначе вечный ложный «⬆ обновление»)
            avail = set()
            complete = (bool(cat) and author_ok
                        and not getattr(self, '_pub_cache_all_incomplete', False))
            try:
                cidx = core.load_chunk_index(repo=self._repo(), token=self._token())
                avail |= set(cidx.get('blobs', {}))
                complete = complete and bool(avail)
            except Exception as e:
                complete = False
                self.vlog(f'⚠ не удалось получить список файлов, лежащих на сервере '
                          f'раздачи ({e}) — часть обновлений могу не увидеть')
            # блобы форк-хотфиксов: файл с таким целевым sha — намеренный фикс, а не
            # дрейф перепаковки → авторитетен даже без снимка (пробивает косметику Lang.dat)
            fork_blobs = set()
            for fidx in self._idx_by_repo.values():
                fork_blobs |= set((fidx or {}).get('blobs', {}))
            avail |= fork_blobs
            ups = dict(author_updates)
            frozen_n = 0
            unavail = 0
            mid_camp = {}                        # мод с диска -> сборка (для сводки в журнале)
            umap = dict(unit_maps)                  # source -> {rel:sha}, для слияния стека
            # фикс-дети по источнику-родителю: 'camp/parent' -> {'camp/fix', …}. Агрегатор
            # сворачивает файлы фикс-юнита (fix_parent) в дескриптор родителя
            # (overlaid_fixes) и убирает фикс-юнит из variants. Апдейт целится в этот
            # слитый дескриптор (после-фикс), а детект строит цель из сырых поюнитных
            # манифестов ТОЛЬКО по variants — без фикс-юнита он целится в ДО-фикс базу и
            # вечно видит ложное «⬆ обновление» (апдейт при этом отвечает «обновлять
            # нечего»). Возвращаем фикс-детей в набор источников слияния → детект==апдейт.
            fix_children = self._fix_children_map()
            pinned = self._pinned_sources()      # явный выбор версии сужает источники
            failed_units = set(getattr(self, '_failed_units', ()) or ())
            packs_all = self._get_packs(self._token()) if failed_units else {}
            for mid, m in idx.get('mods', {}).items():
                if self.should_cancel():
                    raise core.OperationCancelled()
                if mid in mercs:
                    mid_camp[mid] = 'Universe Mercs'
                    continue
                if self._is_frozen(mid):       # 🔒 «не обновлять» — даже не сверяем
                    frozen_n += 1
                    # в сводке «сколько модов сборки стоит» он всё равно должен быть
                    mid_camp[mid] = self._camp_of_disk_mod(mid, cat, src_by_base, order)
                    continue
                disk = {rel: f['sha'] for rel, f in (m.get('files') or {}).items()}
                allowed = src_by_base.get(mid)
                if not allowed:                    # фолбэк по короткому имени (как в index_disk_mods)
                    leaf = mid.split('/')[-1]
                    cands = [k for k in cat if k.split('/')[-1] == leaf]
                    if len(cands) == 1:
                        allowed = src_by_base.get(cands[0].split('@', 1)[0])
                if not allowed:
                    continue                       # мода нет в каталоге → сверять не с чем
                # выбор варианта игроком (переключатель Pol/Shu): нацеливаемся ИМЕННО на
                # выбранный вариант — если диск ему не соответствует, будет «обновление»
                choice = (self.profile.get('variants') or {}).get(mid)
                theirs, tcamp = None, None
                if choice:
                    _, csrc = self._variant_ref(choice)   # реальный или '<base>#<source>'
                    if csrc:
                        tcamp = csrc.split('/')[0] or None
                if not tcamp:
                    # целевая сборка = первый в порядке, где этот мод есть
                    tcamp = self._target_camp(order, allowed)
                    if not tcamp:
                        continue                   # мод не входит ни в одну сборку списка
                mid_camp[mid] = tcamp
                # целевой набор = слитый стек сборки tcamp (base+fixes), как на пути
                # обновления (_full_variant_descriptor) — иначе детект целится в до-фикс
                # версию из base-installer и вечно видит ложное «⬆ обновление».
                # Если версия выбрана явно — стек сужается до неё (см. _pinned_sources),
                # иначе более поздний по load_order пак сборки перекрывал выбор, а детект
                # этого не видел: «выбрано 11.11, установлено 07.04».
                if mid in pinned:
                    camp_srcs = set(pinned[mid])
                else:
                    camp_srcs = {s for s in allowed if (s or '').split('/')[0] == tcamp}
                    if choice and csrc:
                        camp_srcs.add(csrc)        # выбранный источник обязан участвовать
                for s in list(camp_srcs):          # + свёрнутые фикс-юниты (overlaid_fixes)
                    camp_srcs |= fix_children.get(s, set())
                # Если не загрузился хотя бы один нужный источнику пак (основной или
                # пак исправлений этой сборки), цель неполна — пропускаем мод, чтобы не
                # вывести ложное удаление файлов из отсутствия данных.
                if failed_units:
                    tcamp_fixes = {
                        k for k, p in packs_all.items()
                        if p.get('camp') == tcamp and core.is_fix_tier(p.get('tier'))
                        and (mid not in pinned or k in pinned[mid])
                    }
                    missing_srcs = (camp_srcs | tcamp_fixes) & failed_units
                    if missing_srcs:
                        self.vlog(f'{mid}: пропущен при проверке — не прочитаны описи: '
                                  + ', '.join(sorted(missing_srcs)))
                        continue
                # + паки исправлений сборки с файлами в папке мода по пути (чинят и моды
                # чужих паков) — установка сборки их ставит, и цель обязана их видеть
                camp_srcs |= self._camp_fix_sources(tcamp, mid, umap,
                                                    only=pinned.get(mid))
                theirs_full = self._merged_camp_files(mid, umap, camp_srcs)
                if not theirs_full:
                    continue                       # ни один логический вариант не лёг на диск
                unavail += sum(1 for s in theirs_full.values() if s not in avail)
                theirs = {r: s for r, s in theirs_full.items() if s in avail}
                # снимок (если ставили лаунчером) — чтобы НЕ считать правки игрока обновлением
                base = {}
                snap, snap_err = core.load_install_snapshot_status(mods_dir, mid)
                if snap_err:
                    self.log(f'⚠ {mid}: снимок установки повреждён ({snap_err}) — '
                             f'проверьте конфликты при обновлении.')
                if snap:
                    for rp, sha in (snap.get('files') or {}).items():
                        w, rel = core.install_route(rp)
                        if w != 'mods' or rel is None:
                            continue
                        base[rel.replace('\\', '/')] = sha
                if not theirs and not base:
                    continue                       # нечего скачать с сервера
                force = {r for r, s in theirs.items() if s in fork_blobs}
                n = core.plan_actionable_sha(theirs, base, disk, force_rels=force,
                                             full_theirs=theirs_full)
                if n:
                    ups[mid] = {'n': n, 'camp': tcamp}
            self._updates = ups
            self._log_camp_census(idx, cat, mid_camp)
            if frozen_n:
                self.log(f'Не проверял {frozen_n} {core.plural_mods(frozen_n)} '
                         f'с пометкой 🔒 «не обновлять».')
            if unavail:
                self.vlog(f'На сервере раздачи пока нет {unavail} файлов — скачать их '
                          f'нельзя, поэтому в обновления они не идут.')
            for pm in self.profile.get('mods', []):
                if pm.get('type') == 'desc':
                    pm['update_available'] = (pm.get('id') or '').split('@')[0] in ups
            if ups:
                status = f'Доступны обновления: {len(ups)}'
                self.log(f'Проверка закончена: обновить можно {len(ups)} '
                         f'{core.plural_mods(len(ups))}.')
                # по сборкам: «сколько из установленных модов этой сборки ждут обновления»
                inst_by_camp = {}
                for mid, c in mid_camp.items():
                    if c:
                        inst_by_camp[c] = inst_by_camp.get(c, 0) + 1
                up_by_camp = {}
                for mid, u in ups.items():
                    c = u.get('camp')
                    up_by_camp.setdefault(c, []).append(mid)
                for c in sorted(up_by_camp):
                    lst = sorted(up_by_camp[c])
                    self.log(f'{camp_title(c)}: {len(lst)}/{inst_by_camp.get(c, len(lst))} '
                             f'установленных модов ждут обновления')
                    self.vlog(f'{camp_title(c)} — обновить: ' + ', '.join(lst))
            else:
                status = 'Обновлений не найдено.'
            if not complete:
                status = 'Проверка завершена частично. Подробности в журнале.'
                error = True
            if not complete or not ups:
                self.log(status)
            self._emit('tree_dirty')
        except core.OperationCancelled:
            status = 'Проверка обновлений отменена.'
            self.log(status)
        except Exception as e:
            status = 'Не удалось проверить обновления.'
            error = True
            self.log('Не удалось проверить обновления. Проверьте подключение к интернету '
                     'и попробуйте ещё раз.')
            self.vlog(f'Что именно сломалось (это строка для разработчика): {e}')
        self._finish_check(status, error)

    def _camp_of_disk_mod(self, mid, cat, src_by_base, order):
        """Какой сборке принадлежит мод, лежащий в игре. ТОЛЬКО для сводки в журнале
        (для 🔒-модов, которые проверка обновлений пропускает) — на детект не влияет."""
        allowed = src_by_base.get(mid)
        if not allowed:                            # фолбэк по короткому имени
            leaf = mid.split('/')[-1]
            cands = [k for k in cat if k.split('/')[-1] == leaf]
            if len(cands) == 1:
                allowed = src_by_base.get(cands[0].split('@', 1)[0])
        return self._target_camp(order, allowed) if allowed else None

    def _log_camp_census(self, idx, cat, mid_camp):
        """«Сколько модов какой сборки стоит в игре» — строка, ради которой авторы
        модов вообще открывают журнал: сразу видно, что у игрока за набор.
        Знаменатель — сколько модов эта сборка раздаёт всего."""
        # Author packs are outside the regular catalog variants.
        total = {'Universe Mercs': set(universe_mercs.MODS)}
        for k, e in cat.items():
            bid = k.split('@', 1)[0]
            for v in e.get('variants', []):
                c = (v.get('source') or '').split('/')[0]
                if c:
                    total.setdefault(c, set()).add(bid)
        by_camp = {}
        for mid in idx.get('mods', {}):
            by_camp.setdefault(mid_camp.get(mid), []).append(mid)
        for c in sorted(k for k in by_camp if k):
            mods = sorted(by_camp[c])
            self.log(f'{camp_title(c)}: {len(mods)}/{len(total.get(c, ()))} '
                     f'модов установлено')
            self.vlog(f'{camp_title(c)} — установлены: ' + ', '.join(mods))
        other = by_camp.get(None) or []
        if other:
            self.log(f'Не опознано: {len(other)} {core.plural_mods(len(other))} '
                     f'— их нет в каталоге сборок (поставлены вручную или сняты с раздачи).')
            self.vlog('Не опознаны: ' + ', '.join(sorted(other)))

    def _finish_mercs_check(self, updates, ok):
        status = f'Доступны обновления: {len(updates)}' if updates else 'Обновлений не найдено.'
        if not ok:
            status = 'Проверка завершена частично. Подробности в журнале.'
        self.log(status)
        self._emit('tree_dirty')
        self._finish_check(status, error=not ok)

    def _finish_check(self, status, error=False):
        self.busy = False
        self._emit('op_end', {'status': status, 'error': error})

    def set_base(self, camp):
        """Задать базу сборки вручную (селектор в панели). '' = авто (sha-детект по диску).
        На неё опирается проверка обновлений. Мгновенно, без сканирования диска."""
        camp = (camp or '').strip()
        self.profile['base'] = camp
        self._save_profile()
        self._emit('tree_dirty')
        return {'ok': True, 'base': camp}

    def _update_order(self):
        """Порядок сборок для проверки/установки/обновления: строка 1 = текущая база,
        далее — доп.строки из настроек (profile['update_extra']). Для каждого мода берём
        ПЕРВАЯ сборка списка, где этот мод есть, и проверяем его только один раз. Пустая
        база → []."""
        base = (self.profile.get('base') or '').strip()
        if not base:
            return []
        order = [base]
        for c in (self.profile.get('update_extra') or []):
            c = (c or '').strip()
            if c and c != base and c not in order and c in CAMP_KEYS:
                order.append(c)
        return order

    def get_update_order(self):
        """Для диалога/настроек: {base, order, all_camps, needs_order, has_mercs}.
        needs_order=False → все установленные моды есть в базовой сборке, окно порядка можно
        НЕ показывать. has_mercs=True → установлен отдельный комплект Universe Mercs."""
        has_mercs = False
        try:
            mods_dir = self._mods_dir() if self._game_root() is not None else None
            has_mercs = bool(mods_dir and universe_mercs.managed(mods_dir))
        except Exception:
            has_mercs = False
        return {'ok': True, 'base': (self.profile.get('base') or ''),
                'order': self._update_order(), 'all_camps': list(CAMP_KEYS),
                'needs_order': self._needs_order(), 'has_mercs': has_mercs}

    def _needs_order(self):
        """Нужно ли показывать окно порядка сборок. True, если (а) уже настроены доп.строки,
        либо (б) на диске есть мод, которого НЕТ в базовой сборке (только в других) — тогда
        порядок реально влияет. Если все моды есть в базе — False (окно лишнее)."""
        base = (self.profile.get('base') or '').strip()
        if not base:
            return False
        if (self.profile.get('update_extra') or []):
            return True
        cat = self._catalog_cache or {}
        idx = self._disk_index or {}
        if not cat or not idx.get('mods'):
            return False                       # не знаем состав диска → не навязываем окно
        for mid in idx['mods']:
            bid = mid.split('@', 1)[0]
            camps = set()
            for k, e in cat.items():
                if k.split('@', 1)[0] == bid:
                    camps |= self._entry_camps(e)
            if camps and base not in camps:    # мод есть только в НЕ-базовых сборках
                return True
        return False

    def set_update_extra(self, extra):
        """Сохранить доп.строки порядка (сборки после базовой). Строку базы не трогаем."""
        base = (self.profile.get('base') or '').strip()
        seen, clean = {base}, []
        for c in (extra or []):
            c = (c or '').strip()
            if c and c in CAMP_KEYS and c not in seen:
                seen.add(c); clean.append(c)
        self.profile['update_extra'] = clean
        self._save_profile()
        return {'ok': True, 'order': self._update_order()}

    @staticmethod
    def _target_camp(order, allowed_sources):
        """Сборка, по которому проверяем/обновляем мод: первый в order, у которого есть
        источник этого мода. None — мод не входит ни в одну сборку списка (не проверяем)."""
        camps = {(s or '').split('/')[0] for s in (allowed_sources or [])}
        for c in order:
            if c in camps:
                return c
        return None

    def autodetect_base(self):
        """Определить базу по файлам в Mods (sha base-паков) и проставить в панель.
        Фоновая операция: хеширует диск и сравнивает с base-инсталляторами сборок."""
        with self._lock():
            if self.busy:
                return {'ok': False, 'error': 'Уже идёт операция.'}
            if self._game_root() is None:
                return {'ok': False, 'error': 'Сначала укажите папку игры.'}
            self.busy = True
        self._cancel.clear()
        self._begin_op()
        self._emit('op_begin', {'name': 'Определение базы'})
        self._start_worker(self._autodetect_base_worker)
        return {'ok': True}

    def _autodetect_base_worker(self):
        status, error = 'Готово', False
        try:
            mods_dir = self._mods_dir()
            cat = self._catalog_for(self._repo(), self._token())
            self.log('Определяю, какая сборка стоит в игре, — по её файлам…')
            idx = core.index_disk_mods(mods_dir, cat, prev_index=self._disk_index,
                                       log=self.log, progress_cb=self._progress,
                                       should_cancel=self.should_cancel)
            core.save_disk_index(mods_dir, idx)
            self._disk_index = idx
            disk_all = {}
            for m in idx.get('mods', {}).values():
                for rel, f in (m.get('files') or {}).items():
                    disk_all[rel] = f['sha']
            camp = self._detect_base_camp(self._all_unit_maps(), disk_all)
            if camp:
                self.profile['base'] = camp
                self._save_profile()
                self.log(f'✅ Сборка определена: {camp_title(camp)}')
            else:
                self.log('Не понял, какая сборка стоит: знакомых файлов сборки в игре нет.')
            self._emit('tree_dirty')
        except core.OperationCancelled:
            status = 'Отменено'
            self.log('Определение сборки отменено.')
        except Exception as e:
            status, error = 'Ошибка', True
            self.log(f'ОШИБКА определения сборки: {e}')
        finally:
            self.busy = False
            payload = {'status': status}
            if error:
                payload['error'] = True
            self._emit('op_end', payload)

    def _game_root(self):
        """Папка игры по НАСТРОЕННОМУ пути. Определяется ДЕТЕРМИНИРОВАННО из строки, без
        решающей опоры на «живой» is_dir(): сетевой/съёмный диск (или антивирус-блокировка)
        может на миг не ответить, а по прежней логике это молча возвращало None → моды
        уходили в Mods рядом с лаунчером (см. баг «папка сменилась в процессе установки»).
        Возвращаем None ТОЛЬКО когда путь вообще не задан. Проверку доступности делает
        _require_game (внятная ошибка вместо тихой подмены папки)."""
        gp = (self.profile.get('game_path') or '').strip()
        if not gp:
            return None
        p = Path(gp)
        # путь может указывать на Rangers.exe — тогда берём его папку; иначе трактуем сам
        # путь как папку игры (даже если прямо сейчас недоступна)
        if p.suffix.lower() == '.exe':
            return p.parent
        try:
            if p.is_file():
                return p.parent
        except OSError:
            pass
        return p

    def _mods_dir(self):
        # Для чтения только вычисляем путь root / 'Mods' БЕЗ mkdir — опечатка в пути игры
        # не должна создавать отсутствующий каталог на диске.
        root = self._game_root()
        if root is None:
            return ROOT / 'Mods'
        return root / 'Mods'

    def _ensure_mods_dir(self):
        """Путь Mods для записи: создаём подпапку Mods только если корень игры уже существует."""
        d = self._mods_dir()
        root = self._game_root()
        if root is not None and d == root / 'Mods':
            try:
                if root.exists():
                    d.mkdir(parents=False, exist_ok=True)
            except Exception:
                pass
        return d

    def _require_game(self):
        """None, если путь игры задан И доступен; иначе текст ошибки для UI. Проверку
        существования держим здесь (а не в _game_root), чтобы недоступный путь давал явную
        ошибку и операция прерывалась, а не сыпала моды мимо игры."""
        gp = (self.profile.get('game_path') or '').strip()
        if not gp:
            return 'Сначала укажите папку игры (где лежит Rangers.exe).'
        root = self._game_root()
        try:
            ok = root is not None and root.exists()
        except OSError:
            ok = False
        if not ok:
            return (f'Папка игры недоступна: {gp}\n'
                    'Проверьте, что диск подключён и путь верный, затем повторите.')
        return None

    def _autofind_game(self):
        for drive in ('C:', 'D:', 'E:', 'F:'):
            for c in (
                Path(f'{drive}/Program Files (x86)/Steam/steamapps/common/Space Rangers HD A War Apart'),
                Path(f'{drive}/Program Files/Steam/steamapps/common/Space Rangers HD A War Apart'),
                Path(f'{drive}/SteamLibrary/steamapps/common/Space Rangers HD A War Apart'),
                Path(f'{drive}/Games/Space Rangers HD A War Apart'),
            ):
                if c.exists():
                    return str(c)
        return ''

    def _start_worker(self, target, args=()):
        # Reserve and start under the same lock used by the close handler.
        with self._lock():
            if getattr(self, '_closing', False):
                self._cancel.set()
                return
            workers = self.__dict__.setdefault('_workers', set())
            workers.difference_update([t for t in workers if not t.is_alive()])
            thread = threading.Thread(target=target, args=args, daemon=False)
            thread.start()
            workers.add(thread)

    def _on_closing(self, window=None):
        with self._lock():
            with _JS_CONDITION:
                self._closing = True
                pending_js = getattr(self, '_pending_js', 0)
            self._cancel.set()
            self._paused.clear()
            active = [t for t in getattr(self, '_workers', ()) if t.is_alive()]
            if window is None or getattr(self, '_close_ready', False) or not (active or pending_js):
                return
            # EdgeChromium.evaluate_js waits for a GUI callback. Keep the event loop
            # alive until workers already inside it return, then close just once.
            if not getattr(self, '_close_pending', False):
                self._close_pending = True

                def close_after_workers():
                    deadline = time.monotonic() + _CLOSE_GRACE_SECONDS
                    for thread in active:
                        thread.join(max(0, deadline - time.monotonic()))
                    # Network reads can finish after the window closes. Only a
                    # JS call already in flight still needs the GUI event loop.
                    with _JS_CONDITION:
                        _JS_CONDITION.wait_for(lambda: not getattr(self, '_pending_js', 0))
                        self._close_ready = True
                    window.destroy()

                threading.Thread(target=close_after_workers, daemon=False).start()
            return False

    def _finish_close(self):
        # Also handle a GUI failure that bypassed the closing event.
        self._on_closing()
        for thread in getattr(self, '_workers', ()):
            thread.join()
        self._cleanup_downloads()

    def should_cancel(self):
        """Кооперативная точка отмены — И ПАУЗЫ. Ядро дёргает её в каждом цикле
        (по мегабайту скачивания, по файлу, между ретраями), поэтому пауза = просто
        не возвращать управление, пока игрок не нажмёт «Продолжить». Отмена во время
        паузы срабатывает сразу. Соединение может отвалиться по таймауту сервера —
        на возобновлении _with_retries перекачает текущую часть заново."""
        if getattr(self, '_closing', False):
            return True
        while self._paused.is_set() and not self._cancel.is_set():
            time.sleep(0.2)
        return self._cancel.is_set()

    def set_paused(self, val):
        """⏸ Пауза / ▶ продолжение текущей операции (кнопка в полосе прогресса)."""
        val = bool(val)
        if val:
            self._paused.set()
            self.log('⏸ Пауза — операция приостановлена.')
        else:
            self._paused.clear()
            self.log('▶ Продолжаю операцию.')
        self._emit('op_paused', {'paused': val})
        return {'ok': True, 'paused': val}

    def is_paused(self):
        return bool(self._paused.is_set())

    def _begin_op(self):
        """Сброс рантайм-состояния прогресса перед стартом любой операции."""
        self._paused.clear()
        self._parts_done = self._parts_total = 0
        self._parts_anonymous_done = 0
        self._last_parts_emit = 0
        with self._chunk_lock:
            self._chunk_prog.clear()
            self._chunk_sizes = {}

    def _download_dir(self):
        """Each launcher owns its temporary downloads outside the exe/game folder."""
        if getattr(self, '_download_tmp', None) is None:
            base = Path(os.environ.get('LOCALAPPDATA') or (Path.home() / 'AppData' / 'Local'))
            base = base / 'SRModsLauncher' / 'Temp'
            base.mkdir(parents=True, exist_ok=True)
            self._download_tmp = tempfile.TemporaryDirectory(prefix='download-', dir=str(base))
        return Path(self._download_tmp.name)

    def _cleanup_downloads(self):
        temporary = getattr(self, '_download_tmp', None)
        if temporary is not None:
            temporary.cleanup()
            self._download_tmp = None

    # ───────── состояние для фронта ─────────
    def get_state(self):
        """Полное начальное состояние: настройки, профили, тема."""
        if not self.profile.get('game_path'):
            self.profile['game_path'] = self._autofind_game()
        return {
            'theme': self.config.get('theme', 'dark'),
            'language': self.config.get('language', 'ru'),
            'interface_mode': 'classic' if self.config.get('interface_mode') == 'classic' else 'remaster',
            'add_selection': self.config.get('add_selection', {}),
            'tree_mode': self.config.get('tree_mode', 'folder'),
            'name_mode': self.config.get('name_mode', 'folder'),
            'log_verbose': self.config.get('log_verbose', False),
            'profiles': self.config.get('profiles', ['default']),
            'current_profile': self.current_profile,
            'game_path': self.profile.get('game_path', ''),
            'base': self.profile.get('base', ''),
            'repo': self._repo(),
            'has_token': bool(self._token()),
            'forks': self._forks_public(),
            'is_rwt': IS_RWT,
            'version': LAUNCHER_VERSION,
            'xenomods_version': XENOMODS_VERSION,
            'busy': self.busy,
            'tutorial_done': self.config.get('tutorial_done', False),
            'rail_collapsed': self.config.get('rail_collapsed', False),
            'simple_view': self.config.get('simple_view', False),
            'side_collapsed': self.config.get('side_collapsed', False),
            'simple_side_collapsed': self.config.get('simple_side_collapsed', True),
            'always_show_plan': self.config.get('always_show_plan', False),
            'show_hidden': self.config.get('show_hidden', False),
            'freeze_hidden': self.config.get('freeze_hidden', False),
            'desc_in_list': self.config.get('desc_in_list', False),
            'ui_scale': self.config.get('ui_scale', 100),
            'text_scale': self.config.get('text_scale', 100),
            'contrast': self.config.get('contrast', 100),
            'help_url': HELP_URL,
        }

    def _clean_stale_update(self):
        """Остался ли рядом скачанный <exe>.new.exe — значит прошлое автообновление не
        применилось (помощник не сработал). Сообщаем в журнал и убираем файл, иначе он
        лежит мёртвым грузом и следующая попытка выглядит так же молча."""
        if not FROZEN:
            return
        try:
            cur = Path(sys.executable).resolve()
            stale = cur.with_name(cur.stem + '.new.exe')
            if stale.exists():
                self.log('⚠ Прошлое обновление лаунчера не применилось — файл '
                         f'{stale.name} остался. Убрал его; попробуйте обновиться ещё раз.')
                stale.unlink()
        except Exception:
            pass

    def check_self_update(self):
        """Проверить, вышла ли новая версия самого лаунчера (state/launcher_release.json
        в репозитории). Возвращает {'ok','update','version','current','url','notes'}."""
        self._clean_stale_update()
        try:
            info = core._fetch_json(RELEASE_REF, self._repo(), self._token())
            self._launcher_repo(info)
            latest = self._launcher_tag(info)[1:]
            upd = _ver_tuple(latest) > _ver_tuple(LAUNCHER_VERSION)
        except Exception as e:
            return {'ok': False, 'update': False, 'error': str(e)}
        return {'ok': True, 'update': upd, 'version': latest,
                'current': LAUNCHER_VERSION, 'url': LAUNCHER_RELEASES,
                'notes': info.get('notes', ''),
                'can_auto': bool(FROZEN)}    # авто-обновление доступно только в .exe-сборке

    @staticmethod
    def _launcher_repo(info):
        if info.get('repo', LAUNCHER_REPO) != LAUNCHER_REPO:
            raise ValueError('Неизвестный репозиторий лаунчера')
        return LAUNCHER_REPO

    @staticmethod
    def _launcher_tag(info):
        ver = str(info.get('version', '')).strip()
        tag = ver if ver.startswith('v') else 'v' + ver
        if not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', tag) or info.get('tag', tag) != tag:
            raise ValueError('Неверная метка выпуска')
        return tag

    def download_self_update(self):
        """Скачать новую версию лаунчера и применить её (заменить .exe и перезапуститься).
        Только для frozen (.exe); в dev-режиме вернуть {'ok':False,'error':'dev'} — фронт
        откатится на открытие страницы релиза."""
        if not FROZEN:
            return {'ok': False, 'error': 'dev'}
        with self._lock():
            if self.busy:
                return {'ok': False, 'error': 'Уже идёт операция.'}
            self.busy = True
        self._cancel.clear()
        self._begin_op()
        self._emit('op_begin', {'name': 'Обновление лаунчера'})
        self._start_worker(self._self_update_worker)
        return {'ok': True}

    def _self_update_worker(self):
        import time
        info = {}
        try:
            info = core._fetch_json(RELEASE_REF, self._repo(), self._token())
            repo = self._launcher_repo(info)
            tag = self._launcher_tag(info)
            ver = tag[1:]
            if _ver_tuple(ver) <= _ver_tuple(LAUNCHER_VERSION):
                raise ValueError('Версия выпуска не новее установленной')
            want = 'SRModsLauncher-RWT.exe' if IS_RWT else 'SRModsLauncher.exe'
            self.log(f'Смотрю, что за новая версия лаунчера ({tag}) …')
            rel = core.release_by_tag(repo, tag, self._token())
            assets = rel.get('assets', [])
            asset = next((a for a in assets if a.get('name') == want), None)
            if not asset:
                raise RuntimeError(f'в релизе нет {want}')
            cur = Path(sys.executable).resolve()
            newexe = cur.with_name(cur.stem + '.new.exe')
            if newexe.exists():
                newexe.unlink()
            mb = (asset.get('size') or 0) / (1 << 20)
            self.log(f'Скачиваю {asset["name"]} ({mb:.0f} МБ) …')

            def pcb(done, tot):
                self._emit('progress', {'pct': round(done / tot * 100) if tot else 0,
                                        'mode': 'pct'})
            try:
                digest = asset.get('digest') or ''
                if not re.fullmatch(r'sha256:[0-9a-fA-F]{64}', digest):
                    raise RuntimeError('GitHub не вернул SHA-256 файла')
                core.download_asset(asset, self._token(), str(newexe),
                                    progress_cb=pcb, should_cancel=self.should_cancel)
                if newexe.stat().st_size < (1 << 20):
                    raise RuntimeError('скачанный файл слишком мал или повреждён')
                if core.file_sha256(newexe) != digest[7:].lower():
                    raise RuntimeError('SHA-256 скачанного файла не совпадает с GitHub')
                core._check_cancel(self.should_cancel)
                core.spawn_self_replace(cur, newexe, self.log)
            except BaseException:
                newexe.unlink(missing_ok=True)
                raise
            self._emit('op_end', {'status': 'Перезапуск…'})
            self._emit('self_update_applying', {'version': ver})
            self.log(f'Обновление до v{ver} готово. Лаунчер перезапускается…')
            time.sleep(1.3)                       # дать фронту показать сообщение
            try:
                if _WINDOW:
                    _WINDOW.destroy()
            except Exception:
                pass
            os._exit(0)                            # жёсткий выход → освобождаем .exe для замены
        except core.OperationCancelled:
            self.log('Обновление отменено.')
            self._emit('op_end', {'status': 'Отменено'})
            self.busy = False
        except Exception as e:
            self.log(f'Не удалось обновить автоматически: {e}. Откройте страницу релиза вручную.')
            self._emit('op_end', {'status': 'Ошибка'})
            self._emit('self_update_failed', {'url': LAUNCHER_RELEASES})
            self.busy = False

    # ───────── сборка дерева ─────────
    def _tree_mode(self):
        return self.config.get('tree_mode', 'folder')

    def _section_of(self, mid):
        if mid not in self._sections:
            p = self._mods_dir() / mid.replace('/', os.sep) / 'ModuleInfo.txt'
            self._sections[mid] = core.read_module_section(p) if p.exists() else ''
        sec = self._sections[mid]
        if not sec:                         # не установлен — раздел из каталога (чтобы мод,
            ce = self._catalog_entry(mid)   # добавленный «по названию», попал в свою группу,
            sec = (ce.get('section') if ce else '') or ''   # а не в «прочее» вверху списка
        return sec

    def _name_of(self, mid):
        """Имя мода как в игре — поле Name из ModuleInfo (диск, кэш). Фолбэк:
        имя варианта из каталога, затем имя папки. Для режима «Имя из ModuleInfo»."""
        if mid == BASE_MOD:
            return BASE_MOD_SHORT             # псевдо-мод: ModuleInfo у него нет
        if mid not in self._names:
            p = self._mi_path(mid)
            nm = ''
            if p.exists():
                nm = (core.module_card(p) or {}).get('name', '')
            if not nm:
                ce = self._catalog_entry(mid)
                nm = (ce.get('name') if ce else '') or ''
            self._names[mid] = core._strip_color(nm) if nm else mid.split('/')[-1]
        return self._names[mid]

    def _disk_name(self, mid):
        """Name из ModuleInfo, прочитанный С ДИСКА; '' если мода на диске нет.

        В отличие от _name_of (фолбэк: каталог → имя папки) годится для вопроса «какой
        вариант СТОИТ». У Pol/Shu каталожное имя совпадает с именем папки, поэтому фолбэк
        назначал «установленным» базовый (Shu-)вариант даже на чистой игре: на профиле
        «Свободной Бухты» мод показывался с меткой и датой original/universe, хотя её
        redux-версия едет под @Pol-ключом."""
        cache = getattr(self, '_disk_names', None)
        if cache is None:
            cache = self._disk_names = {}
        if mid not in cache:
            try:
                p = self._mi_path(mid)
                nm = (core.module_card(p) or {}).get('name', '') if p.exists() else ''
            except Exception:
                nm = ''
            cache[mid] = core._strip_color(nm) if nm else ''
        return cache[mid]

    def _mi_path(self, mid):
        return self._mods_dir() / mid.replace('/', os.sep) / 'ModuleInfo.txt'

    def _catalog_entry(self, mid):
        """Запись каталога по mid (точно или по короткому имени). None если нет."""
        cat = self._catalog_cache or {}
        if mid in cat:
            return cat[mid]
        leaf = mid.split('/')[-1]
        return next((v for k, v in cat.items() if k.split('/')[-1] == leaf), None)

    def _variant_index(self):
        """base-id → [ключи каталога вариантов] и короткое-имя → [ключи] (фолбэк). Кэш.
        Пустой каталог (ещё не загружен) НЕ кэшируем — иначе бейджи навсегда пустые."""
        cat = self._catalog_cache
        if not cat:
            return {}, {}
        if self._camps_idx is None:
            by_base, by_leaf = {}, {}
            for k in cat:
                b = k.split('@', 1)[0]
                by_base.setdefault(b, []).append(k)
                by_leaf.setdefault(b.split('/')[-1], []).append(k)
            self._camps_idx = (by_base, by_leaf)
        return self._camps_idx

    def _variant_keys(self, mid):
        """Ключи каталога всех вариантов папки mid (base + @-сиблинги). [] если нет."""
        by_base, by_leaf = self._variant_index()
        base = mid.split('@', 1)[0]
        return by_base.get(base) or by_leaf.get(base.split('/')[-1]) or []

    @staticmethod
    def _entry_camps(e):
        return {v['source'].split('/')[0] for v in e.get('variants', [])
                if '/' in (v.get('source') or '')}

    def _camp_member_mids(self, camp):
        """Folder-id всех модов каталога, у которых есть вариант этой сборки — чтобы
        развернуть добавленный «вся сборка» в реальные моды в дереве (превью того, что
        поставится), а не показывать одной строкой «★ вся сборка» вверху списка."""
        cat = self._catalog_cache or {}
        out = set()
        for k, e in cat.items():
            if camp in self._entry_camps(e):
                out.add(k.split('@', 1)[0])
        return out

    def _camp_skips(self, entries=None):
        """{mid, …} — моды, УБРАННЫЕ игроком из добавленных сборок (поле 'skip' у записи
        type='camp').

        Мод из развёрнутой сборки не имеет своей записи профиля: его строка в дереве —
        это `p{idx}#{mid}` той же записи. Раньше «Убрать из профиля» на такой строке
        удаляло ВСЮ запись сборки (диалог при этом честно писал «1 позиция», а из списка
        исчезали все её моды — жалоба тестера). Теперь мод заносится в skip записи.

        Мод выпадает из набора, только если он убран во ВСЕХ добавленных сборках, где он
        состоит (иначе он всё равно приедет из второй сборки — и строка в дереве
        осталась бы). Явное добавление мода отдельной записью (desc/unit) сильнее skip."""
        prof = self.profile.get('mods', [])
        rows = prof if entries is None else entries
        camp_rows = [m for m in rows if m.get('type') == 'camp'
                     and (m.get('part') or PART_ALL) != PART_BASE]
        want = set()
        for m in camp_rows:
            want |= set(m.get('skip') or ())
        if not want:
            return set()
        members, out = {}, set()
        for mid in want:
            for m in camp_rows:
                mem = members.setdefault(m.get('camp'),
                                         self._camp_member_mids(m.get('camp')))
                if mid in mem and mid not in set(m.get('skip') or ()):
                    break                      # эта сборка мод всё равно принесёт
            else:
                out.add(mid)
        explicit = {m.get('id') for m in prof if m.get('type') == 'desc' and m.get('id')}
        explicit |= {m.get('mod') for m in prof if m.get('type') == 'unit' and m.get('mod')}
        return out - explicit

    def _camp_variant_entry(self, mid, camp):
        """Запись каталога варианта папки mid, релевантного сборке camp: у папки Pol/Shu
        (напр. ShusRangers/ShuNukes) под redux канон — @PolNukes, под original/universe —
        базовый ShuNukes. Возвращает (ключ, запись) или None. Для показа в диалоге
        добавления «Сборка→Пак→Мод»: имя/описание берём у варианта ЭТОЙ сборки, а не у
        первого попавшегося (Shu-)варианта."""
        cat = self._catalog_cache or {}
        keys = self._variant_keys(mid)
        if not keys:
            e = self._catalog_entry(mid)
            return (mid, e) if e else None
        match = [k for k in keys if camp in self._entry_camps(cat.get(k) or {})]
        pick = match[0] if match else (mid if mid in cat else keys[0])
        return (pick, cat.get(pick) or {})

    def _disk_files(self, mid):
        """Файлы установленного мода mid с диска {install_rel: sha} из индекса. {} если нет."""
        m = ((self._disk_index or {}).get('mods') or {}).get(mid) or {}
        return {rel: f['sha'] for rel, f in (m.get('files') or {}).items()}

    def _installed_source_key(self, mid, sv=None):
        """Синтетический ключ '<base>#<source>' ИСТОЧНИКА versions_differ-мода, чьи файлы
        лучше всего совпадают с тем, что реально лежит на диске (cover, match). Имена
        вариантов у versions_differ совпадают (по ModuleInfo Name не различить) — детект
        только по байтам, стиль _best_unit_files/pick_disk_variant. None, если данных нет
        (каталог/манифесты ещё не прогреты — не форсируем сетевую загрузку в рендере)."""
        sv = sv if sv is not None else self._source_variants(mid)
        if not sv:
            return None
        disk = self._disk_files(mid)
        unit_maps = self._pub_cache_all            # только прогретый кэш, без форс-загрузки
        if not disk or unit_maps is None:
            return None
        best, best_score = None, (0, 0)
        for key, src, _v in sv:
            fmap = self._variant_files(mid, unit_maps, src)
            if not fmap:
                continue
            cover = sum(1 for r in fmap if r in disk)
            match = sum(1 for r, s in fmap.items() if disk.get(r) == s)
            score = (match, cover)
            if score > best_score:
                best_score, best = score, key
        return best                                # None, если ни один вариант не лёг на диск

    def _installed_variant_key(self, mid):
        """Ключ каталога/источника ИМЕННО установленного варианта папки mid. Pol/Shu —
        по ModuleInfo Name (папка общая, на диске один вариант). versions_differ (имена
        совпадают) — по совпадению файлов с диском (_installed_source_key). None, если не
        определить."""
        cat = self._catalog_cache or {}
        if '@' in mid and mid in cat:
            return mid                               # явный вариант
        sv = self._source_variants(mid)
        if sv:                                       # versions_differ → различаем по байтам
            return self._installed_source_key(mid, sv)
        cands = self._variant_keys(mid)
        if len(cands) == 1:
            return cands[0]
        if not cands:
            return None
        nm = self._disk_name(mid)                    # ТОЛЬКО реально лежащее на диске:
        if not nm:                                   # иначе имя папки «назначало» вариант
            return None                              # неустановленному моду
        for k in cands:
            if (cat[k].get('name') or '') == nm:
                return k
        return None

    def _camps_of(self, mid):
        """Метки сборок ИМЕННО установленного варианта mid. Папка Pol/Shu общая, но на
        диске один вариант → по ModuleInfo Name берём камп(ы) его записи (Pol→redux,
        Shu→uni/orig). Если вариант не определён — объединение всех вариантов папки.

        Если игрок ЯВНО выбрал вариант в переключателе (profile['variants']) — метка
        следует ЗА выбором сразу, ещё до перекачки: «я выбрал мод с другой меткой —
        метка должна обновиться». Иначе — по установленному на диске варианту."""
        cat = self._catalog_cache or {}
        if not cat or not mid:
            return []
        chosen = (self.profile.get('variants') or {}).get(mid.split('@', 1)[0])
        # versions_differ: метка = камп ВЫБРАННОГО источника (или дефолтного варианта)
        if self._source_variants(mid):
            _, src = self._variant_ref(self._chosen_variant(mid))
            return [src.split('/')[0]] if src and '/' in src else []
        # не выбирал и на диске нет → метка того варианта, который ПОСТАВИТСЯ (вариант
        # сборки набора), а не объединение всех: игрок с «Свободной Бухтой» видел ORIG/UNI
        # у мода, чья redux-версия едет под @Pol-ключом
        key = (chosen if (chosen and chosen in cat)
               else self._installed_variant_key(mid) or self._active_variant_key(mid))
        if key and key in cat:
            return sorted(self._entry_camps(cat[key]))
        camps = set()
        for k in self._variant_keys(mid):            # фолбэк: объединение
            camps |= self._entry_camps(cat[k])
        return sorted(camps)

    # ───────── выбор варианта Pol/Shu в общей папке ─────────
    def _active_variant_key(self, mid):
        """Активный каталожный (@-)ключ папки mid: явный выбор игрока → установленный на
        диске (по ModuleInfo Name) → вариант сборки набора → base. Считается БЕЗ
        _chosen_variant/_installed_variant_key: те сами опираются на источники варианта
        (_source_variants), и обращение к ним отсюда дало бы рекурсию."""
        cat = self._catalog_cache or {}
        base = mid.split('@', 1)[0]
        keys = self._variant_keys(mid)
        if len(keys) < 2:
            return keys[0] if keys else base
        ch = (self.profile.get('variants') or {}).get(base)
        if ch:
            k = self._variant_ref(ch)[0]
            if k in keys:
                return k
        nm = self._disk_name(mid)                    # что реально лежит на диске
        for k in keys:
            if nm and (cat[k].get('name') or '') == nm:
                return k
        camp = getattr(self, '_inst_base_camp', None) or self._profile_camp_hint()
        if camp:
            for k in keys:
                if camp in self._entry_camps(cat[k]):
                    return k
        return base if base in cat else sorted(keys)[0]

    def _source_variants(self, mid):
        """versions_differ-мод с НЕСКОЛЬКИМИ источниками (один и тот же мод в разных паках
        с разными билдами, напр. Huk'sShit/Mod_Interface из solyanka/huk/universe):
        синтетические варианты по ИСТОЧНИКУ. Возвращает [(key, source, subentry)],
        key = '<каталожный ключ>#<source>'. [] если у варианта один источник.

        Источники берутся у АКТИВНОГО @-ключа, а не у base. Раньше наличие @-сиблинга
        (Pol/Shu) выключало эту схему целиком, а таких «гибридов» в каталоге 28 (вся
        ShusRangers + OtherMods/SR1Equipment): Shu-ключ раздаётся и в original, и в
        universe, а redux даёт Pol-ключ. Игрок не мог выбрать версию (orig↔uni), дата в
        списке всегда бралась у default_source (=original), хотя при установке universe
        на диск ложилась свежая версия, и пин источника для них не работал."""
        cat = self._catalog_cache or {}
        akey = self._active_variant_key(mid)
        e = cat.get(akey)
        if not e or not e.get('versions_differ'):
            return []
        subs = [v for v in (e.get('variants') or []) if v.get('source')]
        if len(subs) < 2:
            return []
        return [(f'{akey}#{v["source"]}', v['source'], v) for v in subs]

    def _source_variants_key(self, key):
        """То же, но для КОНКРЕТНОГО каталожного ключа (нужно переключателю: кнопки не
        должны прыгать при смене активного варианта)."""
        e = (self._catalog_cache or {}).get(key)
        if not e or not e.get('versions_differ'):
            return []
        subs = [v for v in (e.get('variants') or []) if v.get('source')]
        if len(subs) < 2:
            return []
        return [(f'{key}#{v["source"]}', v['source'], v) for v in subs]

    def _fix_children_map(self, packs=None):
        """'camp/parent' -> {'camp/fix', …}: фикс-юниты, свёрнутые агрегатором в
        дескриптор родителя (fix_parent). Нужны везде, где набор источников мода
        сужается: фикс — это оверлей сборки, а не альтернативная версия мода."""
        packs = packs if packs is not None else self._get_packs(self._token())
        out = {}
        for pk, pv in packs.items():
            fp = pv.get('fix_parent')
            if fp:
                out.setdefault(f"{pv.get('camp')}/{fp}", set()).add(pk)
        return out

    def _pinned_sources(self, packs=None):
        """{mod_id: {'camp/unit', …}} — моды, у которых игрок ЯВНО выбрал источник.

        Мод может ехать в нескольких паках одной сборки (DrKlesMod: авторская раздача
        `drkles_mod` load_order 50 и копия постарше внутри сборника `community_mods`
        load_order 150). Установка сборки сливает юниты по load_order, поэтому копия
        из сборника ложилась поверх выбранной — игрок видел в карточке 11.11.2025, а на
        диске получал 07.04.2025, и детект молчал, потому что целился в тот же слитый
        набор. Явный выбор версии (синтетический ключ '<base>#<source>') сужает набор
        источников этого мода до выбранного (+ его фикс-дети) — и в детекте, и при
        установке сборки. '@'-варианты (Pol/Shu) не трогаем: там ключ каталожный, выбор
        живёт внутри одного юнита и разруливается дескриптором."""
        packs = packs if packs is not None else self._get_packs(self._token())
        kids = self._fix_children_map(packs)
        out = {}
        for mid, choice in (self.profile.get('variants') or {}).items():
            if not choice or '#' not in choice:
                continue
            _, src = self._variant_ref(choice)
            if not src:
                continue
            out[mid] = {src} | kids.get(src, set())
        return out

    def _variant_ref(self, key):
        """Разобрать ключ варианта в (base_key, source). Реальный каталожный ключ →
        (key, default_source); синтетический '<base>#<source>' → (base, source)."""
        cat = self._catalog_cache or {}
        if key and '#' in key and key.rsplit('#', 1)[0] in cat:
            base, src = key.rsplit('#', 1)
            return base, src
        e = cat.get(key) or {}
        return (key, e.get('default_source')) if key in cat else (key, None)

    def _variant_sub(self, key):
        """Под-запись variants[] для варианта key (для карточки/имени/зависимостей).
        Для реального каталожного ключа — сам cat[key]."""
        cat = self._catalog_cache or {}
        if key in cat:
            return cat[key]
        base, src = self._variant_ref(key)
        e = cat.get(base) or {}
        for v in e.get('variants', []):
            if v.get('source') == src:
                return {**e, **v, 'source': src}     # мета берём с базы, уточняем вариантом
        return e

    def _pack_by_name(self, unit):
        """Пак по короткому имени (без camp/) из кэша packs. None, если нет."""
        for p in (getattr(self, '_packs_cache', None) or {}).values():
            if p.get('name') == unit:
                return p
        return None

    def _pack_family(self, unit):
        """Корень «семейства» пака: фикс-пак сворачивается к своему base (fix_parent),
        независимый пак — сам себе семья. Так installer+его fixes = ОДНА кнопка, а разные
        паки разных авторов в одной сборке (huk_mods/solyanka_main) — РАЗНЫЕ кнопки."""
        fp = getattr(self, '_fixparent', None) or {}
        seen = set()
        while unit in fp and unit not in seen:
            seen.add(unit)
            unit = fp[unit]
        return unit

    def _pack_short(self, unit):
        """Короткая метка пака для кнопки-варианта (первое слово display_name: «Huk»,
        «Солянка», «Original»). Фолбэк — имя пака."""
        p = self._pack_by_name(unit)
        dn = ((p or {}).get('display_name') or '').strip()
        return dn.split()[0] if dn else unit

    def _variant_groups(self, mid, sv=None):
        """Группы источников versions_differ-мода: одна кнопка на (сборка, семейство-паков).
        [{'camp','family','key','sources':[src...]}], key = канонический источник группы
        (default_source → фикс-пак → алфавит). installer+fixes одной дистрибуции схлопнуты,
        РАЗНЫЕ паки одной сборки (Huk/Солянка) — отдельными группами. [] если не versions_differ."""
        sv = sv if sv is not None else self._source_variants(mid)
        if not sv:
            return []
        groups, order = {}, []
        for k, s, _v in sv:
            if '/' not in s:
                continue
            camp, unit = s.split('/', 1)
            gk = (camp, self._pack_family(unit))
            if gk not in groups:
                groups[gk] = []; order.append(gk)
            groups[gk].append((k, s))
        # default_source берём у ТОГО ключа, из которого построены sv (у @-варианта он
        # свой): mid здесь — папка, а варианты могут принадлежать @-сиблингу.
        ds = ((self._catalog_cache or {}).get(sv[0][0].rsplit('#', 1)[0]) or {}).get('default_source')
        ver_of = {s: (v or {}).get('version') for _k, s, v in sv}   # источник → хэш-версия
        out, seen_cv = [], {}
        for (camp, fam) in order:
            inc = groups[(camp, fam)]
            key = next((k for k, s in inc if s == ds), None)
            if key is None:
                key = next((k for k, s in inc if s.split('/')[-1].endswith('_fixes')), None)
            if key is None:
                key = sorted(inc, key=lambda x: x[1])[0][0]
            rep_src = key.rsplit('#', 1)[1] if '#' in key else key
            ver = ver_of.get(rep_src)
            # схлопнуть в рамках ОДНОЙ сборки группы с ИДЕНТИЧНЫМ содержимым (совпал хэш-
            # версии): один и тот же билд мода, лежащий в двух паках сборки (напр.
            # PBFairanGraphics одинаков в fairans_vision_redux и redux_base_installer) —
            # это ОДНА кнопка, а не две (отзыв 4.1).
            prev = seen_cv.get((camp, ver)) if ver is not None else None
            if prev is not None:
                if any(s == ds for _k, s in inc) and not any(s == ds for s in prev['sources']):
                    prev['key'], prev['family'] = key, fam        # каноничная копия — с default_source
                prev['sources'] = prev['sources'] + [s for _k, s in inc]
                continue
            g = {'camp': camp, 'family': fam, 'key': key,
                 'sources': [s for _k, s in inc], 'version': ver}
            if ver is not None:
                seen_cv[(camp, ver)] = g
            out.append(g)
        return out

    @staticmethod
    def _group_of_source(groups, src):
        """Группа, которой принадлежит источник src (или её синтетический key). None."""
        if not src:
            return None
        for g in groups:
            if src in g['sources'] or g['key'] == src:
                return g
        return None

    def _variants_of(self, mid):
        """Список вариантов папки mid для переключателя: [{key,name,camps}]. Пусто, если
        вариант один. Покрывает и Pol/Shu (@-ключи), и versions_differ (по источникам)."""
        cat = self._catalog_cache or {}
        keys = self._variant_keys(mid)
        if len(keys) > 1:
            # Pol/Shu: кнопка на каждый @-ключ, а у ключа, который сам раздаётся в
            # нескольких сборках (гибрид — вся ShusRangers, SR1Equipment), — кнопка на
            # каждую его сборку. Иначе выбрать между original- и universe-версией Shu-мода
            # было нельзя вовсе. Кнопки строятся по КЛЮЧАМ (а не по активному варианту),
            # чтобы набор не менялся при переключении.
            out = []
            for k in sorted(keys):
                e = cat.get(k) or {}
                nm = e.get('name') or k.split('/')[-1]
                groups = self._variant_groups(k, self._source_variants_key(k))
                if len(groups) > 1:
                    for g in groups:
                        out.append({'key': g['key'], 'name': nm, 'camps': [g['camp']],
                                    'dual': True})    # подпись = имя варианта + сборка
                else:
                    out.append({'key': k, 'name': nm,
                                'camps': sorted(self._entry_camps(e))})
            if len(out) < 2:
                return []
            out.sort(key=lambda v: (v['name'], v['camps']))
            return out
        sv = self._source_variants(mid)
        if sv:                                        # versions_differ: одна кнопка на ГРУППУ
            groups = self._variant_groups(mid, sv)
            out = [{'key': g['key'], 'name': self._pack_short(g['family']),
                    'camps': [g['camp']], 'by_camp': True} for g in groups]
            # развести совпавшие короткие метки в одной сборке (напр. два разных пака
            # «Солянка» с РАЗНЫМИ билдами LEOGraphicsMod → обе кнопки «Солянка») — берём
            # полное имя пака, чтобы игрок различал варианты (отзыв 4).
            from collections import Counter
            dup = Counter((o['camps'][0], o['name']) for o in out)
            for o, g in zip(out, groups):
                if dup[(o['camps'][0], o['name'])] > 1:
                    full = ((self._pack_by_name(g['family']) or {}).get('display_name') or '').strip()
                    if full:
                        o['name'] = full
            # при неоднозначности сборки (две redux-кнопки huk/solyanka) фронт покажет
            # name; при одной группе на сборку — бейдж сборки (variantLabel сам решает)
            out.sort(key=lambda x: (x['camps'][0], x['name']))
            return out
        return []

    def _source_info(self, mid):
        """Откуда взялся мод: сборка + пак(и), чьи файлы лежат в его папке. Для карточки
        (отзыв 5: «добавь инфу, из какого пака был мод установлен»).

        Источник = выбранный/установленный вариант (`_chosen_variant` → `camp/unit`), плюс
        фикс-паки этой же сборки, которые агрегатор сворачивает в тот же набор файлов
        (fix_parent → родитель): по факту мод «собран» из базы + фиксов, и честнее
        показать всю цепочку, а не только базовый пак. Порядок — load_order (как ставится).
        None, если каталог/паки ещё не прогреты. Сети не трогает."""
        if not mid:
            return None
        cat = self._catalog_cache or {}
        if not cat:
            return None
        base = mid.split('@', 1)[0]
        key = self._chosen_variant(mid) or self._installed_variant_key(mid) or ''
        _bk, src = self._variant_ref(key) if key else (None, None)
        if not src:
            src = ((cat.get(key) or cat.get(base) or {}).get('default_source') or '')
        if not src or '/' not in src:
            return None
        camp, unit = src.split('/', 1)
        packs = getattr(self, '_packs_cache', None) or {}

        def fam(u):                                  # цепочка фикс-паков → базовый пак
            seen = set()
            fp = getattr(self, '_fixparent', None) or {}
            while u in fp and u not in seen:
                seen.add(u); u = fp[u]
            return u

        root = fam(unit)
        umaps = getattr(self, '_pub_cache_all', None)   # прогретые карты (без загрузки)
        chain = []
        for k, p in packs.items():
            nm = p.get('name') or k.split('/')[-1]
            if p.get('camp') != camp or fam(nm) != root:
                continue
            if nm != unit and umaps is not None:
                # фикс-пак семьи показываем, только если он ДЕЙСТВИТЕЛЬНО несёт файлы
                # этого мода (redux_fixes правит не всё подряд)
                if not self._variant_files(mid.split('@', 1)[0], umaps, f'{camp}/{nm}'):
                    continue
            chain.append((k, p))
        chain.sort(key=lambda kp: (kp[1].get('load_order') or 0, kp[0]))
        role_ru = {'base': 'основа', 'fix': 'фиксы', 'fixes': 'фиксы'}
        out = [{'unit': p.get('name') or k.split('/')[-1],
                'title': (p.get('display_name') or '').strip() or (p.get('name') or ''),
                'role': role_ru.get(p.get('tier') or p.get('role') or '', '')}
               for k, p in chain]
        if not out:                                  # паки не прогреты — хотя бы имя юнита
            out = [{'unit': unit, 'title': unit, 'role': ''}]
        return {'camp': camp, 'source': src, 'packs': out,
                'choice': len(self._variants_of(mid) or []) > 1}

    def _dev_date(self, mid):
        """Дата последнего изменения файлов мода РАЗРАБОТЧИКОМ (из каталога/манифеста), а не
        дата установки на диск. Для versions_differ — mtime ВЫБРАННОГО варианта (у фикс-пака
        с более новым файлом дата свежее); иначе — mtime записи каталога. None, если данных
        нет (старые манифесты без mtime → лаунчер откатывается на дату файлов на диске)."""
        if not mid:
            return None
        cat = self._catalog_cache or {}
        if self._source_variants(mid):
            sub = self._variant_sub(self._chosen_variant(mid)) or {}
            mt = sub.get('mtime')
        else:
            key = self._chosen_variant(mid) or mid.split('@', 1)[0]
            mt = (cat.get(key) or cat.get(mid.split('@', 1)[0]) or {}).get('mtime')
        try:
            return int(mt) if mt else None
        except (TypeError, ValueError):
            return None

    def _display_date(self, mid, disk_iso):
        """Дата мода для списка: предпочитаем дату РАЗРАБОТЧИКА (из каталога), иначе —
        дату файлов на диске (дата установки). Форматируем единообразно (fmt_date)."""
        dev = self._dev_date(mid)
        if dev:
            return fmt_date(datetime.fromtimestamp(dev).isoformat())
        return fmt_date(disk_iso)

    def _chosen_variant(self, mid):
        """Выбранный игроком вариант папки mid (profile['variants']) или, если не
        выбирал, — установленный на диске / дефолтный. '' если не определить."""
        cat = self._catalog_cache or {}
        base = mid.split('@', 1)[0]
        ch = (self.profile.get('variants') or {}).get(base)
        sv = self._source_variants(mid)
        if not sv and ch and ch in cat:
            return ch
        if sv:                                        # versions_differ: одна кнопка на ГРУППУ
            groups = self._variant_groups(mid, sv)
            if not groups:
                return sv[0][0]
            # активная группа: явный выбор игрока → установленный источник → default_source.
            # Возвращаем канонический key группы, чтобы совпал с одной из кнопок переключателя.
            # Выбором ИСТОЧНИКА считаем только синтетический ключ: у гибрида (@-вариант,
            # который сам раздаётся в двух сборках) чистый каталожный ключ означает выбор
            # Pol/Shu, а источник для него ещё надо определить фолбэками ниже.
            ch_src = ch.rsplit('#', 1)[1] if (ch and '#' in ch
                                              and ch.rsplit('#', 1)[0] in cat) else None
            g = self._group_of_source(groups, ch_src)
            if g is None:
                inst = self._installed_variant_key(mid)
                g = self._group_of_source(groups, self._variant_ref(inst)[1] if inst else None) if inst else None
            # холодный фолбэк: пока установленный источник не определён (кэш не прогрет),
            # предпочитаем вариант СБОРКИ игрока, а не глобальный default_source
            if g is None and getattr(self, '_inst_base_camp', None):
                g = next((x for x in groups if x['camp'] == self._inst_base_camp), None)
            # ...а у новичка на ЧИСТОЙ игре установленной базы ещё нет — тогда сборку задаёт
            # НАБОР: игрок уже добавил «Свободную Бухту», а карточки показывали вариант чужой
            # сборки из глобального default_source (жалоба «выбираю одну сборку — по дефолту
            # моды с меткой другой»). Профиль здесь авторитетнее каталога.
            if g is None:
                pc = self._profile_camp_hint()
                if pc:
                    g = next((x for x in groups if x['camp'] == pc), None)
            if g is None:
                akey = sv[0][0].rsplit('#', 1)[0]     # ds активного @-ключа, не базового
                g = self._group_of_source(groups, (cat.get(akey) or {}).get('default_source'))
            return (g or groups[0])['key']
        # Pol/Shu без выбора и без диска: активным считаем вариант СБОРКИ набора — иначе
        # метка (по _active_variant_key) и дата/карточка (по базовому ключу) расходились:
        # «REDUX» в строке и дата original-версии рядом
        if len(self._variant_keys(mid)) > 1:
            return self._installed_variant_key(mid) or self._active_variant_key(mid) or ''
        return self._installed_variant_key(mid) or ''

    def set_variant(self, mid, key):
        """Игрок выбрал вариант key для папки mid. Если он отличается от установленного —
        помечаем мод как требующий обновления (перекачки); иначе снимаем пометку."""
        r = self._set_variant_nosave(mid, key)
        if not r.get('ok'):
            return r
        self._save_profile()
        self._emit('tree_dirty')
        return {'ok': True}

    def _set_variant_nosave(self, mid, key):
        """Тело set_variant без записи профиля и без tree_dirty — чтобы массовое
        переключение (set_variants_camp) сохраняло и перерисовывало ОДИН раз."""
        cat = self._catalog_cache or {}
        base = mid.split('@', 1)[0]
        # допустимы синтетические ключи ЛЮБОГО @-варианта папки: у гибрида кнопка чужого
        # варианта («ShuDomiks · UNI» при активном PolDomiks) обязана приниматься
        sv_keys = {k for k, _s, _v in self._source_variants(mid)}
        for vk in self._variant_keys(mid):
            sv_keys |= {k for k, _s, _v in self._source_variants_key(vk)}
        if key not in cat and key not in sv_keys:
            return {'ok': False, 'error': 'Неизвестный вариант.'}
        self.profile.setdefault('variants', {})[base] = key
        installed = self._installed_variant_key(mid)
        # различаем варианты по ИСТОЧНИКУ (у versions_differ имена совпадают, по имени
        # не отличить); source отсутствует → считаем «другим», т.е. предлагаем перекачку
        want_k, want_src = self._variant_ref(key)
        inst_k, inst_src = self._variant_ref(installed) if installed else (None, None)
        sv_w = self._source_variants_key(want_k)
        if installed and want_k != inst_k:
            differ = True                     # другой Pol/Shu-вариант — это другой мод
        elif sv_w:
            # кнопка = группа (сборка+семейство паков) → перекачка нужна при СМЕНЕ ГРУППЫ:
            # смена сборки ИЛИ смена независимого пака внутри сборки (Huk↔Солянка), но НЕ
            # смена installer↔fixes одной дистрибуции (они в одной группе)
            groups = self._variant_groups(mid, sv_w)
            gw = self._group_of_source(groups, want_src)
            gi = self._group_of_source(groups, inst_src)
            differ = (gw is not None and gw is not gi)
        else:
            differ = (key != installed and want_src != inst_src)
        if differ:
            self._updates[base] = {'n': 1, 'variant': key,
                                   'camp': (want_src.split('/')[0] if want_src else None)}
        else:
            self._updates.pop(base, None)
        return {'ok': True, 'differ': differ}

    def set_variants_camp(self, camp, mids, preview=False):
        """Массово перевести версии модов на сборку camp («бегать по списку и везде тыкать
        redux» — жалоба игрока). Трогаем ТОЛЬКО versions_differ (синтетические ключи
        '<base>#<source>'): у них варианты — это одна и та же папка из разных паков, и
        выбор сборки объективен. '@'-варианты (Pol/Shu) — сознательный выбор игрока между
        РАЗНЫМИ модами, массово их не переключаем.

        preview=True — ничего не менять, вернуть список того, что поменялось бы.
        Возвращает {ok, items:[{mid,name,from,to}], redownload, skipped} — redownload
        считает моды, которым смена группы даст перекачку, skipped объясняет НЕтронутые
        (раньше они молча пропускались: «а чё оно не всё перетыкивает?»)."""
        if not camp:
            return {'ok': False, 'error': 'Не указана сборка.'}
        if self._catalog_cache is None:
            return {'ok': False, 'error': 'Каталог ещё загружается — повторите через секунду.'}
        items, changed = [], []
        skipped = {'variant': 0, 'no_version': 0, 'already': 0}
        for mid in (mids or []):
            groups = self._variant_groups(mid)
            g = next((x for x in groups if x['camp'] == camp), None) if groups else None
            if g is None:
                # версия этой сборки может существовать под ДРУГИМ Pol/Shu-вариантом
                # (redux-версия Shu-мода едет как @PolX) — массово его не переключаем,
                # но и молчать нельзя: игрок видит «переключилось не всё».
                kv = self._camp_variant_entry(mid, camp)
                if not kv:
                    skipped['no_version'] += 1
                elif kv[0] != self._active_variant_key(mid):
                    skipped['variant'] += 1
                else:
                    skipped['already'] += 1
                continue
            cur = self._chosen_variant(mid)
            if cur == g['key']:
                skipped['already'] += 1
                continue
            cur_g = self._group_of_source(groups, self._variant_ref(cur)[1] if cur else None)
            items.append({'mid': mid, 'name': (self._variant_sub(g['key']) or {}).get('name')
                          or mid.split('/')[-1],
                          'from': (cur_g or {}).get('camp') if cur_g else '',
                          'to': camp})
            changed.append((mid, g['key']))
        if preview:
            return {'ok': True, 'items': items, 'count': len(items), 'skipped': skipped}
        redownload = 0
        for mid, key in changed:
            r = self._set_variant_nosave(mid, key)
            if r.get('ok') and r.get('differ'):
                redownload += 1
        if changed:
            self._save_profile()
            self.log(f'Версии модов переведены на сборку «{camp_title(camp)}»: {len(changed)}.')
            self._emit('tree_dirty')
        if skipped['variant']:
            self.log(f'Не тронул {skipped["variant"]} '
                     f'{core.plural_mods(skipped["variant"])}: у них версия этой сборки '
                     f'идёт под другим именем (Pol/Shu) — такое переключаете только вы сами.')
        return {'ok': True, 'count': len(changed), 'redownload': redownload,
                'skipped': skipped}

    @staticmethod
    def _variant_files(mid, unit_maps, source):
        """Файлы мода mid из КОНКРЕТНОГО источника source (для нацеливания на выбранный
        вариант). {rel:sha}|None."""
        for label, fmap in unit_maps:
            if label == source:
                return {r: s for r, s in fmap.items() if r == mid or r.startswith(mid + '/')}
        return None

    def get_all_mods(self):
        """Плоский список ВСЕХ модов каталога для поиска по названию (режим добавления
        «По названию»): [{id, name, camps, desc}]. id — ключ каталога (с @-вариантом),
        camps — сборки этого конкретного варианта."""
        cat = self._catalog_cache
        if cat is None:
            return {'ok': False, 'error': 'Каталог ещё загружается — повторите через секунду.'}
        added = self._profile_mod_ids()
        out = []
        for k, e in cat.items():
            camps = sorted({v['source'].split('/')[0] for v in e.get('variants', [])
                            if '/' in (v.get('source') or '')})
            out.append({'id': k, 'base': k.split('@', 1)[0],
                        'name': e.get('name') or k.split('/')[-1],
                        'camps': camps, 'desc': e.get('description', ''),
                        'source': e.get('default_source', ''),
                        'in_profile': k.split('@', 1)[0] in added})
        out.sort(key=lambda m: m['name'].lower())
        pack = universe_mercs.release(cat)
        if pack:
            out.insert(0, {'id': 'author:universe_mercs', 'authorPack': True,
                           'name': 'Universe Mercs',
                           'desc': 'Whisky · ' + ', '.join(mid.split('/')[-1] for mid in pack['mods']),
                           'revision': pack['revision']})
        return {'ok': True, 'mods': out, 'count': len(out)}

    def _profile_mod_ids(self):
        """Queued, installed and disabled profile members, without optional/removed mods."""
        records = self.profile.get('mods', [])
        added = {mid.split('@', 1)[0] for mid in self.profile.get('enabled', [])}
        units = set()
        camps = []
        packs = self._packs_cache or {}
        if self._packs_cache is None and any(record.get('type') == 'camp' for record in records):
            packs = self._get_packs(self._token())
        for record in records:
            kind = record.get('type')
            if kind == 'desc' and record.get('id'):
                added.add(record['id'].split('@', 1)[0])
            elif kind == 'unit':
                if record.get('mod'):
                    added.add(record['mod'].split('@', 1)[0])
                else:
                    units.add(f"{record.get('camp')}/{record.get('unit')}")
            elif kind == 'camp' and record.get('part') != PART_BASE:
                sources = {f"{p.get('camp')}/{p.get('name')}" for p in
                           self._camp_part_packs(record.get('camp'), packs, record.get('part'))}
                camps.append((sources, set(record.get('skip') or [])))
        for key, entry in (self._catalog_cache or {}).items():
            mid = key.split('@', 1)[0]
            sources = {variant.get('source') for variant in entry.get('variants', [])}
            if sources & units or any(mid not in skipped and sources & selected for selected, skipped in camps):
                added.add(mid)
        added.discard(BASE_MOD)
        return added

    def set_add_selection(self, selection):
        if not isinstance(selection, dict) or selection.get('mode') not in ('quick', 'search', 'src', 'fork'):
            return {'ok': False, 'error': 'Неверный способ добавления.'}
        clean = {key: str(selection.get(key) or '')[:512] for key in ('mode', 'camp', 'pack', 'mod')}
        self.config['add_selection'] = clean
        self._save_config()
        return {'ok': True}

    def set_language(self, language):
        if language not in ('ru', 'en'):
            return {'ok': False, 'error': 'Неверный язык.'}
        self.config['language'] = language
        self._save_config()
        return {'ok': True, 'language': language}

    def _file_types(self, *labels):
        if self.config.get('language') != 'en':
            return labels
        english = {'Профиль (*.json)': 'Profile (*.json)',
                   'Все файлы (*.*)': 'All files (*.*)',
                   'Текстовый файл (*.txt)': 'Text file (*.txt)'}
        return tuple(english.get(label, label) for label in labels)

    def _desc_of(self, mid):
        """Краткое описание мода: с диска (ModuleInfo, кэш), фолбэк на каталог
        (для модов сборки, ещё не установленных). '' если нигде нет."""
        if mid not in self._descs:
            p = self._mi_path(mid)
            card = core.module_card(p) if p.exists() else {}
            self._descs[mid] = card.get('small', '')
        if self._descs[mid]:
            return self._descs[mid]
        ce = self._catalog_entry(mid)               # живой фолбэк (каталог грузится лениво)
        return (ce.get('description') or '') if ce else ''

    def _full_desc_of(self, mid):
        """Полное описание мода (без цветовой разметки) — для показа прямо в списке.
        С диска (ModuleInfo), фолбэк на каталог. '' если нигде нет."""
        if not mid:
            return ''
        p = self._mi_path(mid)
        if p.exists():
            card = core.module_card(p) or {}
            if card.get('full'):
                return core._strip_color(card.get('full') or '')
        ce = self._catalog_entry(mid)
        return core._strip_color(ce.get('full_description', '')) if ce else ''

    # ───────── пользовательские метаданные модов (скрытие/теги/заметки) ─────────
    def _meta_of(self, mid):
        """Метаданные мода {hidden, frozen, tags, note} из config['mod_meta'] с дефолтами."""
        m = (self.config.get('mod_meta') or {}).get(mid) or {}
        return {'hidden': bool(m.get('hidden')),
                'frozen': bool(m.get('frozen')),
                'tags': list(m.get('tags') or []),
                'note': str(m.get('note') or '')}

    def _is_frozen(self, mid):
        """Мод исключён из обновлений: явная пометка 🔒 или (по настройке) скрытый."""
        if not mid:
            return False
        meta = self._meta_of(mid)
        return bool(meta['frozen']
                    or (meta['hidden'] and self.config.get('freeze_hidden', False)))

    def _set_meta(self, mid, _save=True, **kw):
        """Обновить (и по умолчанию сохранить) метаданные мода; пустую запись удаляем,
        чтобы не пухла. _save=False — для массовых операций: пишем config один раз в конце."""
        if not mid:
            return
        store = self.config.setdefault('mod_meta', {})
        rec = dict(store.get(mid) or {})
        rec.update(kw)
        # нормализация + отбрасывание пустых значений
        rec = {k: v for k, v in rec.items()
               if not (k == 'hidden' and not v)
               and not (k == 'frozen' and not v)
               and not (k == 'tags' and not v)
               and not (k == 'note' and not v)}
        if rec:
            store[mid] = rec
        else:
            store.pop(mid, None)
        if _save:
            self._save_config()

    @staticmethod
    def _clean_tags(tags):
        """Нормализовать список тегов: обрезка, дедуп без учёта регистра, порядок сохранён."""
        clean, seen = [], set()
        for t in (tags or []):
            t = str(t).strip()
            k = t.lower()
            if t and k not in seen:
                seen.add(k); clean.append(t)
        return clean

    def set_mod_hidden(self, mid, val):
        """Скрыть/показать мод в списке (глобально)."""
        self._set_meta(mid, hidden=bool(val))
        self._emit('tree_dirty')
        return {'ok': True}

    def set_mod_frozen(self, mid, val):
        """🔒 Не обновлять этот мод: проверка обновлений его пропускает, массовое
        «Обновить все» его не трогает. Строка получает статус «🔒 не обновляется»."""
        self._set_meta(mid, frozen=bool(val))
        if val:
            self._updates.pop(mid, None)      # пометка «⬆ обновление» уходит сразу
            for m in self.profile.get('mods', []):
                if m.get('id') == mid:
                    m['update_available'] = False
        self._emit('tree_dirty')
        return {'ok': True}

    def set_mods_frozen(self, mids, val):
        """Массово: заморозить/разморозить обновления у выбранных модов."""
        for mid in (mids or []):
            self._set_meta(mid, _save=False, frozen=bool(val))
            if val:
                self._updates.pop(mid, None)
                for m in self.profile.get('mods', []):
                    if m.get('id') == mid:
                        m['update_available'] = False
        self._save_config()
        self._emit('tree_dirty')
        return {'ok': True, 'n': len(mids or [])}

    def set_freeze_hidden(self, val):
        """Настройка: считать скрытые моды замороженными (не обновлять их)."""
        self.config['freeze_hidden'] = bool(val)
        self._save_config()
        self._emit('tree_dirty')
        return {'ok': True}

    def set_mod_tags(self, mid, tags):
        """Задать список пользовательских тегов мода (список строк)."""
        clean = self._clean_tags(tags)
        self._set_meta(mid, tags=clean)
        self._emit('tree_dirty')
        return {'ok': True, 'tags': clean}

    def set_mod_note(self, mid, note):
        """Задать личную заметку мода."""
        self._set_meta(mid, note=str(note or '').strip())
        self._emit('tree_dirty')
        return {'ok': True}

    # ───────── массовые действия над выбранными модами (отзыв 11) ─────────
    def set_mods_hidden(self, mids, val):
        """Скрыть/показать сразу несколько модов (config пишется один раз)."""
        for mid in (mids or []):
            self._set_meta(mid, _save=False, hidden=bool(val))
        self._save_config()
        self._emit('tree_dirty')
        return {'ok': True}

    def add_mods_tags(self, mids, tags):
        """ДОБАВить теги ко всем указанным модам (существующие теги сохраняются)."""
        add = self._clean_tags(tags)
        if add:
            for mid in (mids or []):
                cur = self._meta_of(mid)['tags']
                self._set_meta(mid, _save=False, tags=self._clean_tags(cur + add))
            self._save_config()
            self._emit('tree_dirty')
        return {'ok': True, 'tags': add}

    def set_mods_note(self, mids, note):
        """Записать одну и ту же заметку всем указанным модам."""
        note = str(note or '').strip()
        for mid in (mids or []):
            self._set_meta(mid, _save=False, note=note)
        self._save_config()
        self._emit('tree_dirty')
        return {'ok': True}

    def set_show_hidden(self, val):
        self.config['show_hidden'] = bool(val)
        self._save_config()
        self._emit('tree_dirty')
        return {'ok': True}

    def set_desc_in_list(self, val):
        self.config['desc_in_list'] = bool(val)
        self._save_config()
        self._emit('tree_dirty')
        return {'ok': True}

    @staticmethod
    def _card_from_entry(ce):
        """Карточка мода из записи каталога (для варианта, которого нет на диске)."""
        var = (ce.get('variants') or [{}])[0]
        return {'name': ce.get('name', ''), 'authors': ce.get('author', ''),
                'small': ce.get('description', ''),
                'full': core._strip_color(ce.get('full_description', '')),
                'full_raw': ce.get('full_description', ''),
                'requires': var.get('depends', []),
                'conflicts': var.get('conflicts', []),
                'section': ce.get('section', ''), 'priority': ''}

    def get_mod_info(self, mid, variant=None):
        """Полная карточка мода для окна (i): из локального ModuleInfo, фолбэк на каталог.

        variant — ключ каталога конкретного варианта папки (Pol/Shu). Если задан, карточку
        строим ИМЕННО по нему (из каталога), чтобы можно было посмотреть описание обоих
        вариантов, даже если на диске стоит другой. Ответ также содержит `variants`
        (переключатель в окне) и `variant_key` (какой вариант сейчас показан)."""
        cat = self._catalog_cache or {}
        variants = self._variants_of(mid) if mid else []       # [{key,name,camps}]
        info, mi_ok, shown_key = {}, False, ''
        if variant and variant in cat:                          # явно запрошенный вариант
            info = self._card_from_entry(cat[variant])
            shown_key = variant
            mi_ok = (variant == self._installed_variant_key(mid))
        elif variant and '#' in variant and self._variant_ref(variant)[1]:
            # versions_differ: карточка конкретного ИСТОЧНИКА (мета с базы, зависимости варианта)
            base_k, _src = self._variant_ref(variant)
            e = cat.get(base_k) or {}
            sub = self._variant_sub(variant)
            info = {'name': e.get('name', ''), 'authors': e.get('author', ''),
                    'small': e.get('description', ''),
                    'full': core._strip_color(e.get('full_description', '')),
                    'full_raw': e.get('full_description', ''),
                    'requires': sub.get('depends', []), 'conflicts': sub.get('conflicts', []),
                    'section': e.get('section', ''), 'priority': sub.get('priority', '')}
            shown_key = variant
            mi_ok = (variant == self._chosen_variant(mid))
        else:
            if mid:
                p = self._mi_path(mid)
                if p.exists():
                    info = core.module_card(p) or {}
                    mi_ok = bool(info)
            if not mi_ok and mid:                               # фолбэк из каталога
                ce = self._catalog_entry(mid)
                if ce:
                    info = self._card_from_entry(ce)
            shown_key = self._chosen_variant(mid) if mid else ''
        if not info:
            return {'ok': False}
        info.setdefault('name', mid.split('/')[-1] if mid else '')
        info['id'] = mid or ''
        info['location'] = (mid or '').replace('/', '\\')   # как в игре: Категория\Имя
        info['installed'] = mi_ok
        info['variants'] = variants                          # [] если вариант один
        info['variant_key'] = shown_key
        # полное описание с цветовой разметкой → безопасный HTML для окна (#12/#13)
        info['full_html'] = core.color_to_html(info.get('full_raw') or info.get('full') or '')
        # зависимости в кликабельном виде: имя → mid (если такой мод есть в каталоге),
        # плюс обратные связи «кто зависит от этого мода» (dependents).
        info['requires'] = [self._dep_ref(x) for x in (info.get('requires') or [])]
        # убрать самоконфликт: мод не конфликтует сам с собой / со своим же вариантом
        # (Pol/Shu одной папки) — иначе PolText показывает «конфликтует с PolText».
        # Чистим и сырой список (фронт откатывается на него, если conflicts_ref пуст).
        if mid:
            self_base = mid.split('@', 1)[0]
            self_names = {(info.get('name') or '').strip().lower(),
                          mid.split('/')[-1].strip().lower(),
                          self_base.split('/')[-1].strip().lower()}
            self_names.discard('')
            kept = []
            for c in (info.get('conflicts') or []):
                ref_base = (self._resolve_dep_name(c) or '').split('@', 1)[0]
                if ref_base and ref_base == self_base:
                    continue
                if str(c).strip().lower() in self_names:
                    continue
                kept.append(c)
            info['conflicts'] = kept
        info['conflicts_ref'] = [self._dep_ref(x) for x in (info.get('conflicts') or [])]
        # добавить ОБРАТНЫЕ конфликты (кто объявил конфликт с этим модом, а он про них — нет),
        # без дублей с прямыми и без самоссылки
        if mid:
            self_base = mid.split('@', 1)[0]
            have = {(r.get('mid') or r.get('name') or '') for r in info['conflicts_ref']}
            for rc in self._conflicted_by(mid):
                if (rc['mid'] or '').split('@', 1)[0] == self_base:
                    continue
                if rc['mid'] in have or rc['name'] in have:
                    continue
                info['conflicts_ref'].append(rc)
                have.add(rc['mid'])
        info['dependents'] = self._dependents_of(mid) if mid else []
        # откуда установлен: сборка + пак(и) — рядом с тегами/заметкой (отзыв 5)
        info['source_info'] = self._source_info(mid) if mid else None
        info['frozen'] = self._is_frozen(mid) if mid else False
        return {'ok': True, 'info': info}

    def _dep_ref(self, name):
        """Ссылка на зависимость: {'name', 'mid'} — mid каталожного мода или '' если нет."""
        return {'name': name, 'mid': self._resolve_dep_name(name)}

    def _resolve_dep_name(self, name):
        """Разрешить имя зависимости (обычно короткое имя мода) в каталожный id.
        Совпадение: точный ключ, либо единственный мод с таким листовым именем."""
        name = (name or '').strip()
        if not name:
            return ''
        cat = self._catalog_cache or {}
        if name in cat:
            return name
        leaf = name.split('/')[-1]
        hits = [k for k in cat if k.split('/')[-1] == leaf]
        mid = 'ShusRangers/' + leaf
        if mid in universe_mercs.MODS and mid in universe_mercs.managed(self._mods_dir()):
            return mid
        return hits[0] if len(hits) == 1 else ''

    def _camp_variants(self, ce, camp):
        """Варианты записи каталога, относящиеся к СБОРКЕ игрока camp (по префиксу source).
        Если camp не задан (сборка не определена) — все варианты (обратная совместимость).
        Так связи (зависимости/конфликты) берутся из того билда мода, что реально у игрока,
        а не «протекают» с вариантов чужой сборки (напр. конфликт ShuKlissan из original/
        universe не виснет на PolKlissan в redux — это варианты одной папки)."""
        vs = ce.get('variants') or []
        if not camp:
            return vs
        return [v for v in vs if (v.get('source') or '').split('/')[0] == camp]

    def _dep_index(self):
        """Обратный индекс зависимостей {mid_цели: [mid_зависящих]} по каталогу — только
        по вариантам сборки игрока. Кэш по (id каталога, сборка)."""
        cat = self._catalog_cache or {}
        camp = getattr(self, '_inst_base_camp', None)
        if getattr(self, '_dep_idx_for', None) != (id(cat), camp):
            idx = {}
            for k, ce in cat.items():
                deps = set()
                for v in self._camp_variants(ce, camp):
                    for d in (v.get('depends') or []):
                        deps.add(d)
                for d in deps:
                    tgt = self._resolve_dep_name(d)
                    if tgt:
                        idx.setdefault(tgt, []).append(k)
            self._dep_idx = {t: sorted(set(v)) for t, v in idx.items()}
            self._dep_idx_for = (id(cat), camp)
        return self._dep_idx

    def _dependents_of(self, mid):
        """Кто зависит от мода: [{'name','mid'}] — моды каталога, требующие этот."""
        dep = self._dep_index().get(mid, [])
        return [{'name': m.split('/')[-1], 'mid': m} for m in dep]

    def _conf_index(self):
        """Обратный индекс конфликтов {mid_цели: [mid_конфликтующих]} по каталогу — только
        по вариантам сборки игрока (конфликт варианта чужой сборки не показывается). Конфликт
        часто прописан в ОДНУ сторону (мод A знает про конфликт с B, B про A — нет) → чтобы
        у B в связях был виден A. Кэш по (id каталога, сборка)."""
        cat = self._catalog_cache or {}
        camp = getattr(self, '_inst_base_camp', None)
        if getattr(self, '_conf_idx_for', None) != (id(cat), camp):
            idx = {}
            for k, ce in cat.items():
                confs = set()
                for v in self._camp_variants(ce, camp):
                    for c in (v.get('conflicts') or []):
                        confs.add(c)
                for c in confs:
                    tgt = self._resolve_dep_name(c)
                    if tgt and tgt != k:
                        idx.setdefault(tgt, []).append(k)
            self._conf_idx = {t: sorted(set(v)) for t, v in idx.items()}
            self._conf_idx_for = (id(cat), camp)
        return self._conf_idx

    def _conflicted_by(self, mid):
        """Кто объявил конфликт С ЭТИМ модом (обратные конфликты): [{'name','mid'}]."""
        return [{'name': m.split('/')[-1], 'mid': m} for m in self._conf_index().get(mid, [])]

    def _mod_group(self, mid):
        folder = mid.split('/')[0] if '/' in mid else None
        if self._tree_mode() == 'section':
            return self._section_of(mid) or folder or 'Не указан'
        return folder

    def _pack_group(self, unit):
        return (self._fixparent or {}).get(unit, unit)

    def _mod_available(self, mid, catalog):
        if not catalog or mid in catalog:
            return mid in catalog
        leaf = mid.split('/')[-1]
        return any(k.split('/')[-1] == leaf for k in catalog)

    def _disk_mods(self):
        mods_dir = self._mods_dir()
        out = {}
        try:
            for mid in core.scan_installed_mods(mods_dir):
                try:
                    p = mods_dir / mid.replace('/', os.sep)
                    out[mid] = datetime.fromtimestamp(p.stat().st_mtime).isoformat()
                except Exception:
                    out[mid] = ''
        except Exception:
            pass
        return out

    def get_tree(self, only_attention=False):
        """Собрать дерево Сборка→Пак→Мод (диск + набор профиля) как вложенный JSON."""
        try:
            inst_base = core.detect_installed_base(self._mods_dir())
        except Exception:
            inst_base = None
        # сборка игрока (redux/universe/original) — для холодного фолбэка выбора варианта:
        # у versions_differ-мода дата/метка должны браться из ЕГО сборки, а не из глобального
        # default_source (напр. AMod_Merchant: default=universe, а игрок на redux) — отзыв 3
        self._inst_base_camp = inst_base['camp'] if inst_base else None
        disk = self._disk_mods()
        try:
            modcfg = set(core.read_modcfg(self._mods_dir()))
        except Exception:
            modcfg = set()
        enabled = set(self.profile.get('enabled', []))
        catalog = self._catalog_cache or {}
        idx_mods = (self._disk_index or {}).get('mods', {})
        mercs = universe_mercs.managed(self._mods_dir())

        def status_of(m, on_disk):
            if m.get('update_available'):
                return ('upd', '⬆ обновление')
            return ('ok', '✅ установлен') if on_disk else ('queued', '➕ добавлен')

        # (camp, pack, kind, label, status_class, status_text, date, iid, mid)
        rows, seen, desc_iids, camp_adds = [], set(), set(), []
        for idx, m in enumerate(self.profile.get('mods', [])):
            typ, iid = m.get('type'), f'p{idx}'
            if typ == 'desc':
                desc_iids.add(iid)
            if typ == 'unit' and m.get('mod'):
                mid = m['mod']; seen.add(mid)
                on = (mid in disk) or bool(m.get('last_downloaded'))
                sc, st = status_of(m, on)
                base_files = mid == BASE_MOD          # псевдо-мод: файлы вне Mods
                rows.append((m.get('camp', 'прочее'),
                             self._pack_group(m.get('unit')) if base_files
                             else self._mod_group(mid),
                             'файлы игры' if base_files else 'мод',
                             BASE_MOD_SHORT if base_files else mid.split('/')[-1], sc, st,
                             m.get('last_downloaded') or disk.get(mid, '') if on else '',
                             iid, mid))
            elif typ == 'unit':
                on = bool(m.get('last_downloaded')); sc, st = status_of(m, on)
                rows.append((m.get('camp', 'прочее'), self._pack_group(m.get('unit')),
                             'пак', m.get('name', m.get('unit')), sc, st,
                             m.get('last_downloaded', '') if on else '', iid, ''))
            elif typ == 'camp':
                part = m.get('part') or PART_ALL
                if part == PART_BASE:
                    # движок сборки — одной строкой (в моды разворачивать нечего)
                    sc, st = status_of(m, bool(m.get('last_downloaded')))
                    rows.append((m.get('camp', 'прочее'), None, 'файлы игры',
                                 PART_TITLES[PART_BASE], sc, st,
                                 m.get('last_downloaded', ''), iid, ''))
                else:
                    # разворачиваем в моды сборки ПОСЛЕ дисковых (чтобы не дублировать уже
                    # установленные) — см. проход camp_adds ниже
                    camp_adds.append((iid, m.get('camp', 'прочее'), part))
            elif typ == 'desc' and m.get('id') and not m.get('url'):
                # мод из каталога, добавленный «по названию»: показываем как обычный мод
                # в ЕГО разделе/папке (а не как «форк» в «прочее» вверху списка)
                mid = m['id']; seen.add(mid)
                on = (mid in disk) or bool(m.get('last_downloaded'))
                sc, st = status_of(m, on)
                rows.append((m.get('camp') or 'набор профиля', self._mod_group(mid), 'мод',
                             mid.split('/')[-1], sc, st,
                             m.get('last_downloaded') or disk.get(mid, '') if on else '',
                             iid, mid))
            else:
                on = bool(m.get('last_downloaded')); sc, st = status_of(m, on)
                rows.append(('прочее', None, 'форк' if typ == 'desc' else 'zip',
                             m.get('name') or m.get('id') or m.get('url', ''),
                             sc, st, m.get('last_downloaded', '') if on else '', iid, ''))

        # Строка «Базовые файлы игры» для УЖЕ установленного движка. Без неё факт установки
        # нигде не виден: запись из очереди после установки удаляется (_finish_set), а
        # дисковой строки у движка нет — scan_installed_mods смотрит только в Mods, тогда
        # как Rangers.exe/DATA/CFG лежат в корне игры.
        bf = self.profile.get('base_files') or {}
        bf_camp = bf.get('camp') or (inst_base['camp'] if inst_base else None)
        queued_base = any(m.get('type') == 'camp' and (m.get('part') or PART_ALL) == PART_BASE
                          and m.get('camp') == bf_camp
                          for m in self.profile.get('mods', []))
        if bf_camp and not queued_base:      # в очереди уже есть своя строка — не двоим
            rows.append((bf_camp, None, 'файлы игры', PART_TITLES[PART_BASE],
                         'ok', '✅ установлен', bf.get('date', ''), 'b:base', ''))
        # То же для файлов игры паков по выбору (Solar): они в корне игры, поверх движка.
        queued_units = {f"{m.get('camp')}/{m.get('unit')}" for m in self.profile.get('mods', [])
                        if m.get('type') == 'unit' and m.get('mod') in ('', None, BASE_MOD)}
        for key, info in sorted((self.profile.get('addon_files') or {}).items()):
            if key not in queued_units:
                rows.append((bf_camp or 'прочее', None, 'файлы игры',
                             f'{info.get("name") or key} — {ADDON_FILES_LABEL}', 'ok',
                             '✅ установлен', info.get('date', ''), f'b:addon:{key}', ''))

        camp_disk = inst_base['camp'] if inst_base else 'прочее'
        for mid, ts in sorted(disk.items()):
            if mid in seen:
                continue
            seen.add(mid)
            unknown = (idx_mods.get(mid) or {}).get('status') == 'unknown'
            if mid in self._updates:
                sc, st = ('upd', '⬆ обновление')
            elif unknown:
                sc, st = ('unknown', '❓ не в каталоге')
            else:
                sc, st = ('ok', '✅ установлен')
            rows.append((camp_disk, self._mod_group(mid), 'мод',
                         mid.split('/')[-1], sc, st, ts, 'd:' + mid, mid))

        prof_camp = self.profile.get('base') or 'набор профиля'
        for mid in sorted(enabled):
            if mid in seen:
                continue
            avail = self._mod_available(mid, catalog)
            sc, st = (('avail', '📥 доступен') if avail
                      else ('miss', '⚠ недоступен') if catalog
                      else ('load', '… каталог грузится'))
            rows.append((prof_camp, self._mod_group(mid), 'мод', mid.split('/')[-1],
                         sc, st, '', 'e:' + mid, mid))

        # развернуть добавленный «вся сборка» в реальные моды сборки: каждый мод —
        # строкой «➕ добавлен» в своей группе (превью того, что поставится), а не одной
        # строкой «★ вся сборка» вверху. iid='p{idx}#mid' → «отменить добавление»/удаление
        # ведёт к записи сборки (число idx); установка остаётся bulk (тип camp).
        skipped_mods = self._camp_skips()        # моды, убранные игроком из сборок
        for cid, camp, part in camp_adds:
            all_members = self._camp_member_mids(camp) - skipped_mods
            if not all_members:
                # каталог не загрузился (нет сети / негодный токен) — показываем факт
                # добавления строкой-заглушкой, но С ИМЕНЕМ сборки: без него игрок видел
                # несколько одинаковых «★ вся сборка» и не понимал, что добавил
                rows.append((camp, None, 'сборка',
                             f'{PART_TITLES[part]} — {camp_title(camp)}',
                             'queued', '➕ добавлен', '', cid, ''))
                continue
            # разворачиваем ТОЛЬКО ещё не показанных членов; если всю сборку уже на диске/
            # в наборе — новых строк нет и заглушка «★ вся сборка» НЕ появляется (моды
            # пресета уже в дереве). Запись сборки остаётся в профиле → bulk-установка цела.
            for mid in sorted(m for m in all_members if m not in seen):
                seen.add(mid)
                rows.append((camp, self._mod_group(mid), 'мод', mid.split('/')[-1],
                             'queued', '➕ добавлен', '', f'{cid}#{mid}', mid))

        # вложенная структура camps → (mods | packs → mods)
        camps = {}

        def camp_obj(c):
            c = c or 'прочее'
            if c not in camps:
                camps[c] = {'label': c, 'kind': 'camp', 'mods': [], 'packs': {}}
            return camps[c]

        show_hidden = self.config.get('show_hidden', False)
        desc_in_list = self.config.get('desc_in_list', False)
        all_tags = set()
        hidden_count = 0
        for camp, pack, kind, label, sc, st, date, iid, mid in sorted(
                rows, key=lambda x: (x[0] or '', x[1] or '', x[3])):
            if only_attention and sc == 'ok':
                continue
            meta = (self._meta_of(mid) if mid
                    else {'hidden': False, 'frozen': False, 'tags': [], 'note': ''})
            all_tags.update(meta['tags'])
            if meta['hidden']:
                hidden_count += 1
                if not show_hidden:
                    continue                       # скрытый мод — не показываем в списке
            frozen = self._is_frozen(mid) if mid else False
            if mid in mercs and not frozen:
                version = self._updates.get(mid, {}).get('version')
                sc, st = ('upd', f'⬆ Universe Mercs {version}') if version else ('ok', 'Universe Mercs')
            elif frozen and sc in ('ok', 'upd'):
                # у замороженного мода пометки «⬆ обновление» быть не должно даже если она
                # осталась от проверки ДО пометки — иначе игрок снова видит то, от чего ушёл
                sc, st = 'frozen', '🔒 не обновляется'
            node = {
                'iid': iid, 'label': label, 'kind': kind,
                'name': (self._name_of(mid) if mid else label),
                'status_class': sc, 'status': st,
                'in_game': bool(mid and mid in modcfg),
                'in_profile': bool(mid and mid in enabled),
                'date': self._display_date(mid, date), 'mid': mid,
                'selectable': bool(iid),
                'folder': (mid.split('/')[0] if mid and '/' in mid else ''),
                'section': (self._section_of(mid) if mid else ''),
                'desc': (self._desc_of(mid) if mid else ''),
                'full_desc': (self._full_desc_of(mid) if (mid and desc_in_list) else ''),
                'hidden': meta['hidden'],
                'frozen': frozen,
                'managed_by_mercs': mid in mercs,
                'frozen_by_hidden': bool(frozen and not meta['frozen']),
                'tags': meta['tags'],
                'note': meta['note'],
                'has_info': bool(mid),
                # мод из комплекта игры (Steam кладёт их в Mods сам): метки сборок у него
                # каталожные и читались как «это ORIG/REDUX», хотя качать его не нужно
                'stock': bool(mid and _is_base_game_path(mid)),
                'labels': (self._camps_of(mid) if mid else []),   # сборки-метки (бейджи)
                'variants': (self._variants_of(mid) if mid else []),  # Pol/Shu-переключатель
                'chosen': (self._chosen_variant(mid) if mid else ''),
                'mergeable': bool(iid and (iid.startswith('d:') or iid in desc_iids or mid in mercs)),
            }
            co = camp_obj(camp)
            if pack and kind == 'мод':
                pk = co['packs'].setdefault(pack, {'label': pack, 'kind': 'pack', 'mods': []})
                pk['mods'].append(node)
            else:
                co['mods'].append(node)

        out = []
        for cname in sorted(camps):
            co = camps[cname]
            packs = [co['packs'][p] for p in sorted(co['packs'])]
            out.append({'label': co['label'], 'kind': 'camp',
                        'mods': co['mods'], 'packs': packs})

        self._lazy_load_catalog()
        self._warm_variant_labels()          # прогрев карт файлов → корректные метки при старте
        return {
            'camps': out,
            'base': ({'camp': inst_base['camp'], 'name': inst_base.get('name', '')}
                     if inst_base else None),
            'base_manual': (self.profile.get('base') or ''),   # выбор базы в панели
            'queue': self._queue_summary(),
            'tree_mode': self._tree_mode(),
            'name_mode': self.config.get('name_mode', 'folder'),
            'all_tags': sorted(all_tags, key=lambda s: s.lower()),
            'hidden_count': hidden_count,
            'skipped_count': len(skipped_mods),   # убраны из добавленных сборок (можно вернуть)
            'show_hidden': show_hidden,
            'freeze_hidden': bool(self.config.get('freeze_hidden', False)),
            'desc_in_list': desc_in_list,
        }

    def _queue_summary(self):
        mods = self.profile.get('mods', [])
        total = sum(self._item_bytes(m) for m in mods)
        return {'count': len(mods), 'size': self._fmt_size(total)}

    def _fmt_size(self, b):
        if not b:
            return ''
        gb = b / (1 << 30)
        return f'{gb:.2f} ГБ' if gb >= 1 else f'{b / (1 << 20):.0f} МБ'

    def _item_bytes(self, m):
        packs = self._packs_cache or {}
        t = m.get('type')
        if t == 'camp':
            return sum(p.get('bytes', 0) for p in self._camp_part_packs(
                m.get('camp'), packs, m.get('part') or PART_ALL))
        if t == 'unit' and not m.get('mod'):
            return packs.get(f"{m.get('camp')}/{m.get('unit')}", {}).get('bytes', 0)
        return 0

    def _lazy_load_catalog(self):
        if self._catalog_cache is not None or getattr(self, '_cat_loading', False):
            return
        gen = getattr(self, '_remote_gen', 0)
        repo, tok = self._repo(), self._token()
        self._cat_loading = True
        self._cat_loading_gen = gen

        def bg():
            try:
                try:
                    cat = core.load_catalog('descriptors/catalog.json', repo, tok) or {}
                except Exception:
                    cat = {}
                try:
                    pk = core.load_packs('state/packs.json', repo, tok)
                    fp = {p['name']: p['fix_parent']
                          for p in pk.values() if p.get('fix_parent')}
                except Exception:
                    pk = None
                    fp = {}
                if getattr(self, '_remote_gen', 0) == gen:
                    self._catalog_cache = cat
                    self._camps_idx = None          # перестроить индекс вариантов на свежем каталоге
                    if pk is not None:
                        self._packs_cache = pk
                    self._fixparent = fp
                    self._emit('tree_dirty')        # фронт перезапросит дерево
            finally:
                if getattr(self, '_cat_loading_gen', None) == gen:
                    self._cat_loading = False
        self._start_worker(bg)

    # ───────── настройки/профили ─────────
    def set_theme(self, theme):
        self.config['theme'] = theme
        self._save_config()
        return True

    def set_tree_mode(self, mode):
        self.config['tree_mode'] = mode
        self._save_config()
        return True

    def set_ui_scale(self, v):
        """Масштаб всего интерфейса в процентах (для мелкого текста на HD/4K). 80..160."""
        try:
            v = int(v)
        except (TypeError, ValueError):
            v = 100
        self.config['ui_scale'] = max(80, min(160, v))
        self._save_config()
        return self.config['ui_scale']

    def set_text_scale(self, v):
        """Размер ТОЛЬКО текста в процентах (множитель шрифтов, без zoom). 80..170."""
        try:
            v = int(v)
        except (TypeError, ValueError):
            v = 100
        self.config['text_scale'] = max(80, min(170, v))
        self._save_config()
        return self.config['text_scale']

    def set_contrast(self, v):
        """Уровень контраста текста/линий в процентах. 100 = как в теме, до 150 — сильнее."""
        try:
            v = int(v)
        except (TypeError, ValueError):
            v = 100
        self.config['contrast'] = max(100, min(150, v))
        self._save_config()
        return self.config['contrast']

    def set_name_mode(self, mode):
        """Что показывать как имя мода в списке: 'folder' (имя папки) либо
        'module' (поле Name из ModuleInfo — как в самой игре)."""
        self.config['name_mode'] = 'module' if mode == 'module' else 'folder'
        self._save_config()
        return True

    def set_verbose(self, v):
        self.config['log_verbose'] = bool(v)
        core.LOG_VERBOSE = bool(v)
        self._save_config()
        return True

    def set_rail_collapsed(self, collapsed=True):
        """Запомнить состояние левой панели (свёрнута/развёрнута)."""
        self.config['rail_collapsed'] = bool(collapsed)
        self._save_config()
        return True

    def set_simple_view(self, enabled):
        self.config['simple_view'] = bool(enabled)
        self._save_config()
        return True

    def set_interface_mode(self, mode):
        if mode not in ('classic', 'remaster'):
            return False
        previous = self.config.get('interface_mode')
        self.config['interface_mode'] = mode
        try:
            self._save_config()
        except OSError:
            if previous is None:
                self.config.pop('interface_mode', None)
            else:
                self.config['interface_mode'] = previous
            return False
        return True

    def set_side_collapsed(self, collapsed, simple_view):
        key = 'simple_side_collapsed' if simple_view else 'side_collapsed'
        self.config[key] = bool(collapsed)
        self._save_config()
        return True

    def set_always_show_plan(self, v):
        """«Всегда показывать план обновления» (выключает тихий режим). ВКЛ → окно-план
        всплывает даже для бесконфликтного апдейта (для тех, кто хочет видеть детали)."""
        self.config['always_show_plan'] = bool(v)
        self._save_config()
        return True

    def set_tutorial_done(self, done=True):
        """Запомнить, что обучающий тур пройден/пропущен — чтобы не показывать его
        автоматически при следующих запусках (повтор доступен из шапки и справки)."""
        self.config['tutorial_done'] = bool(done)
        self._save_config()
        return True

    def _clean_forks(self, forks):
        """Очистить список форков и сохранить прежний токен там, где новый не вводили."""
        prev = {f.get('repo'): (f.get('token') or '')
                for f in self.config.get('forks', []) or []}
        clean = []
        for f in (forks or []):
            repo = (f.get('repo') or '').strip()
            if not repo:
                continue
            tok = (f.get('token') or '').strip()
            if not tok and repo in prev:
                tok = prev[repo]          # токен не вводили заново -> сохранить прежний
            clean.append({'repo': repo, 'token': tok})
        return clean

    def _clear_profile_game_state(self, prof=None):
        """Сбросить сведения об установленных файлах при смене папки игры внутри профиля."""
        target = self.profile if prof is None else prof
        target.pop('base_files', None)
        target.pop('installed_base', None)
        target.pop('addon_files', None)
        for m in target.get('mods', []):
            m['last_downloaded'] = None
            m['update_available'] = False

    def _find_profile_name(self, name):
        """Найти существующее имя профиля без учёта регистра (для Windows)."""
        key = (name or '').strip().casefold()
        if not key:
            return None
        for p in self.config.get('profiles', []) or []:
            if str(p).casefold() == key:
                return p
        return None

    @staticmethod
    def _profile_file_exists(name):
        """Есть ли на диске файл профиля с тем же именем (без учёта регистра)."""
        if (PROFILES_DIR / f'{name}.json').exists():
            return True
        if PROFILES_DIR.is_dir():
            key = (name or '').strip().casefold()
            return any(p.stem.casefold() == key for p in PROFILES_DIR.glob('*.json'))
        return False

    def save_settings(self, game_path, repo, token, base, forks=None):
        # во время операции окно настроек ОТКРЫВАЕТСЯ (смотреть/менять оформление можно),
        # но подмена папки игры/репозитория на лету увела бы текущую закачку мимо цели
        with self._lock():
            if getattr(self, 'busy', False):
                return {'ok': False, 'busy': True, 'error':
                        'Идёт операция — папку игры и репозиторий можно сменить после её '
                        'окончания. Оформление и прочее меняются свободно.'}
            old_profile = copy.deepcopy(self.profile)
            old_config = copy.deepcopy(self.config)
            new_profile = copy.deepcopy(self.profile)
            new_config = copy.deepcopy(self.config)
            old_gp = (old_profile.get('game_path') or '').strip()
            new_gp = (game_path or '').strip()
            new_profile['game_path'] = new_gp
            new_profile['base'] = (base or '').strip()
            if new_gp != old_gp:
                self._clear_profile_game_state(new_profile)
            new_config['repo'] = (repo or '').strip()
            if token is not None:
                new_config['github_token'] = (token or '').strip()
            if forks is not None:
                new_config['forks'] = self._clean_forks(forks)
            pname = new_profile.get('name') or self.current_profile or 'default'
            profs = new_config.setdefault('profiles', [])
            if not any(str(p).casefold() == pname.casefold() for p in profs):
                profs.append(pname)
            new_profile['updated'] = datetime.now().isoformat()
            prof_path = PROFILES_DIR / f'{pname}.json'
            old_prof_bytes = None
            try:
                if prof_path.exists():
                    old_prof_bytes = prof_path.read_text(encoding='utf-8')
            except OSError:
                old_prof_bytes = None
            try:
                core._atomic_write_text(
                    prof_path,
                    json.dumps(new_profile, ensure_ascii=False, indent=2),
                    encoding='utf-8')
            except Exception as e:
                return {'ok': False, 'error': f'Не удалось сохранить настройки: {e}'}
            try:
                core._atomic_write_text(
                    CONFIG_FILE,
                    json.dumps(new_config, ensure_ascii=False, indent=2),
                    encoding='utf-8')
            except Exception as e:
                try:
                    if old_prof_bytes is not None:
                        core._atomic_write_text(prof_path, old_prof_bytes, encoding='utf-8')
                    else:
                        core._atomic_write_text(
                            prof_path,
                            json.dumps(old_profile, ensure_ascii=False, indent=2),
                            encoding='utf-8')
                except Exception:
                    pass
                self.profile = old_profile
                self.config = old_config
                return {'ok': False, 'error': f'Не удалось сохранить настройки: {e}'}
            self.profile = new_profile
            self.config = new_config
            if new_gp != old_gp:
                self._reset_game_caches(reload_index=True)
            self._invalidate_remote_cache()
            return self.get_state()

    def _invalidate_remote_cache(self):
        self._remote_gen = getattr(self, '_remote_gen', 0) + 1
        self._catalog_cache = None
        self._packs_cache = None
        self._camps_idx = None
        self._cat_by_repo = {}
        self._idx_by_repo = {}
        self._fork_man_cache = {}
        self._fix_files_cache = {}
        self._fork_date_cache = {}
        self._unit_man_cache = {}
        self._pub_cache = {}
        self._pub_cache_all = None
        self._pub_cache_all_incomplete = False
        self._failed_units = set()
        self._last_fork_overlay_failed = False
        self._warm_labels_tries = 0          # каталог/кэш сброшены → разрешить новый прогрев меток
        self._warming_labels = False
        self._updates = {}
        self._mercs_pending = None
        self._cat_loading = False

    def _reset_game_caches(self, reload_index=True):
        """Сбросить кэши, привязанные к папке игры и профилю (индекс диска, найденные
        обновления, ожидаемый Mercs, описи фикс-паков, кэши ModuleInfo)."""
        self._disk_index = None
        self._updates = {}
        self._mercs_pending = None
        self._fix_files_cache = {}
        self._sections = {}
        self._names = {}
        self._disk_names = {}
        self._descs = {}
        self._inst_base_camp = None
        if reload_index:
            try:
                mods_dir = self._mods_dir() if self._game_root() is not None else None
                self._disk_index = core.load_disk_index(mods_dir) if mods_dir else None
            except Exception:
                self._disk_index = None

    def set_forks(self, forks):
        """Сохранить список форков (доп. репозиториев). forks: [{'repo','token'}].
        Приоритет = порядок в списке (первый — высший)."""
        with self._lock():
            if getattr(self, 'busy', False):
                return {'ok': False, 'busy': True, 'error':
                        'Идёт операция — список репозиториев можно сменить после её окончания.'}
            old_forks = copy.deepcopy(self.config.get('forks', []))
            self.config['forks'] = self._clean_forks(forks)
            try:
                self._save_config()
            except Exception as e:
                self.config['forks'] = old_forks
                return {'ok': False, 'error': f'Не удалось сохранить настройки: {e}'}
            self._invalidate_remote_cache()
            return {'ok': True, 'forks': self._forks_public()}

    def _forks_public(self):
        """Форки для UI: токен не отдаём целиком, только признак наличия."""
        return [{'repo': f['repo'], 'has_token': bool(f['token'])}
                for f in self._forks()]

    def switch_profile(self, name):
        with self._lock():
            if getattr(self, 'busy', False):
                return {**self.get_state(), 'ok': False, 'busy': True,
                        'error': 'Идёт операция — профиль можно сменить после её окончания.'}
            target = self._find_profile_name(name) or name
            if (target or '').casefold() == (self.current_profile or '').casefold():
                return self.get_state()
            self._save_profile()
            self.current_profile = target
            self.config['last_profile'] = target
            self.profile = self._load_profile(target)
            self.profile['mods'] = []
            self._reset_game_caches(reload_index=True)
            self._save_config()
            return self.get_state()

    def new_profile(self, name):
        with self._lock():
            if getattr(self, 'busy', False):
                return {'ok': False, 'busy': True, 'error': 'Уже идёт операция.'}
            name, err = _validate_profile_name(name)
            if err:
                return {'ok': False, 'error': err}
            if (name.casefold() == 'default'
                    or self._find_profile_name(name) is not None
                    or self._profile_file_exists(name)):
                return {'ok': False, 'error': 'Профиль с таким именем уже есть.'}
            old_current = self.current_profile
            old_profile = self.profile
            old_config = copy.deepcopy(self.config)
            fresh = {'name': name, 'game_path': '', 'mods': [], 'enabled': [],
                     'base': '', 'fork': '', 'created': datetime.now().isoformat()}
            self.config['profiles'].append(name)
            self.current_profile = name
            self.config['last_profile'] = name
            self.profile = fresh
            try:
                self._save_profile()
            except Exception as e:
                self.current_profile = old_current
                self.profile = old_profile
                self.config = old_config
                return {'ok': False, 'error': f'Не удалось сохранить настройки: {e}'}
            self._reset_game_caches(reload_index=True)
            return {'ok': True, 'state': self.get_state()}

    def delete_profile(self, name):
        with self._lock():
            stored = self._find_profile_name(name) or (name or '').strip()
            if stored.casefold() == 'default':
                return {'ok': False, 'error': 'Профиль «default» удалить нельзя.'}
            is_active = stored.casefold() == (self.current_profile or '').casefold()
            if getattr(self, 'busy', False) and is_active:
                return {'ok': False, 'busy': True, 'error':
                        'Идёт операция — активный профиль можно удалить после её окончания.'}
            pfile = PROFILES_DIR / f'{stored}.json'
            try:
                if pfile.exists():
                    pfile.unlink()
            except OSError as e:
                return {'ok': False, 'error': f'Не удалось удалить файл профиля: {e}'}
            self.config['profiles'] = [
                p for p in self.config.get('profiles', [])
                if str(p).casefold() != stored.casefold()
            ]
            if is_active:
                self.current_profile = 'default'
                self.config['last_profile'] = 'default'
                self.profile = self._load_profile('default')
                self.profile['mods'] = []
                self._reset_game_caches(reload_index=True)
            self._save_config()
            return {'ok': True, 'state': self.get_state()}

    def plan_enable(self, mid):
        """Каскад при включении мода mid (как подтверждение в игре): какие
        зависимости подключатся, какие конфликтующие отключатся, чего не хватает.
        Возвращает {'ok', 'cascade': {add[], disable[], missing[], block} | None}.
        cascade=None — каталог ещё не загружен (тогда фронт просто переключит)."""
        cat = self._catalog_cache
        if not cat:
            return {'ok': True, 'cascade': None}
        enabled = set(self.profile.get('enabled', []))
        disk = set(self._disk_mods())
        try:
            c = core.plan_enable(mid, enabled, disk, cat, self._mods_dir(),
                                 name_of=self._name_of)
        except Exception as e:
            return {'ok': True, 'cascade': None, 'error': str(e)}
        # без изменений (нет зависимостей/конфликтов/недостающего) — каскад не нужен
        if not (c['add'] or c['disable'] or c['missing']):
            return {'ok': True, 'cascade': None}
        nm = lambda m: self._name_of(m)
        c['add_names'] = [nm(m) for m in c['add']]
        c['disable_names'] = [nm(m) for m in c['disable']]
        return {'ok': True, 'cascade': c}

    def plan_disable(self, mid):
        """Каскад при выключении мода mid: какие включённые моды зависят от него
        (транзитивно) и отключатся следом. {'ok','cascade':{disable[],disable_names[]}|None}.
        cascade=None — отключать нечего (никто не зависит)."""
        enabled = set(self.profile.get('enabled', []))
        try:
            c = core.plan_disable(mid, enabled, self._catalog_cache or {},
                                  self._mods_dir(), name_of=self._name_of)
        except Exception as e:
            return {'ok': True, 'cascade': None, 'error': str(e)}
        if not c['disable']:
            return {'ok': True, 'cascade': None}
        c['disable_names'] = [self._name_of(m) for m in c['disable']]
        return {'ok': True, 'cascade': c}

    def toggle_enabled(self, mid, on, add=None, disable=None):
        """Включить/выключить мод в сборке. При включении: add — зависимости к
        подключению, disable — конфликтующие к отключению (plan_enable). При
        выключении: disable — зависящие моды, отключаемые следом (plan_disable)."""
        en = self.profile.setdefault('enabled', [])
        if on:
            for m in [mid] + list(add or []):
                if m not in en:
                    en.append(m)
            for m in (disable or []):
                if m in en:
                    en.remove(m)
        else:
            for m in [mid] + list(disable or []):
                if m in en:
                    en.remove(m)
        self._save_profile()
        return True

    # ───────── ModCFG синхронизация ─────────
    def modcfg_to_profile(self):
        try:
            mods = core.read_modcfg(self._mods_dir())
        except Exception as e:
            return {'ok': False, 'error': str(e)}
        self.profile['enabled'] = mods
        self._save_profile()
        self.log(f'Считано из игры: сейчас подключено модов — {len(mods)}.')
        self.vlog(f'Прочитан файл игры ModCFG.txt (в нём игра хранит список '
                  f'подключённых модов): записей — {len(mods)}.')
        return {'ok': True, 'count': len(mods)}

    def profile_to_modcfg(self):
        err = self._require_game()
        if err:
            return {'ok': False, 'error': err}
        en = list(self.profile.get('enabled', []))
        disk_ci = {m.replace('\\', '/').lower() for m in self._disk_mods()}
        missing = [m for m in en if m.replace('\\', '/').lower() not in disk_ci]
        mods_dir = self._ensure_mods_dir()
        # порядок как в игре (по Priority) — иначе игра ругается «нарушение порядка
        # приоритета» и просит поправить при каждом запуске (отзыв 2)
        try:
            ordered = core.order_modcfg(mods_dir, en)
        except Exception:
            ordered = en
        try:
            core.write_modcfg(mods_dir, ordered)
        except Exception as e:
            return {'ok': False, 'error': str(e)}
        self.log(f'Записано в игру: подключено модов — {len(en)}.'
                 + (f' Из них не найдено на диске: {len(missing)}.' if missing else ''))
        self.vlog('Записан файл игры ModCFG.txt (список подключённых модов).'
                  + (f' Нет в папке модов: {", ".join(missing)}' if missing else ''))
        return {'ok': True, 'count': len(en), 'missing': missing}

    def disable_all_mods(self):
        """Снять все галочки «в профиле» — отключить все моды ТОЛЬКО в профиле.
        Подключение в самой игре (ModCFG) и файлы на диске НЕ трогаем: чтобы применить
        это к игре, нужно затем нажать «⟸ Записать профиль в игру»."""
        n = len(self.profile.get('enabled', []))
        self.profile['enabled'] = []
        self._save_profile()
        self.log(f'Отключено в профиле модов: {n}. Чтобы применить к игре — нажмите '
                 '«Записать профиль в игру».')
        self._emit('tree_dirty')
        return {'ok': True}

    # ───────── действия ─────────
    @staticmethod
    def _game_is_running(exe):
        target = os.path.normcase(os.path.realpath(exe))
        for process in psutil.process_iter(['name']):
            if (process.info['name'] or '').casefold() != exe.name.casefold():
                continue
            try:
                path = psutil.Process(process.pid).exe()
                if path and os.path.normcase(os.path.realpath(path)) == target:
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return False

    def get_game_status(self):
        root = self._game_root()
        return {'running': root is not None and self._game_is_running(root / 'Rangers.exe')}

    def launch_game(self):
        root = self._game_root()
        if not root:
            return {'ok': False, 'error': 'Сначала укажите папку игры в настройках.'}
        exe = root / 'Rangers.exe'
        if not exe.exists():
            return {'ok': False, 'error': f'Не найден Rangers.exe в {root}.'}
        try:
            with self._game_launch_lock:
                if self.busy:
                    return {'ok': False, 'error': 'Уже идёт операция.'}
                if self._game_is_running(exe):
                    return {'ok': True, 'running': True, 'already_running': True}
                game = subprocess.Popen([str(exe)], cwd=str(root))
                return {'ok': True, 'running': game.poll() is None}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def open_mods_folder(self):
        try:
            os.startfile(str(self._ensure_mods_dir()))  # noqa
            return {'ok': True}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def open_profiles_folder(self):
        """Открыть в проводнике папку с файлами профилей (.json) — чтобы забрать
        готовый профиль другому игроку или положить присланный."""
        try:
            PROFILES_DIR.mkdir(exist_ok=True)
            os.startfile(str(PROFILES_DIR))  # noqa
            return {'ok': True}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def import_profile(self):
        """Загрузить профиль из файла .json (присланный другим игроком): выбрать файл,
        скопировать в папку профилей под свободным именем и зарегистрировать. Дальше
        фронт переключается на него через switch_profile."""
        if not _WINDOW:
            return {'ok': False, 'error': 'Окно недоступно.'}
        try:
            res = _WINDOW.create_file_dialog(
                webview.OPEN_DIALOG,
                file_types=self._file_types('Профиль (*.json)', 'Все файлы (*.*)'))
        except Exception as e:
            return {'ok': False, 'error': str(e)}
        if not res:
            return {'ok': False, 'cancelled': True}
        path = res[0] if isinstance(res, (list, tuple)) else res
        try:
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                raise ValueError('файл не похож на профиль')
        except Exception as e:
            return {'ok': False, 'error': f'Не удалось прочитать профиль: {e}'}
        # имя берём из ИМЕНИ ФАЙЛА (игрок его и переименовывает под смысл), а НЕ из
        # внутреннего data['name']: у присланных профилей оно почти всегда 'default'
        # (осталось от активного профиля отправителя) → любой файл, как ни назови,
        # импортировался как «default». Фолбэк на внутреннее имя — если стем пуст.
        base = (Path(path).stem.strip() or str(data.get('name') or '').strip() or 'imported')
        valid_base, _err = _validate_profile_name(base)
        if not valid_base:
            base = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', '_', base)
            while '..' in base:
                base = base.replace('..', '_')
            base = base.strip('. ') or 'imported'
            if base.split('.')[0].lower() in _WIN_RESERVED_NAMES:
                base = 'profile_' + base
            valid_base, _err = _validate_profile_name(base)
            if not valid_base:
                base = 'imported'
            else:
                base = valid_base
        else:
            base = valid_base
        existing_ci = {str(p).casefold() for p in self.config.get('profiles', [])}
        existing_ci.add('default')
        if PROFILES_DIR.is_dir():
            existing_ci |= {p.stem.casefold() for p in PROFILES_DIR.glob('*.json')}
        name, i = base, 2
        while name.casefold() in existing_ci or (PROFILES_DIR / f'{name}.json').exists():
            name = f'{base} ({i})'; i += 1
        data['name'] = name
        data.setdefault('game_path', self.profile.get('game_path', ''))
        data['mods'] = []                      # очередь не переносим (сессионная)
        PROFILES_DIR.mkdir(exist_ok=True)
        try:
            core._atomic_write_text(
                PROFILES_DIR / f'{name}.json',
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding='utf-8')
        except Exception as e:
            return {'ok': False, 'error': f'Не удалось сохранить профиль: {e}'}
        if not any(str(p).casefold() == name.casefold() for p in self.config['profiles']):
            self.config['profiles'].append(name)
        self._save_config()
        self.log(f'Профиль загружен из файла: {name}')
        return {'ok': True, 'name': name}

    def open_mod_folder(self, mid):
        try:
            p = self._mods_dir() / mid.replace('/', os.sep)
            os.startfile(str(p if p.exists() else self._mods_dir()))  # noqa
            return {'ok': True}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def open_url(self, url):
        """Открыть ссылку (страница релиза лаунчера) в браузере по умолчанию."""
        url = (url or '').strip()
        if not (url.startswith('http://') or url.startswith('https://')):
            return {'ok': False, 'error': 'Некорректная ссылка.'}
        try:
            import webbrowser
            webbrowser.open(url)
            return {'ok': True}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def pick_game_folder(self):
        """Только выбрать папку игры в системном диалоге (НЕ сохраняет в профиль)."""
        if not _WINDOW:
            return None
        res = _WINDOW.create_file_dialog(webview.FOLDER_DIALOG)
        if res:
            return res[0] if isinstance(res, (list, tuple)) else res
        return None

    def browse_game(self):
        with self._lock():
            if getattr(self, 'busy', False):
                return None
        path = self.pick_game_folder()
        if path:
            with self._lock():
                if getattr(self, 'busy', False):
                    return None
                old_gp = (self.profile.get('game_path') or '').strip()
                self.profile['game_path'] = path
                if path.strip() != old_gp:
                    self._clear_profile_game_state()
                    self._reset_game_caches(reload_index=True)
                self._save_profile()
                return path
        return None

    def save_log(self, text):
        """Сохранить текст журнала в файл (диалог «Сохранить как…»). Удобно приложить
        к обращению в поддержку. text приходит из интерфейса — весь видимый журнал."""
        if not _WINDOW:
            return {'ok': False, 'error': 'Окно недоступно.'}
        try:
            res = _WINDOW.create_file_dialog(
                webview.SAVE_DIALOG, save_filename='sr-launcher-log.txt',
                file_types=self._file_types('Текстовый файл (*.txt)', 'Все файлы (*.*)'))
        except Exception as e:
            return {'ok': False, 'error': str(e)}
        if not res:
            return {'ok': False, 'cancelled': True}
        path = res if isinstance(res, str) else res[0]
        try:
            Path(path).write_text(text or '', encoding='utf-8')
            return {'ok': True, 'path': path}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def remove_pidx(self, indices):
        mods = self.profile.get('mods', [])
        for i in sorted(set(indices), reverse=True):
            if 0 <= i < len(mods):
                mods.pop(i)
        self._save_profile()
        return True

    def _parse_rows(self, iids):
        """iid'ы дерева → (записи к удалению, {idx: {mid…}} к исключению из сборки).

        Строка мода, развёрнутого из добавленной сборки, имеет iid 'p{idx}#{mid}' и
        указывает на ЗАПИСЬ СБОРКИ. Раньше и она, и сама запись сводились к одному
        числу idx, поэтому «убрать» на одном моде сносило всю сборку."""
        mods = self.profile.get('mods', [])
        drop, skip = set(), {}
        for iid in (iids or []):
            m = re.match(r'^p(\d+)(?:#(.+))?$', str(iid or ''))
            if not m:
                continue                       # 'd:'/'e:'/'b:' — не записи профиля
            idx, mid = int(m.group(1)), m.group(2)
            if not (0 <= idx < len(mods)):
                continue
            ent = mods[idx]
            if not mid or ent.get('type') != 'camp':
                drop.add(idx)                  # сама запись (или строка без мода)
            else:
                skip.setdefault(idx, set()).add(mid)
        return drop, {i: s for i, s in skip.items() if i not in drop}

    def remove_preview(self, iids):
        """Что именно уберётся: записи профиля + моды, исключаемые из добавленных сборок.
        Нужно, чтобы подтверждение не врало («1 позиция» вместо всей сборки)."""
        mods = self.profile.get('mods', [])
        drop, skip = self._parse_rows(iids)
        recs = []
        for i in sorted(drop):
            m = mods[i]
            lost = 0
            if m.get('type') == 'camp' and (m.get('part') or PART_ALL) != PART_BASE:
                lost = len(self._camp_member_mids(m.get('camp'))
                           - set(m.get('skip') or ()) - self._camp_skips())
            recs.append({'name': m.get('name') or m.get('id') or m.get('unit')
                         or camp_title(m.get('camp') or ''),
                         'type': m.get('type'), 'mods_lost': lost})
        names = sorted({mid.split('/')[-1] for s in skip.values() for mid in s})
        return {'ok': True, 'records': recs, 'record_count': len(recs),
                'skip_count': sum(len(s) for s in skip.values()), 'skip_names': names[:20],
                'lost_count': sum(r['mods_lost'] for r in recs)}

    def remove_rows(self, iids):
        """Убрать из профиля выделенные СТРОКИ: свои записи удаляются, моды развёрнутой
        сборки заносятся в её skip (сборка остаётся, мод больше не ставится и не
        показывается). Файлы на диске не трогаем — ни здесь, ни при следующей установке
        (см. skip_mods в core.reconstruct_multi)."""
        mods = self.profile.get('mods', [])
        drop, skip = self._parse_rows(iids)
        for i, mids in skip.items():
            ent = mods[i]
            ent['skip'] = sorted(set(ent.get('skip') or ()) | mids)
        for i in sorted(drop, reverse=True):
            mods.pop(i)
        self._save_profile()
        self._emit('tree_dirty')
        return {'ok': True, 'removed': len(drop), 'skipped': sum(len(s) for s in skip.values())}

    def restore_camp_skips(self):
        """Вернуть в набор все моды, убранные из добавленных сборок."""
        n = 0
        for m in self.profile.get('mods', []):
            if m.get('skip'):
                n += len(m['skip'])
                m.pop('skip', None)
        if n:
            self._save_profile()
            self._emit('tree_dirty')
        return {'ok': True, 'restored': n}

    def clear_queue(self):
        """Отменить ВСЕ добавления: очистить очередь сборки (profile['mods']). Файлы на
        диске не трогает — это только неустановленные добавленные записи."""
        n = len(self.profile.get('mods', []))
        self.profile['mods'] = []
        self._save_profile()
        self._emit('tree_dirty')
        return {'ok': True, 'removed': n}

    def add_to_profile(self, mid):
        """Добавить мод из набора профиля в очередь установки (desc-запись)."""
        self.profile.setdefault('mods', []).append(
            {'type': 'desc', 'id': mid, 'name': mid.split('/')[-1], 'repo': self._repo()})
        self._save_profile()
        return True

    def cancel(self):
        self._cancel.set()
        self._paused.clear()          # снять паузу, иначе поток застрянет в гейте
        self._emit('op_paused', {'paused': False})
        self.log('Отмена запрошена…')
        return True

    # ───────── установка (фоновый поток) ─────────
    def install(self, indices):
        if self.busy:
            return {'ok': False, 'error': 'Уже идёт операция.'}
        gp_before = (self.profile.get('game_path') or '').strip()
        err = self._require_game()
        if err:
            return {'ok': False, 'error': err}
        indices = sorted(set(int(i) for i in indices))
        if not indices:
            return {'ok': False, 'error': 'Ничего не выбрано.'}
        with self._lock():
            if self.busy:
                return {'ok': False, 'error': 'Уже идёт операция.'}
            if (self.profile.get('game_path') or '').strip() != gp_before:
                err = self._require_game()
                if err:
                    return {'ok': False, 'error': err}
            self.busy = True
        self._cancel.clear()
        self._begin_op()
        self._emit('op_begin', {'name': 'Установка'})
        self._start_worker(self._install_worker, args=(indices,))
        return {'ok': True}

    # колбэки прогресса → фронт
    def _progress(self, done, total):
        if total:
            self._emit('progress', {'pct': round(done / total * 100), 'mode': 'pct'})

    def _part_progress(self, done, total):
        with self._chunk_lock:
            if done == 0 or total != getattr(self, '_parts_total', 0):
                self._chunk_prog.clear()
                self._chunk_sizes = {}
                self._parts_anonymous_done = 0
                self._parts_done = 0
            self._parts_done = max(self._parts_done, done)
            self._parts_total = total
        self._emit_parts(force=True)

    def _chunk_progress(self, chunk, done, total):
        """Прогресс ВНУТРИ скачиваемой части (полоса не стоит на месте между частями:
        раньше она дёргалась раз в часть — на 300-мегабайтном чанке это выглядело как
        зависание). Части качаются параллельно, поэтому копим доли по имени части."""
        frac = max(0, min(done / total, 1)) if total else 0
        with self._chunk_lock:
            # Keep completed fractions until the next pack begins. Extraction is
            # counted separately and must not erase another active download.
            self._chunk_prog[chunk] = max(self._chunk_prog.get(chunk, 0), frac)
            sizes = getattr(self, '_chunk_sizes', None)
            if sizes is None:
                sizes = self._chunk_sizes = {}
            if total > 1:
                sizes[chunk] = (done, total)
        self._emit_parts()

    def _emit_parts(self, force=False):
        # троттлинг: колбэк прилетает на каждый мегабайт каждой параллельной части,
        # а каждый _emit — это evaluate_js в UI-поток. 5 обновлений в секунду хватает.
        now = time.monotonic()
        if not force and now - getattr(self, '_last_parts_emit', 0) < 0.2:
            return
        self._last_parts_emit = now
        with self._chunk_lock:
            done, total = self._parts_done, self._parts_total
            downloaded = sum(self._chunk_prog.values())
            named_done = sum(fraction == 1 for fraction in self._chunk_prog.values())
            # Cached parts can finish without a byte callback. Keep their
            # contribution when later downloads reach 100% before extraction.
            self._parts_anonymous_done = max(getattr(self, '_parts_anonymous_done', 0), done - named_done)
            downloaded += self._parts_anonymous_done
            active = [name for name, fraction in self._chunk_prog.items() if fraction < 1]
            current = active[-1] if active else ''
            file_done, file_total = getattr(self, '_chunk_sizes', {}).get(current, (0, 0))
        pct = round(min(downloaded, total) / total * 100) if total else 0
        self._emit('progress', {'pct': pct,
                                'parts': f'{done}/{total}', 'mode': 'parts',
                                'ctx': self._pack_ctx,
                                'file': current,
                                'active_count': len(active),
                                'file_done_mb': f'{file_done / (1 << 20):.1f}',
                                'file_total_mb': f'{file_total / (1 << 20):.1f}',
                                'gb': f'{self._dl_bytes / (1 << 30):.2f}',
                                'mb': f'{self._dl_bytes / (1 << 20):.0f}'})

    def _byte_progress(self, delta):
        with self._dl_lock:
            self._dl_bytes += delta

    def _sha_sink(self, rel, target, data):
        pass  # индексация при установке — упрощённо опускаем в первой версии

    def _load_packs_cached(self, tok, strict=False):
        if self._packs_cache is None:
            gen = getattr(self, '_remote_gen', 0)
            try:
                packs = core.load_packs('state/packs.json', self._repo(), tok, strict=True)
            except core.OperationCancelled:
                raise
            except Exception:
                if strict:
                    raise
                return {}
            if getattr(self, '_remote_gen', 0) == gen:
                self._packs_cache = packs
                self._fixparent = {p['name']: p['fix_parent']
                                   for p in packs.values() if p.get('fix_parent')}
            return packs
        return self._packs_cache or {}

    def _get_packs(self, tok):
        return self._load_packs_cached(tok, strict=False)

    def _get_packs_strict(self, tok):
        if '_get_packs' in self.__dict__:
            return self._get_packs(tok)
        return self._load_packs_cached(tok, strict=True)

    @staticmethod
    def _unit_install_rank(p, packs):
        return core.unit_install_rank(p, packs)

    def _install_order(self, source, packs):
        """Место пака 'сборка/пак' при установке сборки: (ранг, load_order); меньше —
        раньше, более поздний перекрывает. Одно правило для установки, проверки и
        обновления мода."""
        p = packs.get(source) or {}
        return (self._unit_install_rank(p, packs) if p else 1, p.get('load_order', 999))

    @staticmethod
    def _part_of_unit(p, packs):
        """К какой части сборки относится пак: PART_BASE — сам base-пак и фиксы К НЕМУ
        (движок игры), PART_MODS — моды/ассеты сборки и фиксы к ним."""
        return core.unit_part(p, packs)

    def _camp_part_packs(self, camp, packs, part):
        """Паки сборки camp, входящие в часть part (PART_ALL — все). Пак по выбору
        (addon) в сборку не входит никогда: его ставят только отдельной записью."""
        return core.camp_part_packs(camp, packs, part)

    # ───────── паки по выбору со своими файлами игры (Solar) ─────────
    # Такой пак везёт, кроме модов, файлы в корень игры: свой Rangers.exe, под который
    # собраны его DLL, и загрузчик XenoNative (dsound.dll, XenoCore.dll, XenoNative\).
    # Без них моды пака не работают, а установка сборки (движок и исправления к нему)
    # кладёт свой Rangers.exe. Правило одно для всех путей: файлы игры такого пака лежат
    # поверх сборки. Очередь профиля после установки пустеет, поэтому установленные паки
    # запоминаются в profile['addon_files'] и их файлы игры возвращаются после каждой
    # установки — пока на диске есть хоть один мод пака.
    def _addon_key_of(self, m, packs):
        """'сборка/пак' пака по выбору, чьи файлы игры нужны записи очереди m, или None."""
        t = m.get('type')
        if t == 'unit':
            key = f"{m.get('camp')}/{m.get('unit')}"
        elif t == 'desc' and not m.get('url'):
            key = m.get('source') or ((self._catalog_cache or {}).get(m.get('id') or '')
                                      or {}).get('default_source') or ''
        else:
            return None
        return key if (packs.get(key) or {}).get('addon') else None

    def _addon_on_disk(self, key, mods_dir, tok):
        """Стоит ли на диске хоть один мод пака (его ModuleInfo.txt по своему пути)."""
        c, u = key.split('/', 1)
        for rp in core._load_manifest(self._repo(), f'mods/{c}/{u}/code.manifest.json', tok):
            where, rel = core.install_route(rp)
            if where == 'mods' and rel.lower().endswith('/moduleinfo.txt') \
                    and (Path(mods_dir) / rel).is_file():
                return True
        return False

    def _reassert_addon_files(self, mods_dir, tok, keys):
        """Положить файлы игры паков по выбору поверх того, что сейчас поставили. keys —
        паки, которые были в этой установке; к ним — ранее установленные (addon_files).
        Сверка по отпечаткам: совпавшее не качается. Сбой пака не роняет установку."""
        packs = self._get_packs(tok)
        rec = self.profile.setdefault('addon_files', {})
        queued = set(keys)
        for key in list(dict.fromkeys(list(keys) + list(rec))):
            p = packs.get(key)
            if not (p and p.get('addon')):
                rec.pop(key, None)
                continue
            name = p.get('display_name') or p.get('name') or key
            try:
                if key in queued or self._addon_on_disk(key, mods_dir, tok):
                    c, u = key.split('/', 1)
                    self.log(f'Файлы игры пака «{name}» — поверх движка сборки: без них '
                             f'моды пака не работают.')
                    ff, fidx = self._fork_unit_overlay(c, u)
                    self._pack_ctx = name
                    core.reconstruct_unit(
                        self._repo(), c, u, mods_dir, tok, self._progress, self.log,
                        tmp_dir=self._download_dir(), mod=BASE_MOD, should_cancel=self.should_cancel,
                        part_cb=self._part_progress, byte_cb=self._byte_progress,
                        chunk_cb=self._chunk_progress, vlog=self.vlog, skip_present=True,
                        fork_files=ff, fork_index=fidx)
                    rec[key] = {'name': name, 'date': datetime.now().isoformat()}
                else:
                    # модов пака на диске больше нет — игрок его убрал; файлы игры не держим
                    self.vlog(f'Модов пака «{name}» в игре больше нет — его файлы игры '
                              f'поверх сборки больше не кладу.')
                    rec.pop(key, None)
            except core.OperationCancelled:
                raise
            except Exception as e:
                self.log(f'ОШИБКА: файлы игры пака «{name}» не легли ({e})')
        if not rec:
            self.profile.pop('addon_files', None)
        self._save_profile()

    @staticmethod
    def _writes_game_root(m):
        """Может ли запись очереди положить файлы в корень игры (сборка, пак целиком или
        его файлы игры, архив). Мод из каталога и мод пака по одному — только в Mods."""
        t = m.get('type')
        if t == 'desc':
            return False
        return not (t == 'unit' and m.get('mod') and m.get('mod') != BASE_MOD)

    def install_xenomods(self):
        return self._start_author_install('XenoMods', self._install_xenomods_worker)

    def install_universe_mercs(self, revision):
        pack = universe_mercs.release(self._catalog_cache)
        if not pack or pack['revision'] != revision:
            return {'ok': False, 'error': universe_mercs.INVALID}
        return self._start_author_install('Universe Mercs', self._install_mercs_worker)

    def _start_author_install(self, name, worker, *args):
        with self._lock(), self._game_launch_lock:
            if self.busy:
                return {'ok': False, 'error': 'Уже идёт операция.'}
            error = self._require_game()
            if error:
                return {'ok': False, 'error': error}
            mods_dir = self._ensure_mods_dir()
            exe = mods_dir.parent / 'Rangers.exe'
            if not exe.is_file():
                return {'ok': False, 'error': f'Не найден Rangers.exe в {exe.parent}.'}
            if self._game_is_running(exe):
                return {'ok': False, 'error': f'Закройте игру перед установкой {name}.'}
            self.busy = True
        self._cancel.clear()
        self._begin_op()
        self._emit('op_begin', {'name': f'Установка {name}'})
        self._start_worker(worker, args=(mods_dir, *args))
        return {'ok': True}

    def _apply_mercs(self, mods_dir, *, from_search=False):
        checked = getattr(self, '_mercs_pending', None)
        self._mercs_pending = None
        if not (mods_dir.parent / 'Rangers.exe').is_file():
            raise FileNotFoundError(mods_dir.parent / 'Rangers.exe')
        if self._game_is_running(mods_dir.parent / 'Rangers.exe'):
            raise RuntimeError('Закройте игру перед установкой Universe Mercs.')
        manifest = (checked[1] if not from_search and checked and checked[0] == mods_dir.parent.resolve()
                    else universe_mercs.latest(self.should_cancel))
        self.log('Universe Mercs ' + manifest.version + ' · GitHub / Whisky20')
        backup = universe_mercs.install(manifest, mods_dir, self._progress, self.should_cancel,
                                        self._game_is_running, self.log)
        if backup:
            self.log(f'Universe Mercs · backup: {backup}')
        for mid in universe_mercs.MODS:
            self._updates.pop(mid, None)
            self._descs.pop(mid, None)
            self._names.pop(mid, None)
            self._sections.pop(mid, None)
        for record in self.profile.get('mods', []):
            if (record.get('id') or record.get('mod') or '').split('@')[0] in universe_mercs.MODS:
                record['update_available'] = False
        self._disk_index = None

    def _install_mercs_worker(self, mods_dir):
        error = False
        try:
            self._apply_mercs(mods_dir, from_search=True)
            status = 'Universe Mercs установлены. Выберите моды для подключения в игре.'
        except core.OperationCancelled:
            status = 'Установка Universe Mercs отменена.'
        except Exception as exc:
            error = True
            self.log(f'Universe Mercs: {exc}')
            status = 'Не удалось установить Universe Mercs. Подробности в журнале.'
        finally:
            self.busy = False
        self.log(status)
        self._emit('op_end', {'status': status, 'error': error})
        self._emit('tree_dirty')

    def _install_xenomods_worker(self, mods_dir):
        error = False
        try:
            with tempfile.TemporaryDirectory(dir=self._download_dir(), prefix='xenomods-') as scratch:
                archive = Path(scratch) / 'XenoMods.zip'
                self.log(f'Скачиваю XenoMods {XENOMODS_VERSION} со страницы релиза автора…')
                try:
                    core.download_url(XENOMODS_RELEASE_URL, None, archive, self._progress,
                                      self.should_cancel)
                except requests.RequestException:
                    raise RuntimeError('Не удалось скачать архив со страницы релиза автора.') from None
                if self._game_is_running(mods_dir.parent / 'Rangers.exe'):
                    raise RuntimeError('Закройте игру перед установкой XenoMods.')
                files = core.install_verified_zip(archive, mods_dir, XENOMODS_SHA256,
                                                  self.should_cancel, docs_dir='XenoMods')
                status = 'XenoMods установлены.' if files else 'XenoMods уже установлены.'
                self.log(status)
        except core.OperationCancelled:
            status = 'Установка XenoMods отменена.'
            self.log(status)
        except Exception as exc:
            status = 'Не удалось установить XenoMods. Подробности в журнале.'
            error = True
            self.log(f'XenoMods: {exc}')
        finally:
            self.busy = False
        self._emit('op_end', {'status': status, 'error': error})
        self._emit('tree_dirty')

    def _addons_after_install(self, mods_dir, tok, done, plan=None):
        """После установки: файлы игры паков по выбору — поверх сборки. Нужны паки этой
        установки (пак целиком, его файлы игры, мод из него — и из каталога, и как
        зависимость), а ранее поставленные — только если сейчас ставилось то, что могло
        переписать корень игры."""
        if not done:
            return
        packs = self._get_packs(tok)
        keys = [k for k in (self._addon_key_of(m, packs) for m in done) if k]
        for d in ((plan or {}).get('mods') or {}).values():
            src = d.get('source') or ''
            if (packs.get(src) or {}).get('addon'):
                keys.append(src)
        if keys or (self.profile.get('addon_files')
                    and any(self._writes_game_root(m) for m in done)):
            self._reassert_addon_files(mods_dir, tok, keys)

    @staticmethod
    def _install_result_ok(res):
        """Определить успех из возврата _install_one/_install_bulk_merged.
        None/True -> успех (совместимо с тестами); False или dict с ok=False/missing>0 -> отказ."""
        if res is False:
            return False, None
        if isinstance(res, dict):
            if res.get('ok') is False:
                return False, res.get('error')
            miss = res.get('missing') or (res.get('stats') or {}).get('missing') or 0
            if miss:
                return False, f'не найдено на сервере файлов — {miss}'
        return True, None

    def _install_worker(self, indices):
        tok = self._token()
        mods_dir = self._ensure_mods_dir()
        self.vlog(f'Ставлю в папку: {mods_dir}')
        self._dl_bytes = 0
        done = []
        failed = 0
        status, error = 'Готово', False
        try:
            for i in indices:
                if i >= len(self.profile['mods']):
                    continue
                m = self.profile['mods'][i]
                label = m.get('name') or m.get('id') or '?'
                self.log(f'=== {label} ===')
                old_dl = m.get('last_downloaded')
                old_upd = m.get('update_available')
                try:
                    res = self._install_one(m, mods_dir, tok)
                    ok, reason = self._install_result_ok(res)
                    if not ok:
                        failed += 1
                        if reason:
                            self.log(f'ОШИБКА {label}: {reason}')
                        continue
                    m['last_downloaded'] = datetime.now().isoformat()
                    m['update_available'] = False
                    self._save_profile()
                    done.append(m)
                    self._emit('tree_dirty')
                except core.OperationCancelled:
                    raise
                except Exception as e:
                    m['last_downloaded'] = old_dl
                    m['update_available'] = old_upd
                    failed += 1
                    self.log(f'ОШИБКА {label}: {e}')
            self._addons_after_install(mods_dir, tok, done)
            if failed and not done:
                self.log(f'Установка не удалась: ошибок — {failed}.')
                status, error = 'Ошибка', True
            elif failed:
                self.log(f'Установка завершена с ошибками: установлено {len(done)}, ошибок — {failed}.')
                status, error = 'Завершено с ошибками', True
            else:
                self.log(f'Установка закончена. Обработано пунктов набора: {len(done)}.')
                status, error = 'Готово', False
        except core.OperationCancelled:
            self.log('Установка отменена.')
            status, error = 'Отменено', False
        except Exception as e:
            self.log(f'ОШИБКА установки: {e}')
            status, error = 'Ошибка', True
        self._finish_install(done, status, error=error)

    def _finish_install(self, done, status, error=False):
        # убрать успешно установленные из очереди (по id записи); отказ сохранения
        # обрабатываем здесь один раз, чтобы op_end всегда отправлялся ровно один раз.
        old_mods = list(self.profile.get('mods', []))
        try:
            if done:
                done_ids = {id(m) for m in done}
                self.profile['mods'] = [m for m in old_mods if id(m) not in done_ids]
            self._save_profile()
        except Exception as e:
            self.profile['mods'] = old_mods
            self.log(f'ОШИБКА сохранения профиля после установки: {e}')
            status, error = 'Ошибка', True
        finally:
            self.busy = False
        payload = {'status': status}
        if error or status == 'Ошибка':
            payload['error'] = True
        self._emit('op_end', payload)
        self._emit('tree_dirty')

    def _mark_base_installed(self, camp, unit):
        """Запомнить установленный движок: чья сборка, какой юнит и когда. Дата нужна
        строке «Базовые файлы игры» в списке — иначе после установки от неё не остаётся
        никакого следа (запись очереди удаляется, в Mods движка нет)."""
        self.profile['installed_base'] = unit
        self.profile['base_files'] = {'camp': camp, 'unit': unit,
                                      'date': datetime.now().isoformat()}

    def _install_bulk_merged(self, entries, mods_dir, tok, repo):
        """Установить НЕСКОЛЬКО манифестных bulk-записей (сборок/паков) ОДНИМ проходом
        reconstruct_multi: манифесты всех юнитов сливаются в один eff с приоритетом
        (base<mod<fixes, внутри — load_order), общий мод-id пишется один раз победителем,
        сироты убранного набора прунятся по снимку. Устраняет коллизию, когда два
        отдельных пака несут один мод-id в одну папку (п.10 cross-entry merge)."""
        packs = self._get_packs_strict(tok)
        seen, order = {}, []
        base_units = []
        ok_entries, empty_entries = [], []

        def add_unit(p, tier=None, rank=None, lo=None):
            c, u = p.get('camp'), p.get('name')
            if (c, u) in seen:
                return
            ff, fidx = self._fork_unit_overlay(c, u)
            d = {'camp': c, 'unit': u, 'tier': p.get('tier', tier),
                 'fix_parent': p.get('fix_parent'),
                 'fork_files': ff, 'fork_index': fidx,
                 '_rank': self._unit_install_rank(p, packs) if rank is None else rank,
                 '_lo': p.get('load_order', 999) if lo is None else lo}
            seen[(c, u)] = d
            order.append(d)
            if d['tier'] == 'base':
                base_units.append((c, u))

        for m in entries:
            if m.get('type') == 'camp':
                part_packs = self._camp_part_packs(m.get('camp'), packs,
                                                   m.get('part') or PART_ALL)
                if not part_packs:
                    empty_entries.append(m)
                    self.log(f'В сборке {camp_title(m.get("camp", ""))} для этой части ничего нет — пропускаю.')
                    continue
                ok_entries.append(m)
                for p in part_packs:
                    add_unit(p)
            else:                                 # целый юнит
                ok_entries.append(m)
                p = packs.get(f"{m.get('camp')}/{m.get('unit')}")
                if p:
                    add_unit(p)
                else:                             # нет в packs (форк/нестандарт) — минимум
                    add_unit({'camp': m.get('camp'), 'name': m.get('unit')},
                             tier=None, rank=1, lo=999)

        if not order:
            return {'ok': False, 'error': 'в выбранных сборках нет доступных паков',
                    'ok_entries': [], 'failed_entries': list(entries)}

        order.sort(key=lambda d: (d['_rank'], d['_lo']))
        units = [{k: v for k, v in d.items() if not k.startswith('_')} for d in order]
        self._pack_ctx = 'объединённые паки'
        stats = core.reconstruct_multi(
            repo, units, mods_dir, tok, log=self.log, vlog=self.vlog, tmp_dir=self._download_dir(),
            should_cancel=self.should_cancel, part_cb=self._part_progress,
            byte_cb=self._byte_progress, prune_snap_id='__bulk_merge__',
            chunk_cb=self._chunk_progress, mod_sources=self._pinned_sources(packs),
            skip_mods=self._camp_skips(entries) | universe_mercs.managed(mods_dir))
        has_missing = bool(isinstance(stats, dict) and stats.get('missing'))
        if not has_missing:
            for c, u in base_units:
                self._mark_base_installed(c, u)
        if empty_entries or has_missing:
            err = (f'не найдено на сервере файлов — {stats["missing"]}' if has_missing
                   else f'пустых частей сборки — {len(empty_entries)}')
            return {'ok': False, 'stats': stats, 'error': err,
                    'ok_entries': [] if has_missing else ok_entries,
                    'failed_entries': list(entries) if has_missing else empty_entries}
        return stats

    def _install_one(self, m, mods_dir, tok):
        """Установить ОДНУ запись сборки (camp / unit / desc / zip).
        Возвращает {'ok': True, 'stats': ...} либо {'ok': False, 'error': ...}."""
        protected = universe_mercs.managed(mods_dir)
        if (m.get('mod') or m.get('id') or '').split('@')[0] in protected:
            raise ValueError('Этим модом управляет Universe Mercs.')
        if m.get('type') == 'camp':
            packs = self._get_packs_strict(tok)
            units = sorted(self._camp_part_packs(m['camp'], packs,
                                                 m.get('part') or PART_ALL),
                           key=lambda p: (self._unit_install_rank(p, packs),
                                          p.get('load_order', 999)))
            if not units:
                msg = f'В сборке {camp_title(m["camp"])} для этой части ничего нет.'
                self.log(f'В сборке {camp_title(m["camp"])} для этой части ничего нет '
                         f'— пропускаю.')
                return {'ok': False, 'error': msg}
            ulist = []
            base_units = []
            for p in units:
                ff, fidx = self._fork_unit_overlay(p['camp'], p['name'])
                ulist.append({'unit': p['name'], 'tier': p.get('tier'),
                              'fix_parent': p.get('fix_parent'),
                              'fork_files': ff, 'fork_index': fidx})
                if p.get('tier') == 'base':
                    base_units.append((p['camp'], p['name']))
            self._pack_ctx = f'сборка {m["camp"]}'
            stats = core.reconstruct_camp(
                m['repo'], m['camp'], ulist, mods_dir, tok,
                log=self.log, vlog=self.vlog, tmp_dir=self._download_dir(), should_cancel=self.should_cancel,
                part_cb=self._part_progress, byte_cb=self._byte_progress,
                chunk_cb=self._chunk_progress,
                mod_sources=self._pinned_sources(packs),
                skip_mods=self._camp_skips([m]) | protected)
            if isinstance(stats, dict) and stats.get('missing'):
                return {'ok': False, 'stats': stats,
                        'error': f'не найдено на сервере файлов — {stats["missing"]}'}
            for c, u in base_units:
                self._mark_base_installed(c, u)
            return {'ok': True, 'stats': stats}
        elif m.get('type') == 'unit':
            self._pack_ctx = m.get('name', m.get('unit', ''))
            ff, fidx = self._fork_unit_overlay(m['camp'], m['unit'])
            pack = self._pack_by_name(m['unit']) or m
            stats = core.reconstruct_unit(
                m['repo'], m['camp'], m['unit'], mods_dir, tok,
                self._progress, self.log, tmp_dir=self._download_dir(), mod=m.get('mod') or None,
                should_cancel=self.should_cancel,
                part_cb=self._part_progress, byte_cb=self._byte_progress,
                chunk_cb=self._chunk_progress, vlog=self.vlog,
                skip_present=True,             # «починка»: сверка хешей, качаем только отличия
                is_fix=bool(pack.get('fix_parent') or core.is_fix_tier(pack.get('tier'))
                            or m['unit'] in (getattr(self, '_fixparent', None) or {})),
                fork_files=ff, fork_index=fidx, skip_mods=protected)
            if isinstance(stats, dict) and stats.get('missing'):
                return {'ok': False, 'stats': stats,
                        'error': f'не найдено на сервере файлов — {stats["missing"]}'}
            return {'ok': True, 'stats': stats}
        elif m.get('type') == 'desc':
            if m.get('url'):               # явный форк одного мода по URL (старое поведение)
                idx = core.load_chunk_index(repo=self._repo(), token=tok)
                desc = core.descriptor_for({'url': m['url']}, self._catalog_cache,
                                           self._repo(), tok)
            else:                          # наложение форков поверх основного (по файлам)
                desc, idx = self._overlay(m['id'], m.get('source'))
                # + паки исправлений сборки по пути — как при установке сборки целиком
                desc, _owners = self._with_camp_fixes(desc, m.get('source'), strict=True)
            if desc:
                if desc.get('overlaid'):
                    self.log('  (с дополнительными исправлениями от лаунчера)')
                stats = core.install_descriptor(
                    desc, mods_dir, idx, tok, self._progress, self.log,
                    tmp_dir=self._download_dir(), should_cancel=self.should_cancel,
                    part_cb=self._part_progress, byte_cb=self._byte_progress,
                    chunk_cb=self._chunk_progress, vlog=self.vlog)
                if isinstance(stats, dict) and stats.get('missing'):
                    return {'ok': False, 'stats': stats,
                            'error': f'не найдено на сервере файлов — {stats["missing"]}'}
                return {'ok': True, 'stats': stats}
            else:
                self.log('  этого мода нет в каталоге — ставить нечего')
                return {'ok': False, 'error': 'не удалось получить описание мода'}
        else:
            core.install_zip(m['url'], mods_dir, tok, self._progress, self.log,
                             tmp_dir=self._download_dir(), should_cancel=self.should_cancel)
            return {'ok': True}

    # ───────── установить всю сборку С ЗАВИСИМОСТЯМИ ─────────
    def install_set_with_deps(self):
        """Установить всю сборку: bulk-записи (сборка/пак/zip) обычной логикой +
        каталожные моды (desc/unit-мод) через resolve_set (подтянуть Dependence)."""
        if self.busy:
            return {'ok': False, 'error': 'Уже идёт операция.'}
        gp_before = (self.profile.get('game_path') or '').strip()
        err = self._require_game()
        if err:
            return {'ok': False, 'error': err}
        with self._lock():
            if self.busy:
                return {'ok': False, 'error': 'Уже идёт операция.'}
            if (self.profile.get('game_path') or '').strip() != gp_before:
                err = self._require_game()
                if err:
                    return {'ok': False, 'error': err}
            if not self.profile.get('mods'):
                return {'ok': False, 'error': 'В профиле пока нет позиций. Нажмите «➕ Добавить мод».'}
            self.busy = True
        self._cancel.clear()
        self._begin_op()
        self._emit('op_begin', {'name': 'Установка профиля'})
        self._start_worker(self._resolve_set_worker)
        return {'ok': True}

    def _resolve_set_worker(self):
        try:
            repo, tok = self._repo(), self._token()
            sels, bulk = [], []
            for m in self.profile.get('mods', []):
                t = m.get('type')
                if t == 'desc':
                    sels.append(self._desc_sel(m))
                elif t == 'unit' and m.get('mod') and m['mod'] != BASE_MOD:
                    # '_base' — не мод каталога: resolve_set его не найдёт (в catalog.json
                    # таких записей нет) и он молча уехал бы в missing_deps. Его ставит
                    # reconstruct_unit(mod='_base') → ветка bulk ниже.
                    sel = {'id': m['mod']}
                    if m.get('camp') and m.get('unit'):
                        sel['source'] = f"{m['camp']}/{m['unit']}"
                    sels.append(sel)
                else:
                    bulk.append(m)                    # сборка / весь пак / zip
            plan = None
            if sels:
                self.log('Проверяю, каких ещё модов не хватает для работы выбранных…')
                try:
                    cat = core.load_catalog('descriptors/catalog.json', repo, tok)
                    plan = core.resolve_set(sels, cat, repo, tok)
                    protected = universe_mercs.managed(self._mods_dir())
                    for mid in list(plan['order']):
                        if mid.split('@')[0] in protected:
                            self.log(f'{mid} · Universe Mercs')
                            plan['order'].remove(mid)
                            plan['mods'].pop(mid, None)
                except core.OperationCancelled:
                    self.log('Отменено.'); self._finish_set('Отменено'); return
                except Exception as e:
                    self.log(f'ОШИБКА: не удалось составить список нужных модов ({e})')
                    self._finish_set('Ошибка', error=True); return
                if plan['added_deps']:
                    self.log('➕ доставлю моды, без которых выбранные не заработают: '
                             + ', '.join(plan['added_deps']))
                if plan['missing_deps']:
                    self.log('⚠ этих нужных модов в каталоге нет, поставить их лаунчер не может: '
                             + ', '.join(plan['missing_deps']))
                for a, b in plan['conflicts']:
                    self.log(f'⚠ КОНФЛИКТ: моды «{a}» и «{b}» вместе не работают')
            self._pending_set = {'plan': plan, 'bulk': bulk, 'repo': repo, 'tok': tok}
            order = (plan or {}).get('order', [])
            # bulk-записи (целые сборки/паки/архивы) — считать в них моды поштучно не выходит
            # (сборка ставится пофайлово через reconstruct_camp), поэтому передаём их описания,
            # а фронт покажет «все моды сборки …» вместо бессмысленного «сборок: 1».
            bulk_items = [{'type': m.get('type'), 'name': m.get('name', ''),
                           'camp': m.get('camp', ''), 'mod': m.get('mod', ''),
                           'part': m.get('part') or ''} for m in bulk]
            self._emit('deps_confirm', {
                'count': len(order), 'bulk': len(bulk), 'bulk_items': bulk_items,
                'added_deps': (plan or {}).get('added_deps', []),
                'missing_deps': (plan or {}).get('missing_deps', []),
                'conflicts': [list(p) for p in (plan or {}).get('conflicts', [])],
                'order': list(order)[:60],
            })
        except core.OperationCancelled:
            self.log('Отменено.'); self._finish_set('Отменено')
        except Exception as e:
            self.log(f'ОШИБКА: не удалось составить список нужных модов ({e})')
            self._finish_set('Ошибка', error=True)

    def confirm_install_deps(self):
        ps = getattr(self, '_pending_set', None)
        if not ps:
            return {'ok': False}
        self._pending_set = None
        self._start_worker(self._install_set_worker, args=(ps,))
        return {'ok': True}

    def cancel_deps(self):
        self._pending_set = None
        self.log('Установка профиля отменена.')
        self._finish_set('Отменено')
        return {'ok': True}

    def _install_set_worker(self, ps):
        repo, tok = ps['repo'], ps['tok']
        mods_dir = self._ensure_mods_dir()
        self.vlog(f'Ставлю в папку: {mods_dir}')
        self._dl_bytes = 0
        plan, bulk = ps['plan'], ps['bulk']
        done = []
        failed = 0
        status, error = 'Готово', False
        try:
            man_bulk = [m for m in bulk
                        if m.get('type') in ('camp', 'unit') and not m.get('mod')]
            if len(man_bulk) >= 2:
                for m in man_bulk:
                    self.log(f'=== {m.get("name", "?")} ===')
                saved_fields = [(m, m.get('last_downloaded'), m.get('update_available')) for m in man_bulk]
                try:
                    res = self._install_bulk_merged(man_bulk, mods_dir, tok, repo)
                    ok, reason = self._install_result_ok(res)
                    if not ok:
                        partial_ok = (res.get('ok_entries') if isinstance(res, dict) else None) or []
                        partial_fail = (res.get('failed_entries') if isinstance(res, dict) else None) or man_bulk
                        if partial_ok:
                            now = datetime.now().isoformat()
                            for m in partial_ok:
                                m['last_downloaded'] = now
                                m['update_available'] = False
                            self._save_profile()
                            done.extend(partial_ok)
                            self._emit('tree_dirty')
                        failed += len(partial_fail)
                        self.log(f'ОШИБКА: не удалось поставить часть паков ({reason or "неполная установка"})')
                    else:
                        now = datetime.now().isoformat()
                        for m in man_bulk:
                            m['last_downloaded'] = now
                            m['update_available'] = False
                        self._save_profile()
                        done.extend(man_bulk)
                        self._emit('tree_dirty')
                except core.OperationCancelled:
                    raise
                except Exception as e:
                    for m, old_dl, old_upd in saved_fields:
                        m['last_downloaded'] = old_dl
                        m['update_available'] = old_upd
                    failed += len(man_bulk)
                    self.log(f'ОШИБКА: не удалось поставить несколько паков разом ({e})')
                bulk = [m for m in bulk if m not in man_bulk]
            for m in bulk:                        # zip / одиночная запись — обычной логикой
                if self.should_cancel():
                    raise core.OperationCancelled()
                label = m.get('name') or m.get('id') or '?'
                self.log(f'=== {label} ===')
                old_dl = m.get('last_downloaded')
                old_upd = m.get('update_available')
                try:
                    res = self._install_one(m, mods_dir, tok)
                    ok, reason = self._install_result_ok(res)
                    if not ok:
                        failed += 1
                        if reason:
                            self.log(f'ОШИБКА {label}: {reason}')
                        continue
                    m['last_downloaded'] = datetime.now().isoformat()
                    m['update_available'] = False
                    self._save_profile()
                    done.append(m)
                    self._emit('tree_dirty')
                except core.OperationCancelled:
                    raise
                except Exception as e:
                    m['last_downloaded'] = old_dl
                    m['update_available'] = old_upd
                    failed += 1
                    self.log(f'ОШИБКА {label}: {e}')
            if plan and plan.get('order'):        # каталожные моды + зависимости
                ov_index = self._overlay_plan(plan)   # наложить форки на каждый мод плана
                if ov_index is not None:
                    index = ov_index
                else:
                    idx_url = next((d.get('chunk_index_url') for d in plan['mods'].values()
                                    if d.get('chunk_index_url')), None)
                    index = core.load_chunk_index(url=idx_url, repo=repo, token=tok)
                # + паки исправлений сборки по пути — как при установке сборки целиком
                for mid, d in list(plan['mods'].items()):
                    plan['mods'][mid], _owners = self._with_camp_fixes(d, d.get('source'), strict=True)
                self._pack_ctx = 'набор модов'
                results = core.install_set(plan, mods_dir, index, token=tok, log=self.log,
                                           vlog=self.vlog,
                                           tmp_dir=self._download_dir(), should_cancel=self.should_cancel,
                                           part_cb=self._part_progress, byte_cb=self._byte_progress)
                results = results if isinstance(results, dict) else {}
                ok_mids, bad_mids = set(), set()
                for mid in plan['order']:
                    st = results.get(mid)
                    miss = (st or {}).get('missing', 0) if isinstance(st, dict) else 0
                    if miss:
                        bad_mids.add(mid)
                        self.log(f'ОШИБКА {mid}: не найдено на сервере файлов — {miss}')
                    else:
                        ok_mids.add(mid)
                now = datetime.now().isoformat()
                matched_bad = set()
                for m in self.profile.get('mods', []):
                    mid = m.get('id') or m.get('mod')
                    if not mid or mid not in plan['mods']:
                        continue
                    if mid in bad_mids:
                        matched_bad.add(mid)
                        failed += 1
                        continue
                    m['installed_version'] = plan['mods'][mid].get('version')
                    m['last_downloaded'] = now
                    m['update_available'] = False
                    done.append(m)
                # Неудавшиеся зависимости (не в profile['mods'], но в plan['order']) тоже считаем сбоем
                failed += len(bad_mids - matched_bad)
                if ok_mids:
                    self.log(f'Моды набора установлены: {len(ok_mids)} '
                             f'{core.plural_mods(len(ok_mids))} (вместе с нужными им).')
            if plan and plan.get('missing_requested'):
                miss_req = plan['missing_requested']
                failed += len(miss_req)
                self.log('ОШИБКА: выбранные моды отсутствуют в каталоге: ' + ', '.join(miss_req))
            self._addons_after_install(mods_dir, tok, done, plan)
            if failed and not done:
                self.log(f'Установка не удалась: ошибок — {failed}.')
                status, error = 'Ошибка', True
            elif failed:
                self.log(f'Установка завершена с ошибками: установлено {len(done)}, ошибок — {failed}.')
                status, error = 'Завершено с ошибками', True
            else:
                self.log('Установка закончена.')
                status, error = 'Готово', False
        except core.OperationCancelled:
            self.log('Установка отменена.')
            status, error = 'Отменено', False
        except Exception as e:
            self.log(f'ОШИБКА установки: {e}')
            status, error = 'Ошибка', True
        self._finish_set(status, done, error=error)

    def _finish_set(self, status, done=None, error=False):
        old_mods = list(self.profile.get('mods', []))
        try:
            if done:
                done_ids = {id(m) for m in done}
                self.profile['mods'] = [m for m in old_mods if id(m) not in done_ids]
                self._save_profile()
        except Exception as e:
            self.profile['mods'] = old_mods
            self.log(f'ОШИБКА сохранения профиля после установки: {e}')
            status, error = 'Ошибка', True
        finally:
            self.busy = False
        payload = {'status': status}
        if error or status == 'Ошибка':
            payload['error'] = True
        self._emit('op_end', payload)
        self._emit('tree_dirty')

    # ───────── добавление мода в сборку ─────────
    def get_camp_packs(self):
        """{сборка: [{key,camp,unit,name,tier,load_order}]} для каскада добавления."""
        try:
            packs = self._get_packs(self._token())
            camps = core.camp_packs(packs)
            for entries in camps.values():
                for entry in entries:
                    entry['in_profile'] = any(
                        (record.get('type') == 'unit' and record.get('camp') == entry.get('camp')
                         and record.get('unit') == entry.get('unit') and not record.get('mod'))
                        or (record.get('type') == 'camp' and record.get('camp') == entry.get('camp')
                            and (record.get('part') or PART_ALL) == PART_ALL and not entry.get('addon'))
                        for record in self.profile.get('mods', []))
            return {'ok': True, 'camps': camps}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    # Порядок сборок в быстром старте — как на вики (сперва самая полная), а не по алфавиту.
    QUICK_CAMP_ORDER = ('universe', 'redux', 'original')

    def get_camp_choices(self):
        """Сборки для «быстрого старта»: [{camp, title, mods, has_base, in_profile}].
        mods — сколько модов каталога имеют вариант этой сборки (None, пока каталог не
        прогрет: счётчик косметический, ждать его не нужно). in_profile — сборка уже
        набрана целиком, повторный клик ничего не добавит."""
        try:
            packs = self._get_packs(self._token())
        except Exception as e:
            return {'ok': False, 'error': str(e)}
        # 'shared' — не сборка (его паки подмешаны в каждую), а пак по выбору целой
        # сборкой не ставится — ни того, ни другого в быстром старте нет
        camps = sorted({p.get('camp') for p in packs.values()
                        if p.get('camp') and p.get('camp') != 'shared'
                        and not p.get('addon')},
                       key=lambda c: (self.QUICK_CAMP_ORDER.index(c)
                                      if c in self.QUICK_CAMP_ORDER else len(self.QUICK_CAMP_ORDER), c))
        cat_ready = self._catalog_cache is not None
        have = {(m.get('camp'), m.get('part') or PART_ALL)
                for m in self.profile.get('mods', []) if m.get('type') == 'camp'}
        out = []
        for c in camps:
            whole = (c, PART_ALL) in have or {(c, PART_BASE), (c, PART_MODS)} <= have
            out.append({
                'camp': c, 'title': camp_title(c),
                'mods': (len(self._camp_member_mids(c)) if cat_ready else None),
                'has_base': any(p.get('tier') == 'base' and p.get('camp') == c
                                for p in packs.values()),
                'in_profile': whole})
        return {'ok': True, 'camps': out, 'base_camp': self._profile_base_camp()}

    def get_unit_mods(self, camp, unit):
        """Список модов пака (для выбора конкретного мода). Каждый мод — объект
        {key, name, camps, desc}: key — папка (мод-ключ для установки), а имя/описание/
        метки берём у варианта ИМЕННО этой сборки (redux→Pol*, orig/uni→Shu*), чтобы в
        диалоге не показывались Shu*-названия для redux-пака."""
        try:
            keys = core.list_unit_mods(self._repo(), camp, unit, self._token(),
                                       mods_dir=self._mods_dir() if self._game_root() else None)
        except Exception as e:
            return {'ok': False, 'error': str(e)}
        added = self._profile_mod_ids()
        out = []
        addon = bool((self._packs_cache or {}).get(f'{camp}/{unit}', {}).get('addon'))
        for key in keys:
            if key == BASE_MOD:
                out.append({'key': key, 'camps': [],
                            'name': ADDON_FILES_TITLE if addon else BASE_MOD_LABEL,
                            'desc': ADDON_FILES_DESC if addon else BASE_MOD_DESC})
                continue
            ent = self._camp_variant_entry(key, camp)
            if ent and ent[1]:
                e = ent[1]
                out.append({'key': key, 'name': e.get('name') or key.split('/')[-1],
                            'camps': sorted(self._entry_camps(e)),
                            'desc': e.get('description', '')})
            else:
                out.append({'key': key, 'name': key.split('/')[-1], 'camps': [], 'desc': ''})
        for entry in out:
            entry['in_profile'] = entry['key'].split('@', 1)[0] in added if entry['key'] != BASE_MOD else any(
                record.get('type') == 'unit' and record.get('camp') == camp
                and record.get('unit') == unit and record.get('mod') in (None, '', BASE_MOD)
                for record in self.profile.get('mods', []))
        return {'ok': True, 'mods': out}

    def _profile_base_camp(self):
        """Сборка, движок которой уже набран в профиле (база целиком, часть 'base' или
        псевдо-мод '_base'), или None. Две базы разом ставить нельзя — их файлы движка
        перетирают друг друга по (rank, load_order), а не «вторая поверх первой»."""
        packs = self._packs_cache or {}
        for m in self.profile.get('mods', []):
            t, c = m.get('type'), m.get('camp')
            if t == 'camp' and (m.get('part') or PART_ALL) in (PART_BASE, PART_ALL):
                return c
            if t == 'unit':
                if packs.get(f"{c}/{m.get('unit')}", {}).get('addon'):
                    continue                     # файлы игры пака по выбору — не движок
                if m.get('mod') == BASE_MOD:
                    return c
                if not m.get('mod') and packs.get(
                        f"{c}/{m.get('unit')}", {}).get('tier') == 'base':
                    return c
        return None

    def _profile_camp_hint(self):
        """Сборка, на которую нацелен НАБОР игрока, или None. Сперва движок (_profile_base_camp),
        а если базы в профиле ещё нет — единственная сборка среди записей camp/unit. Нужна
        холодному фолбэку выбора варианта: на чистой игре установленной базы нет, и без этой
        подсказки versions_differ-мод показывался вариантом чужой сборки (default_source).
        Сборок в наборе несколько → None (гадать нельзя, пусть решает default_source)."""
        base = self._profile_base_camp()
        if base:
            return base
        # 'shared' — не сборка: его паки (фоны, паки по выбору) годятся для любой
        camps = {m.get('camp') for m in self.profile.get('mods', [])
                 if m.get('type') in ('camp', 'unit') and m.get('camp')
                 and m.get('camp') != 'shared'}
        return camps.pop() if len(camps) == 1 else None

    def _base_conflict_error(self, camp):
        """Текст отказа, если в профиле уже есть база ДРУГОЙ сборки. None — можно."""
        have = self._profile_base_camp()
        if not have or have == camp:
            return None
        return (f'В профиле уже есть движок сборки «{camp_title(have)}». Две базы разом '
                f'ставить нельзя: их файлы игры перетрут друг друга, а сейвы привязаны '
                f'к базе. Уберите «{camp_title(have)}» из профиля или добавьте из '
                f'«{camp_title(camp)}» только моды.')

    def add_mod(self, payload):
        """Добавить запись в сборку. payload:
        {mode:'src'|'fork', camp, pack:{camp,unit,name}|None, mod:'', part:'', url:''}"""
        repo = self._repo()
        if payload.get('mode') == 'search':
            mid = (payload.get('id') or '').strip()
            if not mid:
                return {'ok': False, 'error': 'Не выбран мод.'}
            self._dedup_folder(mid)
            entry = {'type': 'desc', 'id': mid, 'repo': repo,
                     'name': (payload.get('name') or mid.split('/')[-1])}
            src = (payload.get('source') or '').strip()
            if src:
                entry['source'] = src
            self.profile.setdefault('mods', []).append(entry)
            self._save_profile()
            return {'ok': True}
        if payload.get('mode') == 'fork':
            url = (payload.get('url') or '').strip()
            if not url:
                return {'ok': False, 'error': 'Укажите ссылку на дескриптор форка.'}
            nm = url.rsplit('/', 1)[-1].replace('.json', '') or 'форк'
            self.profile.setdefault('mods', []).append({
                'type': 'desc', 'name': nm, 'repo': repo,
                'catalog': 'descriptors/catalog.json', 'id': '', 'source': '',
                'url': url})
            self._save_profile()
            return {'ok': True}
        camp = (payload.get('camp') or '').strip()
        if not camp:
            return {'ok': False, 'error': 'Выберите сборку.'}
        pack = payload.get('pack')
        if not pack:                                   # часть сборки: движок / моды
            part = (payload.get('part') or PART_ALL).strip()
            if part not in (PART_BASE, PART_MODS, PART_ALL):
                part = PART_ALL
            # дедуп: повторный клик по тому же пункту не должен плодить записи
            if any(m.get('type') == 'camp' and m.get('camp') == camp
                   and (m.get('part') or PART_ALL) == part
                   for m in self.profile.get('mods', [])):
                return {'ok': True, 'dup': True}
            if part in (PART_BASE, PART_ALL):
                err = self._base_conflict_error(camp)
                if err:
                    return {'ok': False, 'error': err}
            self.profile.setdefault('mods', []).append({
                'type': 'camp', 'camp': camp, 'part': part, 'repo': repo,
                'name': f'{camp_title(camp)} — {PART_TITLES[part]}'})
            self._save_profile()
            return {'ok': True}
        mod = {'type': 'unit', 'repo': repo, 'camp': pack['camp'], 'unit': pack['unit'],
               'name': pack['name'], 'mod': ''}
        msel = (payload.get('mod') or '').strip()
        pk = (self._packs_cache or {}).get(f"{pack['camp']}/{pack['unit']}", {})
        # пак по выбору: его файлы игры ложатся поверх движка сборки, а не вместо него —
        # запрет второй базы и замена «Базовых файлов игры» его не касаются
        addon = bool(pk.get('addon'))
        # база другой сборки уже в профиле → и целый base-пак, и его '_base' запрещены
        base_pack = pk.get('tier') == 'base'
        if not addon and (msel == BASE_MOD or (base_pack and (not msel or msel == ALL_PACK))):
            err = self._base_conflict_error(pack['camp'])
            if err:
                return {'ok': False, 'error': err}
        if msel and msel != ALL_PACK:
            if addon and msel == BASE_MOD:
                self.profile['mods'] = [
                    m for m in self.profile.get('mods', [])
                    if not (m.get('type') == 'unit' and m.get('camp') == pack['camp']
                            and m.get('unit') == pack['unit'] and m.get('mod') == BASE_MOD)]
                mod['mod'] = msel
                mod['name'] = f"{pack['name']} — {ADDON_FILES_LABEL}"
            else:
                self._dedup_folder(msel)           # один вариант на папку (#2.2)
                mod['mod'] = msel
                mod['name'] = BASE_MOD_LABEL if msel == BASE_MOD else msel
        self.profile.setdefault('mods', []).append(mod)
        self._save_profile()
        return {'ok': True}

    def _dedup_folder(self, mid):
        """Убрать из набора прежние записи ТОГО ЖЕ мода (та же дисковая папка/база), чтобы
        не оказалось двух вариантов одной папки с разными метками (правило #2.2). База —
        id без @-варианта; затрагивает только записи-моды (unit с mod / desc с id)."""
        base = (mid or '').split('@', 1)[0]
        if not base:
            return
        packs = self._packs_cache or {}
        kept, dropped = [], 0
        for m in self.profile.get('mods', []):
            emid = m.get('mod') or m.get('id') or ''
            if emid and emid.split('@', 1)[0] == base and m.get('type') in ('unit', 'desc'):
                if base == BASE_MOD and packs.get(
                        f"{m.get('camp')}/{m.get('unit')}", {}).get('addon'):
                    kept.append(m)             # файлы игры пака по выбору — поверх базы
                    continue
                dropped += 1
                continue
            kept.append(m)
        if dropped:
            self.profile['mods'] = kept
            nm = BASE_MOD_LABEL if base == BASE_MOD else base.split('/')[-1]
            self.log(f'Версия мода «{nm}» в наборе заменена.')

    # ───────── обновление с сохранением правок (Фаза 4) ─────────
    def _desc_sel(self, m):
        if m.get('url'):
            return {'url': m['url']}
        sel = {'id': m['id']}
        if m.get('source'):
            sel['source'] = m['source']
        return sel

    def start_merge(self, iids):
        if self.busy:
            return {'ok': False, 'error': 'Уже идёт операция.'}
        gp_before = (self.profile.get('game_path') or '').strip()
        err = self._require_game()
        if err:
            return {'ok': False, 'error': err}
        with self._lock():
            if self.busy:
                return {'ok': False, 'error': 'Уже идёт операция.'}
            if (self.profile.get('game_path') or '').strip() != gp_before:
                err = self._require_game()
                if err:
                    return {'ok': False, 'error': err}
            targets, skipped, frozen = [], 0, 0
            managed = universe_mercs.managed(self._mods_dir())
            author_selected = False
            for iid in iids:
                mid = iid[2:] if iid.startswith('d:') else iid.partition('#')[2]
                if iid[1:].isdigit() and int(iid[1:]) >= len(self.profile['mods']):
                    skipped += 1
                    continue
                if iid.startswith('p') and iid[1:].isdigit():
                    record = self.profile['mods'][int(iid[1:])]
                    mid = record.get('id') or record.get('mod')
                if (mid or '').split('@')[0] in managed:
                    author_selected = True
                    continue
                if iid.startswith('d:'):
                    if self._is_frozen(iid[2:]):
                        frozen += 1; continue      # 🔒 «не обновлять» — не трогаем
                    targets.append(('disk', iid[2:]))
                elif iid[1:].isdigit() and self.profile['mods'][int(iid[1:])].get('type') == 'desc':
                    i = int(iid[1:])
                    if self._is_frozen(self.profile['mods'][i].get('id')):
                        frozen += 1; continue
                    targets.append(('profile', i))
                else:
                    skipped += 1
            if author_selected:
                if any(self._is_frozen(mid) for mid in managed):
                    frozen += 1
                else:
                    targets.insert(0, ('mercs', self._mods_dir()))
            if not targets and frozen:
                return {'ok': False, 'error':
                        'Все выбранные моды помечены 🔒 «не обновлять». Снимите пометку '
                        '(ПКМ по строке), если хотите их обновить.'}
            if not targets:
                return {'ok': False, 'error':
                        'Выберите мод из профиля (добавленный из каталога/по ссылке) '
                        'или мод из «Установлено в игре». Паки/сборки обновляются кнопкой «Установить».'}
            self.busy = True
        self._cancel.clear()
        self._merge_queue = targets
        self._merge_remember = {}          # запомненные решения конфликтов (status -> code)
        self._merge_remember_on = False    # «больше не спрашивать» до конца серии
        self._silent_updates = []          # тихо применённые моды (для итогового тоста)
        self._merge_total = len(targets)   # для итоговой строки журнала
        self._merge_applied = {}           # сборка -> [обновлённые моды]
        self._merge_failed = []            # моды, которые не обновились (или не до конца)
        self._merge_cancelled = False      # игрок нажал «Отмена»
        self._begin_op()
        self._emit('op_begin', {'name': 'Обновление'})
        self.log(f'Обновляю моды: выбрано {len(targets)} '
                 f'{core.plural_mods(len(targets))}.')
        if skipped:
            self.log(f'Пропускаю {skipped}: это паки и сборки целиком — они ставятся '
                     f'кнопкой «Установить».')
        if frozen:
            self.log(f'Пропускаю {frozen} с пометкой 🔒 «не обновлять».')
        self._start_worker(self._merge_next)
        return {'ok': True}

    def _finish_merge_series(self):
        status = 'Готово'
        try:
            self._log_merge_summary()      # итог в журнале: сколько модов какой сборки
            self._emit_silent_summary()    # тост-итог по тихо применённым модам
            # итог серии — честный: до 0.28.0 здесь всегда было «Готово», даже если
            # обновление упало или было отменено (аудит 15.10.2026, находка L5)
            failed = getattr(self, '_merge_failed', None) or []
            if getattr(self, '_merge_cancelled', False):
                status = 'Отменено'
            elif failed:
                status = 'Ошибка'
                self.log(f'Не обновились: {", ".join(failed)} — причина выше в журнале; '
                         f'отметка «⬆ обновление» у них осталась.')
            else:
                status = 'Готово'
        finally:
            self._merge_failed, self._merge_cancelled = [], False
            self.busy = False
            payload = {'status': status}
            if status == 'Ошибка':
                payload['error'] = True
            self._emit('op_end', payload)
            self._emit('tree_dirty')

    def _merge_next(self):
        try:
            while True:
                if self.should_cancel():
                    self._merge_queue = []
                    self._merge_cancelled = True
                if not getattr(self, '_merge_queue', None):
                    self._finish_merge_series()
                    return
                kind, ref = self._merge_queue.pop(0)
                if kind == 'mercs':
                    try:
                        if ref != self._mods_dir() or not universe_mercs.managed(ref):
                            raise ValueError(universe_mercs.INVALID)
                        self._apply_mercs(ref)
                        self._merge_applied.setdefault('Universe Mercs', []).append('Universe Mercs')
                    except core.OperationCancelled:
                        self._merge_cancelled = True
                        self._merge_queue.clear()
                    except Exception as exc:
                        self.log(f'Universe Mercs: {exc}')
                        self._merge_failed_add('Universe Mercs')
                    continue
                elif kind == 'profile':
                    cont = self._plan_merge_profile(ref, _from_loop=True)
                else:
                    cont = self._plan_merge_disk(ref, _from_loop=True)
                if not cont:
                    return
        except Exception as exc:
            self.log(f'ОШИБКА очереди обновления: {exc}')
            self._merge_queue = []
            self._merge_failed_add('?')
            self._finish_merge_series()

    def _emit_plan_or_skip(self, target, desc, plan, index, _from_loop=False):
        s = plan['summary']
        actionable = (sum(s.get(k, 0) for k in
                          ('add', 'update', 'automerge', 'deleted_clean'))
                      + s.get('conflicts', 0))
        if actionable == 0:
            self.log(f'{plan.get("id")}: обновлять нечего — в игре уже свежая версия '
                     f'(отличия только в ваших правках).')
            # согласованность с детектом: раз обновлять нечего — снять бейдж «обновление»
            upd_mid = target[1] if target[0] == 'disk' else (desc.get('id') if desc else None)
            if upd_mid:
                self._updates.pop(upd_mid, None)
                self._emit('tree_dirty')
            if _from_loop:
                return True
            self._merge_next()
            return False
        self._pending_merge = {'target': target, 'desc': desc, 'plan': plan, 'index': index}
        # «Запомнить решения до конца обновления»: если все конфликты этого мода
        # покрыты ранее запомненными решениями (по типу конфликта) — применяем без
        # диалога, чтобы не спрашивать по каждому моду.
        auto = self._remembered_decisions(plan)
        if auto is not None:
            self.log(f'{plan.get("id")}: спорные файлы решаю так же, как вы решили раньше '
                     f'в этом обновлении.')
            pm = self._pending_merge
            self._pending_merge = None
            self._start_worker(self._apply_merge_worker, args=(pm, auto))
            return False
        # Тихий режим (по умолчанию): бесконфликтный апдейт применяем БЕЗ окна — все
        # действия автоматические и безопасные, спрашивать нечего. Окно всплывает только
        # при конфликтах, либо если игрок включил «всегда показывать план».
        if s.get('conflicts', 0) == 0 and not self.config.get('always_show_plan', False):
            pm = self._pending_merge
            self._pending_merge = None
            self.log(f'{plan.get("id")}: спорных файлов нет — обновляю сразу, '
                     f'ничего не спрашивая.')
            # в итоговый тост «обновлён» мод попадёт только после удачного применения
            self._start_worker(self._apply_merge_worker, args=(pm, {}, True))
            return False
        self._emit('merge_plan', self._serialize_plan(plan))
        return False

    def _log_merge_summary(self):
        """Итог серии обновлений в журнале — по сборкам, с именами модов в подробном.
        Строка «сколько из скольких» нужна и игроку, и автору мода, которому этот
        журнал перешлют: сразу видно, дошло ли обновление до всех выбранных модов."""
        applied = getattr(self, '_merge_applied', None)
        total = getattr(self, '_merge_total', 0)
        if not total:
            return
        self._merge_total = 0                      # итог печатаем один раз на серию
        n = sum(len(v) for v in (applied or {}).values())
        self.log(f'Обновление закончено: обновлено {n} из {total} '
                 f'{core.plural_mods(total)}.')
        for camp in sorted(applied or {}, key=lambda c: c or ''):
            mods = sorted(applied[camp])
            self.log(f'{camp_title(camp)}: обновлено {len(mods)} '
                     f'{core.plural_mods(len(mods))}')
            self.vlog(f'{camp_title(camp)} — обновлены: ' + ', '.join(mods))

    def _emit_silent_summary(self):
        """Тост-итог по модам, применённым в тихом режиме (в конце очереди)."""
        ups = getattr(self, '_silent_updates', None) or []
        self._silent_updates = []
        if not ups:
            return
        if len(ups) == 1:
            u = ups[0]; s = u['summary']
            repl = s.get('update', 0) + s.get('automerge', 0)
            kept = s.get('player_only', 0)
            deleted = u.get('deleted', s.get('deleted_clean', 0))
            parts = []
            if repl:
                parts.append(f'обновлено {repl} {_plF(repl)}')
            if s.get('add', 0):
                parts.append(f'добавлено {s["add"]} {_plF(s["add"])}')
            if deleted:
                parts.append(f'удалено {deleted} {_plF(deleted)}')
            if kept:
                parts.append('ваши правки сохранены')
            detail = ' · '.join(parts) or 'без изменений файлов'
            self._emit('merge_silent', {'text': f'{u["id"]} обновлён',
                                        'sub': detail, 'sub_parts': parts or [detail], 'count': 1})
        else:
            self._emit('merge_silent',
                       {'text': f'Обновлено модов: {len(ups)}',
                        'sub': 'все — автоматически, ваши правки сохранены',
                        'count': len(ups)})

    def _remembered_decisions(self, plan):
        """Если игрок выбрал «Запомнить» (self._merge_remember_on) — применяем все
        следующие моды БЕЗ диалога: конфликты решаются запомненным выбором по типу,
        а не покрытые типы — дефолтом; add/update и так авто. Иначе (None) — диалог.
        При повреждённом снимке (snapshot_corrupt) автоприменение отключаем — игрок
        должен явно подтвердить выбор."""
        if plan.get('snapshot_corrupt'):
            return None
        if not getattr(self, '_merge_remember_on', False):
            return None
        rem = getattr(self, '_merge_remember', {})
        has_snap = plan.get('has_snapshot', True)
        snap_corrupt = bool(plan.get('snapshot_corrupt', False))
        dec = {}
        for r in plan['actions']:
            if r['status'] in CONFLICT_OPTIONS:
                dec[r['relpath']] = (rem.get(r['status'])
                                     or core.default_decision(r['status'], has_snap, snap_corrupt))
        return dec

    def _serialize_plan(self, plan):
        groups = {}
        for r in plan['actions']:
            groups.setdefault(r['status'], []).append(core.install_relpath(r['relpath']))
        conflicts = []
        has_snap = plan.get('has_snapshot', True)
        snap_corrupt = bool(plan.get('snapshot_corrupt', False))
        for r in plan['actions']:
            if r['status'] in CONFLICT_OPTIONS:
                conflicts.append({
                    'relpath': r['relpath'],
                    'display': core.install_relpath(r['relpath']),
                    'status': r['status'],
                    'options': [{'label': l, 'code': c} for l, c in CONFLICT_OPTIONS[r['status']]],
                    'default': core.default_decision(r['status'], has_snap, snap_corrupt),
                })
        return {
            'id': plan.get('id'), 'version_old': plan.get('version_old'),
            'version_new': plan.get('version_new'), 'summary': plan['summary'],
            'snapshot_corrupt': snap_corrupt,
            'groups': groups, 'labels': STATUS_LABELS, 'conflicts': conflicts,
        }

    def _resolve_profile_update(self, i):
        """Собрать (desc, plan, index) для мода профиля (без применения). None — если
        обновлять нечем (нет дескриптора/снимка). Может бросить OperationCancelled/Exception.
        Используется и обычным обновлением, и предпросмотром плана (preview_update_plan)."""
        m = self.profile['mods'][i]
        repo, tok = self._repo(), self._token()
        mods_dir = self._mods_dir()
        cat = {}
        if not m.get('url'):
            cat = core.load_catalog(m.get('catalog', 'descriptors/catalog.json'), repo, tok)
        desc = core.descriptor_for(self._desc_sel(m), cat, repo, tok)
        if not desc:
            self.log('Не удалось получить описание мода — похоже, его нет в каталоге.')
            return None
        if not m.get('url'):           # + паки исправлений сборки, как при установке сборки
            desc, _owners = self._with_camp_fixes(desc, desc.get('source'), strict=True)
        snap, snap_err = core.load_install_snapshot_status(mods_dir, desc.get('id'))
        if snap is None and not snap_err:
            self.log('Лаунчер этот мод не ставил, поэтому не знает, что в нём ваше, а что '
                     'авторское. Установите его лаунчером один раз — дальше будет обновляться.')
            return None
        if snap_err:
            self.log(f'⚠ {desc.get("id")}: снимок установки повреждён ({snap_err}) — '
                     f'проверьте конфликты при обновлении.')
        desc, index = self._overlay_theirs(desc, desc.get('source'), allow=not m.get('url'), strict=True)
        plan = core.plan_update_merge(desc, mods_dir, index, token=tok, log=self.log,
                                      snapshot=snap, snapshot_corrupt=bool(snap_err),
                                      tmp_dir=self._download_dir(),
                                      progress_cb=self._progress,
                                      should_cancel=self.should_cancel)
        return desc, plan, index

    def _plan_merge_profile(self, i, _from_loop=False):
        m = self.profile['mods'][i]
        self.log(f'=== Обновляю мод: {m.get("name", m.get("id", "?"))} ===')
        try:
            res = self._resolve_profile_update(i)
        except core.OperationCancelled:
            self.log('Подготовка обновления отменена.')
            self._merge_cancelled = True
            if _from_loop:
                return True
            self._merge_next(); return False
        except Exception as e:
            self.log(f'ОШИБКА при подготовке обновления: {e}')
            self._merge_failed_add(m.get('id') or m.get('name'))
            if _from_loop:
                return True
            self._merge_next(); return False
        if res is None:
            self._merge_failed_add(m.get('id') or m.get('name'))
            if _from_loop:
                return True
            self._merge_next(); return False
        desc, plan, index = res
        return self._emit_plan_or_skip(('profile', i), desc, plan, index, _from_loop=_from_loop)

    def _full_variant_descriptor(self, key, cat, repo, tok, source=None, strict=False):
        """Полный дескриптор варианта: НАБОР ФАЙЛОВ = слияние ВСЕХ источников его сборки
        (base-installer + *_fixes), fixes поверх base. Иначе default_source, указывающий
        на куцый *_fixes-пак (напр. 5 файлов из 54), даёт неполный «theirs» — и апдейт
        сносит остальные файлы мода: «при смене Pol/Shu мод полностью удаляется».
        source задаёт сборка (по умолчанию default_source записи). Все дескрипторы
        адресуют один общий HF-индекс, поэтому блобы из разных паков резолвятся."""
        ent = cat.get(key) or {}
        src = source or ent.get('default_source') or ''
        camp = src.split('/')[0]
        srcs = [v['source'] for v in ent.get('variants', [])
                if (v.get('source') or '').split('/')[0] == camp] if camp else []
        try:
            packs = self._get_packs_strict(tok) if strict else self._get_packs(tok)
        except Exception:
            if strict:
                raise
            packs = {}
        # явно выбранная версия — только её пак, как у установки сборки и проверки обновлений
        only = self._pinned_sources(packs).get(key.split('@', 1)[0])
        if only and only & set(srcs):
            srcs = [s for s in srcs if s in only]
        if len(srcs) <= 1:                       # один источник — сливать нечего
            one = src or (srcs[0] if srcs else None)
            d = core.descriptor_for({'id': key, 'source': one}, cat, repo, tok)
            own = {rp: one for rp in core.desc_files_flat(d)} if d else {}
            # + паки исправлений сборки по пути — как при установке сборки целиком
            d, self._last_variant_sources = self._with_camp_fixes(d, one, own, strict=strict)
            return d
        srcs.sort(key=lambda s: self._install_order(s, packs))   # низший → высший
        pairs = [(s, core.descriptor_for({'id': key, 'source': s}, cat, repo, tok)) for s in srcs]
        missing_srcs = [s for s, d in pairs if not d]
        pairs = [(s, d) for s, d in pairs if d]
        if strict and missing_srcs:
            raise RuntimeError(f'не удалось загрузить описание паков {", ".join(missing_srcs)} для {key}')
        if not pairs:
            self._last_variant_sources = {}
            return None

        def place(rp):
            where, rel = core.install_route(rp)
            if where is None or rel is None:
                return None
            return rel.replace('\\', '/').lower()
        won = {}                                  # место -> (источник, relpath, dev-дата)
        for s, d in pairs:
            p = packs.get(s) or {}
            fix = core.is_fix_tier(p.get('tier'))
            parent = f"{p.get('camp')}/{p['fix_parent']}" if fix and p.get('fix_parent') else None
            mine = {}                             # две копии в одном паке — по copy_rank
            for kind in ('code', 'assets'):
                for rp, meta in (d.get('files', {}).get(kind) or {}).items():
                    pl = place(rp)
                    if pl is None:
                        continue
                    cur = mine.get(pl)
                    if cur is None or (core.copy_rank(rp, meta.get('mtime'))
                                       > core.copy_rank(cur[0], cur[1])):
                        mine[pl] = (rp, meta.get('mtime'))
            for pl, (rp, mt) in mine.items():
                old = won.get(pl)
                if old and fix and not core.fix_overrides(parent, mt, old[0], old[2]):
                    continue
                won[pl] = (s, rp, mt)
        fsrc = {rp: s for s, rp, _mt in won.values()}   # файл → пак, чей файл попал в набор
        self._last_variant_sources = fsrc
        kept = [(s, dict(d, files={kind: {rp: m for rp, m in (d.get('files', {}).get(kind)
                                                            or {}).items() if fsrc.get(rp) == s}
                                   for kind in ('code', 'assets')}))
                for s, d in pairs]
        merged = core.merge_descriptors([d for _, d in reversed(kept)])   # высший первым
        if merged is not None and src:
            merged = dict(merged); merged['source'] = src
        # + паки исправлений сборки на своём ранге: свёрнутое агрегатором исправление
        # живёт в дескрипторе родителя (reflection_installer, 130) и проигрывало копии мода
        # из community_mods (150), а установка сборки кладёт его поверх (RefGeorgia)
        merged, self._last_variant_sources = self._with_camp_fixes(merged, src, fsrc, strict=strict)
        return merged

    def _resolve_disk_update(self, mid):
        """Собрать (desc, plan, index) для дискового мода (без применения). None — если
        мод не найден в каталоге. Может бросить OperationCancelled/Exception. Используется
        и обычным обновлением, и предпросмотром плана (preview_update_plan)."""
        repo, tok = self._repo(), self._token()
        mods_dir = self._mods_dir()
        if True:
            cat = self._catalog_for(repo, tok)
            try:
                ib = core.detect_installed_base(mods_dir)
            except Exception:
                ib = None
            bid = mid.split('@', 1)[0]
            allowed = set()
            for k, e in cat.items():
                if k.split('@', 1)[0] == bid:
                    allowed |= {v['source'] for v in e.get('variants', [])}
            tcamp = (self._updates.get(mid, {}) or {}).get('camp') \
                or self._target_camp(self._update_order(), allowed) \
                or (ib['camp'] if ib else None)
            prefer = tcamp
            desc = info = None
            choice = (self.profile.get('variants') or {}).get(mid.split('@', 1)[0])
            if choice:
                base_k, src = self._variant_ref(choice)   # реальный ключ или '<base>#<source>'
                if src and base_k in cat:
                    nm = self._variant_sub(choice).get('name') or base_k.split('/')[-1]
                    self.log(f'Беру выбранную вами версию «{nm}» — из сборки '
                             f'{camp_title(src.split("/")[0])}, пак {src.split("/")[-1]}.')
                    self.vlog(f'Файлы беру из пака {src}; в каталоге эта версия '
                              f'записана как {base_k}.')
                    d = self._full_variant_descriptor(base_k, cat, repo, tok, source=src, strict=True)
                    if d:
                        d = dict(d); d['id'] = base_k
                        desc, info = d, {'source': src}
                    else:
                        self.log('Описания выбранной версии на сервере нет — '
                                 'подбираю по файлам, которые уже стоят в игре.')
            if not desc and tcamp:
                kv = self._camp_variant_entry(mid, tcamp)
                if kv:
                    key, ent = kv
                    src = next((v['source'] for v in ent.get('variants', [])
                                if (v.get('source') or '').split('/')[0] == tcamp),
                               ent.get('default_source'))
                    d = self._full_variant_descriptor(key, cat, repo, tok, source=src, strict=True)
                    if d and d.get('files'):
                        d = dict(d); d['id'] = key
                        desc, info = d, {'source': src}
                        self.log(f'Обновляю до версии из сборки {camp_title(tcamp)} '
                                 f'(пак {str(src).split("/")[-1]}).')
                        self.vlog(f'Сборку выбрал не я, а порядок проверки: {camp_title(tcamp)}. '
                                  f'Файлы беру из пака {src}.')
            if not desc:
                self.log('Смотрю, какая это версия мода, по файлам в игре…')
                desc, info = core.pick_disk_variant(cat, mid, mods_dir, repo, tok,
                                                    prefer_camp=prefer, log=self.log,
                                                    should_cancel=self.should_cancel)
                if desc:
                    full = self._full_variant_descriptor(desc.get('id'), cat, repo, tok,
                                                         source=info.get('source'), strict=True)
                    if full and full.get('files'):
                        full = dict(full); full['id'] = desc.get('id')
                        desc = full
                    src = str(info['source'])
                    note = ''
                    if prefer and not src.startswith(prefer + '/'):
                        note = (f' Версия не из вашей сборки ({camp_title(prefer)}), и это '
                                f'нормально: один и тот же мод раздаётся в нескольких сборках.')
                    self.log(f'Похоже на версию из сборки {camp_title(src.split("/")[0])} '
                             f'(пак {src.split("/")[-1]}): совпало файлов '
                             f'{info["match"]} из {info["cover"]}.{note}')
                    self.vlog(f'Как подбирал: у пака {src} совпало {info["match"]} файлов '
                              f'из {info["cover"]} проверенных (всего в моде '
                              f'{info["total"]}). Побеждает пак с наибольшим совпадением.')
            if not desc:
                self.log(f'Мода {mid} нет в каталоге — обновлять его лаунчеру нечем.')
                return None
            snap, snap_err = core.load_install_snapshot_status(mods_dir, mid)
            desc, index = self._overlay_theirs(desc, info.get('source'), strict=True)
            if desc.get('id') != mid:
                desc = dict(desc); desc['id'] = mid
            plan = core.plan_update_merge(desc, mods_dir, index, token=tok, log=self.log,
                                          snapshot=snap, snapshot_corrupt=bool(snap_err),
                                          tmp_dir=self._download_dir(),
                                          progress_cb=self._progress,
                                          should_cancel=self.should_cancel)
        return desc, plan, index

    def _plan_merge_disk(self, mid, _from_loop=False):
        self.log(f'=== Обновляю мод: {mid} ===')
        try:
            res = self._resolve_disk_update(mid)
        except core.OperationCancelled:
            self.log('Подготовка обновления отменена.')
            self._merge_cancelled = True
            if _from_loop:
                return True
            self._merge_next(); return False
        except Exception as e:
            self.log(f'ОШИБКА при подготовке обновления: {e}')
            self._merge_failed_add(mid)
            if _from_loop:
                return True
            self._merge_next(); return False
        if res is None:
            self._merge_failed_add(mid)
            if _from_loop:
                return True
            self._merge_next(); return False
        desc, plan, index = res
        return self._emit_plan_or_skip(('disk', mid), desc, plan, index, _from_loop=_from_loop)

    # ───────── предпросмотр плана обновления (read-only, из ПКМ) ─────────
    def preview_update_plan(self, iid):
        """Построить и показать план обновления мода БЕЗ применения (пункт ПКМ
        «Посмотреть план обновления»). Работает и в тихом режиме — ничего не пишет
        на диск. Тяжёлую часть (сеть) считает в фоне, результат шлёт событием."""
        if self.busy:
            return {'ok': False, 'error': 'Идёт операция — дождитесь окончания.'}
        if getattr(self, '_previewing', False):
            return {'ok': False, 'error': 'План уже строится…'}
        err = self._require_game()
        if err:
            return {'ok': False, 'error': err}
        if iid.startswith('d:'):
            target = ('disk', iid[2:])
        elif (iid[1:].isdigit() and int(iid[1:]) < len(self.profile['mods'])
              and self.profile['mods'][int(iid[1:])].get('type') == 'desc'):
            target = ('profile', int(iid[1:]))
        else:
            return {'ok': False, 'error':
                    'План доступен только для модов из каталога/по ссылке или дисковых. '
                    'Паки и сборки обновляются кнопкой «Установить».'}
        mid = target[1] if target[0] == 'disk' else self.profile['mods'][target[1]].get('id')
        if (mid or '').split('@')[0] in universe_mercs.managed(self._mods_dir()):
            return {'ok': False, 'error': 'Этим модом управляет Universe Mercs.'}
        self._previewing = True
        self._cancel.clear()      # предпросмотр вне очереди обновления — не отменён
        self._start_worker(self._preview_worker, args=(target,))
        return {'ok': True}

    def _preview_worker(self, target):
        try:
            self._emit('preview_begin', {'id': target[1] if target[0] == 'disk' else None})
            self._last_fork_files = set()
            self._last_fork_sources = {}
            self._last_fork_dates = {}
            self._last_variant_sources = {}
            if target[0] == 'disk':
                res = self._resolve_disk_update(target[1])
            else:
                res = self._resolve_profile_update(target[1])
            if not res:
                self._emit('preview_error',
                           {'error': 'Обновлять нечего либо мод не найден в каталоге.'})
                return
            desc, plan, index = res
            # Согласованность с реальным обновлением: если применять нечего (всё уже на
            # диске совпадает с новой версией — «застрявшая» пометка из-за устаревшего
            # снимка), снимаем бейдж «⬆ обновление», как это делает _emit_plan_or_skip.
            s = plan['summary']
            actionable = (sum(s.get(k, 0) for k in
                              ('add', 'update', 'automerge', 'deleted_clean')) + s.get('conflicts', 0))
            det = self._serialize_plan_detailed(target, desc, plan)
            if actionable == 0:
                upd_mid = target[1] if target[0] == 'disk' else (desc.get('id') if desc else None)
                if upd_mid and upd_mid in self._updates:
                    self._updates.pop(upd_mid, None)
                    self._emit('tree_dirty')
                    det['reconciled'] = True     # фронт покажет «пометка снята»
            self._emit('preview_plan', det)
        except core.OperationCancelled:
            self._emit('preview_error', {'error': 'Построение плана отменено.'})
        except Exception as e:
            self._emit('preview_error', {'error': str(e)})
        finally:
            self._previewing = False

    def _fork_commit_date(self):
        """ISO-дата последнего коммита форк-репо (для файлов-хотфиксов). Кэш по repo."""
        forks = self._forks()
        if not forks:
            return None
        src = forks[0]
        cache = getattr(self, '_fork_date_cache', None)
        if cache is None:
            cache = self._fork_date_cache = {}
        repo = src['repo']
        if repo not in cache:
            try:
                cache[repo] = core.unit_remote_updated(repo, None, src.get('token'))
            except Exception:
                cache[repo] = None
        return cache[repo]

    def _serialize_plan_detailed(self, target, desc, plan):
        """План обновления с деталями по каждому изменяемому файлу. Для каждого файла две
        стороны сравнения: «мой файл» (на диске — дата и размер) и «обновление» (входящий
        файл — дата по источнику и размер из манифеста). Источник указывается ТОЧНО: из
        какого пака/сборки (напр. redux/redux_fixes vs original/original_installer) или из
        какого форк-репозитория (хотфикс). Файлы без изменений — только счётчиком."""
        mid = target[1] if target[0] == 'disk' else desc.get('id')
        mods_dir = self._mods_dir()
        fork_files = getattr(self, '_last_fork_files', set()) or set()
        fork_src = getattr(self, '_last_fork_sources', {}) or {}
        fork_dates = getattr(self, '_last_fork_dates', {}) or {}
        var_src = getattr(self, '_last_variant_sources', {}) or {}
        # размер И РЕАЛЬНАЯ ДАТА ФАЙЛА (mtime разработчика) — из per-file метаданных
        # дескриптора. Агрегатор пишет mtime в манифесты (EMIT_DEV_MTIME), и он доезжает
        # в дескриптор; в слитом desc mtime — от источника-победителя (форк > пак).
        theirs_size, theirs_mtime = {}, {}
        for kind in ('code', 'assets'):
            for rp, meta in (desc.get('files', {}).get(kind) or {}).items():
                theirs_size[rp] = meta.get('size')
                theirs_mtime[rp] = meta.get('mtime')

        def epoch_date(e):
            try:
                return fmt_date(datetime.fromtimestamp(e).isoformat()) if e else ''
            except Exception:
                return ''
        dev_date = epoch_date(self._dev_date(mid))    # фолбэк на уровень мода (старые манифесты)
        fork_commit = fmt_date(self._fork_commit_date()) if fork_files else ''   # общий фолбэк
        def_src = desc.get('source') or ''

        def hotfix_date(rp):     # дата хотфикса: mtime из каталога форка, иначе дата коммита
            # ...иначе дата родительского мода (dev_date): форк-хотфикс кладёт блоб без
            # снимка и без per-file mtime, а mtime записи каталога форка/дата коммита могут
            # отсутствовать (нет токена/сеть) → без этого фолбэка правая ячейка «обновление»
            # пуста (симптом того же `bsha is None`, что форсит conflict_binary). См. память.
            return epoch_date(fork_dates.get(rp)) or fork_commit or dev_date

        def disk_stat(rp):
            try:
                st = (mods_dir / core.install_relpath(rp)).stat()
                return (fmt_date(datetime.fromtimestamp(st.st_mtime).isoformat()), st.st_size)
            except Exception:
                return ('', None)

        # статусы, где на диск ПРИХОДИТ новый файл мода (есть сторона «обновление»)
        INCOMING = {'add', 'update', 'automerge', 'conflict_text', 'conflict_binary'}
        # статусы, где на диске УЖЕ есть файл игрока (есть сторона «мой файл»)
        HAS_MINE = {'update', 'automerge', 'player_only', 'conflict_text',
                    'conflict_binary', 'conflict_deleted', 'deleted_clean'}
        files, unchanged = [], 0
        for r in plan['actions']:
            st, rp = r['status'], r['relpath']
            if st == 'unchanged':
                unchanged += 1
                continue
            disp = core.install_relpath(rp)
            # реальная дата файла из дескриптора (per-file mtime); фолбэк — дата уровня
            # источника (хотфикс: каталог форка/коммит; разработчик: дата мода в каталоге)
            per_file = epoch_date(theirs_mtime.get(rp))
            # источник входящего файла: форк-хотфикс > пак сборки > дефолт дескриптора
            if rp in fork_files:
                kind, detail = 'hotfix', (fork_src.get(rp) or '')
                their_date = per_file or hotfix_date(rp)
            else:
                kind, detail = 'developer', (var_src.get(rp) or def_src)
                their_date = per_file or dev_date
            mine = their = None
            if st in HAS_MINE:
                md, ms = disk_stat(rp)
                mine = {'date': md, 'size': ms}
            if st in INCOMING:
                their = {'date': their_date, 'size': theirs_size.get(rp)}
            files.append({'path': disp, 'status': st, 'source': kind,
                          'source_detail': detail, 'mine': mine, 'their': their})
        # порядок: сперва хотфиксы, затем по источнику-паку, затем по имени файла
        order = {'hotfix': 0, 'developer': 1, 'disk': 2}
        files.sort(key=lambda f: (order.get(f['source'], 9),
                                  f.get('source_detail') or '', f['path'].lower()))
        return {
            'id': mid, 'name': (mid or '').split('/')[-1] or mid,
            'source_label': plan.get('source'),
            'version_old': plan.get('version_old'),
            'version_new': plan.get('version_new'),
            'summary': plan['summary'], 'labels': STATUS_LABELS,
            'files': files, 'unchanged': unchanged,
            'has_forks': bool(fork_files),
        }

    def apply_merge(self, decisions, remember=False):
        pm = getattr(self, '_pending_merge', None)
        if not pm:
            return {'ok': False, 'error': 'Нет плана для применения.'}
        self._pending_merge = None
        decisions = decisions or {}
        if remember:
            # «больше не спрашивать до конца серии»: дальше моды применяются авто.
            # Запоминаем ВЫБОР по типу конфликта (текст/бинарь/удалён); для не покрытых
            # типов в следующих модах применится дефолт. Добавления/обновления и так авто.
            self._merge_remember_on = True
            self._merge_remember = getattr(self, '_merge_remember', {})
            has_snap = pm['plan'].get('has_snapshot', True)
            snap_corrupt = bool(pm['plan'].get('snapshot_corrupt', False))
            for r in pm['plan']['actions']:
                if r['status'] in CONFLICT_OPTIONS:
                    code = (decisions.get(r['relpath'])
                            or core.default_decision(r['status'], has_snap, snap_corrupt))
                    if code:
                        self._merge_remember[r['status']] = code
        self._start_worker(self._apply_merge_worker, args=(pm, decisions))
        return {'ok': True}

    def merge_skip(self, freeze=False):
        """Пропустить обновление этого мода. freeze=True — заодно пометить его 🔒
        «не обновлять», чтобы не спрашивать про него каждый раз (отзыв 1)."""
        pm = getattr(self, '_pending_merge', None)
        self._pending_merge = None
        if pm:
            self.log(f'{pm["plan"].get("id")}: пропущено (изменения не применялись).')
            if freeze:
                tgt, desc = pm['target'], pm['desc']
                mid = tgt[1] if tgt[0] == 'disk' else ((desc or {}).get('id') or '')
                if mid:
                    self.set_mod_frozen(mid, True)
                    self.log(f'{mid}: помечен 🔒 «не обновлять» — больше не спрашиваю.')
        self._merge_next()
        return {'ok': True}

    @staticmethod
    def _stats_phrase(stats, full=False):
        """Итог применения обновления словами. Раньше в журнал уходил сырой словарь
        ({'written': 1, 'merged': 0, 'kept': 17, …}) — автору мода, которому игрок
        пересылает журнал, он ничего не говорит.
        full=True — для подробного лога: перечисляются все виды действий, включая
        нулевые (видно, что лаунчер их проверял, а не забыл)."""
        if not isinstance(stats, dict):
            return str(stats)                  # неожиданный формат — лучше как есть
        rows = [('written', 'обновлено файлов'),
                ('merged', 'ваши правки вписаны в новую версию'),
                ('kept', 'оставлено как у вас'),
                ('deleted', 'удалено лишних'),
                ('sidecar', 'новая версия положена рядом (файлы .srnew)'),
                ('conflict', 'спорных файлов (решали вы)'),
                ('skipped', 'пропущено — файла нет на сервере раздачи')]
        parts = [f'{title} — {stats.get(key, 0)}' for key, title in rows
                 if full or stats.get(key)]
        return '; '.join(parts) if parts else 'менять было нечего'

    def _merge_failed_add(self, mid):
        if getattr(self, '_merge_failed', None) is None:
            self._merge_failed = []
        self._merge_failed.append(mid or '?')

    def _apply_merge_worker(self, pm, decisions, silent=False):
        """Применить план обновления одного мода. Мод считается обновлённым (снимается
        «⬆», в тихом режиме — тост «обновлён») только если применение прошло без ошибки и
        ни один файл не пропущен; иначе он остаётся в обновлениях, а итог серии — «Ошибка»
        или «Отменено» (_merge_next)."""
        mid_now = ''
        try:
            mods_dir = self._ensure_mods_dir()
            desc, plan, index, target = pm['desc'], pm['plan'], pm['index'], pm['target']
            mid_now = (desc or {}).get('id') or plan.get('id') or ''
            self._pack_ctx = f'обновление: {mid_now}'
            self._dl_bytes = 0
            try:
                stats = core.apply_update_plan(desc, plan, decisions, mods_dir, index,
                                               token=self._token(), log=self.log,
                                               tmp_dir=self._download_dir(), progress_cb=self._progress,
                                               should_cancel=self.should_cancel,
                                               byte_cb=self._byte_progress,
                                               part_cb=self._part_progress,
                                               chunk_cb=self._chunk_progress)
            except core.OperationCancelled:
                self.log('Применение отменено (часть файлов могла записаться).')
                self._merge_cancelled = True
                return
            except Exception as e:
                self.log(f'ОШИБКА применения: {e}')
                self._merge_failed_add(mid_now)
                return
            self.vlog(f'{mid_now} — по файлам: {self._stats_phrase(stats, full=True)}.')
            if isinstance(stats, dict) and stats.get('skipped'):
                # часть файлов не записана (их нет на сервере раздачи): мод НЕ обновлён — пусть
                # «⬆» остаётся и версия в профиле прежняя, иначе пометка снимется до
                # следующей проверки, а файлы так и останутся старыми
                self.log(f'⚠ {mid_now}: обновлён не полностью — {self._stats_phrase(stats)}. '
                         f'Отметка «⬆ обновление» остаётся: повторите обновление позже.')
                self._merge_failed_add(mid_now)
                self._emit('tree_dirty')
                return
            # Для записи профиля сохраняем профиль ДО переноса в _merge_applied и снятия
            # _updates: если запись профиля не удалась, откатываем поля в памяти и не
            # считаем мод одновременно обновлённым и неудавшимся.
            if target[0] == 'profile':
                m = self.profile['mods'][target[1]]
                had_ver = 'installed_version' in m
                old_ver = m.get('installed_version')
                had_upd = 'update_available' in m
                old_upd = m.get('update_available')
                m['installed_version'] = plan.get('version_new')
                m['update_available'] = False
                try:
                    self._save_profile()
                except Exception as e:
                    if had_ver:
                        m['installed_version'] = old_ver
                    else:
                        m.pop('installed_version', None)
                    if had_upd:
                        m['update_available'] = old_upd
                    else:
                        m.pop('update_available', None)
                    self.log(f'ОШИБКА сохранения состояния после обновления {mid_now}: {e}')
                    self._merge_failed_add(mid_now)
                    self._emit('tree_dirty')
                    return
            self.log(f'✔ {mid_now}: {self._stats_phrase(stats)}')
            upd_mid = target[1] if target[0] == 'disk' else (desc.get('id') if desc else None)
            if upd_mid:
                camp = (self._updates.get(upd_mid) or {}).get('camp')
                if getattr(self, '_merge_applied', None) is None:
                    self._merge_applied = {}
                self._merge_applied.setdefault(camp, []).append(upd_mid)
                self._updates.pop(upd_mid, None)
            if silent:
                if getattr(self, '_silent_updates', None) is None:
                    self._silent_updates = []
                deleted_n = (stats.get('deleted', 0) if isinstance(stats, dict)
                             else (plan.get('summary') or {}).get('deleted_clean', 0))
                self._silent_updates.append({'id': plan.get('id'), 'summary': plan['summary'],
                                             'deleted': deleted_n,
                                             'version_new': plan.get('version_new')})
            self._emit('tree_dirty')
        except Exception as e:
            self.log(f'ОШИБКА сохранения состояния после обновления {mid_now}: {e}')
            self._merge_failed_add(mid_now or '?')
        finally:
            self._merge_next()

    # ───────── индексация дисковых модов ─────────
    def reindex(self):
        if self.busy:
            return {'ok': False, 'error': 'Уже идёт операция.'}
        gp_before = (self.profile.get('game_path') or '').strip()
        err = self._require_game()
        if err:
            return {'ok': False, 'error': err}
        with self._lock():
            if self.busy:
                return {'ok': False, 'error': 'Уже идёт операция.'}
            if (self.profile.get('game_path') or '').strip() != gp_before:
                err = self._require_game()
                if err:
                    return {'ok': False, 'error': err}
            self.busy = True
        self._cancel.clear()
        self._begin_op()
        self._emit('op_begin', {'name': 'Индексация'})
        self._start_worker(self._reindex_worker)
        return {'ok': True}

    def _reindex_worker(self):
        mods_dir = self._mods_dir()
        status, error, dirty = 'Индексация готова', False, False
        try:
            cat = self._catalog_cache
            if not cat:
                self.log('Загружаю каталог модов…')
                try:
                    cat = core.load_catalog('descriptors/catalog.json', self._repo(),
                                            self._token()) or {}
                    self._catalog_cache = cat
                except core.OperationCancelled:
                    raise
                except Exception as e:
                    self.log(f'⚠ каталог не загрузился ({e}) — все моды покажу как незнакомые')
                    cat = {}
            self.log('Смотрю, какие моды лежат в папке игры…')
            idx = core.index_disk_mods(mods_dir, cat, prev_index=self._disk_index,
                                       log=self.log, progress_cb=self._progress,
                                       should_cancel=self.should_cancel)
            core.save_disk_index(mods_dir, idx)
            self._disk_index = idx
            self.config['skip_index_offer'] = True
            self._save_config()
            base = idx.get('base') or {}
            self.log(f'Готово: в игре {idx["count"]} модов — из каталога {idx["known"]}, '
                     f'незнакомых {idx["unknown"]}. '
                     f'Сборка: {camp_title(base.get("camp"))}.')
            dirty = True
        except core.OperationCancelled:
            self.log('Осмотр папки модов отменён.')
            status = 'Отменено'
        except Exception as e:
            self.log(f'ОШИБКА при осмотре папки модов: {e}')
            status, error = 'Ошибка', True
        finally:
            self.busy = False
            payload = {'status': status}
            if error:
                payload['error'] = True
            self._emit('op_end', payload)
            if dirty:
                self._emit('tree_dirty')

    # ───────── очистка папки Mods ─────────
    def mods_info(self):
        err = self._require_game()
        if err:
            return {'ok': False, 'error': err}
        d = self._mods_dir()
        removable = kept = 0
        if d.exists():
            for p in d.rglob('*'):
                if not p.is_file():
                    continue
                if _is_base_game_path(p.relative_to(d).as_posix()):
                    kept += 1
                else:
                    removable += 1
        # count = что реально удалится (базовые моды игры исключены)
        return {'ok': True, 'count': removable, 'kept': kept, 'path': str(d)}

    def clear_mods(self):
        with self._lock():
            if self.busy:
                return {'ok': False, 'error': 'Уже идёт операция.'}
            err = self._require_game()
            if err:
                return {'ok': False, 'error': err}
            d = self._mods_dir()
            self.log('🧹 Очищаю папку модов…')
            self.vlog(f'Папка модов: {d}')
            removed = kept = 0
            failed_files = []
            failed_snaps = []
            if d.exists():
                # удаляем снизу вверх (сначала файлы, потом опустевшие папки); базовые моды
                # игры (BASE_GAME_KEEP) и их родительские папки пропускаем
                for p in sorted(d.rglob('*'), key=lambda x: len(x.parts), reverse=True):
                    rel = p.relative_to(d).as_posix()
                    if _is_base_game_path(rel):
                        if p.is_file():
                            kept += 1
                        continue
                    try:
                        if p.is_file():
                            p.unlink()
                            removed += 1
                        elif p.is_dir():
                            p.rmdir()                 # удалится только если опустела
                    except OSError as e:
                        if p.is_file():
                            failed_files.append(rel)
                            self.vlog(f'⚠ не удалось удалить файл {rel}: {e}')
            else:
                self.log('Папки с модами нет — привожу состояние профиля и снимков в соответствие.')

            # Согласовать снимки и индекс с фактическим диском: для уцелевших при отказе
            # удаления файлов сохраняем их записи в снимке, а остальные снимки убираем.
            surviving_ci = {r.replace('\\', '/').lower() for r in failed_files}
            snap_dir = core._snap_dir(d)
            if snap_dir.is_dir():
                for sp in list(snap_dir.glob('*.json')):
                    if sp.name == '_index.json':
                        try:
                            sp.unlink()
                        except OSError as e:
                            failed_snaps.append(sp.name)
                            self.vlog(f'⚠ не удалось удалить индекс {sp.name}: {e}')
                        continue
                    if surviving_ci:
                        try:
                            sdata = json.loads(sp.read_text(encoding='utf-8'))
                        except OSError as e:
                            failed_snaps.append(sp.name)
                            self.vlog(f'⚠ не удалось прочитать снимок {sp.name}: {e}')
                            continue
                        except ValueError:
                            sdata = None
                        if isinstance(sdata, dict) and isinstance(sdata.get('files'), dict):
                            kept_entries = {}
                            for rp, sha in sdata['files'].items():
                                w, rel = core.install_route(rp)
                                if w == 'mods' and rel and rel.replace('\\', '/').lower() in surviving_ci:
                                    kept_entries[rp] = sha
                            if kept_entries:
                                if len(kept_entries) != len(sdata['files']):
                                    sdata = dict(sdata, files=kept_entries)
                                    try:
                                        core._atomic_write_text(
                                            sp, json.dumps(sdata, ensure_ascii=False, indent=2),
                                            encoding='utf-8')
                                    except OSError as e:
                                        failed_snaps.append(sp.name)
                                        self.vlog(f'⚠ не удалось обновить снимок {sp.name}: {e}')
                                continue
                    try:
                        sp.unlink()
                    except OSError as e:
                        failed_snaps.append(sp.name)
                        self.vlog(f'⚠ не удалось удалить снимок {sp.name}: {e}')

            for m in self.profile.get('mods', []):
                m['update_available'] = False
                if not failed_files:
                    m['last_downloaded'] = None
            if not failed_files:
                self.profile.pop('base_files', None)
                self.profile.pop('installed_base', None)
                self.profile.pop('addon_files', None)
            self._reset_game_caches(reload_index=False)
            self._save_profile()
            self._emit('tree_dirty')
            if failed_files or failed_snaps:
                err_parts = []
                if failed_files:
                    err_parts.append(f'не удалось удалить файлов — {len(failed_files)}')
                if failed_snaps:
                    err_parts.append(f'не удалось очистить снимков — {len(failed_snaps)}')
                err_msg = 'Частичная очистка: ' + '; '.join(err_parts) + '.'
                self.log(f'⚠ {err_msg} Удалено файлов: {removed}.')
                self.vlog(f'Очищена папка (частично): {d}')
                return {'ok': False, 'partial': True, 'removed': removed, 'kept': kept,
                        'failed': len(failed_files), 'failed_files': failed_files,
                        'failed_snapshots': failed_snaps, 'error': err_msg}
            self.log(f'Готово. Удалено файлов: {removed}'
                     + (f' (базовые моды игры сохранены: {kept}).' if kept else '.'))
            self.vlog(f'Очищена папка: {d}')
            return {'ok': True, 'removed': removed, 'kept': kept}

    # ───────── совместимость (показ) ─────────
    def _registry_issues(self, enabled):
        if not enabled:
            return []
        path = 'compat/incompatibilities.json'
        local = ROOT / path
        registries = []
        if local.is_file():
            try:
                registries.append(json.loads(local.read_bytes()))
            except (OSError, ValueError):
                self.log(f'⚠ Не удалось прочитать {local}')
        for src in self._forks():
            try:
                data = core.repo_file_bytes(src['repo'], path, src['token'])
                registries.append(json.loads(data))
            except requests.HTTPError as exc:
                if exc.response is None or exc.response.status_code != 404:
                    self.log(f'⚠ Не удалось проверить правила совместимости {src["repo"]}')
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                self.log(f'⚠ Не удалось прочитать {path} ({type(exc).__name__})')
        issues = {}
        for registry in registries:
            try:
                rows = core.registry_issues(registry, enabled, self._mods_dir(), self._name_of,
                                            self.profile.get('active_patches', []),
                                            catalog=self._catalog_cache)
            except (KeyError, TypeError, OSError, ValueError, AttributeError) as exc:
                self.log(f'⚠ Не удалось проверить {path} ({type(exc).__name__})')
                continue
            for issue in rows:
                issues.setdefault(issue['id'], issue)
        return list(issues.values())

    def check_compat(self):
        """Отчёт о совместимости для модалки: список {level, text}. level —
        ok|warn|info. Собирается из структурной проверки паков (check_pack_
        compatibility возвращает СЛОВАРЬ, не список!) + проверки зависимостей с диска."""
        tok = self._token()
        try:
            packs = self._get_packs(tok)
        except Exception:
            packs = {}
        pmods = self.profile.get('mods', [])
        # ЦЕЛЫЕ паки (без 'mod') — только они несут базовые файлы игры; пак, добавленный
        # одним модом, приезжает без Rangers.exe/DATA/CFG (core.mod_key → '_base' отсеян).
        units = [f'{m["camp"]}/{m["unit"]}' for m in pmods
                 if m.get('type') == 'unit' and m.get('unit') and not m.get('mod')]
        # базу дают и записи, которых нет в units: «вся сборка» / «движок» и отдельные базовые файлы
        extra_base = any(
            (m.get('type') == 'camp' and (m.get('part') or PART_ALL) in (PART_BASE, PART_ALL))
            or (m.get('type') == 'unit' and m.get('mod') == BASE_MOD)
            for m in pmods)
        # моды, набранные поштучно (из каталога, по одному моду пака или «все моды сборки» без
        # движка) — им база нужна, но сами они её не тянут; без этого «нет базы» молчало
        loose = any(m.get('type') == 'desc'
                    or (m.get('type') == 'camp' and (m.get('part') or PART_ALL) == PART_MODS)
                    or (m.get('type') == 'unit' and m.get('mod')
                        and m['mod'] != BASE_MOD)
                    for m in pmods)
        try:
            base = core.detect_installed_base(self._mods_dir())
        except Exception:
            base = None
        base_name = base.get('base') if base else None      # detect_* отдаёт ключ 'base'
        try:
            rep = core.check_pack_compatibility(units, packs, installed_base=base_name,
                                                extra_playable=loose,
                                                extra_base=extra_base) or {}
        except Exception as e:
            rep = {}
            self.log(f'Не удалось проверить, уживутся ли выбранные паки вместе ({e})')
        # проверка набора «в сборке» по зависимостям/конфликтам (Name-aware)
        enabled = set(self.profile.get('enabled', []))
        try:
            disk = set(self._disk_mods())
        except Exception:
            disk = set()
        try:
            setrep = core.check_enabled_compat(enabled, disk, self._catalog_cache or {},
                                               self._mods_dir(), name_of=self._name_of) or {}
        except Exception as e:
            setrep = {}
            self.log(f'Не удалось проверить, уживутся ли подключённые моды вместе ({e})')
        items = []
        nm = lambda u: (packs.get(u) or {}).get('name', u)
        mn = lambda m: (self._name_of(m) if m else m)   # имя мода как в игре
        if base_name:
            items.append({'level': 'ok', 'text': f'База установлена: {base_name}'})
        if rep.get('missing_base'):
            items.append({'level': 'warn',
                          'text': 'В профиле нет базы. Файлы движка (Rangers.exe, DATA, '
                                  'CFG) приезжают только с базовым паком или сборкой '
                                  'целиком — моды, набранные по отдельности, их не несут '
                                  f'и могут не заработать. Добавьте сборку целиком, её '
                                  f'базовый пак или пункт «{BASE_MOD_LABEL}» из него.'})
        if rep.get('base_conflict'):
            names = ', '.join(nm(b) for b in rep.get('bases', []))
            items.append({'level': 'warn', 'text': f'В профиле несколько баз ({names}) — оставьте одну.'})
        if rep.get('save_warning'):
            items.append({'level': 'warn', 'text': rep['save_warning']})
        for fix, parent in rep.get('fix_orphans', []):
            items.append({'level': 'warn',
                          'text': f'Фикс «{nm(fix)}» требует родительский пак «{parent}», которого нет в профиле.'})
        if rep.get('mandatory'):
            names = ', '.join(nm(u) for u in rep['mandatory'])
            items.append({'level': 'info', 'text': f'Обязательны к обновлению (база/фикс): {names}'})
        # направление 1/2: у включённого мода есть зависимость не в сборке
        for d in setrep.get('dep_issues', []):
            if d.get('available'):
                items.append({'level': 'warn',
                              'text': f'Моду «{d.get("name")}» нужен «{d.get("dep")}», но он не в профиле — подключите его (или включение мода подтянет его само).'})
            else:
                items.append({'level': 'warn',
                              'text': f'Моду «{d.get("name")}» нужен «{d.get("dep")}», которого нет ни в профиле, ни в каталоге, ни на диске.'})
        # направление 2/2: два конфликтующих мода оба в сборке
        for a, b in setrep.get('conflicts', []):
            items.append({'level': 'warn',
                          'text': f'Конфликт: «{mn(a)}» и «{mn(b)}» оба в профиле — оставьте один.'})
        # зависимости подключённых в игре модов по ИМЕНИ (ModuleInfo Name, как делает
        # сама игра): ловит «PolMercsHQ требует PolMercs, а на диске лежит ShuMercs»
        try:
            dc = self._disk_compat_issues()
            for it in dc['deps']:
                items.append({'level': 'warn',
                              'text': f'Подключённому в игре моду «{it["name"]}» не хватает '
                                      f'(нет на диске): {", ".join(it["missing"])}.'})
            for a, b in dc['conflicts']:
                items.append({'level': 'warn',
                              'text': f'Конфликт подключённых в игре: «{a}» и «{b}» несовместимы — оставьте один.'})
        except Exception as e:
            self.log(f'Не удалось проверить, всё ли нужное для этих модов стоит ({e})')
        try:
            items.extend(self._registry_issues(enabled))
        except (KeyError, TypeError, OSError, ValueError, AttributeError) as exc:
            self.log(f'⚠ Не удалось проверить правила совместимости ({type(exc).__name__})')
        if not items:
            items.append({'level': 'ok', 'text': 'Проблем не найдено.'})
        return {'ok': True, 'items': items, 'base': base_name}

    def _disk_compat_issues(self):
        """Совместимость подключённых в игре модов ПО ИМЕНИ (ModuleInfo Name): нехватка
        зависимостей и конфликты между подключёнными. Игра резолвит Dependence/Conflict
        по полю Name, а не по имени папки — поэтому Pol/Shu-варианты (одна папка
        ShusRangers/ShuDomiks, но Name=ShuDomiks либо PolDomiks — выбор игрока, вместе
        нельзя) сверяются по Name. Пример: ShuDomiks + PolDomiksPlus → PolDomiksPlus
        требует PolDomiks (нет на диске, стоит ShuDomiks) — обе стороны видны.
        {'deps': [{'name','missing':[Name,...]}], 'conflicts': [(a,b),...]}."""
        mods_dir = self._mods_dir()
        try:
            mids = core.scan_installed_mods(mods_dir)
        except Exception:
            return {'deps': [], 'conflicts': []}
        try:
            connected = set(core.read_modcfg(mods_dir))
        except Exception:
            connected = set()
        present_names, info = set(), {}
        for mid in mids:
            mi = core.read_module_info(mods_dir / mid.replace('/', os.sep) / 'ModuleInfo.txt')
            nm = core._strip_color(mi.get('Name', '')) or mid.split('/')[-1]
            deps = core._split_modlist(mi.get('Dependence', ''))
            cons = core._split_modlist(mi.get('Conflict', ''))
            present_names.add(nm)
            present_names.add(mid.split('/')[-1])   # фолбэк по имени папки
            info[mid] = (nm, deps, cons)
        # проверяем подключённые в игре (если ModCFG пуст — все установленные)
        check = [m for m in info if not connected or m in connected]
        # для конфликтов сверяем ТОЛЬКО по фактическим ModuleInfo Name (НЕ по имени папки:
        # папка Pol/Shu общая — лист 'ShuText' совпал бы с собственным Conflict Pol-варианта
        # и давал ложный «PolText ⟷ ShuText», хотя стоит один вариант)
        conn_names = {info[m][0] for m in check}
        # Объявленный Conflict — ВСЕГДА конфликт, даже если встречная сторона объявляет
        # этот мод зависимостью. Кейс Cat_Nuke↔PolNukes: Cat_Nuke.Dependence=PolNukes, но
        # PolNukes.Conflict=Cat_Nuke — это противоречивая пара (нужен, но несовместим),
        # и её НАДО показать конфликтом, чтобы игрок оставил один. Зависимость не гасит.
        deps_out, conflicts, seen = [], [], set()
        for mid in check:
            nm, deps, cons = info[mid]
            missing = [d for d in deps if d not in present_names]
            if missing:
                deps_out.append({'name': nm, 'missing': missing})
            for c in cons:                          # конфликт: оба реально подключены (по Name)
                if c in conn_names and c != nm:
                    pair = tuple(sorted((nm, c)))
                    if pair not in seen:
                        seen.add(pair)
                        conflicts.append(pair)
        return {'deps': deps_out, 'conflicts': conflicts}

    def refresh_remote(self, extra=None):
        """Кнопка ⟳: сбросить кэши, перетянуть каталог с GitHub И запустить пофайловую
        проверку обновлений (хеши диска ↔ опубликованные манифесты, фоном)."""
        if self.busy or self._game_root() is None:
            return self.check_updates()
        self._invalidate_remote_cache()    # каталог/packs/форки/опубликованные/обновления
        self._descs = {}
        self._sections = {}
        self._names = {}
        self._lazy_load_catalog()
        return self.check_updates(extra)  # сохранить порядок до фоновой сверки


def main():
    global _WINDOW
    api = Api()
    index = WEB_DIR / 'index.html'
    _WINDOW = webview.create_window(
        'SR Mods Launcher', str(index), js_api=api,
        width=1180, height=780, min_size=(960, 640))
    _WINDOW.events.closing += api._on_closing
    try:
        webview.start(debug=('--debug' in sys.argv))
    finally:
        api._finish_close()


if __name__ == '__main__':
    main()
