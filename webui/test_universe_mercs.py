"""Small synthetic author release, no network or game required."""
import hashlib
import io
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import app
import universe_mercs as mercs


class DirectInstallTest(unittest.TestCase):
    def setUp(self):
        self.messages = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.mods = self.root / 'Mods'
        self.files = {f'Mods/{mid}/ModuleInfo.txt': mid.encode() for mid in mercs.MODS}
        self.files[mercs.LICENSE] = b'license'
        self.files['Rangers.exe'] = b'ignored'
        self.files[mercs.DLL] = b'author'
        self.extra = 'Mods/ShusRangers/ShuMercsHQ/DATA/extra.txt'
        self.files[self.extra] = b'unchanged'
        self.make_release()
        self.old = self.mods / mercs.MODS[0] / 'old.txt'
        self.old.parent.mkdir(parents=True)
        self.old.write_bytes(b'old')
        (self.root / 'Rangers.exe').write_bytes(b'keep')
        network = patch.object(app.core, 'download_url', side_effect=self.download)
        self.downloads = network.start()
        self.addCleanup(network.stop)

    def make_release(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as z:
            for name, content in self.files.items():
                if name != self.extra:
                    z.writestr(name, content)
        self.archive = data.getvalue()
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as z:
            z.writestr(self.extra, self.files[self.extra])
        self.second = data.getvalue()
        lines = ['V|1.0.40|date', 'B|' + mercs.PACKS] + ['M|' + mid for mid in mercs.MODS]
        lines.append(f'P|test.zip|{len(self.archive)}|{hashlib.sha1(self.archive).hexdigest()}')
        lines.append(f'P|extra.zip|{len(self.second)}|{hashlib.sha1(self.second).hexdigest()}')
        lines.extend(f'F|{name}|{len(b)}|{hashlib.sha1(b).hexdigest()}|' +
                     ('extra.zip' if name == self.extra else 'test.zip')
                     for name, b in self.files.items())
        self.manifest = '\n'.join(lines).encode()

    def download(self, url, token, dest, *args, **kwargs):
        self.assertIsNone(token)
        dest.write_bytes({mercs.SOURCE + 'main/manifest.txt': self.manifest,
                          mercs.PACKS + 'extra.zip': self.second,
                          mercs.PACKS + 'test.zip': self.archive}[url])

    def install(self, cancel=lambda: False, running=lambda exe: False):
        return mercs.install(mercs.latest(cancel), self.mods, lambda *_: None, cancel, running)

    def test_install_repeat_and_backup(self):
        backup = self.install()
        self.assertEqual(mercs.managed(str(self.mods)), set(mercs.MODS))
        self.assertEqual((backup / self.old.relative_to(self.root)).read_bytes(), b'old')
        self.assertEqual((self.root / 'Rangers.exe').read_bytes(), b'keep')
        for name, data in self.files.items():
            if name != 'Rangers.exe':
                self.assertEqual((self.root / name).read_bytes(), data)
        self.downloads.reset_mock()
        self.assertIsNone(self.install())
        self.assertEqual(self.downloads.call_count, 1)

    def test_reject_unrelated_file(self):
        self.files['Mods/ShusRangers/ShuMercs/../../bad.txt'] = b'bad'
        self.make_release()
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(self.downloads.call_count, 1)
        self.assertTrue(self.old.exists())

    def api(self):
        api = app.Api.__new__(app.Api)
        api.profile = {'game_path': str(self.root), 'mods': [], 'base': 'universe'}
        api.config = {}
        api._catalog_cache = {'Group/Other': {'variants': []}}
        api._updates, api._descs, api._names, api._sections = {}, {}, {}, {}
        api._disk_index = None
        api._idx_by_repo, api._packs_cache = {}, {}
        api._cancel, api._paused = threading.Event(), threading.Event()
        api._chunk_lock, api._chunk_prog = threading.Lock(), {}
        api._repo = lambda: 'test/repo'
        api._token = lambda: None
        api._all_unit_maps = lambda: {}
        api._game_is_running = lambda _: False
        api._emit = lambda *args: None
        api.busy = False
        api.log = self.messages.append
        return api

    def test_check_then_update_all_reuses_manifest_and_downloads_one_archive(self):
        api = self.api()
        self.assertEqual(api._check_mercs(self.mods), (set(), {}, True))
        self.assertEqual(self.downloads.call_count, 0)
        self.install()
        self.files[self.extra] = b'new'
        self.make_release()
        self.manifest = self.manifest.replace(b'1.0.40', b'1.0.41')
        self.downloads.reset_mock()
        with patch.object(api, '_catalog_for') as catalog, patch.object(
                app.core, 'load_chunk_index', return_value={'blobs': {}}) as hf:
            api._check_updates_worker()
        catalog.assert_not_called()
        hf.assert_not_called()
        self.assertEqual(set(api._updates), set(mercs.MODS), self.messages)
        self.assertEqual(self.downloads.call_count, 1)
        with patch.object(threading, 'Thread'):
            self.assertTrue(api.start_merge(['d:' + m for m in mercs.MODS])['ok'])
        self.assertEqual(len(api._merge_queue), 1)
        api._merge_next()
        self.assertEqual(api._updates, {}, self.messages)
        self.assertEqual([call.args[0] for call in self.downloads.call_args_list],
                         [mercs.SOURCE + 'main/manifest.txt', mercs.PACKS + 'extra.zip'])
        self.assertEqual((self.root / self.extra).read_bytes(), b'new')
        self.assertEqual((self.root / mercs.DLL).read_bytes(), b'author')
        self.assertEqual(api._check_mercs(self.mods)[1:], ({}, True))
        self.assertEqual(self.downloads.call_count, 3)

    def test_mixed_install_checks_both_sources_and_displays_author_updates(self):
        api = self.api()
        api._camps_idx = api._pub_cache_all = None
        api._pub_mtimes_all = {}
        self.install()
        other = self.mods / 'Group/Other/ModuleInfo.txt'
        other.parent.mkdir(parents=True)
        other.write_bytes(b'Other')
        self.files[self.extra] = b'new'
        self.make_release()
        self.downloads.reset_mock()
        with patch.object(app.core, 'load_chunk_index', return_value={'blobs': {'sha': {}}}) as hf, \
                patch.object(app.core, 'save_disk_index'), patch.object(api, '_warm_variant_labels'):
            api._check_updates_worker()
            camps = api.get_tree()['camps']
        hf.assert_called_once()
        self.downloads.assert_called_once()
        self.assertIn('Universe Mercs: 4/4 модов установлено', self.messages)
        rows = [row for camp in camps for group in [camp, *camp['packs']]
                for row in group['mods'] if row['managed_by_mercs']]
        self.assertCountEqual([row['mid'] for row in rows], mercs.MODS)
        self.assertTrue(all(row['status_class'] == 'upd' and row['mergeable'] for row in rows))

    def test_remove_only_update_does_not_download_archives(self):
        rel = 'Mods/ShusRangers/ShuMercs/previous.scr'
        self.files[rel] = b'old'
        self.make_release()
        self.install()
        del self.files[rel]
        self.make_release()
        self.downloads.reset_mock()
        backup = self.install()
        self.assertEqual(self.downloads.call_count, 1)
        self.assertFalse((self.root / rel).exists())
        self.assertEqual((backup / rel).read_bytes(), b'old')

    def test_frozen_and_variant_routes(self):
        self.install()
        self.downloads.reset_mock()
        api = self.api()
        mid = mercs.MODS[0]
        api.profile['mods'] = [{'type': 'desc', 'id': mid + '@test'}]
        api.config['mod_meta'] = {mid: {'frozen': True}}
        self.assertFalse(api.start_merge(['p0'])['ok'])
        self.assertEqual(api._check_mercs(self.mods)[1:], ({}, True))
        self.downloads.assert_not_called()
        api.config.clear()
        self.assertFalse(api.start_merge(['p500'])['ok'])
        with patch.object(threading, 'Thread'):
            self.assertTrue(api.start_merge(['p0'])['ok'])
        self.assertEqual(api._merge_queue, [('mercs', self.mods)])

    def test_retry_reads_fresh_manifest_and_preserves_other_files(self):
        self.install()
        api = self.api()
        custom = self.mods / mercs.MODS[0] / 'my-settings.txt'
        custom.write_bytes(b'keep')
        self.files[self.extra] = b'new'
        self.make_release()
        api._check_mercs(self.mods)
        self.second = b'corrupt'
        with self.assertRaises(ValueError):
            api._apply_mercs(self.mods)
        self.assertIsNone(api._mercs_pending)
        self.make_release()
        self.downloads.reset_mock()
        api._apply_mercs(self.mods)
        self.assertEqual(self.downloads.call_count, 2)
        self.assertEqual(custom.read_bytes(), b'keep')
        self.assertFalse(list(self.root.glob('UniverseMercs-backup-*/' + mercs.DLL)))

    def test_broken_receipt_and_stale_marker_after_clear(self):
        self.install()
        (self.root / mercs.RECEIPT).write_bytes(b'{')
        self.downloads.reset_mock()
        self.api()._apply_mercs(self.mods)
        self.assertEqual(self.downloads.call_count, 1)
        self.assertTrue(mercs._previous(self.root, self.fail))
        (self.root / mercs.DLL).unlink()
        for mid in mercs.MODS[2:]:
            (self.mods / mid / 'ModuleInfo.txt').unlink()
        self.assertEqual(mercs.managed(self.mods), set())

    def test_incremental_rollback(self):
        self.install()
        self.files[self.extra] = b'next'
        self.make_release()
        original = Path.rename
        def rename(path, target):
            if target == self.root / mercs.RECEIPT and path.parent.name.startswith('.universe-mercs-'):
                raise PermissionError('locked')
            return original(path, target)
        with patch.object(Path, 'rename', rename), self.assertRaises(PermissionError):
            self.install()
        self.assertEqual((self.root / self.extra).read_bytes(), b'unchanged')
        self.assertTrue(mercs._previous(self.root, self.fail))

    def test_corruption_cancel_and_game_started_during_download(self):
        with self.assertRaises(app.core.OperationCancelled):
            self.install(cancel=lambda: True)
        with self.assertRaises(RuntimeError):
            self.install(running=lambda exe: True)
        self.archive = self.archive[:-1] + b'x'
        with self.assertRaises(ValueError):
            self.install()
        self.manifest = self.manifest.replace(b'B|https:', b'B|http:')
        with self.assertRaises(ValueError):
            self.install()
        self.assertTrue(self.old.exists())

    def test_restore_after_second_folder_fails(self):
        original = Path.rename

        def rename(path, target):
            if target == self.mods / mercs.MODS[1]:
                raise PermissionError('locked')
            return original(path, target)

        with patch.object(Path, 'rename', rename), self.assertRaises(PermissionError):
            self.install()
        self.assertEqual(self.old.read_bytes(), b'old')
        self.assertFalse((self.old.parent / 'ModuleInfo.txt').exists())
        self.assertFalse((self.root / mercs.LICENSE).exists())

    def test_get_update_order_reports_standalone_mercs(self):
        # F1219-launcher-prod-1: проверка обновлений разрешена для отдельного Universe Mercs без базы
        api = self.api()
        api.profile['base'] = ''
        self.assertFalse(api.get_update_order()['has_mercs'])
        self.install()
        ord_info = api.get_update_order()
        self.assertEqual(ord_info['base'], '')
        self.assertTrue(ord_info['has_mercs'])
