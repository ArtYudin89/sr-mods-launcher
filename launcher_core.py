#!/usr/bin/env python3
"""Движок лаунчера (без GUI) — тестируется headless.

Две модели модов:
  * "zip"  — generic: ссылка на GitHub Release -> берём zip-ассет -> распаковка в Mods.
  * "unit" — мод из агрегатора sr-mods-aggregator: сборка по рецепту
             (код-трек релиз + content-addressed ассет-чанки по manifest+asset_index).

Пути установки нормализуются по сегменту 'Mods/': всё после него кладётся в игровую
папку Mods (архивы модов часто имеют обёртку вида '<Имя>/Mods/<Mod>/...').
"""
import hashlib
import json
import ntpath
import os
import re
import shutil
import tempfile
import threading
import time
from urllib.parse import urlsplit
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher
from pathlib import Path

import requests

API = 'https://api.github.com'
# Сырой доступ к файлам публичного репозитория. В отличие от Contents API
# (api.github.com) у него НЕТ анонимного лимита 60 запросов/час — критично, когда
# репо публичный и токена нет (каталог + сотни дескрипторов набора). Приватные
# репо raw не отдаёт, поэтому при наличии токена остаёмся на Contents API.
RAW = 'https://raw.githubusercontent.com'
DEFAULT_BRANCH = 'master'

# Сколько частей качать одновременно. На канале с большой задержкой/DPI один поток
# не насыщает полосу (предел = окно/RTT) — параллель даёт основной выигрыш (как у
# браузера). Умеренно (по умолч. 6), чтобы не словить rate-limit HF / лишний DPI.
PARALLEL_DOWNLOADS = int(os.environ.get('SRML_PARALLEL', '6'))

# Общая HTTP-сессия с пулом соединений: переиспользование TCP+TLS между частями
# (без неё requests.get на каждую часть = новый handshake). Пул потокобезопасен.
_SESSION = requests.Session()
_adapter = requests.adapters.HTTPAdapter(
    pool_connections=PARALLEL_DOWNLOADS * 2, pool_maxsize=PARALLEL_DOWNLOADS * 2,
    max_retries=0)
_SESSION.mount('https://', _adapter)
_SESSION.mount('http://', _adapter)

# Детальность лога: в GUI подробные записи всегда доходят до фронта (там их прячет
# галочка «Подробный лог»), а в headless-использовании (тесты, CLI) их печатать или
# нет решает этот флаг. GUI переключает перед операцией.
LOG_VERBOSE = True

# Человеческие имена сборок: лог читают не только мы, но и авторы модов, которым
# игроки пересылают журнал. 'redux'/'universe' им ничего не говорят.
CAMP_TITLES = {'redux': 'ПБ «Свободная Бухта»',
               'universe': 'Space Rangers Universe (Community)',
               'original': 'Original'}

# Псевдо-мод для всего, что лежит ВНЕ папки Mods (см. mod_key): движок, DATA, CFG.
BASE_MOD = '_base'

# Что за файлы едут в паке — словами, а не тиром агрегатора.
TIER_TITLES = {'base': 'движок и базовые файлы игры',
               'mod': 'моды',
               'assets': 'графика и звук',
               'fix': 'исправления',
               'fixes': 'исправления'}


def camp_title(camp):
    return CAMP_TITLES.get(camp, camp or 'сборка')


def tier_title(tier):
    return TIER_TITLES.get(tier, tier or 'файлы мода')


def _vlogger(log, vlog=None):
    """Куда писать технические подробности (пути, хеши, служебные термины).
    В GUI передают Api.vlog (фронт прячет такие строки под галочкой), в headless —
    ничего не передают, и подробности идут в обычный log только при LOG_VERBOSE."""
    if vlog is not None:
        return vlog
    return log if LOG_VERBOSE else (lambda *_a, **_k: None)


def plural_mods(n):
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return 'мод'
    if n10 in (2, 3, 4) and n100 not in (12, 13, 14):
        return 'мода'
    return 'модов'


class ModProgress:
    """Ход работы в понятных единицах — по МОДАМ, а не по файлам и «частям».

    Лог лаунчера читают авторы модов, когда игрок присылает его со словами «не
    работает». Строка «Часть 1530/2800 готова» им бесполезна, а «ПБ «Свободная
    Бухта»: 130/200 модов установлено» — сразу говорит, что и докуда доехало.
    Имена готовых модов уходят в подробный лог (полный список — на руки автору).

    Счёт ведётся по сборкам: в один набор попадают моды из разных сборок, и общий
    счётчик скрыл бы, что из «Original» приехало 10 модов, а не 120."""

    def __init__(self, log, vlog=None, verb='установлено', key=None):
        self.log = log
        self.vlog = _vlogger(log, vlog)
        self.verb = verb
        self._key = key or mod_key   # relpath -> мод (тот же, что строил план, см. mod_keyer)
        self._camp = {}        # mod_key -> сборка
        self._files = {}       # mod_key -> файлов всего
        self._left = {}        # mod_key -> файлов ещё не записано
        self.total = {}        # сборка -> модов в наборе
        self.done = {}         # сборка -> модов готово
        self._shown = {}       # сборка -> при каком значении печатали строку

    def plan(self, items):
        """items: {mod_key: (сборка, файлов всего, файлов к скачиванию)}.
        Моды, у которых качать нечего, сразу считаются готовыми — поэтому первая
        же строка показывает, сколько из набора уже стоит в игре."""
        for mk, (camp, total_files, need_files) in items.items():
            self._camp[mk] = camp
            self._files[mk] = total_files
            self._left[mk] = need_files
            self.total[camp] = self.total.get(camp, 0) + 1
            if not need_files:
                self.done[camp] = self.done.get(camp, 0) + 1
        self.report(final=True)

    def file_written(self, relpath):
        """Записан очередной файл: когда у мода не остаётся недостающих — он готов."""
        mk = self._key(relpath)
        left = self._left.get(mk)
        if not left:                       # мод не отслеживается или уже готов
            return
        self._left[mk] = left - 1
        if left == 1:
            camp = self._camp.get(mk)
            self.done[camp] = self.done.get(camp, 0) + 1
            self.vlog(f'✔ {mk} — {self.verb} (файлов у мода: {self._files.get(mk, 0)})')
            self.report()

    def report(self, final=False):
        """Строка состояния по каждой сборке. Без final печатается не чаще, чем
        раз в 10 модов (или 10% набора) — иначе счётчик забьёт весь журнал."""
        for camp, total in sorted(self.total.items()):
            d = self.done.get(camp, 0)
            if d == self._shown.get(camp):
                continue                   # с прошлой строки ничего не изменилось
            if not final and d - (self._shown.get(camp) or 0) < max(10, total // 10):
                continue
            self._shown[camp] = d
            self.log(f'{camp_title(camp)}: {d}/{total} модов {self.verb}')

    def finish(self):
        self.report(final=True)


class OperationCancelled(Exception):
    """Операция отменена пользователем (кооперативная отмена через should_cancel)."""


def _check_cancel(should_cancel):
    if should_cancel and should_cancel():
        raise OperationCancelled()


def _with_retries(fn, attempts=4, base_delay=1.5, should_cancel=None):
    """Повторять сетевой вызов при таймаутах/обрывах/5xx (нестабильная сеть/DPI).
    4xx (кроме 429) не повторяем. Между попытками — нарастающая пауза."""
    last = None
    for k in range(attempts):
        _check_cancel(should_cancel)
        try:
            return fn()
        except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as e:
            last = e
        except requests.HTTPError as e:
            sc = e.response.status_code if e.response is not None else 0
            if sc == 429 or 500 <= sc < 600:
                last = e
            else:
                raise
        if k < attempts - 1:
            time.sleep(base_delay * (k + 1))
    raise last


# ---------------------------------------------------------------------------
# GitHub helpers (поддержка приватных репозиториев через token)
# ---------------------------------------------------------------------------

def _headers(token, accept='application/vnd.github+json'):
    h = {'Accept': accept, 'X-GitHub-Api-Version': '2022-11-28'}
    if token:
        h['Authorization'] = 'Bearer ' + token
    return h


# Хосты GitHub, которым можно показать токен игрока. Адреса приходят и из данных —
# описание мода (chunk_index_url на Hugging Face), индекс частей форка, ссылка на мод или
# архив от другого человека, — а токен даёт доступ к репозиториям игрока. До 0.28.0 он
# уходил заголовком на любой такой адрес (аудит 15.10.2026).
_TOKEN_HOSTS = {'api.github.com', 'github.com', 'raw.githubusercontent.com',
                'codeload.github.com'}


def _token_for(url, token):
    """Токен — только для https-адресов GitHub; для всех остальных — None."""
    if not token or not isinstance(url, str) or '\\' in url:
        return None
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    if u.username is not None or u.password is not None or '@' in (u.netloc or ''):
        return None
    return token if u.scheme == 'https' and (u.hostname or '').lower() in _TOKEN_HOSTS \
        else None


# Hugging Face — части модов и индекс частей. В exe (urllib3 2.6.1 + brotli 1.2.0) ответ
# с Content-Encoding: br то распаковывается, то падает (can_accept_more_data() is False);
# без br в Accept-Encoding HF отдаёт gzip — и всегда успех (проверка v0.28.0 15.10.2026).
# Заголовок явный: сам requests просит br, как только в сборке есть brotli.
_HF_HOSTS = ('huggingface.co', 'hf.co')
HF_ACCEPT_ENCODING = 'gzip, deflate'


def _is_hf(url):
    try:
        host = (urlsplit(url).hostname or '').lower()
    except ValueError:
        return False
    return any(host == h or host.endswith('.' + h) for h in _HF_HOSTS)


def _url_headers(url, token, accept='*/*'):
    """Заголовки запроса на произвольный адрес: токен — только GitHub (_token_for), на
    Hugging Face — Accept-Encoding без br."""
    h = _headers(_token_for(url, token), accept)
    if _is_hf(url):
        h['Accept-Encoding'] = HF_ACCEPT_ENCODING
    return h


def gh_json(url, token, params=None, should_cancel=None):
    def do():
        r = requests.get(url, headers=_headers(_token_for(url, token)), params=params,
                         timeout=(10, 30))
        r.raise_for_status()
        return r.json()
    return _with_retries(do, should_cancel=should_cancel)


def repo_file_bytes(repo, path, token, should_cancel=None, branch=None):
    """Сырой файл из репозитория. С токеном — Contents API (работает и для
    приватных). Без токена (публичный репо) — raw.githubusercontent.com, чтобы не
    упереться в анонимный лимит 60 запросов/час у api.github.com.
    С ретраями: нестабильная сеть/DPI рвут TLS — раньше падало по таймауту."""
    branch = branch or DEFAULT_BRANCH

    def raw():
        r = _SESSION.get(f'{RAW}/{repo}/{branch}/{path}', timeout=(10, 60))
        r.raise_for_status()
        return r.content

    def do():
        if not token:
            return raw()
        r = _SESSION.get(f'{API}/repos/{repo}/contents/{path}',
                         headers=_headers(token, 'application/vnd.github.raw'),
                         timeout=(10, 60))
        # Негодный токен (протухший, чужой, от форка) не должен ослеплять лаунчер на
        # ПУБЛИЧНОМ репозитории: 401/403 -> та же попытка анонимно через raw. Если репо
        # и правда приватный, raw тоже ответит 404 — вернётся честная ошибка.
        if r.status_code in (401, 403):
            try:
                return raw()
            except requests.HTTPError:
                pass
        r.raise_for_status()
        return r.content
    return _with_retries(do, should_cancel=should_cancel)


def list_releases(repo, token):
    return gh_json(f'{API}/repos/{repo}/releases', token, {'per_page': 100})


def latest_release_with_prefix(repo, token, prefix):
    cand = [r for r in list_releases(repo, token)
            if r['tag_name'].startswith(prefix)]
    cand.sort(key=lambda r: r.get('created_at', ''), reverse=True)
    return cand[0] if cand else None


def release_by_tag(repo, tag, token):
    return gh_json(f'{API}/repos/{repo}/releases/tags/{tag}', token)


def _zip_asset(release):
    for a in release.get('assets', []):
        if a['name'].lower().endswith('.zip'):
            return a
    return None


def _stream_download(url, headers, dest, progress_cb=None, should_cancel=None, byte_cb=None):
    """Потоковое скачивание с ретраями и кооперативной отменой.
    byte_cb(delta) — инкремент скачанных байт (для агрегатного счётчика при параллели)."""
    def do():
        with _SESSION.get(url, headers=headers, stream=True, timeout=(10, 120)) as r:
            r.raise_for_status()
            total = int(r.headers.get('content-length', 0))
            done = 0
            with open(dest, 'wb') as f:
                for c in r.iter_content(1 << 20):
                    _check_cancel(should_cancel)
                    f.write(c)
                    done += len(c)
                    if byte_cb:
                        byte_cb(len(c))
                    if progress_cb and total:
                        progress_cb(done, total)
        return dest
    return _with_retries(do, should_cancel=should_cancel)


def download_asset(asset, token, dest, progress_cb=None, should_cancel=None, byte_cb=None):
    """Скачать ассет релиза по api-url (Accept: octet-stream). Работает для приватных."""
    return _stream_download(asset['url'],
                            _headers(_token_for(asset['url'], token), 'application/octet-stream'),
                            dest, progress_cb, should_cancel, byte_cb)


def download_url(url, token, dest, progress_cb=None, should_cancel=None, byte_cb=None):
    """Скачать произвольный URL (для generic zip — browser_download_url). Токен уйдёт,
    только если это адрес GitHub (_token_for)."""
    return _stream_download(url, _url_headers(url, token), dest, progress_cb,
                            should_cancel, byte_cb)


def spawn_self_replace(current_exe, new_exe, log=print):
    """Windows-самообновление: запустить фоновый .bat, который заменит exe скачанным,
    дождётся выхода лаунчера и запустит новую версию. После вызова лаунчер ДОЛЖЕН
    закрыться, чтобы файл освободился. Работает только для frozen (.exe).

    Три вещи, на которых предыдущая версия молча ломалась (отзывы «автообновление не
    работает»), — все три про то, что помощник исполняет чужой текст в чужой кодировке:
    1) ПУТЬ В ТЕКСТ .bat НЕ ПИШЕМ. cmd читает батник в OEM-кодировке (cp866), а он писался
       в utf-8: путь с кириллицей (C:\\Users\\Артём\\…) превращался в мусор — move молча не
       срабатывал, а `start` показывал окно «Не удаётся найти …», и лаунчер не возвращался.
       Папку берёт сам cmd через %~dp0 (он знает её в Unicode, без перекодировки), в тексте
       остаются только ИМЕНА файлов, а текст пишем в OEM-кодировке — тогда и имя с
       кириллицей (если игрок переименовал exe) доедет целым.
    2) Помощник запускается БЕЗ DETACHED_PROCESS (см. ниже): без консоли cmd теряет кодовую
       страницу и снова читает батник мусором.
    3) Выхода лаунчера ждём НЕ через `tasklist … | find <pid>`: конвейер поднимает ещё два
       процесса и в отцепленном помощнике умирал молча, не дойдя до подмены. Ждём проще и
       по существу: запущенный exe переименовать МОЖНО, а удалить — нельзя, пока процесс
       жив. «Получилось удалить .old.exe» = «лаунчер вышел» — без PID и без конвейера.
       Пауза — ping, а не timeout (тому нужен консольный ввод)."""
    import subprocess
    current_exe, new_exe = Path(current_exe), Path(new_exe)
    bak = current_exe.with_name(current_exe.stem + '.old.exe')
    bat = current_exe.with_name('_sr_selfupdate.bat')
    script = (
        '@echo off\r\n'
        'title SR Mods Launcher update\r\n'
        'setlocal\r\n'
        'set "DIR=%~dp0"\r\n'
        f'set "EXE=%DIR%{current_exe.name}"\r\n'
        f'set "NEW=%DIR%{new_exe.name}"\r\n'
        f'set "BAK=%DIR%{bak.name}"\r\n'
        'if exist "%BAK%" del /F /Q "%BAK%" >nul 2>&1\r\n'
        'move /Y "%EXE%" "%BAK%" >nul 2>&1\r\n'
        'move /Y "%NEW%" "%EXE%" >nul 2>&1\r\n'
        # новая версия не встала → вернуть прежнюю, чтобы игрок не остался без лаунчера
        'if not exist "%EXE%" move /Y "%BAK%" "%EXE%" >nul 2>&1\r\n'
        'set /a TRIES=0\r\n'
        ':wait\r\n'
        'if not exist "%BAK%" goto done\r\n'
        'del /F /Q "%BAK%" >nul 2>&1\r\n'
        'if not exist "%BAK%" goto done\r\n'
        'set /a TRIES+=1\r\n'
        'if %TRIES% GEQ 60 goto done\r\n'         # ~2 минуты и хватит ждать
        'ping -n 3 127.0.0.1 >nul\r\n'
        'goto wait\r\n'
        ':done\r\n'
        'start "" "%EXE%"\r\n'
        'del "%~f0"\r\n'
    )
    try:                                  # OEM-кодировка консоли (RU Windows → cp866)
        import ctypes
        enc = 'cp%d' % ctypes.windll.kernel32.GetOEMCP()
        bat.write_text(script, encoding=enc)
    except Exception:
        bat.write_text(script, encoding='utf-8')
    # БЕЗ DETACHED_PROCESS: у отцепленного процесса нет консоли, а cmd без консоли теряет
    # кодовую страницу и читает текст батника мусором — путь/имя с кириллицей ломались.
    # CREATE_NO_WINDOW даёт СВОЮ консоль (скрытую, окно не мигает) с нормальной OEM-CP;
    # CREATE_NEW_PROCESS_GROUP отвязывает помощника от закрывающегося лаунчера.
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    CREATE_NO_WINDOW = 0x08000000
    subprocess.Popen(['cmd', '/c', str(bat)],
                     creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
                     close_fds=True, cwd=str(current_exe.parent))
    log('Помощник обновления запущен — лаунчер закроется и перезапустится.')


def _parallel_fetch_extract(need, mods_dir, tmp, resolver, log,
                            should_cancel=None, part_cb=None,
                            workers=None, byte_cb=None, sha_sink=None, chunk_cb=None,
                            written_cb=None):
    """Скачать нужные части ПАРАЛЛЕЛЬНО и извлечь файлы во все целевые пути.

    need: {chunk_name: {sha256: [(relpath, kind), ...]}}.
    resolver(chunk, cpath, should_cancel, byte_cb, progress_cb): скачать часть chunk в cpath.
    chunk_cb(chunk, done_bytes, total_bytes) — прогресс ВНУТРИ части (для плавной полосы;
    done==total означает «часть докачана»).
    written_cb(relpath) — файл записан на диск (счётчик готовых модов для лога).
    Параллелится только СКАЧИВАНИЕ (узкое место — сеть); распаковка/запись идут в
    главном потоке по мере готовности частей → на диске одновременно не больше
    ~workers скачанных частей. Кооперативная отмена и побайтовые ретраи сохранены.
    """
    mods_dir = Path(mods_dir); tmp = Path(tmp)
    total = len(need)
    if not total:
        return
    workers = max(1, min(workers or PARALLEL_DOWNLOADS, total))
    if part_cb:
        part_cb(0, total)

    created_paths = []
    created_lock = threading.Lock()

    def fetch(chunk):
        _check_cancel(should_cancel)
        fd, tmp_name = tempfile.mkstemp(prefix='_chunk_', suffix='.zip', dir=str(tmp))
        os.close(fd)
        cpath = Path(tmp_name)
        with created_lock:
            created_paths.append(cpath)
        pcb = (lambda d, t, _c=chunk: chunk_cb(_c, d, t)) if chunk_cb else None
        try:
            resolver(chunk, cpath, should_cancel, byte_cb, pcb)  # ретраи внутри _stream_download
        except BaseException:
            cpath.unlink(missing_ok=True)
            raise
        if chunk_cb:
            chunk_cb(chunk, 1, 1)                        # часть скачана целиком
        return chunk, cpath

    done = 0
    ex = ThreadPoolExecutor(max_workers=workers)
    futs = {ex.submit(fetch, ch): ch for ch in need}
    try:
        for fut in as_completed(futs):
            _check_cancel(should_cancel)
            chunk, cpath = fut.result()
            shamap = need[chunk]
            try:
                with zipfile.ZipFile(cpath) as z:
                    for sh, targets in shamap.items():
                        data = z.read(sh)
                        for relpath, _kind in targets:
                            _check_cancel(should_cancel)
                            where, rel = install_route(relpath)
                            if where is None:            # мусор инсталлятора — пропустить
                                continue
                            base = mods_dir if where == 'mods' else mods_dir.parent
                            target = base / rel
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(data)
                            if sha_sink and where == 'mods':   # отпечаток для индекса
                                sha_sink(rel, target, data)
                            if written_cb:
                                written_cb(relpath)
            finally:
                cpath.unlink(missing_ok=True)
            done += 1
            if part_cb:
                part_cb(done, total)
            # Построчного «Часть N/M готова» здесь нет намеренно: для читателя лога
            # (в т.ч. автора мода) это тысячи строк без единого полезного факта —
            # ход работы показывает ModProgress в понятных единицах, по модам.
    except BaseException:
        for f in futs:                               # отменить ещё не начатые
            f.cancel()
        raise
    finally:
        ex.shutdown(wait=True, cancel_futures=True)
        with created_lock:
            leftovers = list(created_paths)
        for p in leftovers:                           # подчистить временные части
            p.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Пути установки
# ---------------------------------------------------------------------------

# Куда раскладывать файл при установке. Источники (Inno-распаковка агрегатором) дают
# пути трёх видов: 1) контент Mods (`.../Mods/<Кат>/<Мод>/...`); 2) корневые файлы игры
# (`{app}/matrix/...`, `Rangers.exe`, `CFG/`, `DATA/` — у базы/фиксов `{app}`=корень игры);
# 3) мусор инсталлятора (readme, .iss, .exe-установщик, Inno-плейсхолдеры `{userdocs}`).
# А ещё бывают staging-обёртки `<X>_unpacked/...` (вложенный инсталлятор) — их срезаем.
# Имена корня игры — небольшой фиксированный набор; всё прочее в папке мода — это мод.
# xenonative / xenonative.ini — загрузчик нативных плагинов XenoNative (Xenomorphchyma):
# лежит рядом с Rangers.exe вместе с dsound.dll и XenoCore.dll (их ведёт ROOT_EXTS).
# fhdnative / fhdnative.ini — загрузчик нативных плагинов FHDNative (Prolog_D):
# лежит рядом с Rangers.exe вместе с version.dll и FHDCore.dll (их ведёт ROOT_EXTS).
ROOT_DIRS = {'cfg', 'data', 'matrix', 'soundtrack', 'help', 'man', 'build', 'dist',
             'xenonative', 'fhdnative'}
ROOT_FILES = {
    'rangers.exe', 'cassandra.exe', 'manualrus.exe', 'matrixgame.dll',
    'build version.txt', 'cachedata.txt', 'cfg.txt', 'cfg.dat', 'lang.txt',
    'main.txt', 'changelog_rus.txt', 'generatemergedcfg.bat',
    'install.txt', 'install_russian.txt', 'readme_ru_ru.txt', 'xenonative.ini',
    'fhdnative.ini',
}
ROOT_EXTS = {'.dll'}        # libogg-0.dll, zlib.dll, steam_api.dll … — в корень игры


def install_route(relpath):
    """Решить назначение файла: ('mods', rel) — в папку Mods; ('root', rel) — в корень
    игры; (None, None) — пропустить (мусор инсталлятора). rel — путь относительно
    выбранного корня. См. комментарий выше про виды путей."""
    parts = [p for p in relpath.replace('\\', '/').split('/') if p]
    # 0) путь, выводящий за пределы игры, — не контент мода ни при каких условиях.
    # Пути приходят из дескрипторов каталога и из имён записей в zip; zipfile и
    # json не проверяют их сами. Про '..' проверка ниже (п.0b) сработала бы и так,
    # но лишь по совпадению — она про .temp-каталоги агрегатора, и стоит её однажды
    # сузить до '.temp', как побег молча открывается снова.
    # Буква диска отдельно и опаснее: base / 'C:/Windows/x' в pathlib даёт
    # АБСОЛЮТНЫЙ путь — правая часть побеждает целиком, и файл уезжает не «на
    # уровень выше», а куда угодно. Ведущий '/' безобиден: пустой сегмент выше
    # уже отброшен, путь остаётся относительным.
    if any(p == '..' or ntpath.splitdrive(p)[0] for p in parts):
        return (None, None)
    # 0b) staging агрегатора (.temp/.tmp и пр. скрытые сегменты) — не контент мода
    if any(p.startswith('.') for p in parts):
        return (None, None)
    # 1) срезать staging-обёртки '<X>_unpacked/' (вложенные инсталляторы)
    while parts and parts[0].lower().endswith('_unpacked'):
        parts = parts[1:]
    if not parts:
        return (None, None)
    # 1b) сам файл-инсталлятор/скрипт инсталлятора (.exe не из набора игры, .iss) —
    # это не контент мода, где бы ни лежал → пропустить
    base = parts[-1].lower()
    ext = os.path.splitext(base)[1]
    if ext == '.iss' or (ext == '.exe' and base not in ROOT_FILES):
        return (None, None)
    # 2) Inno-плейсхолдеры ({app} = папка игры; прочие вроде {userdocs}/{commondocs} —
    # не в игру). Проверяем ДО поиска сегмента 'Mods', иначе {userdocs}/Mods/... утечёт в Mods.
    top = parts[0]
    topl = top.lower()
    if topl.startswith('{') and topl.endswith('}'):
        if topl != '{app}':
            return (None, None)
        parts = parts[1:]
        if not parts:
            return (None, None)
        top = parts[0]
        topl = top.lower()
    # 3) контент Mods/ — всё после последнего сегмента 'Mods'
    low = [p.lower() for p in parts]
    if 'mods' in low:
        i = max(j for j, p in enumerate(low) if p == 'mods')
        rest = parts[i + 1:]
        return ('mods', '/'.join(rest)) if rest else (None, None)
    # 5) корневые папки/файлы игры
    if topl in ROOT_DIRS:
        return ('root', '/'.join(parts))
    if len(parts) == 1:                      # одиночный файл на верхнем уровне
        ext = os.path.splitext(topl)[1]
        if topl in ROOT_FILES or ext in ROOT_EXTS:
            return ('root', top)
        return (None, None)                  # readme/changelog/.iss/.exe-установщик
    # 6) всё прочее (папка категории/мода) — это мод
    return ('mods', '/'.join(parts))


def install_target(relpath, mods_dir):
    """Path назначения файла на диске или None (пропустить). mods_dir = <игра>/Mods;
    корневые файлы кладутся в mods_dir.parent (= папка игры)."""
    where, rel = install_route(relpath)
    if where is None:
        return None
    base = Path(mods_dir) if where == 'mods' else Path(mods_dir).parent
    return base / rel


def install_relpath(relpath):
    """Путь относительно Mods/ (для модовых файлов — корректный; используется в
    отображении и 3-way merge, который работает только с модами)."""
    where, rel = install_route(relpath)
    return rel if rel is not None else relpath.replace('\\', '/')


def _route_key(relpath):
    """Канонический ключ назначения на диске: (where, rel_lower) или None для отброшенных путей."""
    where, rel = install_route(relpath)
    if where is None or rel is None:
        return None
    return (where, rel.replace('\\', '/').lower())


# ---------------------------------------------------------------------------
# Generic zip
# ---------------------------------------------------------------------------

def resolve_zip(url, token):
    """По ссылке на GitHub Releases вернуть (download_url, published_at, asset_updated_at)."""
    m = re.match(r'https?://github\.com/([^/]+)/([^/]+)/releases(?:/tag/([^/]+))?', url)
    if not m:
        return {'download_url': url, 'updated': None}
    owner, repo, tag = m.groups()
    slug = f'{owner}/{repo}'
    rel = release_by_tag(slug, tag, token) if tag else \
        gh_json(f'{API}/repos/{slug}/releases/latest', token)
    a = _zip_asset(rel)
    if a:
        return {'download_url': a['browser_download_url'], 'asset': a,
                'updated': a.get('updated_at') or rel.get('published_at')}
    return {'download_url': rel.get('zipball_url'),
            'updated': rel.get('published_at')}


def install_zip(url, mods_dir, token, progress_cb=None, log=print, tmp_dir=None,
                should_cancel=None):
    info = resolve_zip(url, token)
    base_tmp = Path(tmp_dir) if tmp_dir else Path(mods_dir).parent
    base_tmp.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='_dl_', suffix='.zip', dir=str(base_tmp))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        log('Скачиваю архив мода…')
        if info.get('asset'):
            download_asset(info['asset'], token, tmp, progress_cb, should_cancel)
        else:
            download_url(info['download_url'], token, tmp, progress_cb, should_cancel)
        log('Распаковываю архив в папку модов…')
        _extract_zip_to(tmp, Path(mods_dir))
    finally:
        tmp.unlink(missing_ok=True)
    return info.get('updated')


def _extract_zip_to(zip_path, mods_dir):
    """Распаковать zip в mods_dir с CP866-фиксом имён и нормализацией по 'Mods/'."""
    mods_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as z:
        for info, target in _zip_targets(z, mods_dir):
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(target, 'wb') as out:
                shutil.copyfileobj(src, out)


def _zip_targets(archive, mods_dir, docs_dir=None):
    for info in archive.infolist():
        if info.is_dir():
            continue
        name = info.filename
        if not (info.flag_bits & 0x800):
            try:
                name = name.encode('cp437').decode('cp866')
            except UnicodeError:
                pass
        target = install_target(name, mods_dir)
        if target is None and docs_dir and name in ('LICENSE', 'README.md'):
            target = mods_dir / docs_dir / name
        if target is not None:
            yield info, target


def install_verified_zip(zip_path, mods_dir, expected_sha256, should_cancel, docs_dir=None):
    """Install an author's pinned archive while retaining files already in the game."""
    if file_sha256(zip_path) != expected_sha256:
        raise ValueError('Контрольная сумма архива не совпала с релизом автора.')
    mods_dir = Path(mods_dir)
    root = mods_dir.parent.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        pending, conflicts, seen = [], [], set()
        for info, target in _zip_targets(archive, mods_dir, docs_dir):
            _check_cancel(should_cancel)
            resolved = target.resolve()
            if not resolved.is_relative_to(root) or resolved in seen:
                raise ValueError(f'Недопустимый путь в архиве: {info.filename}')
            seen.add(resolved)
            if not target.exists():
                pending.append((info, target))
                continue
            if target.is_file() and target.stat().st_size == info.file_size:
                with archive.open(info) as source:
                    if _stream_sha256(source) == file_sha256(target):
                        continue
            conflicts.append(target.relative_to(mods_dir.parent).as_posix())
        if conflicts:
            raise ValueError('Уже установлены отличающиеся файлы: ' + ', '.join(conflicts))

        # Set up the mods and runtime before the library that bootstraps the loader.
        pending.sort(key=lambda entry: entry[1] == mods_dir.parent / 'dsound.dll')
        created = []
        try:
            for info, target in pending:
                _check_cancel(should_cancel)
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, target.open('xb') as output:
                    created.append(target)
                    shutil.copyfileobj(source, output)
        except BaseException:
            for target in reversed(created):
                target.unlink(missing_ok=True)
            raise
        return len(created)


# ---------------------------------------------------------------------------
# Aggregator unit (сборка по рецепту) — код И ассеты раздаются с HF
# по content-addressed чанкам (asset_index). Поддержка установки одного мода.
# ---------------------------------------------------------------------------

def mod_key(relpath):
    """Fallback for manifests without ModuleInfo. Ignore installer-only files."""
    where, rel = install_route(relpath)
    if where == 'root':
        return BASE_MOD
    if not rel:
        return None
    parts = rel.split('/')[:-1]
    for i, part in enumerate(parts):
        if part.lower() in ('cfg', 'data') and i:
            return '/'.join(parts[:i])
    return '/'.join(parts) or None


def mod_keyer(relpaths, *, mods_dir=None, snap_dir=None):
    """Find the nearest ModuleInfo directory in install space, across wrappers."""
    roots = {}
    for rp in relpaths:
        where, rel = install_route(rp)
        if where == 'mods' and rel.lower().endswith('/moduleinfo.txt'):
            root = rel.rsplit('/', 1)[0]
            roots.setdefault(root.lower(), root)
    if not roots and mods_dir is None:
        return mod_key
    installed = {}

    def mod_of(relpath):
        where, rel = install_route(relpath)
        if where == 'mods':
            while '/' in rel:
                rel = rel.rsplit('/', 1)[0]
                hit = roots.get(rel.lower())
                if hit:
                    return hit
            if mods_dir is not None:
                mods_root = Path(mods_dir)
                # Standalone overlays often omit ModuleInfo, even for Music/Native.
                _, rel = install_route(relpath)
                while '/' in rel:
                    rel = rel.rsplit('/', 1)[0]
                    if rel not in installed:
                        installed[rel] = ((mods_root / rel / 'ModuleInfo.txt').is_file()
                                          or snapshot_path(mods_root, rel, snap_dir).is_file())
                    if installed[rel]:
                        return rel
        return mod_key(relpath)
    return mod_of


def _refresh_mod_snapshots(mods_dir, installed, mod_of, snap_dir, complete_roots):
    """Replace complete baselines. Only amend existing ones for partial installs."""
    groups = {}
    for rp, sha in installed.items():
        key = _route_key(rp)
        if key and key[0] == 'mods':
            mid = mod_of(rp)
            if mid:
                groups.setdefault(mid, {})[key] = (rp, sha)
    for mid, updates in groups.items():
        old = load_install_snapshot(mods_dir, mid, snap_dir) or {}
        files = {}
        if mid.lower() not in complete_roots:
            if not old:
                continue
            files = {rp: sha for rp, sha in old.get('files', {}).items()
                     if _route_key(rp) not in updates}
        files.update(updates.values())
        if files != old.get('files'):
            save_install_snapshot(mods_dir, mid, old.get('version'), files,
                                  source=old.get('source'), snap_dir=snap_dir)


def _load_manifest(repo, path, token):
    """Манифест {files:{relpath:{sha256,size}}} из репо; {} если файла нет (404)."""
    try:
        return json.loads(repo_file_bytes(repo, path, token)).get('files', {})
    except requests.HTTPError as e:
        resp = getattr(e, 'response', None)
        if (resp is not None and resp.status_code == 404) or (resp is None and '404' in str(e)):
            return {}
        raise


def list_unit_mods(repo, camp, unit, token, *, mods_dir=None, snap_dir=None):
    """Список mod_key, доступных в юните (по code+asset манифестам), для выбора в GUI.
    '_base' (общие файлы игры) идёт первым, если есть."""
    rels = []
    for kind in ('code', 'assets'):
        rels += list(_load_manifest(repo, f'mods/{camp}/{unit}/{kind}.manifest.json', token))
    mod_of = mod_keyer(rels, mods_dir=mods_dir, snap_dir=snap_dir)
    mods = {mod_of(relpath) for relpath in rels} - {None}
    base = ['_base'] if '_base' in mods else []
    return base + sorted(m for m in mods if m != '_base')


def reconstruct_unit(repo, camp, unit, mods_dir, token, progress_cb=None,
                     log=print, tmp_dir=None, dry_run=False, mod=None, should_cancel=None,
                     part_cb=None, byte_cb=None, sha_sink=None, skip_present=False,
                     fork_files=None, fork_index=None, chunk_cb=None, vlog=None, skip_mods=None,
                     snap_dir=None, is_fix=False):
    """Собрать юнит (или один мод mod=mod_key) из HF: код И ассеты берутся из
    content-addressed чанков asset_index по code.manifest + assets.manifest.
    mod=None -> весь юнит; mod='Кат/Имя' или '_base' -> только этот мод.
    dry_run: посчитать и проверить без скачивания/записи. Возвращает stats.
    skip_present: «починка» — файлы, которые УЖЕ есть на диске с верным sha,
    не скачиваются (части без единого недостающего блоба пропускаются целиком).
    Это сверяет хеши на диске (без сети) и качает только отличия/недостающее."""
    mods_dir = Path(mods_dir)
    tmp = Path(tmp_dir or mods_dir.parent)
    tmp.mkdir(parents=True, exist_ok=True)
    vlog = _vlogger(log, vlog)
    stats = {'code_files': 0, 'asset_files': 0, 'chunks': [], 'missing': 0,
             'mod': mod, 'updated': None, 'skipped': 0}

    index = json.loads(repo_file_bytes(repo, 'state/asset_index.json', token))
    code_man = _load_manifest(repo, f'mods/{camp}/{unit}/code.manifest.json', token)
    asset_man = _load_manifest(repo, f'mods/{camp}/{unit}/assets.manifest.json', token)
    if not code_man and not asset_man:
        raise RuntimeError(f'нет манифестов для {camp}/{unit} в {repo}')

    if skip_present:
        log('Смотрю, что уже стоит в игре (сверяю файлы, ничего не качаю)…')

    def _on_disk_ok(relpath, sh):
        """Файл уже лежит на диске по своему маршруту с верным sha?"""
        where, rel = install_route(relpath)
        if where is None:
            return False
        tgt = (mods_dir if where == 'mods' else mods_dir.parent) / rel
        return tgt.is_file() and file_sha256(tgt) == sh

    # Эффективный набор файлов пака: основной + наложение форков (переопределение
    # существующих путей и добавление файлов форка к модам этого пака).
    mod_of = mod_keyer(list(code_man) + list(asset_man) + list(fork_files or ()),
                       mods_dir=mods_dir, snap_dir=snap_dir)
    eff = {}    # relpath -> (sha256, kind)
    for kind, man in (('code', code_man), ('asset', asset_man)):
        for relpath, meta in man.items():
            if mod is not None and mod_of(relpath) != mod:
                continue
            eff[relpath] = (meta['sha256'], kind)
    if fork_files:
        eff = overlay_manifest(eff, fork_files)
        index = merge_chunk_indexes([fork_index, index])   # форки приоритетнее
        log('Поверх этого пака лягут дополнительные исправления (из репозитория исправлений).')

    # Сгруппировать нужные блобы по чанкам. Один sha может вести к нескольким
    # путям (дубли) и из обоих манифестов — храним список (relpath, kind).
    # Попутно считаем файлы ПО МОДАМ: это единицы, понятные читателю лога.
    need = {}    # chunk -> {sha256: [(relpath, kind), ...]}
    per_mod = {}                 # mod_key -> [файлов всего, файлов к скачиванию]
    installed = {}
    copies = best_copies({rp: code_man.get(rp) or asset_man.get(rp) for rp in eff},
                         fork_files or ())
    for relpath in copies:
        sh, kind = eff[relpath]
        if mod is not None and mod_of(relpath) != mod:
            continue
        if skip_mods and mod_of(relpath) in skip_mods:
            continue
        mk = mod_of(relpath)
        row = per_mod.setdefault(mk, [0, 0]) if mk else None
        if row:
            row[0] += 1
        if skip_present:
            _check_cancel(should_cancel)
            if _on_disk_ok(relpath, sh):
                installed[relpath] = sh
                stats['skipped'] += 1
                continue
        b = index['blobs'].get(sh)
        if not b:
            stats['missing'] += 1
            continue
        if row:
            row[1] += 1
        need.setdefault(b['chunk'], {}).setdefault(sh, []).append((relpath, kind))

    if skip_present and stats['skipped']:
        log(f'Уже стоит и совпадает: {stats["skipped"]} файлов — их качать не нужно.')

    stats['chunks'] = list(need.keys())
    for shamap in need.values():
        for targets in shamap.values():
            for _relpath, kind in targets:
                stats[f'{kind}_files'] += 1
    scope = f'мод {mod}' if mod else f'пак {unit}'
    dl = stats['code_files'] + stats['asset_files']
    log(f'{scope}: нужно скачать файлов — {dl}'
        + (f' (скрипты и настройки — {stats["code_files"]}, '
           f'графика и звук — {stats["asset_files"]})' if dl else '')
        + (f'; НЕ найдено на сервере: {stats["missing"]}' if stats['missing'] else ''))
    if need:
        vlog(f'Пак {unit} (сборка {camp_title(camp)}): качаю {stats["code_files"]} '
             f'файлов-скриптов и {stats["asset_files"]} файлов-ресурсов; на сервере они '
             f'лежат в {len(need)} архивах-частях.')
    if dry_run:
        return stats
    prog = ModProgress(log, vlog, key=mod_of)
    prog.plan({mk: (camp, tot, nd) for mk, (tot, nd) in per_mod.items()
               if mk and mk != BASE_MOD})
    base_row = per_mod.get(BASE_MOD)
    if base_row and base_row[1]:
        log(f'Базовые файлы игры (движок): к скачиванию {base_row[1]} файлов.')

    # Скачать нужные части ПАРАЛЛЕЛЬНО и извлечь файлы во все целевые пути.
    def resolve(chunk, cpath, sc, bcb, pcb=None):
        meta = index['chunks'].get(chunk, {})
        url = meta.get('url')
        if url:                                  # HF public / любой прямой URL
            ctoken = token if meta.get('store') == 'github' else None
            download_url(url, ctoken, cpath, pcb, sc, bcb)
        else:                                    # back-compat: GitHub release по тегу
            tag = meta.get('release_tag')
            crel = release_by_tag(repo, tag, token)
            casset = next((a for a in crel.get('assets', []) if a['name'] == chunk), None)
            if not casset:
                raise RuntimeError(f'часть {chunk}: нет ссылки/релиза')
            download_asset(casset, token, cpath, pcb, sc, bcb)

    def written(rp):
        installed[rp] = eff[rp][0]
        prog.file_written(rp)

    complete_roots = set()
    try:
        _parallel_fetch_extract(need, mods_dir, tmp, resolve, log,
                                should_cancel=should_cancel, part_cb=part_cb, byte_cb=byte_cb,
                                sha_sink=sha_sink, chunk_cb=chunk_cb, written_cb=written)
        if not stats['missing'] and not is_fix:
            complete_roots = _mod_roots(installed)
    finally:
        # Even cancellation may leave a subset of files successfully installed.
        _refresh_mod_snapshots(mods_dir, installed, mod_of, snap_dir, complete_roots)
    prog.finish()
    log(f'Готово: скачано файлов — {dl}.' if dl
        else 'Готово: всё уже стояло как надо, качать ничего не пришлось.')
    vlog(f'Папка модов: {mods_dir}')
    return stats


def reconstruct_camp(repo, camp, units, mods_dir, token, log=print, tmp_dir=None,
                     should_cancel=None, part_cb=None, byte_cb=None, sha_sink=None,
                     dry_run=False, chunk_cb=None, mod_sources=None, skip_mods=None,
                     vlog=None, snap_dir=None):
    """Установить ВЕСЬ лагерь одним идемпотентным проходом (обёртка над reconstruct_multi:
    все юниты одного лагеря camp). См. reconstruct_multi. Прунинг не включаем — лагерь и так
    ставится полным набором, а per-мод сироты чистит install_descriptor."""
    umulti = [{**u, 'camp': u.get('camp', camp)} for u in units]
    return reconstruct_multi(repo, umulti, mods_dir, token, log=log, tmp_dir=tmp_dir,
                             should_cancel=should_cancel, part_cb=part_cb, byte_cb=byte_cb,
                             sha_sink=sha_sink, dry_run=dry_run, chunk_cb=chunk_cb,
                             mod_sources=mod_sources, skip_mods=skip_mods, vlog=vlog,
                             snap_dir=snap_dir)


def reconstruct_multi(repo, units, mods_dir, token, log=print, tmp_dir=None,
                      should_cancel=None, part_cb=None, byte_cb=None, sha_sink=None,
                      dry_run=False, prune_snap_id=None, snap_dir=None, chunk_cb=None,
                      mod_sources=None, skip_mods=None, vlog=None):
    """Установить НЕСКОЛЬКО юнитов (возможно из РАЗНЫХ лагерей и с фильтром на один мод)
    одним идемпотентным проходом.

    Раньше лагерь ставился по юниту за раз (reconstruct_unit в цикле), и каждый юнит
    сверял диск ТОЛЬКО со своим манифестом. Но base / fixes / разные моды нередко
    делят один и тот же целевой файл с РАЗНЫМ содержимым (после install_route их пути
    сходятся в одно место на диске). При пофайловой установке юниты перезаписывали
    файлы друг друга на КАЖДОЙ установке и «сверка хешей» никогда не сходилась к нулю
    — отсюда «постоянно что-то устанавливается».

    То же и при установке НЕСКОЛЬКИХ bulk-записей (паков/сборок), несущих ОДИН мод-id:
    отдельные reconstruct_unit-проходы затирали файлы друг друга (2-й перезаписывал
    общие, уникальные файлы 1-го, напр. Lang.dat, оставались сиротами, порядок плавал).
    Слияние всех в ОДИН eff убирает недетерминизм (п.10 cross-entry merge).

    Здесь манифесты всех юнитов сливаются в ОДИН эффективный набор с приоритетом:
    `units` идёт в порядке низший→высший приоритет, и более поздний юнит перезаписывает
    того же по ЦЕЛЕВОМУ пути на диске (регистронезависимо). Затем — одна сверка хешей и
    одна запись. Каждый спорный файл пишется ровно раз победителем → повторная установка
    видит совпадение и не пишет ничего.

    units: список dict в порядке приоритета (низший→высший):
      {'camp': лагерь, 'unit': имя, 'tier': 'base'|'fixes'|..., 'mod': 'Кат/Имя'|None
       (фильтр на один мод по mod_key), 'fork_files': {relpath:(sha,kind)}|None,
       'fork_index': idx|None}.
    prune_snap_id: если задан — ПОСЛЕ записи убрать файлы-сироты слитого набора (те, что
      были в прошлом снимке этого набора, но которых нет в новом eff; только модовые и
      только если disk-sha == снимку — правки игрока целы) и сохранить новый снимок.
      Так чистятся уникальные файлы пака, который игрок убрал из профиля.
    mod_sources: {mod_key: {'camp/unit', …}} — моды, для которых игрок ЯВНО выбрал
      версию. Файлы такого мода берутся ТОЛЬКО из перечисленных юнитов, остальные юниты
      сборки его не переопределяют. Без этого мод, который едет и в авторской раздаче, и
      в сборнике-компиляции, всегда доставался из пака с бОльшим load_order — выбор
      версии в карточке ни на что не влиял (DrKlesMod: выбрано 11.11.2025, ставилось
      07.04.2025 из community_mods).
    skip_mods: {mod_key, …} — моды, которые игрок убрал из добавленной сборки. Их файлы
      не участвуют в eff (не ставятся и не докачиваются). Уже лежащее на диске НЕ
      удаляется: перед прунингом сирот файлы таких модов возвращаются в псевдо-набор из
      прошлого снимка — иначе «убрал из профиля» молча стирало бы их с диска, хотя UI
      обещает обратное."""
    mods_dir = Path(mods_dir)
    tmp = Path(tmp_dir or mods_dir.parent)
    tmp.mkdir(parents=True, exist_ok=True)
    vlog = _vlogger(log, vlog)
    stats = {'code_files': 0, 'asset_files': 0, 'chunks': [], 'missing': 0, 'skipped': 0}

    index = json.loads(repo_file_bytes(repo, 'state/asset_index.json', token))

    # 1) Слить манифесты всех юнитов в эффективный набор, дедуп по ЦЕЛЕВОМУ пути на
    #    диске: более поздний юнит (выше приоритет) выигрывает. Ключ — (куда, путь.lower())
    #    т.к. ФС Windows регистронезависима и разные relpath могут лечь в один файл.
    eff = {}            # (where, rel_lower) -> {'sha','kind','relpath'}
    fork_indexes = []   # индексы частей форков, в порядке юнитов (низший→высший)
    conflicts = 0

    # Манифесты читаем ДО слияния: нужно знать, какие юниты вообще несут мод, чтобы
    # не «запинить» его в юнит, которого нет в этом наборе (иначе мод молча выпал бы
    # из установки вместо того, чтобы приехать хоть откуда-то).
    raw = []            # [(u, code_man, asset_man)]
    for u in units:
        _check_cancel(should_cancel)
        cu, unit = u['camp'], u['unit']
        code_man = _load_manifest(repo, f'mods/{cu}/{unit}/code.manifest.json', token)
        asset_man = _load_manifest(repo, f'mods/{cu}/{unit}/assets.manifest.json', token)
        if not code_man and not asset_man:
            log(f'⚠ пак {unit} ({camp_title(cu)}): на сервере нет списка файлов — пропускаю')
            continue
        raw.append((u, code_man, asset_man))
    # корни модов — по ModuleInfo.txt всех паков набора: у пака исправлений своего
    # ModuleInfo обычно нет, а его файлы принадлежат моду из основного пака
    mod_of = mod_keyer((rp for u, cm, am in raw
                        for group in (cm, am, u.get('fork_files') or {}) for rp in group),
                       mods_dir=mods_dir, snap_dir=snap_dir)

    loaded = []         # [(u, {relpath: (sha, kind)})]
    provided = {}       # мод -> {'camp/unit', …}
    skip = set(skip_mods or ())
    skipped_mods = set()
    for u, code_man, asset_man in raw:
        cu, unit = u['camp'], u['unit']
        umod = u.get('mod')                    # фильтр на один мод, None = весь юнит
        umap = {}       # relpath -> (sha, kind)
        umtime = {}     # relpath -> dev-дата из описи (copy_rank, fix_overrides)
        for kind, man in (('code', code_man), ('asset', asset_man)):
            for relpath, meta in man.items():
                mk = mod_of(relpath)
                if umod is not None and mk != umod:
                    continue
                if mk in skip:                 # мод убран игроком из этой сборки
                    skipped_mods.add(mk)
                    continue
                provided.setdefault(mk, set()).add(f'{cu}/{unit}')
                umap[relpath] = (meta['sha256'], kind)
                umtime[relpath] = meta.get('mtime')
        loaded.append((u, umap, umtime))

    if skipped_mods:
        log(f'Убрано вами из набора: {len(skipped_mods)} {plural_mods(len(skipped_mods))} '
            f'— не ставлю (то, что уже стоит в игре, не трогаю).')
        vlog('Не ставлю (вы убрали их из набора): ' + ', '.join(sorted(skipped_mods)))
    pins = {}
    for mk, allowed in (mod_sources or {}).items():
        here = provided.get(mk)
        if not here:
            continue                           # мода нет в этом наборе — пин ни при чём
        if here & set(allowed):
            pins[mk] = set(allowed)
        else:
            log(f'⚠ {mk}: выбранной вами версии в этом наборе нет — '
                f'ставлю ту, что идёт в сборке')

    for u, umap, umtime in loaded:
        _check_cancel(should_cancel)
        cu, unit = u['camp'], u['unit']
        umod = u.get('mod')
        label = f'{cu}/{unit}'
        pinned_skipped = 0
        if pins:
            keep = {}
            for relpath, val in umap.items():
                allowed = pins.get(mod_of(relpath))
                if allowed is not None and label not in allowed:
                    pinned_skipped += 1        # версия этого мода выбрана в другом паке
                    continue
                keep[relpath] = val
            umap = keep
        ff = {rp: item for rp, item in (u.get('fork_files') or {}).items()
              if (umod is None or mod_of(rp) == umod) and mod_of(rp) not in skip
              and label in pins.get(mod_of(rp), (label,))}
        forked = set()
        forked_rkeys = set()
        if ff:
            umap = overlay_manifest(umap, ff)
            forked = set(ff)
            forked_rkeys = {rk for rk in (_route_key(frp) for frp in ff) if rk is not None}
            if u.get('fork_index'):
                fork_indexes.append(u['fork_index'])
        # две копии одного места на диске внутри пака — по copy_rank (как дескриптор
        # агрегатора); файл форка — всегда он
        mine = {}       # (where, rel_lower) -> (relpath, sha, kind, mtime)
        for relpath, (sh, kind) in umap.items():
            where, rel = install_route(relpath)
            if where is None:
                continue                       # мусор инсталлятора — никуда не пишется
            key = (where, rel.lower())
            fork = (relpath in forked) or (key in forked_rkeys)
            mt = None if fork else umtime.get(relpath)
            cur = mine.get(key)
            if cur is None or (copy_rank(relpath, float('inf') if fork else mt)
                               > copy_rank(cur[0], float('inf')
                                           if (cur[0] in forked or key in forked_rkeys)
                                           else cur[3])):
                mine[key] = (relpath, sh, kind, mt)
        fix = is_fix_tier(u.get('tier'))
        parent = f"{cu}/{u['fix_parent']}" if fix and u.get('fix_parent') else None
        added = overridden = older = 0
        for key, (relpath, sh, kind, mt) in mine.items():
            old = eff.get(key)
            if old is not None:
                if fix and not fix_overrides(parent, mt, old.get('source'), old.get('mtime')):
                    older += 1                 # исправление старше файла другого пака
                    continue
                overridden += 1                # этот юнит переопределяет предыдущий
            else:
                added += 1
            eff[key] = {'sha': sh, 'kind': kind, 'relpath': relpath, 'camp': cu,
                        'source': label, 'mtime': mt}
        conflicts += overridden
        log(f'--- Пак {unit} ({tier_title(u.get("tier"))}): файлов {added}'
            + (f', ещё {overridden} заменяют файлы предыдущих паков' if overridden else '')
            + (f', пропущено {pinned_skipped} (вы выбрали эти файлы из другого пака)'
               if pinned_skipped else '')
            + (f', не ставлю {older}: в других паках эти файлы новее' if older else '')
            + ' ---')

    if fork_indexes:                            # форки приоритетнее основного индекса;
        # высший приоритет первым: юниты шли низший→высший → развернуть, затем базовый.
        index = merge_chunk_indexes(list(reversed(fork_indexes)) + [index])
        log('Поверх сборки лягут дополнительные исправления (из репозитория исправлений).')

    # 2) Одна сверка хешей на диске + сбор недостающего/изменённого.
    log('Смотрю, что уже стоит в игре (сверяю файлы, ничего не качаю)…')

    need = {}           # chunk -> {sha: [(relpath, kind), ...]}
    per_mod = {}        # mod_key -> [сборка, файлов всего, файлов к скачиванию]
    missing_rps = []
    installed = {}
    for info in eff.values():
        _check_cancel(should_cancel)
        sh, kind, relpath = info['sha'], info['kind'], info['relpath']
        # счёт по модам — единицы, понятные читателю лога (см. ModProgress)
        mk = mod_of(relpath)
        row = per_mod.setdefault(mk, [info.get('camp'), 0, 0]) if mk else None
        if row:
            row[1] += 1
        # сверяем по фактическому пути победителя (relpath)
        wr, real_rel = install_route(relpath)
        tgt = (mods_dir if wr == 'mods' else mods_dir.parent) / real_rel
        if tgt.is_file() and file_sha256(tgt) == sh:
            installed[relpath] = sh
            stats['skipped'] += 1
            continue
        b = index['blobs'].get(sh)
        if not b:
            stats['missing'] += 1
            missing_rps.append(relpath)
            continue
        if row:
            row[2] += 1
        need.setdefault(b['chunk'], {}).setdefault(sh, []).append((relpath, kind))

    if stats['skipped']:
        log(f'Уже стоит и совпадает: {stats["skipped"]} файлов — их качать не нужно.')
    stats['chunks'] = list(need.keys())
    for shamap in need.values():
        for targets in shamap.values():
            for _relpath, kind in targets:
                stats[f'{kind}_files'] += 1
    dl = stats['code_files'] + stats['asset_files']
    log(f'Нужно скачать файлов: {dl}'
        + (f' (скрипты и настройки — {stats["code_files"]}, '
           f'графика и звук — {stats["asset_files"]})' if dl else '')
        + (f'; НЕ найдено на сервере: {stats["missing"]}' if stats['missing'] else ''))
    if need:
        vlog(f'На сервере эти файлы лежат в {len(need)} архивах-частях.')
    if conflicts:
        vlog(f'Один и тот же файл предлагали разные паки {conflicts} раз — оставил файл '
             f'того пака, который в сборке идёт позже (он главнее).')
    if dry_run:
        return stats
    prog = ModProgress(log, vlog, key=mod_of)
    prog.plan({mk: (camp, tot, nd) for mk, (camp, tot, nd) in per_mod.items()
               if mk and mk != BASE_MOD})
    base_row = per_mod.get(BASE_MOD)
    if base_row and base_row[2]:
        log(f'Базовые файлы игры (движок): к скачиванию {base_row[2]} файлов.')

    def resolve(chunk, cpath, sc, bcb, pcb=None):
        meta = index['chunks'].get(chunk, {})
        url = meta.get('url')
        if url:                                  # HF public / любой прямой URL
            ctoken = token if meta.get('store') == 'github' else None
            download_url(url, ctoken, cpath, pcb, sc, bcb)
        else:                                    # back-compat: GitHub release по тегу
            tag = meta.get('release_tag')
            crel = release_by_tag(repo, tag, token)
            casset = next((a for a in crel.get('assets', []) if a['name'] == chunk), None)
            if not casset:
                raise RuntimeError(f'часть {chunk}: нет ссылки/релиза')
            download_asset(casset, token, cpath, pcb, sc, bcb)

    def written(rp):
        installed[rp] = eff[_route_key(rp)]['sha']
        prog.file_written(rp)

    complete_roots = set()
    try:
        _parallel_fetch_extract(need, mods_dir, tmp, resolve, log,
                                should_cancel=should_cancel, part_cb=part_cb, byte_cb=byte_cb,
                                sha_sink=sha_sink, chunk_cb=chunk_cb, written_cb=written)
        if not stats['missing'] and len(raw) == len(units):
            complete_roots = _mod_roots(rp for u, cm, am in raw
                                        if not is_fix_tier(u.get('tier')) and not u.get('fix_parent')
                                        for manifest in (cm, am) for rp in manifest)
            complete_roots.intersection_update(_mod_roots(installed))
    finally:
        # Even cancellation may leave a subset of files successfully installed.
        _refresh_mod_snapshots(mods_dir, installed, mod_of, snap_dir, complete_roots)
    prog.finish()
    # прунинг сирот слитого набора (п.10): файлы прошлого снимка набора, которых нет в
    # новом eff, — только модовые и только если disk-sha == снимку (правки игрока целы).
    # Псевдо-дескриптор из eff переиспользует prune_orphans_by_snapshot/снимок набора.
    if prune_snap_id is not None:
        pseudo = {'id': prune_snap_id, 'version': None, 'files': {'code': {}, 'assets': {}}}
        for info in eff.values():
            sub = 'code' if info['kind'] == 'code' else 'assets'
            pseudo['files'][sub][info['relpath']] = {'sha256': info['sha']}
        old = load_install_snapshot(mods_dir, prune_snap_id, snap_dir) or {}
        if skip:
            # мод, убранный из сборки, выпал из eff — для прунинга он «сирота» и его файлы
            # были бы стёрты с диска. Возвращаем их из прошлого снимка: «убрать из профиля»
            # значит «не ставить», а не «удалить установленное».
            for rp, sha in (old.get('files') or {}).items():
                if mod_of(rp) in skip:
                    pseudo['files']['code'].setdefault(rp, {'sha256': sha})
        overrides = None
        if missing_rps:
            old_by_place = {}
            for orp, osha in (old.get('files') or {}).items():
                rk = _route_key(orp)
                if rk is not None:
                    old_by_place.setdefault(rk, osha)
            overrides = {rp: old_by_place.get(_route_key(rp)) for rp in missing_rps}
        prune_orphans_by_snapshot(mods_dir, pseudo, snap_dir, log)
        save_snapshot_from_desc(mods_dir, pseudo, snap_dir, overrides=overrides)
    log(f'Готово: скачано файлов — {dl}.' if dl
        else 'Готово: всё уже стояло как надо, качать ничего не пришлось.')
    vlog(f'Папка модов: {mods_dir}')
    return stats


def unit_remote_updated(repo, camp, token):
    """Дата последнего коммита репо (отражает обновление кода/ассетов/индекса).
    Код больше не в релизах — staleness считаем по последнему коммиту ветки."""
    try:
        commits = gh_json(f'{API}/repos/{repo}/commits', token, {'per_page': 1})
        if commits:
            return commits[0]['commit']['committer']['date']
    except requests.HTTPError:
        pass
    return None


# ---------------------------------------------------------------------------
# Фаза 1: моды-дескрипторы (мод = самоописываемый пакет по URL).
# Дескриптор: {id, source, version, name, depends[], conflicts[], chunk_index_url,
#              files:{code:{relpath:{sha256,size}}, assets:{...}}}.
# Каталог descriptors/catalog.json группирует id -> {variants:[...], default_source}.
# Источник дескриптора может быть: http(s)-URL (форк где угодно), путь в репо
# (descriptors/<camp>/<unit>/<id>.json), или локальный файл.
# ---------------------------------------------------------------------------

def _fetch_json(ref, repo=None, token=None):
    """JSON из http(s)-URL / локального файла / пути в репозитории. По http(s) токен
    уходит, только если это адрес GitHub (_token_for)."""
    if ref.startswith('http://') or ref.startswith('https://'):
        r = requests.get(ref, headers=_url_headers(ref, token), timeout=30)
        r.raise_for_status()
        return r.json()
    p = Path(ref)
    if p.exists():
        return json.loads(p.read_text(encoding='utf-8'))
    if repo:
        return json.loads(repo_file_bytes(repo, ref, token))
    raise FileNotFoundError(ref)


class ModCatalog(dict):
    """Keep direct author downloads out of normal variant and update resolution."""

    def __init__(self, data):
        super().__init__(data.get('mods', {}))
        self.author_packs = data.get('author_packs') or {}


def load_catalog(ref='descriptors/catalog.json', repo=None, token=None):
    """Каталог модов: {mod_id: {name, author, default_source, versions_differ, variants}}."""
    return ModCatalog(_fetch_json(ref, repo, token))


def load_descriptor(ref, repo=None, token=None):
    """Дескриптор одного мода-варианта."""
    return _fetch_json(ref, repo, token)


def _variant_path(catalog, mod_id, source=None):
    """Путь дескриптора для mod_id (конкретный source или дефолтный)."""
    ent = catalog.get(mod_id)
    if not ent:
        return None
    vs = ent['variants']
    if source:
        for v in vs:
            if v['source'] == source:
                return v['path']
    default = ent.get('default_source')
    for v in vs:
        if v['source'] == default:
            return v['path']
    return vs[0]['path'] if vs else None


def descriptor_for(sel, catalog=None, repo=None, token=None):
    """Загрузить ОДИН дескриптор по выбору: {'url':..} (форк) | {'id':..,'source':..}.
    Для id нужен catalog (берётся вариант source или дефолтный). -> descriptor | None."""
    if sel.get('url'):
        return load_descriptor(sel['url'], repo, token)
    path = _variant_path(catalog or {}, sel.get('id'), sel.get('source'))
    if not path:
        return None
    return load_descriptor(path, repo, token)


# ---------------------------------------------------------------------------
# Наложение форков (дополнительных репозиториев) на основной.
# Мод существует, только если он есть в ОСНОВНОМ каталоге (форк не добавляет новые
# моды). Разрешение источника файлов — ПОФАЙЛОВОЕ: набор путей объединяется в
# рамках мода, и для каждого пути выигрывает самый приоритетный репозиторий, где
# этот путь присутствует (форки бьют основной). Каждый файл скачивается из HF
# того репозитория, чей дескриптор «выиграл» (через объединённый chunk-index).
# ---------------------------------------------------------------------------

def _fileset_version(files):
    """Версия мода = хэш слитого набора path->sha256 (рецепт как у агрегатора)."""
    flat = {}
    for kind in ('code', 'assets'):
        for rp, meta in (files.get(kind) or {}).items():
            flat[rp] = meta.get('sha256')
    payload = json.dumps(sorted(flat.items()), ensure_ascii=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]


def merge_descriptors(descs, log=print):
    """Слить дескрипторы ОДНОГО мода из нескольких репо в эффективный (наложение).
    descs — в порядке приоритета, ВЫСШИЙ первым: [форк_верх, ..., форк_низ, основной].
    Идентичность/метаданные (id/source/name/depends/conflicts) берутся из ОСНОВНОГО
    (последнего) — он задаёт «что это за мод». Файлы объединяются в рамках мода:
    для каждого пути выигрывает первый (приоритетный) дескриптор, где путь есть;
    version пересчитывается по слитому набору. Исходники не мутируются.
    [] -> None; один дескриптор -> он же без изменений."""
    descs = [d for d in descs if d]
    if not descs:
        return None
    if len(descs) == 1:
        return descs[0]
    merged = dict(descs[-1])                      # основной — носитель идентичности
    upstream = {}
    for track in ('code', 'assets'):
        for raw, meta in (descs[-1].get('files', {}).get(track) or {}).items():
            rk = _route_key(raw)
            if rk is None:
                continue
            cur = upstream.get(rk)
            if cur is None or (copy_rank(raw, (meta or {}).get('mtime'))
                               > copy_rank(cur[1], (cur[2] or {}).get('mtime'))):
                upstream[rk] = (track, raw, meta)
    files = {'code': {}, 'assets': {}}
    placed = {}                                   # _route_key -> [(kind, raw)]
    for kind in ('code', 'assets'):
        for rp, meta in (descs[-1].get('files', {}).get(kind) or {}).items():
            files[kind][rp] = meta
            rk = _route_key(rp)
            if rk is not None:
                placed.setdefault(rk, []).append((kind, rp))
    for d in reversed(descs[:-1]):                # низший приоритет форка первым → высший перезапишет
        for kind in ('code', 'assets'):
            for rp, meta in (d.get('files', {}).get(kind) or {}).items():
                rk = _route_key(rp)
                if rk is None:
                    continue
                if 'base_sha256' in meta:
                    hit_up = upstream.get(rk)
                    if not hit_up:
                        overlay_matches(meta, None, rp, log)
                        continue
                    track, raw, base = hit_up
                    if overlay_matches(meta, base, rp, log):
                        for ekind, eraw in placed.get(rk, ()):
                            files[ekind].pop(eraw, None)
                        files[track][raw] = meta
                        placed[rk] = [(track, raw)]
                else:
                    existing = placed.get(rk)
                    if existing:
                        track, raw = existing[0]
                        for ekind, eraw in existing:
                            files[ekind].pop(eraw, None)
                        files[track][raw] = meta
                        placed[rk] = [(track, raw)]
                    else:
                        files[kind][rp] = meta
                        placed[rk] = [(kind, rp)]
    merged['files'] = files
    merged['version'] = _fileset_version(files)
    merged['overlaid'] = True
    return merged


def merge_chunk_indexes(indexes):
    """Объединить несколько asset_index (по одному на репо) в один.
    indexes — в порядке приоритета, ВЫСШИЙ первым. Блобы адресуются по sha256
    (контент идентичен при равном sha), поэтому при коллизии достаточно взять
    первый. Имена частей у разных репо могут совпадать при разном url — поэтому
    ключ части в объединённом индексе неймспейсится номером источника.
    -> {'blobs': {sha:{chunk}}, 'chunks': {chunk:{url,store}}}."""
    indexes = [i for i in indexes if i]
    if not indexes:
        return {'blobs': {}, 'chunks': {}}
    if len(indexes) == 1:
        return indexes[0]
    blobs, chunks = {}, {}
    for n, idx in enumerate(indexes):            # высший приоритет первым
        for sh, b in (idx.get('blobs') or {}).items():
            if sh in blobs:
                continue                          # приоритетный источник уже дал этот блоб
            cname = b.get('chunk')
            key = f'{n}:{cname}'                  # неймспейс по источнику — без коллизий имён
            blobs[sh] = {'chunk': key}
            cm = (idx.get('chunks') or {}).get(cname)
            if cm is not None:
                chunks[key] = cm
    return {'blobs': blobs, 'chunks': chunks}


def _mod_roots(relpaths):
    """Корни модов пака = папки, содержащие ModuleInfo.txt (по нормализованным путям в нижнем регистре)."""
    roots = set()
    for rp in relpaths:
        where, rel = install_route(rp)
        if where == 'mods' and rel:
            parts = rel.replace('\\', '/').split('/')
            if parts[-1].lower() == 'moduleinfo.txt' and len(parts) > 1:
                roots.add('/'.join(parts[:-1]).lower())
        parts = rp.replace('\\', '/').split('/')
        if parts[-1].lower() == 'moduleinfo.txt' and len(parts) > 1:
            roots.add('/'.join(parts[:-1]).lower())
    return roots


def overlay_matches(meta, base, path, log):
    """A guarded replacement can only replace its exact upstream version."""
    if 'base_sha256' not in meta:
        return True
    expected = meta['base_sha256']
    actual = (base or {}).get('sha256')
    if (isinstance(expected, str) and re.fullmatch('[0-9a-fA-F]{64}', expected)
            and expected.lower() == str(actual).lower()):
        return True
    log(f'⚠ Исправление пропущено: {path}. SHA-256 в паке {actual or "не найден"}, '
        f'ожидался {expected}. Сохранена версия пака.')
    return False


def overlay_manifest(main_map, fork_files):
    """Наложить файлы форков на манифест пака (для bulk-установки лагеря/пака).
    main_map / fork_files: {relpath: (sha256, kind)}. fork_files уже слиты по
    приоритету (высший выиграл). Правило:
      * путь есть в основном (по каноническому маршруту на диске) -> ПЕРЕОПРЕДЕЛИТЬ
        файлом форка с сохранением ключа основного файла;
      * пути нет, но он внутри мода, ПРИСУТСТВУЮЩЕГО в этом паке (под папкой с
        ModuleInfo.txt, без учёта регистра) -> ДОБАВИТЬ (объединение в рамках мода);
      * иначе (мод не из этого пака) -> игнорировать (форк не добавляет новые моды).
    Возвращает эффективный {relpath: (sha256, kind)}."""
    eff = dict(main_map)
    roots = _mod_roots(main_map)
    main_by_rkey = {}
    for mrp in main_map:
        rk = _route_key(mrp)
        if rk is not None:
            main_by_rkey.setdefault(rk, []).append(mrp)
    added_by_rkey = {}
    for rp, val in fork_files.items():
        rk = _route_key(rp)
        if rk is None:
            continue
        if rk in main_by_rkey:
            keep = main_by_rkey[rk][0]
            for extra in main_by_rkey[rk][1:]:
                eff.pop(extra, None)
            eff[keep] = val                      # переопределение с сохранением ключа основного
        elif rk in added_by_rkey:
            eff[added_by_rkey[rk]] = val
        else:
            nrp_low = rp.replace('\\', '/').lower()
            rel_low = rk[1] if rk[0] == 'mods' else ''
            if any((rel_low and rel_low.startswith(r + '/')) or nrp_low.startswith(r + '/')
                   for r in roots):
                eff[rp] = val                    # добавление к моду этого пака
                added_by_rkey[rk] = rp
    return eff


def copy_rank(relpath, mtime):
    """Какая копия файла ложится в игру, когда в ОДНОМ паке две записи описи уходят в одно
    место на диске (прямая ветка `Mods/X/…` и вложенная обёртка `…_unpacked/Mods/X/…`):
    больше — лучше. Новее dev-дата → меньше вложенность → путь. Это правило `_dedup_key`
    агрегатора, по нему он собирает дескриптор мода, — поэтому установка сборки, установка
    по одному моду и проверка обновлений берут одну и ту же копию. До 13.10.2026 сборка
    брала копию, стоящую в описи позже, и Mod_ExpTCPlus, NoSou_PBase, NoSou_PBRebalance
    ставились старыми (сверка sr-lab 12–13.10.2026)."""
    depth = len([p for p in relpath.replace('\\', '/').split('/') if p])
    return (mtime if mtime is not None else float('-inf'), -depth, relpath)


def is_fix_tier(tier):
    """Пак исправлений. Агрегатор пишет tier='fix', старые данные — 'fixes'."""
    return tier in ('fix', 'fixes')


def best_copies(files, forked=()):
    """{relpath: meta} → по одной записи на место на диске: лучшая по copy_rank, файл
    форка (relpath из forked) — всегда он. Записи вне Mods и корня игры отбрасываются."""
    best = {}           # (where, rel_lower) -> (relpath, ранг)
    for rp, meta in files.items():
        where, rel = install_route(rp)
        if where is None:
            continue
        key = (where, rel.replace('\\', '/').lower())
        rank = copy_rank(rp, float('inf') if rp in forked else (meta or {}).get('mtime'))
        cur = best.get(key)
        if cur is None or rank > cur[1]:
            best[key] = (rp, rank)
    return {rp: files[rp] for rp, _rank in best.values()}


def fix_overrides(fix_parent, fix_mtime, owner, owner_mtime):
    """Ложится ли файл пака исправлений поверх файла, который уже занял это место.

    fix_parent и owner — источники 'сборка/пак'. Файл своего родителя (fix_parent)
    исправление перекрывает всегда: пак для него и собран. Файл ДРУГОГО пака (пак
    исправлений чинит по пути и моды чужих паков) — только если исправление не старше:
    старый пак поверх более нового файла мода откатил бы правки автора (denmods_fix 2023
    поверх ModuleInfo.txt 2025 у EvoFreeInflation и EvoNoInflation). Нет даты у одной из
    сторон — перекрывает, как раньше."""
    if owner is None or owner == fix_parent:
        return True
    if fix_mtime is None or owner_mtime is None:
        return True
    return fix_mtime >= owner_mtime


def published_meta(code_man, asset_man, fork_files=None):
    """{install_rel: (sha256, mtime)} файлов пака, которые ложатся в Mods. Форки
    накладываются (overlay_manifest), у файла форка даты нет (None), и из двух копий
    одного места на диске он выигрывает всегда; прочие копии — по copy_rank."""
    main_map, mtimes = {}, {}
    for kind, man in (('code', code_man or {}), ('asset', asset_man or {})):
        for rp, meta in man.items():
            main_map[rp] = (meta['sha256'], kind)
            mtimes[rp] = meta.get('mtime')
    eff = overlay_manifest(main_map, fork_files) if fork_files else main_map
    forked = set(fork_files or ())
    forked_rkeys = {rk for rk in (_route_key(frp) for frp in forked) if rk is not None}
    best = {}           # install_rel.lower() -> (install_rel, sha, mtime, ранг копии)
    for rp, (sha, _kind) in eff.items():
        where, rel = install_route(rp)
        if where != 'mods':
            continue
        rel = rel.replace('\\', '/')
        rk = (where, rel.lower())
        fork = (rp in forked) or (rk in forked_rkeys)
        mtime = None if fork else mtimes.get(rp)
        rank = copy_rank(rp, float('inf') if fork else mtime)
        cur = best.get(rel.lower())
        if cur is None or rank > cur[3]:
            best[rel.lower()] = (rel, sha, mtime, rank)
    return {rel: (sha, mtime) for rel, sha, mtime, _rank in best.values()}


def published_files(code_man, asset_man, fork_files=None):
    """Карта опубликованных файлов пака {install_rel: sha256} (только то, что ложится
    в Mods) — для пофайловой сверки обновлений с диском. Форки накладываются
    (overlay_manifest). install_rel — путь относительно Mods (как ключи дискового
    индекса), root/игровые файлы пропускаются (их нет в индексе модов). Две копии
    одного места на диске — как при установке сборки (copy_rank)."""
    return {rel: sha for rel, (sha, _mt)
            in published_meta(code_man, asset_man, fork_files).items()}


def overlay_fix_layers(desc, layers, owners=None):
    """Наложить паки исправлений сборки на дескриптор мода — так же, как они ложатся при
    установке сборки целиком.

    Агрегатор сворачивает в дескриптор только паки исправлений родителя мода (fix_parent),
    а пак исправлений чинит по пути и моды других паков сборки (redux_fixes —
    AskForWarriorsOnPlanets из community_mods; reflection_fixes — RefGeorgia, у которой
    в сборке есть копия поновее в community_mods). Сборка такие файлы ставит, установка по
    одному моду — нет, и проверка обновлений после установки сборки звала «обновить» назад,
    к файлам без исправлений (сверка sr-lab 12–13.10.2026).

    layers: [(источник пака исправлений, его fix_parent 'сборка/пак', {relpath: meta}), …]
    в порядке установки сборки (ранг, load_order); meta — как в описи (sha256, size, mtime,
    kind 'code'|'assets'). owners: {relpath дескриптора: источник} — чей файл сейчас в
    дескрипторе (по умолчанию desc['source']). Файл с тем же местом на диске заменяется
    под прежним relpath (как делает свёртка агрегатора), новый — добавляется. Если в
    слитом дескрипторе одно место занимают несколько relpath (копии мода из разных паков),
    исправление получают все — иначе на диск могла бы лечь любая из них. Возвращает
    (новый дескриптор или прежний, если ничего не изменилось; {relpath: источник})."""
    if not desc:
        return desc, dict(owners or {})
    files = {k: dict(desc.get('files', {}).get(k) or {}) for k in ('code', 'assets')}
    src = desc.get('source')
    owners = dict(owners or {})
    place = {}                                  # место на диске (lower) -> [(kind, relpath)]
    for kind in ('code', 'assets'):
        for rp in list(files[kind]):
            where, rel = install_route(rp)
            if where is None or rel is None:
                continue
            place.setdefault(rel.replace('\\', '/').lower(), []).append((kind, rp))
            owners.setdefault(rp, src)
    changed = 0
    for fsrc, parent, fmap in layers:
        for rp, meta in fmap.items():
            where, rel = install_route(rp)
            if where is None or rel is None:
                continue
            low = rel.replace('\\', '/').lower()
            nm = {'sha256': meta['sha256'], 'size': meta.get('size')}
            if meta.get('mtime') is not None:
                nm['mtime'] = meta['mtime']
            cur = place.get(low)
            if not cur:
                kind = 'assets' if meta.get('kind') in ('asset', 'assets') else 'code'
                files[kind][rp] = nm
                place[low] = [(kind, rp)]
                owners[rp] = fsrc
                changed += 1
                continue
            # копию своего родителя перекрываем всегда; иначе исправление не старше
            # самой новой из лежащих на этом месте копий
            own = any(owners.get(crp) == parent for _k, crp in cur)
            dates = [files[k][crp].get('mtime') for k, crp in cur]
            newest = max((d for d in dates if d is not None), default=None)
            if not own and not fix_overrides(parent, meta.get('mtime'), owners.get(cur[0][1]),
                                             newest):
                continue
            for kind, crp in cur:
                owners[crp] = fsrc
                if files[kind][crp].get('sha256') != meta['sha256']:
                    files[kind][crp] = nm
                    changed += 1
    if not changed:
        return desc, owners
    out = dict(desc)
    out['files'] = files
    out['version'] = _fileset_version(files)
    return out, owners


def plan_actionable_sha(theirs, base, disk, force_rels=None, full_theirs=None,
                        allow_deletions=True):
    """Сколько файлов реально требуют обновления — та же классификация, что в
    plan_update_merge, но ТОЛЬКО по sha (без скачивания), для детекта обновлений.
    theirs/base/disk: {install_rel: sha}. Считаются add/update/удаление/конфликт;
    player_only (мод не менял, правил игрок) и unchanged — НЕ считаются. Без снимка
    (base пуст) ЛЮБОЕ отличие = обновление. full_theirs — полный состав новой версии
    до фильтрации по доступным блобам (чтобы временно недоступный блоб не считался
    удалением файла автором).

    Раньше тут была «косметика» (Lang.dat/CacheData.dat/Main.dat←.txt подавлялись без
    снимка) на посылке, будто игра пересобирает .dat из .txt и байтовый дрейф не в счёт.
    Посылка ложная: игра файлы модов НЕ меняет, поэтому любое расхождение файла — это
    реальная разница версий, которую надо доставить (иначе фиксы, меняющие только .dat,
    напр. EvoTranc/NotSoMinimap, молча не доходили). Подавление убрано.
    force_rels — оставлен для совместимости сигнатуры (вызовы передают его); больше не
    влияет, т.к. отличие засчитывается всегда."""
    n = 0
    force_rels = force_rels or set()
    base_ci = {k.replace('\\', '/').lower(): v for k, v in (base or {}).items()}
    disk_ci = {k.replace('\\', '/').lower(): v for k, v in (disk or {}).items()}
    full_src = theirs if full_theirs is None else full_theirs
    theirs_ci = {k.replace('\\', '/').lower() for k in (full_src or {})}
    for rel, tsha in (theirs or {}).items():
        rk = rel.replace('\\', '/').lower()
        bsha = base_ci.get(rk)
        msha = disk_ci.get(rk)
        if msha is None:
            n += 1                       # add: файла новой версии нет на диске
        elif msha == tsha:
            pass                         # unchanged
        elif bsha is None:
            n += 1                       # нет снимка → любое отличие = обновление
        elif msha == bsha:
            n += 1                       # update: мод изменил, игрок не трогал
        elif tsha == bsha:
            pass                         # player_only: мод не менял → не обновление
        else:
            n += 1                       # both changed → конфликт
    # Удаления: файл был в снимке, всё ещё лежит на диске, но отсутствует в новой версии
    # (deleted_clean или conflict_deleted — оба требуют действия). При неполных описях
    # (allow_deletions=False) удаления из отсутствия данных НЕ выводим.
    if allow_deletions:
        for rk in base_ci:
            if rk not in theirs_ci and disk_ci.get(rk) is not None:
                n += 1
    return n


def pick_disk_variant(catalog, mod_id, mods_dir, repo=None, token=None, prefer_camp=None,
                      log=print, should_cancel=None):
    """Подобрать вариант мода из каталога, лучше всего совпадающий с тем, что лежит
    на диске (для дисковых модов без снимка). Совпадение = сколько файлов варианта
    физически есть в Mods (cover), затем сколько с тем же sha (match). prefer_camp —
    предпочесть варианты этого лагеря при равенстве. -> (descriptor, info) | (None, None).
    info['reason'] при неудаче: 'not_in_catalog' | 'load_failed'."""
    catalog = catalog or {}
    ent = catalog.get(mod_id)
    # варианты mod_id + его Pol/Shu-сиблингов (mod_id@<Name>): одна дисковая папка
    # (ShusRangers/X) может нести genuine X ИЛИ X@PolX (redux_base кладёт Pol-контент
    # под тем же путём). Кандидаты ОБЯЗАНЫ включать сиблингов — иначе на redux-сборке
    # выбирается чужой genuine-вариант и затирает Pol-папку (вечная «нужда в обновлении»).
    variants = list(ent['variants']) if ent else []
    for k, e in catalog.items():
        if k != mod_id and k.startswith(mod_id + '@'):
            variants.extend(e.get('variants', []))
    if not variants:                             # fallback: матч по короткому имени
        leaf = mod_id.split('/')[-1]
        cands = [k for k in catalog if k.split('/')[-1] == leaf]
        if not cands:
            return None, {'reason': 'not_in_catalog'}
        variants = list(catalog[cands[0]]['variants'])   # неоднозначно — берём первый
    mods_dir = Path(mods_dir)
    best, best_desc, best_info = None, None, None
    load_errors = 0
    for v in variants:
        _check_cancel(should_cancel)
        try:
            desc = load_descriptor(v['path'], repo, token)
        except OperationCancelled:
            raise
        except Exception as e:
            load_errors += 1
            log(f'⚠ версия из пака {v["source"]}: не удалось загрузить описание ({e})')
            continue
        flat = desc_files_flat(desc)
        cover = match = 0
        for rp, meta in flat.items():
            fp = mods_dir / install_relpath(rp)
            if fp.exists() and fp.is_file():
                cover += 1
                if file_sha256(fp) == meta['sha256']:
                    match += 1
        same_camp = bool(prefer_camp and v['source'].startswith(prefer_camp))
        score = (cover, match, same_camp)
        if best is None or score > best:
            best = score
            best_desc = desc
            best_info = {'source': v['source'], 'cover': cover, 'match': match,
                         'total': len(flat), 'same_camp': same_camp, 'reason': 'ok'}
    if best_desc is None:
        return None, {'reason': 'load_failed' if load_errors else 'not_in_catalog'}
    return best_desc, best_info


def _build_leaf_index(catalog):
    """Индекс короткое-имя -> [полные id]. depends/conflicts в ModuleInfo ссылаются по
    короткому ИМЕНИ мода (поле Name), а id каталога = 'Категория/Имя'[@Вариант]. Поэтому
    индексируем по: листу id, имени варианта после '@' (Pol*/Shu*) и полю name записи/
    вариантов — иначе зависимость «PolMercs» (вариант ключа .../ShuMercs@PolMercs) не
    находится. Имя -> несколько id (разные лагеря); выбор лагеря — в _pick_id_variant."""
    idx = {}
    for mid, ent in catalog.items():
        keys = {mid.split('/')[-1].split('@', 1)[0]}     # лист базового id (без @)
        if '@' in mid:
            keys.add(mid.split('@', 1)[1])               # имя варианта после @
        if isinstance(ent, dict):
            if ent.get('name'):
                keys.add(ent['name'])
            for v in ent.get('variants', []):
                if v.get('name'):
                    keys.add(v['name'])
        for k in keys:
            lst = idx.setdefault(k, [])
            if mid not in lst:
                lst.append(mid)
    return idx


def _pick_id_variant(catalog, ids, prefer_camp=None):
    """Из кандидатов ids выбрать (id, source), предпочитая лагерь prefer_camp (чтобы
    зависимость наследовала метку требующего мода). Если в prefer_camp есть вариант —
    берём его; иначе первый id и его default_source."""
    if prefer_camp:
        for mid in ids:
            ent = catalog.get(mid) or {}
            for v in ent.get('variants', []):
                if (v.get('source') or '').split('/')[0] == prefer_camp:
                    return mid, v['source']
    mid = ids[0]
    ent = catalog.get(mid) or {}
    return mid, ent.get('default_source')


def _resolve_ref_ids(catalog, leaf_index, ref):
    """ref (полный id или короткое имя) -> список полных id из каталога."""
    if ref in catalog:
        return [ref]
    return list(leaf_index.get(ref, []))


def resolve_set(selections, catalog, repo=None, token=None):
    """Разрешить НАБОР модов: подтянуть зависимости (замыкание по depends через
    дефолтные варианты каталога) и найти конфликты (ТОЛЬКО показать — не снимаем).
    depends/conflicts в ModuleInfo ссылаются по короткому имени -> матчим через
    индекс лист-имя -> id.
    selections: список выбора, каждый — либо mod_id (str), либо dict
      {'id':..., 'source':...} (конкретный вариант), либо {'url':...} (форк по URL).
    Возвращает план: {'mods': {id: descriptor}, 'order': [...], 'requested': set,
      'added_deps': [...], 'missing_deps': [...], 'conflicts': [(a,b), ...]}."""
    leaf_index = _build_leaf_index(catalog)
    mods = {}            # id -> descriptor
    requested = set()
    added_deps = []
    missing_deps = []
    missing_requested = []
    queue = [(sel if isinstance(sel, dict) else {'id': sel}, False) for sel in selections]

    while queue:
        sel, is_dep = queue.pop(0)
        if sel.get('url'):
            desc = load_descriptor(sel['url'], repo, token)
        else:
            ref = sel['id']
            ids = _resolve_ref_ids(catalog, leaf_index, ref)
            if not ids:
                missing_deps.append(ref)
                if not is_dep:
                    missing_requested.append(ref)
                continue
            # зависимость наследует метку (лагерь) требующего мода: среди кандидатов
            # выбираем вариант того же лагеря, если он есть (#2.2)
            prefer = sel.get('_camp')
            mid0, src0 = _pick_id_variant(catalog, ids, prefer)
            if mid0 in mods:
                if not is_dep:
                    requested.add(mid0)
                continue
            src = sel.get('source') or src0
            desc = load_descriptor(_variant_path(catalog, mid0, src), repo, token)
            sel = {**sel, 'source': src}       # запомнить выбранный source для камп-наследования
        mid = desc['id']
        if not is_dep:
            requested.add(mid)
        if mid in mods:
            continue
        mods[mid] = desc
        if is_dep:
            added_deps.append(mid)
        cur_camp = (sel.get('source') or '').split('/')[0] or sel.get('_camp')
        for dep in desc.get('depends', []):
            queue.append(({'id': dep, '_camp': cur_camp}, True))

    # конфликты внутри набора, ИГНОРИРУЯ метку (#2.2): конфликт «ShuMercs» исключает
    # мод этой папки ЛЮБОЙ метки (ShuMercs, ShuMercs@PolMercs, …). Имя -> все
    # присутствующие id (по базовому имени и имени варианта после @).
    present_by_name = {}
    for mid in mods:
        base_leaf = mid.split('/')[-1].split('@', 1)[0]
        present_by_name.setdefault(base_leaf, set()).add(mid)
        if '@' in mid:
            present_by_name.setdefault(mid.split('@', 1)[1], set()).add(mid)
    conflicts = []
    seen_pairs = set()
    for mid, desc in mods.items():
        for c in desc.get('conflicts', []):
            others = set(present_by_name.get(c, set()))
            if c in mods:
                others.add(c)
            for other in others:
                if other and other != mid:
                    pair = tuple(sorted((mid, other)))
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        conflicts.append(pair)

    order = sorted(mods)
    return {'mods': mods, 'order': order, 'requested': requested,
            'added_deps': sorted(set(added_deps) - requested),
            'missing_deps': sorted(set(missing_deps)),
            'missing_requested': sorted(set(missing_requested)),
            'conflicts': conflicts}


def load_packs(ref='state/packs.json', repo=None, token=None, strict=False):
    """Загрузить packs.json (тиры юнитов: base/fix/mod/assets + fix_parent)."""
    try:
        data = _fetch_json(ref, repo, token)
        if strict and (not isinstance(data, dict) or not isinstance(data.get('packs'), dict)):
            raise RuntimeError(f'некорректный {ref}')
        return (data or {}).get('packs', {})
    except Exception:
        if strict:
            raise
        return {}


def unit_install_rank(pack, packs):
    """Base, mods/assets, fixes to mods, fixes to base, then optional game patches."""
    if pack.get('addon'):
        return 4
    tier = pack.get('tier')
    if tier == 'base':
        return 0
    if tier in ('fix', 'fixes'):
        parent = packs.get(f"{pack['camp']}/{pack.get('fix_parent', '')}")
        return 3 if parent and parent.get('tier') == 'base' else 2
    return 1


def unit_part(pack, packs):
    """The base includes its fixes; mods/assets include their fixes."""
    if pack.get('tier') == 'base':
        return 'base'
    if pack.get('tier') in ('fix', 'fixes'):
        parent = packs.get(f"{pack.get('camp')}/{pack.get('fix_parent', '')}")
        return 'base' if parent and parent.get('tier') == 'base' else 'mods'
    return 'mods'


def _camp_pack_items(camp, packs, part, include_shared=False):
    for key, pack in packs.items():
        if (pack.get('camp') == camp or include_shared and pack.get('camp') == 'shared') \
                and not pack.get('addon') \
                and (part in ('all', None) or unit_part(pack, packs) == part):
            yield key, pack


def camp_part_packs(camp, packs, part):
    """Packs installed by a camp record, in catalog order; addons require a separate record."""
    return [pack for _key, pack in _camp_pack_items(camp, packs, part)]


def camp_install_order(packs):
    """Camp -> pack keys, including shared packs but excluding optional addons.

    Higher rank/load_order overwrites earlier files. At a tie, shared packs follow
    the camp's own packs; catalog order breaks any remaining tie.
    """
    camps = dict.fromkeys(pack['camp'] for pack in packs.values() if pack['camp'] != 'shared')
    position = {key: number for number, key in enumerate(packs)}
    return {camp: [key for key, _pack in sorted(
                _camp_pack_items(camp, packs, 'all', include_shared=True),
                key=lambda item: (unit_install_rank(item[1], packs),
                                  item[1].get('load_order', 999),
                                  item[1].get('camp') == 'shared', position[item[0]]))]
            for camp in camps}


def camp_packs(packs):
    """{лагерь: [{'key':'camp/unit','unit':..,'name':..,'tier':..}]} для выпадающих списков.
    Сортировка по load_order.

    Лагерь 'shared' — НЕ отдельная база (люди путались, что ставить): его юниты
    подмешиваются в каждый реальный лагерь. Реальный key/camp ('shared/...')
    сохраняется, чтобы установка тянула манифесты из mods/shared/<unit>/; флаг
    'shared': True помечает такие записи для UI."""
    out = {}
    shared = []
    for key, p in packs.items():
        entry = {
            'key': key, 'camp': p['camp'], 'unit': p['name'], 'tier': p['tier'],
            'name': p.get('display_name', p['name']),
            'load_order': p.get('load_order', 999),
            'shared': p['camp'] == 'shared',
            # пак патчит файлы игры вне Mods (Rangers.exe/CFG/matrix) — пометка в UI
            'game_root': bool(p.get('touches_game_root')),
            # пак по выбору: в установку сборки не входит (см. Api._camp_part_packs)
            'addon': bool(p.get('addon')),
        }
        (shared if entry['shared'] else out.setdefault(p['camp'], [])).append(entry)
    for camp in out:
        out[camp].extend(shared)                 # shared доступен в каждой базе
        out[camp].sort(key=lambda x: (x['load_order'], x['unit']))
    return out


BASE_MARKERS = [
    # (базовый юнит, лагерь, маркеры — папки/моды уникальные для этой базы в Mods/)
    ('redux_base_installer', 'redux', ['Den', 'Solyanka', 'FairansVision', 'AnotherMods']),
    ('universe_community', 'universe',
     ['Tweaks/CheatsOff', 'Evolution/EvoFreeInflation', 'PlanetaryBattles/PBHelpFromAbove']),
    ('original_installer', 'original',
     ['Tweaks/SR2Balance', 'Revolution/RevBomber', 'Tweaks/UIRecolor_ShuKlissan']),
]


def detect_installed_base(mods_dir):
    """Определить установленную базу по уникальным маркерам в папке Mods.
    Возвращает {'base': юнит, 'camp': лагерь} или None. Порядок маркеров важен
    (redux самый отличимый — проверяется первым)."""
    import os
    root = Path(mods_dir)
    if not root.is_dir():
        return None
    for base, camp, markers in BASE_MARKERS:
        for mk in markers:
            if (root / mk.replace('/', os.sep)).exists():
                return {'base': base, 'camp': camp}
    return None


def read_module_info(modinfo_path):
    """ModuleInfo.txt -> dict 'Ключ'->'Значение' (cp1251 / UTF-16 BOM / UTF-8).
    Повторяющиеся ключи склеиваются переводом строки. {} при ошибке."""
    out = {}
    try:
        with open(modinfo_path, 'rb') as stream:
            b = stream.read()
        if b[:2] in (b'\xff\xfe', b'\xfe\xff'):
            txt = b.decode('utf-16', 'replace')
        else:
            try:
                txt = b.decode('utf-8-sig')
            except UnicodeDecodeError:
                txt = b.decode('cp1251', 'replace')
        for line in txt.splitlines():
            if '=' not in line:
                continue
            k, _, v = line.partition('=')
            k, v = k.strip(), v.strip()
            if k:
                out[k] = (out[k] + '\n' + v) if k in out else v
    except Exception:
        pass
    return out


def read_module_section(modinfo_path):
    """Поле Section из ModuleInfo.txt. '' если нет."""
    return read_module_info(modinfo_path).get('Section', '')


def _strip_color(s):
    """Убрать игровую разметку (<color=...>, <clr>/<clrEnd>) для показа ПЛОСКОГО текста."""
    s = re.sub(r'</?color[^>]*>', '', s or '')
    s = re.sub(r'<\s*/?\s*clr(?:End)?[^>]*>', '', s, flags=re.I)
    return s.strip()


def color_to_html(text):
    """Игровую разметку <clr>…<clrEnd> (и <color>…</color>) → безопасный HTML для
    окна информации: текст экранируется, цветные участки оборачиваются в <span
    class="sr-clr">, переводы строк → <br>. Одинокая строка-маркер вида
    «<clr><clrEnd>» после экранирования становится пустой и работает как пустой
    абзац-разделитель (а не показывается дословно)."""
    import html as _html
    if not text:
        return ''
    s = str(text)
    OPEN, CLOSE = '\x00O\x00', '\x00C\x00'
    s = re.sub(r'<\s*clrEnd\s*>', CLOSE, s, flags=re.I)
    s = re.sub(r'<\s*/\s*clr\s*>', CLOSE, s, flags=re.I)
    s = re.sub(r'<\s*clr(?:\s*=\s*[^>]*)?\s*>', OPEN, s, flags=re.I)
    s = re.sub(r'<\s*color\s*=\s*[^>]*>', OPEN, s, flags=re.I)
    s = re.sub(r'<\s*/\s*color\s*>', CLOSE, s, flags=re.I)
    s = _html.escape(s, quote=False)
    s = s.replace(OPEN, '<span class="sr-clr">').replace(CLOSE, '</span>')
    return s.replace('\n', '<br>')


def module_card(modinfo_path):
    """Карточка мода из ModuleInfo.txt для показа в лаунчере (как в самой игре):
    краткое/полное описание, авторы, требования, конфликты, раздел. Русские поля
    с фолбэком на английские; цветовая разметка <color> убирается. {} если файла нет."""
    mi = read_module_info(modinfo_path)
    if not mi:
        return {}

    def g(*keys):
        for k in keys:
            v = mi.get(k)
            if v:
                return _strip_color(v)
        return ''

    return {
        'name': g('Name'),
        'authors': g('Author', 'Autor'),
        'small': g('SmallDescription', 'SmallDescriptionEng'),
        'full': g('FullDescription', 'FullDescriptionEng'),
        # сырое полное описание с цветовой разметкой (для рендера в HTML, см. color_to_html)
        'full_raw': (mi.get('FullDescription') or mi.get('FullDescriptionEng') or ''),
        'requires': _split_modlist(mi.get('Dependence', '')),
        'conflicts': _split_modlist(mi.get('Conflict', '')),
        'section': g('Section', 'SectionEng'),
        'priority': g('Priority'),
    }


def _split_modlist(val):
    """Conflict/Dependence -> список имён модов (разделители , ; пробел)."""
    if not val:
        return []
    return [x for x in re.split(r'[,;\s]+', val.strip()) if x]


def check_disk_dependencies(mods_dir, progress_cb=None, should_cancel=None):
    """Проверить зависимости (поле Dependence в ModuleInfo) установленных модов.
    Возвращает список {'mod': id, 'name': имя, 'missing': [неуст. зависимости]} —
    только для модов, у которых есть НЕустановленные зависимости. Сопоставление по
    короткому имени (Dependence ссылается по имени мода, не по 'Кат/Имя')."""
    mods_dir = Path(mods_dir)
    mids = scan_installed_mods(mods_dir)
    present = set(mids) | {m.split('/')[-1] for m in mids}
    out = []
    n = max(1, len(mids))
    for i, mid in enumerate(mids):
        _check_cancel(should_cancel)
        mi = read_module_info(mods_dir / mid.replace('/', os.sep) / 'ModuleInfo.txt')
        deps = _split_modlist(mi.get('Dependence', ''))
        missing = [d for d in deps if d not in present and d.split('/')[-1] not in present]
        if missing:
            out.append({'mod': mid, 'name': mi.get('Name', '') or mid.split('/')[-1],
                        'missing': missing})
        if progress_cb:
            progress_cb(i + 1, n)
    return out


def _catalog_entry(catalog, mid):
    """Запись каталога по mid (точно или по короткому имени-листу). None если нет."""
    if mid in catalog:
        return catalog[mid]
    leaf = mid.split('/')[-1]
    return next((v for k, v in catalog.items() if k.split('/')[-1] == leaf), None)


def _name_token_fns(catalog, mods_dir, name_of=None):
    """Вернуть (name_fn, tokens_fn) для опознания мода. tokens(mid) = {имя папки,
    Name из ModuleInfo} — depends/conflicts ссылаются по Name (PolDomiks), а id/папка
    могут быть другими (ShuDomiks). name_of — внешний кэш-резолвер mid->Name (опц.)."""
    _ncache = {}

    def _name(m):
        if name_of:
            try:
                return name_of(m) or ''
            except Exception:
                return ''
        if m not in _ncache:
            p = Path(mods_dir) / m.replace('/', os.sep) / 'ModuleInfo.txt'
            nm = (module_card(p) or {}).get('name', '') if p.is_file() else ''
            if not nm:
                ent = _catalog_entry(catalog, m)
                nm = (ent.get('name') if ent else '') or ''
            _ncache[m] = _strip_color(nm) if nm else ''
        return _ncache[m]

    def _tokens(m):
        t = {m.split('/')[-1]}
        nm = _name(m)
        if nm:
            t.add(nm)
        return t

    return _name, _tokens


def _ref_in(ref, toks):
    """Ссылка depends/conflicts совпала с набором токенов (по полному или листу)."""
    return ref in toks or ref.split('/')[-1] in toks


def _mod_reqs(mid, catalog, mods_dir):
    """(depends, conflicts) короткими именами для мода mid. Источник: ModuleInfo
    с диска (если мод установлен), иначе вариант из каталога. depends/conflicts в
    игре указываются короткими именами мода — так и возвращаем."""
    p = Path(mods_dir) / mid.replace('/', os.sep) / 'ModuleInfo.txt'
    if p.is_file():
        c = module_card(p)
        return c.get('requires', []), c.get('conflicts', [])
    ent = _catalog_entry(catalog, mid)
    if ent:
        var = (ent.get('variants') or [{}])[0]
        return list(var.get('depends', [])), list(var.get('conflicts', []))
    return [], []


def plan_enable(mid, enabled, disk_mids, catalog, mods_dir, name_of=None):
    """Каскад при ВКЛЮЧЕНИИ мода mid в сборку — как запрос подтверждения в игре.
    enabled: текущий набор включённых mid; disk_mids: моды физически на диске;
    catalog: load_catalog() (может быть пустым — тогда каскад минимален);
    name_of: callable mid->Name (поле Name из ModuleInfo) с кэшем; если None —
    читаем ModuleInfo/каталог сами.
    Возвращает {'add': [...], 'disable': [...], 'missing': [...], 'block': bool}:
      add     — зависимости (Dependence), которые подключатся (замыкание);
      disable — уже включённые моды, конфликтующие с mid или его зависимостями;
      missing — обязательные зависимости, которых нет нигде (каталог/диск) → block.
    ВАЖНО: depends/conflicts в ModuleInfo ссылаются по ПОЛЮ Name (напр. PolDomiks),
    а не по имени папки (ShuDomiks) — Pol*/Shu*-моды этим и отличаются. Поэтому
    каждый мод опознаётся по НАБОРУ токенов {имя папки, Name из ModuleInfo}, и
    ссылка сопоставляется с любым из них (иначе зависимость ложно «отсутствует»).

    «Удовлетворена» зависимость, только если мод УЖЕ В СБОРКЕ (enabled) — мод на
    диске, но не в сборке, игре не активирован, поэтому его НАДО подключить (add).
    «Доступна» (можно подключить) = есть в каталоге ИЛИ на диске; нет нигде → block."""
    catalog = catalog or {}
    enabled = set(enabled)
    disk_mids = set(disk_mids)
    _name, _tokens = _name_token_fns(catalog, mods_dir, name_of)

    # токен (имя папки ИЛИ Name) -> mid; при коллизии короткого имени предпочитаем
    # уже установленный на диске мод (disk_mids), а затем каталог.
    token_to_mid = {}
    for m in sorted(disk_mids) + list(catalog.keys()):
        for t in _tokens(m):
            token_to_mid.setdefault(t, m)
    avail_tokens = set(token_to_mid)          # можно подключить (каталог ∪ диск)
    present_tokens = set()                     # уже удовлетворено = только в сборке
    for m in enabled:
        present_tokens |= _tokens(m)

    def _resolve(ref):
        if ref in disk_mids:
            return ref
        if '/' in ref and ref in catalog:
            return ref
        hit = token_to_mid.get(ref) or token_to_mid.get(ref.split('/')[-1])
        if hit:
            return hit
        if ref in catalog:
            return ref
        return None

    add, missing, seen, add_tokens = [], [], set(), set()
    queue = [mid]
    while queue:
        cur = queue.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        deps, _ = _mod_reqs(cur, catalog, mods_dir)
        for d in deps:
            if _ref_in(d, present_tokens) or _ref_in(d, add_tokens):
                continue                       # уже есть/уже добавили
            if not _ref_in(d, avail_tokens):
                if d not in missing:
                    missing.append(d)          # обязательной зависимости нет нигде
                continue
            did = _resolve(d)
            if did and did not in enabled:
                add.append(did)
                add_tokens |= _tokens(did)
                queue.append(did)

    # конфликты: какие из УЖЕ включённых нужно выключить из-за mid и его зависимостей
    newly = {mid} | set(add)
    new_tokens = set()
    for m in newly:
        new_tokens |= _tokens(m)
    disable = set()
    for e in enabled:
        if e == mid:
            continue
        etok = _tokens(e)
        _, ecf = _mod_reqs(e, catalog, mods_dir)
        # двунаправленно: новый конфликтует с включённым ИЛИ включённый с новым
        e_conf_new = any(_ref_in(c, new_tokens) for c in ecf)
        new_conf_e = False
        for m in newly:
            _, mcf = _mod_reqs(m, catalog, mods_dir)
            if any(_ref_in(c, etok) for c in mcf):
                new_conf_e = True
                break
        if e_conf_new or new_conf_e:
            disable.add(e)

    # транзитив: включённые моды, зависящие от выключаемых-по-конфликту, гаснут следом
    # (иначе остались бы в сборке с битой зависимостью). Тот же приём, что в plan_disable.
    changed = True
    while changed:
        changed = False
        dis_tokens = set()
        for r in disable:
            dis_tokens |= _tokens(r)
        for e in enabled:
            if e == mid or e in disable:
                continue
            deps_e, _ = _mod_reqs(e, catalog, mods_dir)
            if any(_ref_in(d, dis_tokens) for d in deps_e):
                disable.add(e)
                changed = True

    return {'add': sorted(set(add)), 'disable': sorted(disable),
            'missing': sorted(set(missing)), 'block': bool(missing)}


def plan_disable(mid, enabled, catalog, mods_dir, name_of=None):
    """Каскад при ВЫКЛЮЧЕНИИ мода mid из сборки: какие включённые моды зависят от
    него (Dependence) и должны отключиться следом — ТРАНЗИТИВНО (зависящие от
    зависящих). Возвращает {'disable': [...]} (без самого mid). Матч по токенам
    {имя папки, Name}. Работает и без каталога — deps берутся из ModuleInfo на диске."""
    catalog = catalog or {}
    enabled = set(enabled)
    _name, _tokens = _name_token_fns(catalog, mods_dir, name_of)
    edeps = {m: _mod_reqs(m, catalog, mods_dir)[0] for m in enabled}

    removed = {mid}
    changed = True
    while changed:
        changed = False
        rem_tokens = set()
        for r in removed:
            rem_tokens |= _tokens(r)
        for e in enabled:
            if e in removed:
                continue
            if any(_ref_in(d, rem_tokens) for d in edeps.get(e, [])):
                removed.add(e)
                changed = True
    removed.discard(mid)
    return {'disable': sorted(removed)}


def _installed_patch(files, mods_dir, enabled):
    """Require all outputs on disk. A downloaded descriptor proves nothing."""
    root = Path(mods_dir).resolve().parent
    enabled_ci = {m.replace('\\', '/').strip('/').casefold() for m in enabled}
    for item in files:
        rel = item['file']
        if '\\' in rel or ':' in rel or '..' in rel.split('/') or rel.startswith('/'):
            return False
        path = (root / rel).resolve()
        if root not in path.parents or not path.is_file():
            return False
        rel_ci = rel.casefold()
        if rel_ci.startswith('mods/') and not any(
                rel_ci.startswith('mods/' + m + '/') for m in enabled_ci):
            return False
        if file_sha256(path).lower() != str(item['sha256']).lower():
            return False
    return bool(files)


def registry_issues(registry, enabled, mods_dir, name_of=None, active_patches=(), catalog=None):
    """Evaluate optional compatibility rules against this profile and its game."""
    enabled = {mid.split('@')[0].replace('\\', '/') for mid in enabled}
    name, _ = _name_token_fns(catalog or {}, mods_dir, name_of)
    names = {mid: name(mid) or mid.split('/')[-1] for mid in enabled}
    def is_active(mod):
        hint = mod.get('path_hint', '').replace('\\', '/').casefold()
        return any(n == mod['name'] and (not hint or mid.casefold() == hint)
                   for mid, n in names.items())

    exe_hash = None
    issues = []
    for rule in registry.get('entries', []):
        kind = rule['kind']
        if kind not in ('mod_pair', 'mod_set', 'mod_exe'):
            continue
        if not all(map(is_active, rule['mods'])):
            continue
        patch = rule.get('unless_patch')
        if patch and (patch in active_patches or _installed_patch(
                registry.get('patch_files', {}).get(patch, []), mods_dir, enabled)):
            continue
        if kind == 'mod_exe':
            if exe_hash is None:
                try:
                    exe_hash = file_sha256(Path(mods_dir).parent / 'Rangers.exe')
                except OSError:
                    exe_hash = ''
            allowed_exe = {str(h).lower() for h in rule['allowed_exe_sha256']}
            if exe_hash and exe_hash.lower() in allowed_exe:
                continue
        prefix = 'Конфликт' if rule['severity'] == 'fatal' else 'Предупреждение'
        if kind == 'mod_exe' and not exe_hash:
            prefix += ' (не удалось прочитать Rangers.exe)'
        issues.append(dict(id=rule['id'], severity=rule['severity'], reason=rule['reason'],
                           level='warn', text=prefix + ': ' + rule['reason']))
    return issues


def check_enabled_compat(enabled, disk_mids, catalog, mods_dir, name_of=None):
    """Проверка НАБОРА «в сборке» (enabled) по ModuleInfo Dependence/Conflict, матч по
    токенам {имя папки, Name} (как plan_enable). Два направления:
      'dep_issues': [{'mod','name','dep','available'}] — у включённого мода есть
         зависимость, которой НЕТ в сборке. available=True — её можно подключить
         (есть в каталоге/на диске); False — отсутствует везде (тогда никак).
      'conflicts': [(mid_a, mid_b)] — два конфликтующих мода ОБА в сборке.
    Это статический отчёт по уже собранному набору (в отличие от plan_enable —
    каскада на ОДНО включение)."""
    catalog = catalog or {}
    enabled = set(enabled)
    disk_mids = set(disk_mids)
    _name, _tokens = _name_token_fns(catalog, mods_dir, name_of)

    present_tokens = set()                     # токены того, что в сборке
    tok_to_enabled = {}                        # токен -> set(включённых mid) (для пар)
    for m in enabled:
        for t in _tokens(m):
            present_tokens.add(t)
            tok_to_enabled.setdefault(t, set()).add(m)
    avail_tokens = set()                        # что вообще можно подключить
    for m in list(catalog.keys()) + list(disk_mids):
        avail_tokens |= _tokens(m)

    dep_issues, conflicts, seen = [], [], set()
    for m in sorted(enabled):
        deps, confs = _mod_reqs(m, catalog, mods_dir)
        for d in deps:
            if not _ref_in(d, present_tokens):
                dep_issues.append({'mod': m, 'name': _name(m) or m.split('/')[-1],
                                   'dep': d, 'available': _ref_in(d, avail_tokens)})
        for c in confs:
            others = set(tok_to_enabled.get(c) or ()) | set(tok_to_enabled.get(c.split('/')[-1]) or ())
            for other in sorted(others):
                if other != m:
                    pair = tuple(sorted((m, other)))
                    if pair not in seen:
                        seen.add(pair)
                        conflicts.append(pair)
    return {'dep_issues': dep_issues, 'conflicts': conflicts}


def scan_installed_mods(mods_dir):
    """Найти физически установленные моды в папке Mods игры — каталоги с ModuleInfo.txt.
    Возвращает список mod_id (путь после последнего 'Mods/' до папки мода, напр.
    'OtherMods/DrKlesMod'). Без сети — читает только файловую систему."""
    import os
    root = Path(mods_dir)
    if not root.is_dir():
        return []
    found = set()
    for dirpath, _dirs, files in os.walk(root):
        if any(f.lower() == 'moduleinfo.txt' for f in files):
            rel = os.path.relpath(dirpath, root).replace(os.sep, '/')
            if rel and rel != '.':
                found.add(rel)
    return sorted(found)


def read_modcfg(mods_dir):
    """Моды, ПОДКЛЮЧЁННЫЕ в игре — поле CurrentMod из Mods/ModCFG.txt.
    Возвращает список mod_id с '/' (как scan_installed_mods), порядок сохраняется.
    [] если файла нет. Без сети — только файловая система."""
    p = Path(mods_dir) / 'ModCFG.txt'
    if not p.is_file():
        return []
    raw = read_module_info(p).get('CurrentMod', '')
    out, seen = [], set()
    for part in raw.replace('\n', ',').split(','):
        mid = part.strip().replace('\\', '/').strip('/')
        if mid and mid not in seen:
            seen.add(mid)
            out.append(mid)
    return out


def write_modcfg(mods_dir, mod_ids):
    """Записать ПОДКЛЮЧЁННЫЕ моды в Mods/ModCFG.txt (CurrentMod=Кат\\Мод, ...).
    Прочие строки и кодировка существующего файла сохраняются; '/' -> '\\'.
    Возвращает Path к файлу."""
    p = Path(mods_dir) / 'ModCFG.txt'
    line = 'CurrentMod=' + ', '.join(m.replace('/', '\\') for m in mod_ids)
    enc, lines, replaced = 'utf-8', [], False
    if p.is_file():
        b = open(p, 'rb').read()
        if b[:2] in (b'\xff\xfe', b'\xfe\xff'):
            enc, txt = 'utf-16', b.decode('utf-16', 'replace')
        elif b[:3] == b'\xef\xbb\xbf':
            enc, txt = 'utf-8-sig', b.decode('utf-8-sig', 'replace')
        else:
            try:
                txt = b.decode('utf-8')
            except UnicodeDecodeError:
                enc, txt = 'cp1251', b.decode('cp1251', 'replace')
        for ln in txt.splitlines():
            if ln.split('=', 1)[0].strip().lower() == 'currentmod':
                if not replaced:
                    lines.append(line)
                    replaced = True
            else:
                lines.append(ln)
    if not replaced:
        lines.append(line)
    _atomic_write_text(p, '\r\n'.join(lines) + '\r\n', encoding=enc, newline='')
    return p


def mod_priority(mods_dir, mid):
    """Числовой Priority мода из ModuleInfo.txt (первое целое в значении). Мод без поля
    Priority или не найденный на диске → 0 (в игре это база по умолчанию — такие моды
    идут первой группой). Отрицательные значения допускаются."""
    mi = read_module_info(Path(mods_dir) / mid.replace('/', os.sep) / 'ModuleInfo.txt')
    m = re.match(r'-?\d+', (mi.get('Priority') or '').strip())
    return int(m.group()) if m else 0


def order_modcfg(mods_dir, mod_ids):
    """Упорядочить подключаемые моды так, как это делает сама игра, чтобы не всплывало
    предупреждение «моды подключены с нарушением порядка приоритета». Игра сортирует по
    полю Priority (ModuleInfo.txt) по возрастанию; при равном приоритете — по пути
    «Категория\\Мод» порядковым сравнением (заглавные раньше строчных, как в игре: напр.
    ExpBK раньше ExpBasesAutoUpgrade). Мод без Priority → 0 (первая группа по алфавиту).
    Сортировка стабильная. Возвращает НОВЫЙ список тех же id в игровом порядке."""
    return sorted(mod_ids, key=lambda m: (mod_priority(mods_dir, m), m.replace('/', '\\')))


def check_pack_compatibility(selected_units, packs, installed_base=None,
                             extra_playable=False, extra_base=False):
    """Структурная совместимость НАБОРА на уровне паков (Фаза 2). Только показывает.
    selected_units: список ключей 'camp/unit'. packs: из load_packs.
    installed_base: имя базового юнита текущей установки (для предупреждения о сейвах).
    extra_playable: в наборе есть моды ВНЕ паков (добавленные поштучно из каталога или
      по одному моду пака) — базовых файлов игры они не несут, значит база им тоже нужна.
    extra_base: базовые файлы игры в наборе уже есть иначе, чем целым base-паком
      (запись «вся сборка» или отдельный псевдо-мод '_base').
    Возвращает: bases (выбранные базы), fixes, fix_orphans [(fix, нужный_родитель)],
      base_conflict (>1 базы), missing_base, save_warning, mandatory (base/fix к обновлению)."""
    present_names = {packs[u]['name'] for u in selected_units if u in packs}
    bases, fixes, fix_orphans, mandatory = [], [], [], []
    has_playable = bool(extra_playable)   # есть ли в наборе моды/фиксы (им нужна база)
    for u in selected_units:
        p = packs.get(u)
        if not p:
            continue
        tier = p['tier']
        if tier == 'base':
            bases.append(u)
        elif tier == 'fix':
            fixes.append(u)
            has_playable = True
            parent = p.get('fix_parent')
            if parent and parent not in present_names:
                fix_orphans.append((u, parent))
        elif tier == 'mod':
            has_playable = True
        if p.get('update_required'):
            mandatory.append(u)

    base_names = [packs[b]['name'] for b in bases]
    save_warning = None
    if installed_base and base_names and installed_base not in base_names:
        save_warning = (f'Смена базового пака ({installed_base} → {base_names[0]}): '
                        f'сейвы текущей партии НЕСОВМЕСТИМЫ. Новую партию начать можно.')
    return {
        'bases': bases, 'fixes': fixes, 'fix_orphans': fix_orphans,
        'base_conflict': len(bases) > 1,
        # «нет базы» — только если её нет ни в наборе (базовым паком или иначе:
        # «вся сборка» / отдельные базовые файлы), ни уже установленной на диске
        'missing_base': (len(bases) == 0 and not extra_base
                         and not installed_base and has_playable),
        'installed_base': installed_base,
        'save_warning': save_warning,
        'mandatory': mandatory,
    }


def load_chunk_index(desc=None, url=None, repo=None, token=None):
    """Загрузить индекс чанков (blobs/chunks). Источник: chunk_index_url из дескриптора
    (HF public) с фолбэком на state/asset_index.json в репозитории."""
    src = url or (desc or {}).get('chunk_index_url')
    last_err = None
    if src:
        try:
            return _fetch_json(src, repo, token)
        except Exception as e:
            last_err = e
    if repo:
        return json.loads(repo_file_bytes(repo, 'state/asset_index.json', token))
    if last_err:
        raise last_err
    raise ValueError('load_chunk_index: не указан ни url/chunk_index_url, ни repo')


def install_descriptor(desc, mods_dir, index, token=None, progress_cb=None,
                       log=print, tmp_dir=None, dry_run=False, snap_dir=None,
                       should_cancel=None, part_cb=None, byte_cb=None, sha_sink=None,
                       chunk_cb=None, vlog=None):
    """Установить мод из дескриптора: блобы (code+assets) резолвятся по sha через index
    -> чанки -> извлечение -> запись в mods_dir/install_relpath(relpath)."""
    vlog = _vlogger(log, vlog)
    mods_dir = Path(mods_dir)
    tmp = Path(tmp_dir or mods_dir.parent)
    tmp.mkdir(parents=True, exist_ok=True)
    files = desc.get('files', {})
    stats = {'id': desc.get('id'), 'code_files': 0, 'asset_files': 0,
             'chunks': [], 'missing': 0, 'skipped': 0}
    need = {}    # chunk -> {sha256: [(relpath, kind)]}
    missing_rps = []
    for kind in ('code', 'assets'):
        for relpath, meta in files.get(kind, {}).items():
            _check_cancel(should_cancel)
            target = install_target(relpath, mods_dir)
            if target is None:
                continue
            sh = meta['sha256']
            # The disk index rounds mtime to seconds. Verify same-size edits too.
            if (target.is_file() and meta.get('size') in (None, target.stat().st_size)
                    and file_sha256(target) == sh):
                stats['skipped'] += 1
                continue
            b = index['blobs'].get(sh)
            if not b:
                stats['missing'] += 1
                missing_rps.append(relpath)
                continue
            need.setdefault(b['chunk'], {}).setdefault(sh, []).append((relpath, kind))
    stats['chunks'] = list(need.keys())
    for shamap in need.values():
        for targets in shamap.values():
            for _rel, kind in targets:
                stats[('code_files' if kind == 'code' else 'asset_files')] += 1
    dl = stats['code_files'] + stats['asset_files']
    log(f'{desc.get("id")}: нужно скачать файлов — {dl}'
        + (f' (скрипты и настройки — {stats["code_files"]}, '
           f'графика и звук — {stats["asset_files"]})' if dl else '')
        + (f'; НЕ найдено на сервере: {stats["missing"]}' if stats['missing'] else ''))
    vlog(f'{desc.get("id")}: версия {desc.get("version")}'
         + (f'; на сервере файлы лежат в {len(need)} архивах-частях.' if need else '.'))
    if dry_run:
        return stats
    def resolve(chunk, cpath, sc, bcb, pcb=None):
        meta = index['chunks'].get(chunk, {})
        ctoken = token if meta.get('store') == 'github' else None
        download_url(meta.get('url'), ctoken, cpath, pcb, sc, bcb)

    _parallel_fetch_extract(need, mods_dir, tmp, resolve, log,
                            should_cancel=should_cancel, part_cb=part_cb, byte_cb=byte_cb,
                            sha_sink=sha_sink, chunk_cb=chunk_cb)
    old_snap = load_install_snapshot(mods_dir, desc.get('id'), snap_dir) if missing_rps else None
    old_by_place = {}
    if old_snap:
        for orp, osha in (old_snap.get('files') or {}).items():
            old_by_place.setdefault(install_relpath(orp).replace('\\', '/').lower(), osha)
    # убрать файлы-сироты прошлого варианта/версии этого мода (по прошлому снимку),
    # ДО сохранения нового снимка — иначе на диске остаются лишние файлы (п.10)
    prune_orphans_by_snapshot(mods_dir, desc, snap_dir, log)
    # снимок установки -> база для будущего 3-way merge при обновлении (Фаза 4).
    # Файлы, чей блоб отсутствовал в индексе, не записываем как установленные новой версией.
    overrides = ({rp: old_by_place.get(install_relpath(rp).replace('\\', '/').lower())
                  for rp in missing_rps} if missing_rps else None)
    save_snapshot_from_desc(mods_dir, desc, snap_dir, overrides=overrides)
    log(f'✔ Мод установлен: {desc.get("id")}')
    return stats


def install_set(plan, mods_dir, index, token=None, log=print, tmp_dir=None, dry_run=False,
                should_cancel=None, part_cb=None, byte_cb=None, sha_sink=None, chunk_cb=None,
                vlog=None):
    """Установить весь разрешённый набор (resolve_set -> план). Ставит все mods плана."""
    results = {}
    total = len(plan['order'])
    for n, mid in enumerate(plan['order'], 1):
        _check_cancel(should_cancel)
        log(f'[{n}/{total}] Ставлю мод: {mid}')
        results[mid] = install_descriptor(plan['mods'][mid], mods_dir, index,
                                          token=token, log=log, tmp_dir=tmp_dir,
                                          dry_run=dry_run, should_cancel=should_cancel,
                                          part_cb=part_cb, byte_cb=byte_cb, sha_sink=sha_sink,
                                          chunk_cb=chunk_cb, vlog=vlog)
    return results


# ---------------------------------------------------------------------------
# Фаза 4: сохранение правок игрока при обновлении мода (3-way merge).
#
# База 3-way НЕ хранится байтами: снимок установки = манифест (relpath->sha256)
# + version. Содержимое base-файлов при необходимости переподтягивается по sha
# из тех же content-addressed чанков (как при установке).
#   base   = снимок прошлой установки (то, что лаунчер положил)
#   theirs = новая версия мода (манифест нового дескриптора)
#   mine   = то, что сейчас на диске (правки игрока)
# Текст мёржим diff3 (чистый Python, без git): непересекающиеся изменения
# сливаются авто; пересекающиеся -> конфликт (решает игрок). Бинарь не мёржим.
#
# Снимок лежит ВНЕ папки Mods (её могут очистить целиком) — в домашнем каталоге
# пользователя, с привязкой к конкретной инсталляции по пути Mods.
# После применения обновления снимок := манифест новой версии (то, что отгрузил
# мод) — он и есть общий предок для следующего 3-way; на диске при этом может
# остаться правка игрока (это `mine` в следующий раз). ВАЖНО: только для файлов,
# которые реально приняли новую версию. Там, где игрок оставил свой файл (решение
# 'mine'/'both') или блоб не скачался, в снимке остаётся ПРЕЖНЯЯ база — иначе
# base==theirs и следующая проверка сочтёт расхождение правкой игрока, а мод
# навсегда пропадёт из списка обновлений (см. save_snapshot_from_desc/overrides).
# ---------------------------------------------------------------------------

TEXT_EXTS = {
    '.txt', '.rson', '.scr', '.cfg', '.ini', '.json', '.xml', '.lng',
    '.csv', '.lua', '.h', '.c', '.cpp', '.md', '.log', '.script', '.def',
    '.yml', '.yaml', '.html', '.htm', '.glsl', '.fx', '.shader',
}


def is_text_path(relpath):
    """Текстовый ли файл (по расширению). ModuleInfo.txt и скрипты -> текст."""
    return os.path.splitext(relpath)[1].lower() in TEXT_EXTS


def file_sha256(path):
    with open(path, 'rb') as f:
        return _stream_sha256(f)


def _stream_sha256(stream):
    h = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1 << 20), b''):
        h.update(chunk)
    return h.hexdigest()


def _safe_id(s):
    return re.sub(r'[^A-Za-z0-9._-]', '_', str(s))


def _snap_dir(mods_dir, snap_dir=None):
    """Каталог снимков для данной инсталляции. ВНЕ Mods (её могут очистить).
    По умолчанию ~/.sr-mods-launcher/snapshots/<хэш пути Mods>/."""
    if snap_dir is not None:
        return Path(snap_dir)
    key = hashlib.sha1(str(Path(mods_dir).resolve()).lower().encode('utf-8')).hexdigest()[:16]
    return Path.home() / '.sr-mods-launcher' / 'snapshots' / key


def snapshot_path(mods_dir, mod_id, snap_dir=None):
    return _snap_dir(mods_dir, snap_dir) / (_safe_id(mod_id) + '.json')


def desc_files_flat(desc):
    """Плоский манифест дескриптора: {relpath: {'sha256':.., 'kind':..}}."""
    out = {}
    files = desc.get('files', {})
    for kind in ('code', 'assets'):
        for relpath, meta in files.get(kind, {}).items():
            out[relpath] = {'sha256': meta['sha256'], 'kind': kind}
    return out


def _atomic_write_text(path, text, encoding='utf-8', newline=None):
    """Атомарная запись текстового файла: временный файл в той же папке + os.replace."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=p.name + '.', suffix='.tmp', dir=str(p.parent))
    try:
        with os.fdopen(fd, 'w', encoding=encoding, newline=newline) as f:
            f.write(text)
            f.flush()
        os.replace(tmp_name, p)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return p


def save_install_snapshot(mods_dir, mod_id, version, files, source=None, snap_dir=None):
    """Сохранить снимок установки (relpath->sha256) для будущего 3-way."""
    p = snapshot_path(mods_dir, mod_id, snap_dir)
    _atomic_write_text(
        p,
        json.dumps({'id': mod_id, 'source': source, 'version': version, 'files': files},
                   ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    return p


def load_install_snapshot_status(mods_dir, mod_id, snap_dir=None):
    """Загрузить снимок установки с различением отсутствия и повреждения.
    Возвращает (dict|None, error_str|None):
      * файла нет -> (None, None)
      * файл повреждён или не читается -> (None, причина)
      * исправный словарь -> (data, None)"""
    p = snapshot_path(mods_dir, mod_id, snap_dir)
    if not p.exists():
        return None, None
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return None, 'invalid snapshot format'
        return data, None
    except (OSError, ValueError) as e:
        return None, str(e)


def load_install_snapshot(mods_dir, mod_id, snap_dir=None):
    data, _err = load_install_snapshot_status(mods_dir, mod_id, snap_dir)
    return data


def save_snapshot_from_desc(mods_dir, desc, snap_dir=None, overrides=None):
    """Снимок из дескриптора: {relpath: sha256}. Вызывается после установки/обновления.

    overrides — {relpath: sha|None} для файлов, которые НЕ приняли новую версию (игрок
    оставил свой / блоб не скачался). Снимок обязан описывать то, что реально лежит на
    диске: если записать туда новую sha для файла, который мы не писали, следующая
    проверка обновлений увидит base==theirs и посчитает расхождение «правкой игрока» →
    мод навсегда исчезнет из обновлений (см. plan_actionable_sha, ветка player_only).
    None в overrides = убрать запись (базы для этого файла нет)."""
    flat = {rp: m['sha256'] for rp, m in desc_files_flat(desc).items()
            if install_route(rp)[0] is not None}
    for rp, sha in (overrides or {}).items():
        if sha:
            if install_route(rp)[0] is not None:
                flat[rp] = sha
        else:
            flat.pop(rp, None)
    return save_install_snapshot(mods_dir, desc.get('id'), desc.get('version'),
                                 flat, desc.get('source'), snap_dir)


def prune_orphans_by_snapshot(mods_dir, desc, snap_dir=None, log=print):
    """Удалить файлы-СИРОТЫ мода: те, что были в ПРЕДЫДУЩЕМ снимке этого мода, но
    которых НЕТ в новом наборе `desc`, — чтобы при смене варианта/версии на диске не
    оставались лишние файлы (напр. Lang.dat варианта, где его нет). БЕЗОПАСНО: удаляем
    только МОДОВЫЕ файлы (в Mods) и только если их sha на диске СОВПАДАЕТ со снимком
    (т.е. это наш неизменённый файл — правки игрока не трогаем). Вызывать ПОСЛЕ записи
    новых файлов и ДО сохранения нового снимка. Возвращает число удалённых.

    ВАЖНО: применимо только там, где ставится ПОЛНЫЙ набор мода (install_descriptor,
    reconstruct_camp с уже слитым eff). Для одиночного пак-юнита (частичный фикс поверх
    базы) прунить НЕЛЬЗЯ — снесёт базовые файлы."""
    mods_dir = Path(mods_dir)
    old = load_install_snapshot(mods_dir, desc.get('id'), snap_dir)
    if not old:
        return 0
    old_flat = old.get('files') or {}
    # install-rel новых файлов (только модовые, регистронезависимо для Windows)
    new_rel = set()
    for rp in desc_files_flat(desc):
        where, rel = install_route(rp)
        if where == 'mods' and rel is not None:
            new_rel.add(rel.replace('\\', '/').lower())
    removed, dirs = 0, set()
    for rp, sha in old_flat.items():
        where, rel = install_route(rp)
        if where != 'mods' or rel is None:
            continue                                  # игровые/корневые файлы не трогаем
        rel = rel.replace('\\', '/')
        if rel.lower() in new_rel:
            continue                                  # файл остаётся в новом наборе
        p = mods_dir / rel
        try:
            if p.is_file() and file_sha256(p).lower() == str(sha).lower():  # наш неизменённый файл — сирота
                p.unlink()
                removed += 1
                dirs.add(p.parent)
        except Exception:
            pass
    for d in sorted(dirs, key=lambda x: len(str(x)), reverse=True):
        try:
            cur = d
            while cur != mods_dir and cur.is_dir() and not any(cur.iterdir()):
                cur.rmdir(); cur = cur.parent
        except Exception:
            pass
    if removed:
        log(f'  убрано устаревших файлов мода «{desc.get("id")}»: {removed} '
            f'(их нет в новой версии; ваши правки не трогаю)')
    return removed


def fetch_blobs(index, shas, token, tmp, log=print, progress_cb=None, should_cancel=None,
                byte_cb=None, part_cb=None, chunk_cb=None):
    """Скачать блобы по sha256 из content-addressed чанков. -> {sha: bytes}.
    Чанк скачивается один раз, из него извлекаются все нужные блобы."""
    tmp = Path(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    need = {}    # chunk -> set(sha)
    for sh in set(shas):
        b = index['blobs'].get(sh)
        if b:
            need.setdefault(b['chunk'], set()).add(sh)
    out = {}
    chunks = [c for c in need if index['chunks'].get(c, {}).get('url')]
    for c in need:                                # части без ссылки — пропустить с логом
        if c not in chunks:
            log(f'⚠ пропущено {len(need[c])} файлов: их пока нет на сервере раздачи')
    if not chunks:
        return out

    if part_cb:
        part_cb(0, len(chunks))

    created_paths = []
    created_lock = threading.Lock()

    def fetch(chunk):
        _check_cancel(should_cancel)
        meta = index['chunks'].get(chunk, {})
        fd, tmp_name = tempfile.mkstemp(prefix='_chunk_', suffix='.zip', dir=str(tmp))
        os.close(fd)
        cpath = Path(tmp_name)
        with created_lock:
            created_paths.append(cpath)
        ctoken = token if meta.get('store') == 'github' else None
        pcb = (lambda d, t, _c=chunk: chunk_cb(_c, d, t)) if chunk_cb else None
        try:
            download_url(meta['url'], ctoken, cpath, pcb, should_cancel, byte_cb)
        except BaseException:
            cpath.unlink(missing_ok=True)
            raise
        if chunk_cb:
            chunk_cb(chunk, 1, 1)                     # часть скачана целиком
        return chunk, cpath

    workers = max(1, min(PARALLEL_DOWNLOADS, len(chunks)))
    ex = ThreadPoolExecutor(max_workers=workers)
    futs = {ex.submit(fetch, c): c for c in chunks}
    done = 0
    try:
        for fut in as_completed(futs):
            _check_cancel(should_cancel)
            chunk, cpath = fut.result()
            try:
                with zipfile.ZipFile(cpath) as z:
                    for sh in need[chunk]:
                        try:
                            out[sh] = z.read(sh)
                        except KeyError:
                            log(f'⚠ файл с отпечатком {sh[:12]}… не нашёлся в архиве-части — пропускаю')
            finally:
                cpath.unlink(missing_ok=True)
            done += 1
            if part_cb:
                part_cb(done, len(chunks))
    except BaseException:
        for f in futs:
            f.cancel()
        raise
    finally:
        ex.shutdown(wait=True, cancel_futures=True)
        with created_lock:
            leftovers = list(created_paths)
        for p in leftovers:
            p.unlink(missing_ok=True)
    return out


# --- diff3 (3-way merge) на списках строк ----------------------------------

def _find_sync_regions(base, a, b):
    """Точки синхронизации: куски, совпадающие во всех трёх. Алгоритм bzr/merge3."""
    amatches = SequenceMatcher(None, base, a).get_matching_blocks()
    bmatches = SequenceMatcher(None, base, b).get_matching_blocks()
    ia = ib = 0
    sl = []
    while ia < len(amatches) and ib < len(bmatches):
        abase, amatch, alen = amatches[ia]
        bbase, bmatch, blen = bmatches[ib]
        i = max(abase, bbase)
        j = min(abase + alen, bbase + blen)
        if i < j:
            asub = amatch + (i - abase)
            bsub = bmatch + (i - bbase)
            sl.append((i, j, asub, asub + (j - i), bsub, bsub + (j - i)))
        if abase + alen <= bbase + blen:
            ia += 1
        else:
            ib += 1
    n = len(base)
    sl.append((n, n, len(a), len(a), len(b), len(b)))
    return sl


def merge3(base, a, b):
    """3-way merge списков строк. -> (merged_list, conflict: bool).
    conflict=True, если a и b правят одно и то же место (пересекающееся изменение).
    При conflict содержимое merged_list не используется (решение — по файлу целиком)."""
    out = []
    conflict = False
    iz = ia = ib = 0
    for zmatch, zend, amatch, aend, bmatch, bend in _find_sync_regions(base, a, b):
        a_reg = a[ia:amatch]
        b_reg = b[ib:bmatch]
        base_reg = base[iz:zmatch]
        if a_reg or b_reg or base_reg:
            if a_reg == b_reg:
                out += a_reg                 # оба сделали одинаковую правку
            elif a_reg == base_reg:
                out += b_reg                 # изменил только b (новая версия)
            elif b_reg == base_reg:
                out += a_reg                 # изменил только a (игрок)
            else:
                conflict = True              # оба правят -> конфликт
        if zend > zmatch:
            out += base[zmatch:zend]         # стабильный кусок
        iz, ia, ib = zend, aend, bend
    return out, conflict


def merge3_bytes(base_b, mine_b, theirs_b):
    """3-way merge байтовых файлов построчно (кодировка-агностично: cp1251/UTF-16
    переживают, т.к. строки — точные байтовые срезы оригиналов). -> (bytes, conflict)."""
    merged, conflict = merge3(base_b.splitlines(keepends=True),
                              mine_b.splitlines(keepends=True),
                              theirs_b.splitlines(keepends=True))
    return b''.join(merged), conflict


# --- планирование и применение обновления ----------------------------------

# Статусы действий: add/update/unchanged/player_only/automerge/deleted_clean —
# применяются автоматически; conflict_* — требуют решения игрока.
CONFLICT_STATUSES = ('conflict_text', 'conflict_binary', 'conflict_deleted')
DECISION_DEFAULTS = {
    'conflict_text': 'mine',      # оставить файл игрока (мод не сломается)
    'conflict_binary': 'mine',
    'conflict_deleted': 'keep',   # не удалять правленый игроком файл
}


def default_decision(status, has_snapshot=True, snapshot_corrupt=False):
    """Дефолтное решение конфликта. БЕЗ снимка (готовая сборка — базы 3-way нет, и
    каждый отличающийся файл выглядит конфликтом) «обновить» означает взять НОВУЮ
    версию, иначе обновление ничего не изменит. Со снимком — либо если снимок
    существовал, но оказался повреждён (snapshot_corrupt=True) — бережём правку
    игрока ('mine'). Удалённый в новой версии файл не трогаем ('keep')."""
    if snapshot_corrupt:
        return DECISION_DEFAULTS.get(status)
    if not has_snapshot and status in ('conflict_text', 'conflict_binary'):
        return 'theirs'
    return DECISION_DEFAULTS.get(status)


def plan_update_merge(desc, mods_dir, index, token=None, log=print, snapshot=None,
                      snap_dir=None, tmp_dir=None, progress_cb=None, should_cancel=None,
                      snapshot_corrupt=False):
    """Спланировать обновление мода с 3-way merge (НЕ пишет на диск).
    desc — новый дескриптор; snapshot — снимок прошлой установки (или авто-загрузка).
    Возвращает план: {id, version_old/new, has_snapshot, snapshot_corrupt, actions:[...], summary}."""
    mods_dir = Path(mods_dir)
    mod_id = desc.get('id')
    if snapshot is None:
        snapshot, snap_err = load_install_snapshot_status(mods_dir, mod_id, snap_dir)
        if snap_err:
            snapshot_corrupt = True
            log(f'⚠ {mod_id}: снимок прошлой установки повреждён — ваши правки сохранены '
                f'по умолчанию, проверьте конфликты.')
    base = (snapshot or {}).get('files', {})            # relpath -> sha256
    theirs = desc_files_flat(desc)                      # relpath -> {sha256,kind}
    tmp = Path(tmp_dir or mods_dir.parent)

    # План — по МЕСТУ НА ДИСКЕ, а не по ключу описи. Ключ — путь в раздаче вместе с
    # именем архива-обёртки, и ночной прогон его меняет, когда автор переименует архив
    # (DrKlesMod 14.10.2026: все 235 ключей, «DrKlesMod_unpacked/…» → «Miscellaneous_
    # unpacked/…»). По ключам старый файл выходил «больше не нужен» и удалялся, а новый
    # по тому же месту — «без изменений»: «Обновить» стирало мод целиком. Проверка
    # обновлений сравнивает по месту на диске (install_relpath) — и план так же.
    # Отвергнутые маршруты (install_route -> (None, None), напр. {userdocs}/...) исключаем.
    def place(rp):
        where, rel = install_route(rp)
        if where is None or rel is None:
            return None
        return rel.replace('\\', '/').lower()
    tmeta = {**desc.get('files', {}).get('code', {}), **desc.get('files', {}).get('assets', {})}
    theirs_at, base_at = {}, {}
    for rp in sorted(theirs):                   # две копии одного места — как best_copies
        pl = place(rp)
        if pl is None:
            continue
        cur = theirs_at.get(pl)
        if cur is None or (copy_rank(rp, (tmeta.get(rp) or {}).get('mtime'))
                           > copy_rank(cur, (tmeta.get(cur) or {}).get('mtime'))):
            theirs_at[pl] = rp
    for rp in sorted(base):
        pl = place(rp)
        if pl is None:
            continue
        base_at.setdefault(pl, rp)

    disk = {}
    for pl in set(theirs_at) | set(base_at):
        _check_cancel(should_cancel)
        fp = mods_dir / install_relpath(theirs_at.get(pl) or base_at[pl])
        if fp.exists() and fp.is_file():
            disk[pl] = file_sha256(fp)

    actions = []
    both_text = []   # relpaths, требующие diff3 (нужно скачать base+theirs)
    for pl in sorted(set(theirs_at) | set(base_at)):
        trp, brp = theirs_at.get(pl), base_at.get(pl)
        rp = trp or brp                         # ключ новой версии, если файл в ней есть
        bsha = base.get(brp) if brp else None
        tinfo = theirs.get(trp) if trp else None
        tsha = tinfo['sha256'] if tinfo else None
        msha = disk.get(pl)
        text = is_text_path(rp)
        rec = {'relpath': rp, 'kind': (tinfo or {}).get('kind', 'code'),
               'text': text, 'base': bsha, 'theirs': tsha, 'mine': msha}
        if tinfo is None:                       # был в прошлой версии, в новой нет
            if msha is None:
                rec['status'] = 'unchanged'        # файла уже нет на диске — удалять нечего
            elif msha == bsha:
                rec['status'] = 'deleted_clean'    # игрок не трогал -> удалить
            else:
                rec['status'] = 'conflict_deleted'  # игрок правил -> спросить
        elif msha is None:
            rec['status'] = 'add'               # нового файла ещё нет на диске
        elif msha == tsha:
            rec['status'] = 'unchanged'         # уже совпадает с новой версией
        elif bsha is None:                      # нет базы (дисковый мод без снимка):
            rec['status'] = 'conflict_text' if text else 'conflict_binary'
            # без базы 3-way невозможен -> всегда конфликт, diff3 не запускаем
        elif msha == bsha:
            rec['status'] = 'update'            # игрок не трогал, мод изменил
        elif tsha == bsha:
            rec['status'] = 'player_only'       # мод не менял, игрок правил -> оставить
        else:                                   # оба меняли
            if text:
                rec['status'] = 'conflict_text'  # уточним diff3 ниже
                both_text.append(rp)
            else:
                rec['status'] = 'conflict_binary'
        actions.append(rec)

    if both_text:
        recmap = {r['relpath']: r for r in actions}
        shas = set()
        for rp in both_text:
            r = recmap[rp]
            for s in (r['base'], r['theirs']):
                if s:
                    shas.add(s)
        blobs = fetch_blobs(index, shas, token, tmp, log, progress_cb, should_cancel)
        for rp in both_text:
            r = recmap[rp]
            if r['base'] not in blobs or r['theirs'] not in blobs:
                r['status'] = 'conflict_text'
                r['missing_blob'] = True
                log(f'⚠ {install_relpath(rp)}: не удалось получить версию с сервера '
                    f'для авто-слияния — требуется ваше решение')
                continue
            fp = mods_dir / install_relpath(rp)
            mine_b = fp.read_bytes()
            base_b = blobs[r['base']]
            theirs_b = blobs[r['theirs']]
            merged, conflict = merge3_bytes(base_b, mine_b, theirs_b)
            if conflict:
                r['status'] = 'conflict_text'
            else:
                r['status'] = 'automerge'
                r['_merged'] = merged           # готовые байты слияния

    plan = {'id': mod_id, 'source': desc.get('source'),
            'version_old': (snapshot or {}).get('version'),
            'version_new': desc.get('version'),
            'has_snapshot': snapshot is not None,
            'snapshot_corrupt': bool(snapshot_corrupt),
            'actions': actions}
    plan['summary'] = summarize_plan(actions)
    return plan


def summarize_plan(actions):
    s = {}
    for r in actions:
        s[r['status']] = s.get(r['status'], 0) + 1
    s['conflicts'] = sum(s.get(k, 0) for k in CONFLICT_STATUSES)
    return s


def apply_update_plan(desc, plan, decisions, mods_dir, index, token=None, log=print,
                      snap_dir=None, tmp_dir=None, progress_cb=None, dry_run=False,
                      should_cancel=None, byte_cb=None, part_cb=None, chunk_cb=None):
    """Применить план обновления. decisions: {relpath: решение} для conflict_*:
      conflict_text/binary -> 'mine' | 'theirs' | 'both' (both: новая рядом как .srnew)
      conflict_deleted     -> 'keep' | 'delete'
    Снимок установки после применения := манифест новой версии (desc)."""
    mods_dir = Path(mods_dir)
    tmp = Path(tmp_dir or mods_dir.parent)
    decisions = decisions or {}
    actions = plan['actions']
    has_snap = plan.get('has_snapshot', True)
    snap_corrupt = bool(plan.get('snapshot_corrupt', False))

    need_theirs = set()
    for r in actions:
        st, rp, tsha = r['status'], r['relpath'], r.get('theirs')
        if install_route(rp)[0] is None:
            continue
        dec = decisions.get(rp, default_decision(st, has_snap, snap_corrupt))
        if st in ('add', 'update'):
            need_theirs.add(tsha)
        elif st in ('conflict_text', 'conflict_binary') and dec in ('theirs', 'both'):
            need_theirs.add(tsha)
    need_theirs.discard(None)
    blobs = ({} if dry_run else
             fetch_blobs(index, need_theirs, token, tmp, log, progress_cb, should_cancel,
                         byte_cb=byte_cb, part_cb=part_cb, chunk_cb=chunk_cb))

    stats = {'written': 0, 'merged': 0, 'kept': 0, 'deleted': 0,
             'sidecar': 0, 'conflict': 0, 'skipped': 0}
    # файлы, которые НЕ приняли новую версию (игрок оставил свой / блоб не скачался):
    # в снимок для них идёт ПРЕЖНЯЯ база, а не sha новой версии — иначе следующая
    # проверка сочтёт расхождение правкой игрока и мод молча выпадет из обновлений.
    keep_base = {}
    for r in actions:
        st, rp, tsha = r['status'], r['relpath'], r.get('theirs')
        where, rel = install_route(rp)
        if where is None or rel is None:
            continue
        fp = mods_dir / rel
        dec = decisions.get(rp, default_decision(st, has_snap, snap_corrupt))

        if st in ('add', 'update'):
            data = blobs.get(tsha)
            if data is None:
                stats['skipped'] += 1
                keep_base[rp] = r.get('base')      # файл не записан → база прежняя
            elif not dry_run:
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(data)
                stats['written'] += 1
            else:
                stats['written'] += 1
        elif st == 'automerge':
            merged_b = r.get('_merged')
            if merged_b is None:
                stats['skipped'] += 1
                keep_base[rp] = r.get('base')
            else:
                if not dry_run:
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_bytes(merged_b)
                stats['merged'] += 1
        elif st == 'deleted_clean':
            if not dry_run and fp.exists():
                fp.unlink()
            stats['deleted'] += 1
        elif st == 'conflict_deleted':
            if dec == 'delete':
                if not dry_run and fp.exists():
                    fp.unlink()
                stats['deleted'] += 1
            else:
                stats['kept'] += 1
        elif st in ('conflict_text', 'conflict_binary'):
            stats['conflict'] += 1
            if dec == 'theirs':
                data = blobs.get(tsha)
                if not dry_run and data is None:
                    stats['skipped'] += 1
                    keep_base[rp] = r.get('base')
                else:
                    if not dry_run:
                        fp.parent.mkdir(parents=True, exist_ok=True)
                        fp.write_bytes(data)
                    stats['written'] += 1
            elif dec == 'both':
                data = blobs.get(tsha)
                if not dry_run and data is None:
                    stats['skipped'] += 1
                    keep_base[rp] = r.get('base')
                else:
                    if not dry_run:
                        side = fp.with_name(fp.name + '.srnew')
                        side.parent.mkdir(parents=True, exist_ok=True)
                        side.write_bytes(data)
                    stats['sidecar'] += 1
                    keep_base[rp] = r.get('base')  # сам файл остался прежним (новая — рядом)
            else:                              # 'mine' — оставить файл игрока
                stats['kept'] += 1
                keep_base[rp] = r.get('base')
        else:                                  # unchanged / player_only
            stats['kept'] += 1

    if not dry_run:
        save_snapshot_from_desc(mods_dir, desc, snap_dir, overrides=keep_base)
    return stats


# ---------------------------------------------------------------------------
# Индексация дисковых модов (локально, без сети). Определяет базу, знакомые/
# незнакомые моды и «знакомые с изменениями» (version-хэш файлсета с диска не
# совпал ни с одной версией вариантов каталога). version-хэш считается тем же
# рецептом, что в агрегаторе: sha256(json sorted [(путь_после_Mods, sha)])[:16].
# Инкрементально: sha файла переиспользуется, если size+mtime не изменились.
# ---------------------------------------------------------------------------

def disk_mod_fingerprint(mods_dir, mid, prev_files=None, sha_cache=None):
    """Отпечаток мода с диска: ({rel: {size,mtime,sha}}, version). prev_files —
    отпечаток из прошлого индекса; sha_cache — глобальные отпечатки, посчитанные при
    самой установке (sha берётся повторно при тех же size+mtime → файл НЕ перечитывается)."""
    mods_dir = Path(mods_dir)
    base = mods_dir / mid.replace('/', os.sep)
    prev_files = prev_files or {}
    sha_cache = sha_cache or {}
    files = {}
    if base.is_dir():
        for dp, _dirs, fs in os.walk(base):
            for fn in fs:
                fp = Path(dp) / fn
                try:
                    rel = fp.relative_to(mods_dir).as_posix()
                    stt = fp.stat()
                except (OSError, ValueError):
                    continue
                size, mtime = stt.st_size, int(stt.st_mtime)
                pv = prev_files.get(rel) or sha_cache.get(rel)
                if pv and pv.get('size') == size and pv.get('mtime') == mtime and pv.get('sha'):
                    sha = pv['sha']
                else:
                    sha = file_sha256(fp)
                files[rel] = {'size': size, 'mtime': mtime, 'sha': sha}
    pairs = sorted([(rel, f['sha']) for rel, f in files.items()])
    version = hashlib.sha256(
        json.dumps(pairs, ensure_ascii=False).encode('utf-8')).hexdigest()[:16]
    return files, version


def index_disk_mods(mods_dir, catalog, prev_index=None, log=print,
                    progress_cb=None, should_cancel=None, sha_cache=None):
    """Локальная индексация Mods (без сети): база + статус каждого мода:
    'known' (есть в каталоге) | 'unknown' (нет в каталоге). Хранит отпечаток
    (sha/size/mtime) + version-хэш для инкрементального реиндекса и точечных сверок.
    ВАЖНО: «изменён?» тут НЕ определяем — version-хэш всего файлсета ненадёжен
    (дисковый набор файлов часто != дескриптору → ложные срабатывания). Точная
    проверка правок — на этапе самого обновления мода (пофайловая сверка)."""
    catalog = catalog or {}
    prev_mods = (prev_index or {}).get('mods', {})
    try:
        base = detect_installed_base(mods_dir)
    except Exception:
        base = None
    mids = scan_installed_mods(mods_dir)
    out = {'base': base, 'mods': {}, 'count': len(mids)}
    n = max(1, len(mids))
    for i, mid in enumerate(mids):
        _check_cancel(should_cancel)
        files, version = disk_mod_fingerprint(
            mods_dir, mid, (prev_mods.get(mid) or {}).get('files'), sha_cache)
        ent = catalog.get(mid)
        if not ent:
            leaf = mid.split('/')[-1]
            cands = [k for k in catalog if k.split('/')[-1] == leaf]
            ent = catalog[cands[0]] if len(cands) == 1 else None
        status = 'known' if ent else 'unknown'
        out['mods'][mid] = {'status': status, 'version': version,
                            'n_files': len(files), 'files': files}
        if progress_cb:
            progress_cb(i + 1, n)
    out['known'] = sum(1 for m in out['mods'].values() if m['status'] == 'known')
    out['unknown'] = sum(1 for m in out['mods'].values() if m['status'] == 'unknown')
    return out


def index_path(mods_dir, snap_dir=None):
    return _snap_dir(mods_dir, snap_dir) / '_index.json'


def load_disk_index(mods_dir, snap_dir=None):
    p = index_path(mods_dir, snap_dir)
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None
    return None


def save_disk_index(mods_dir, index, snap_dir=None):
    p = index_path(mods_dir, snap_dir)
    _atomic_write_text(p, json.dumps(index, ensure_ascii=False), encoding='utf-8')
    return p
