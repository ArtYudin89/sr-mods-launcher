"""Direct, opt-in download from Whisky. Never publish or mirror author files."""
import hashlib
import json
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

import launcher_core as core


MODS = ('ShusRangers/ShuMercs', 'ShusRangers/ShuMercsHQ',
        'ShusRangers/RiseOfTheProtectorate', 'ShusRangers/ProtNotSoMiniIcons')
LICENSE = 'LICENSE_UniverseMercs.txt'
SOURCE = 'https://raw.githubusercontent.com/Whisky20/universe-mercs/'
PACKS = 'https://github.com/Whisky20/universe-mercs/releases/download/packs/'
INVALID = 'Не удалось проверить состав Universe Mercs.'
RECEIPT = 'UniverseMercs.installed.json'
DLL = 'Mods/ShusRangers/ShuMercs/DATA/Script/ShuMercs_Renovation.dll'


@dataclass(frozen=True)
class Manifest:
    version: str
    archives: dict

    def files(self):
        return {name: sha for _, _, entries in self.archives.values()
                for name, (_, sha) in entries.items() if name != 'Rangers.exe'}


def managed(mods_dir):
    """Only this game directory. Two folder names overlap with older camp mods."""
    mods_dir = Path(mods_dir)
    # A receipt alone may survive "Clear Mods" followed by a regular camp install.
    present = {mid for mid in MODS if (mods_dir / mid / 'ModuleInfo.txt').is_file()}
    if not ((mods_dir.parent / DLL).is_file() or
            (present.intersection(MODS[2:]) and (mods_dir.parent / RECEIPT).is_file())):
        return set()
    return present


def release(catalog):
    packs = getattr(catalog, 'author_packs', {})
    data = packs.get('universe_mercs') if isinstance(packs, dict) else None
    if isinstance(data, dict) and data.get('mods') == list(MODS) and data.get('revision') == 'main':
        return data


def latest(cancel):
    # One GET. Both the archive names and their hashes come from this same response.
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'manifest.txt'
        core.download_url(SOURCE + 'main/manifest.txt', None, path, should_cancel=cancel)
        return _parse(path)


def _payload_path(name):
    if name == LICENSE:
        return True
    parts = name.split('/')
    return (len(parts) >= 4 and parts[0] == 'Mods' and '/'.join(parts[1:3]) in MODS
            and all(s and not s.startswith('.') and not s.endswith(('.', ' '))
                    and not re.search(r'[\\:*?"<>|\x00-\x1f]', s)
                    and not Path(s).is_reserved() for s in parts))


def _parse(path):
    archives, files, mods = {}, {}, []
    version = base = None
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        kind, *fields = line.split('|')
        if kind == 'V':
            if version or not fields or not re.fullmatch(r'\d+(?:\.\d+){2,3}', fields[0]):
                raise ValueError(INVALID)
            version = fields[0]
        elif kind == 'B':
            if base or fields != [PACKS]:
                raise ValueError(INVALID)
            base = fields[0]
        elif kind == 'M':
            mods.append(fields[0].replace('\\', '/'))
        elif kind == 'P':
            name, size, digest = fields
            if (not re.fullmatch(r'[\w.-]+\.zip', name) or name in archives
                    or not re.fullmatch('[0-9a-f]{40}', digest) or int(size) <= 0):
                raise ValueError(INVALID)
            archives[name] = (int(size), digest, {})
        elif kind == 'F':
            rel, size, digest, name = fields
            rel = rel.replace('\\', '/')
            if rel != 'Rangers.exe' and not _payload_path(rel):
                raise ValueError(INVALID)
            if (rel.lower() in files or name not in archives or int(size) < 0
                    or not re.fullmatch('[0-9a-f]{40}', digest)):
                raise ValueError(INVALID)
            files[rel.lower()] = digest
            archives[name][2][rel] = (int(size), digest)
    required = [LICENSE, DLL, *(f'Mods/{mid}/ModuleInfo.txt' for mid in MODS)]
    if (not version or not base or sorted(mods) != sorted(MODS)
            or any(not entries for _, _, entries in archives.values())
            or any(rel.lower() not in files for rel in required)):
        raise ValueError(INVALID)
    return Manifest(version, archives)


def _sha1(stream):
    digest = hashlib.sha1()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


def _previous(root, log):
    path = root / RECEIPT
    if not path.is_file():
        return {}
    if path.resolve() != path:
        raise ValueError(INVALID)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(data, dict) or not isinstance(data.get('files'), dict)
                or not re.fullmatch(r'\d+(?:\.\d+){2,3}', data.get('version', ''))
                or any(not _payload_path(name) or not re.fullmatch('[0-9a-f]{40}', sha)
                       for name, sha in data['files'].items())):
            raise ValueError(INVALID)
        return data
    except (ValueError, TypeError, OSError) as exc:
        log(f'Universe Mercs · {RECEIPT}: {exc}')
        return {}


def needed(root, manifest, cancel, log=print):
    """Return only archives with missing or different payload files."""
    previous = _previous(root, log)
    if previous and tuple(map(int, previous['version'].split('.'))) > tuple(map(int, manifest.version.split('.'))):
        raise ValueError('Установленная версия Universe Mercs новее опубликованной.')
    pending = {}
    for archive, spec in manifest.archives.items():
        _, _, entries = spec
        for name, (size, sha) in entries.items():
            core._check_cancel(cancel)
            if name == 'Rangers.exe':
                continue
            path = root / name
            if path.resolve() != path:
                raise ValueError(INVALID)
            if path.is_file() and path.stat().st_size == size:
                with path.open('rb') as src:
                    if _sha1(src) == sha:
                        continue
            pending[archive] = spec
            break
    current = {name.lower() for name in manifest.files()}
    retired = {name for name in previous.get('files', {})
               if name.lower() not in current and (root / name).is_file()}
    return pending, retired


def _unpack(path, spec, stage, cancel):
    size, digest, expected = spec
    with path.open('rb') as stream:
        if path.stat().st_size != size or _sha1(stream) != digest:
            raise ValueError(INVALID)
    with zipfile.ZipFile(path) as z:
        if len(z.infolist()) != len(expected) or set(z.namelist()) != expected.keys():
            raise ValueError(INVALID)
        for info in z.infolist():
            core._check_cancel(cancel)
            name = info.filename
            length, sha = expected[name]
            if info.file_size != length:
                raise ValueError(INVALID)
            if name == 'Rangers.exe':
                continue
            dest = stage / name
            if not dest.resolve().is_relative_to(stage.resolve()):
                raise ValueError(INVALID)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, dest.open('xb') as out:
                shutil.copyfileobj(src, out)
            with dest.open('rb') as src:
                if _sha1(src) != sha:
                    raise ValueError(INVALID)


def _replace(stage, root, changes, retired):
    # Use same-volume renames. Backups stay outside Mods, including on rollback failure.
    paths = [Path(name) for name in changes] + [Path(name) for name in retired] + [Path(RECEIPT)]
    for rel in paths:
        target = root / rel
        if (target.resolve() != target or target.is_symlink()
                or (target.is_dir() and rel.as_posix() not in {'Mods/' + mid for mid in MODS})):
            raise ValueError(INVALID)
    backup = None
    moved, installed = [], []
    try:
        for rel in paths:
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if backup is None:
                    backup = Path(tempfile.mkdtemp(dir=root, prefix='UniverseMercs-backup-'))
                previous = backup / rel
                previous.parent.mkdir(parents=True, exist_ok=True)
                target.rename(previous)
                moved.append(rel)
            if rel.as_posix() not in retired:
                (stage / rel).rename(target)
                installed.append(rel)
    except BaseException:
        for rel in reversed(installed):
            (root / rel).rename(stage / rel)
        for rel in reversed(moved):
            (backup / rel).rename(root / rel)
        raise
    return backup


def install(manifest, mods_dir, progress, cancel, game_running, log=print):
    root = Path(mods_dir).parent.resolve()
    pending, retired = needed(root, manifest, cancel, log)
    receipt = {'version': manifest.version, 'files': manifest.files()}
    if not pending and not retired:
        progress(1, 1)
        if _previous(root, log) == receipt:
            return None
    with tempfile.TemporaryDirectory(dir=root, prefix='.universe-mercs-') as tmp:
        stage = Path(tmp)
        archive = stage / 'pack.zip'
        done, total = 0, sum(spec[0] for spec in pending.values())
        for name, spec in pending.items():
            core._check_cancel(cancel)
            core.download_url(PACKS + name, None, archive,
                              lambda n, _: progress(done + n, total), cancel)
            _unpack(archive, spec, stage, cancel)
            done += spec[0]
            progress(done, total)
        if managed(mods_dir) or not pending:
            # Subsequent updates leave unchanged archives and unrelated files in place.
            changes = []
            for _, _, entries in pending.values():
                for name, (size, sha) in entries.items():
                    core._check_cancel(cancel)
                    if name == 'Rangers.exe':
                        continue
                    src = root / name
                    if src.resolve() != src:
                        raise ValueError(INVALID)
                    if src.is_file() and src.stat().st_size == size:
                        with src.open('rb') as stream:
                            if _sha1(stream) == sha:
                                continue
                    changes.append(name)
        else:
            # First install replaces old camp folders as a whole, retaining a backup.
            changes = ['Mods/' + mid for mid in MODS] + [LICENSE]
            retired = set()
            for name, sha in receipt['files'].items():
                core._check_cancel(cancel)
                dest = stage / name
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(root / name, dest)
                    with dest.open('rb') as stream:
                        if _sha1(stream) != sha:
                            raise ValueError(INVALID)
        (stage / RECEIPT).write_text(json.dumps(receipt), encoding='utf-8')
        core._check_cancel(cancel)
        if game_running(root / 'Rangers.exe'):
            raise RuntimeError('Закройте игру перед установкой Universe Mercs.')
        return _replace(stage, root, changes, retired)
