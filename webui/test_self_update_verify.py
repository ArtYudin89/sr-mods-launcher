"""Exercise release selection, download, verification and handoff without launching an exe."""
import hashlib
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock

import app


class UpdateTests(unittest.TestCase):
    def attempt(self, *, repo=app.LAUNCHER_REPO, name='SRModsLauncher.exe',
                digest=None, success=False, interrupted=False, version='0.33.0',
                rwt=False, size=1 << 20, invalid=False):
        api = app.Api.__new__(app.Api)
        api._repo = api._token = lambda: None
        api._cancel, api._paused = threading.Event(), threading.Event()
        api._emit = Mock()
        data = b'a' * size
        asset = dict(name=name, digest=digest)
        info = dict(version=version, repo=repo)
        with tempfile.TemporaryDirectory() as tmp:
            cur = Path(tmp) / 'current.exe'
            new = cur.with_name('current.new.exe')

            def download(item, token, path, **kwargs):
                Path(path).write_bytes(data)
                if interrupted:
                    raise app.core.OperationCancelled()

            with patch.object(app, 'IS_RWT', rwt), patch.object(app, '_WINDOW', None), \
                    patch.object(app, 'LAUNCHER_VERSION', '0.32.1'), \
                    patch.object(app.sys, 'executable', str(cur)), \
                    patch.object(app.core, '_fetch_json', return_value=info), \
                    patch.object(app.core, 'release_by_tag', return_value={'assets': [asset]}) as release, \
                    patch.object(app.core, 'download_asset', side_effect=download) as dl, \
                    patch.object(app.core, 'spawn_self_replace') as replace, \
                    patch.object(app.time, 'sleep'), patch.object(app.os, '_exit') as exit_process:
                api._self_update_worker()
                self.assertEqual(success, replace.called)
                self.assertEqual(success, exit_process.called)
                self.assertEqual(success, new.exists())
                if repo != app.LAUNCHER_REPO or invalid:
                    release.assert_not_called()
                if name != ('SRModsLauncher-RWT.exe' if rwt else 'SRModsLauncher.exe'):
                    dl.assert_not_called()
                if size < 1 << 20:
                    dl.assert_called_once()
                if success:
                    release.assert_called_once_with(app.LAUNCHER_REPO, 'v0.33.0', None)
                    self.assertEqual(data, new.read_bytes())

    def test_badge_validates_origin_and_tag(self):
        api = app.Api.__new__(app.Api)
        api._repo = api._token = api._clean_stale_update = lambda: None
        for info, expected in ((dict(version='v0.33.0'), True),
                               (dict(version='0.33.0', repo='other/repo'), False),
                               (dict(version='0.33.0', tag='../evil'), False),
                               (dict(version='0.33.0/bad'), False)):
            with self.subTest(info=info), patch.object(app, 'LAUNCHER_VERSION', '0.32.1'), \
                    patch.object(app.core, '_fetch_json', return_value=info):
                self.assertEqual(api.check_self_update()['update'], expected)

    def test_worker_rechecks_version(self):
        for version in ('0.22.0', 'v0.32.1', '../evil', '0.33.0/other'):
            with self.subTest(version=version):
                self.attempt(version=version, invalid=True)

    def test_rwt_requires_exact_asset(self):
        digest = 'sha256:' + hashlib.sha256(b'a' * (1 << 20)).hexdigest()
        self.attempt(rwt=True, digest=digest)
        self.attempt(rwt=True, name='SRModsLauncher-RWT.exe', digest=digest, success=True)

    def test_small_matching_download_is_removed(self):
        self.attempt(size=12, digest='sha256:' + hashlib.sha256(b'a' * 12).hexdigest())

    def test_digest_required(self):
        for value in (None, '', 'md5:abc', 'sha256:' + '0' * 64):
            with self.subTest(value=value):
                self.attempt(digest=value)

    def test_origin_and_exact_name(self):
        self.attempt(repo='other/launcher')
        self.attempt(name='other.exe')
        self.attempt(name='srmodslauncher.exe')

    def test_verified_and_interrupted(self):
        digest = 'sha256:' + hashlib.sha256(b'a' * (1 << 20)).hexdigest()
        self.attempt(digest=digest, success=True)
        self.attempt(digest=digest, interrupted=True)


if __name__ == '__main__':
    unittest.main()

