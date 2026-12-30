import hashlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'webui')]
sys.modules.setdefault('webview', types.ModuleType('webview'))
import launcher_core as core
import app


class OverlayTest(unittest.TestCase):
    def setUp(self):
        self.api = app.Api.__new__(app.Api)
        self.api.config = {'forks': [{'repo': 'fix'}]}
        self.api._index_for = lambda *a, **k: {}
        self.api._catalog_for = lambda *a: {'G/A': {}}
        self.logs = []
        self.api.log = self.logs.append

    def test_guard_in_install_update_and_bulk(self):
        raw = '{app}/Mods/G/A/x.scr'
        rel = 'Mods/G/A/x.scr'
        sha = 'a' * 64
        base = {raw: {'sha256': sha}}
        main = {'id': 'G/A', 'files': {'code': base, 'assets': {}}}
        for expected, winner in [(sha, 'f' * 64), ('b' * 64, sha), (None, 'f' * 64)]:
            with self.subTest(expected=expected):
                self.logs.clear()
                meta = {'sha256': 'f' * 64}
                if expected:
                    meta['base_sha256'] = expected
                fork = {(rel if expected else raw): meta}
                desc = {'id': 'G/A', 'files': {'code': fork, 'assets': {}}}
                self.api._fork_manifest = lambda *a: fork if a[-1] == 'code' else {}
                with patch.object(core, '_load_manifest', return_value=base):
                    ff, _ = self.api._fork_unit_overlay('redux', 'fixes')
                self.assertEqual(core.published_files(base, {}, ff)['G/A/x.scr'], winner)
                with patch.object(core, 'descriptor_for', return_value=desc), \
                     patch.object(core, 'load_chunk_index', return_value={}):
                    updated, _ = self.api._overlay_theirs(main, None)
                with patch.object(core, 'descriptor_for', side_effect=[desc, main]):
                    installed, _ = self.api._overlay('G/A')
                for d in [updated, installed]:
                    self.assertEqual(d['files']['code'], {raw: {'sha256': winner}} if winner == sha
                                     else {raw: meta})
                self.assertEqual(bool(self.logs), winner == sha)
                self.assertEqual(base[raw]['sha256'], sha)

    def test_missing_base_and_unknown_exe(self):
        self.assertFalse(core.overlay_matches({'base_sha256': 'a' * 64}, None, 'x', self.logs.append))
        self.assertTrue(self.logs)
        rule = dict(id='exe', kind='mod_exe', mods=[dict(name='A', path_hint='G/A')],
                    severity='fatal', reason='locked', allowed_exe_sha256=['a' * 64])
        with tempfile.TemporaryDirectory() as tmp:
            mods = Path(tmp) / 'Mods'
            self.assertEqual([], core.registry_issues({'entries': [rule]}, ['H/A'], mods))
            self.assertIn('Rangers.exe', core.registry_issues({'entries': [rule]}, ['G/A'], mods)[0]['text'])

    def test_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            mods = Path(tmp) / 'Mods'
            exe = mods.parent / 'Rangers.exe'
            exe.write_bytes(b'good')
            pair = dict(id='pair', kind='mod_pair', mods=[dict(name='A'), dict(name='B')],
                        severity='fatal', reason='pair reason', unless_patch='p')
            group = dict(pair, id='set', kind='mod_set', mods=pair['mods'] + [dict(name='C')])
            lock = dict(id='exe', kind='mod_exe', mods=[dict(name='A')], severity='warn',
                        reason='exe reason', allowed_exe_sha256=[hashlib.sha256(b'good').hexdigest()])
            reg = {'entries': [pair, group, lock]}
            active = ['G/A', 'G/B']
            issues = core.registry_issues(reg, active, mods)
            self.assertEqual([(i['severity'], i['reason']) for i in issues], [('fatal', 'pair reason')])
            self.assertEqual(len(core.registry_issues(reg, active + ['G/C'], mods)), 2)
            self.assertFalse(core.registry_issues(reg, active, mods, active_patches=['p']))
            file = mods / 'G/A/x.scr'
            file.parent.mkdir(parents=True)
            reg['patch_files'] = {'p': [{'file': 'Mods/G/A/x.scr', 'sha256': lock['allowed_exe_sha256'][0]}]}
            file.write_bytes(b'old')
            self.assertEqual(len(core.registry_issues(reg, active, mods)), 1)
            file.write_bytes(b'good')
            self.assertFalse(core.registry_issues(reg, active, mods))
            exe.write_bytes(b'other')
            self.api.profile = {'enabled': active}
            self.api._mods_dir = lambda: mods
            self.api._name_of = lambda m: m.split('/')[-1]
            self.api._get_packs = lambda tok: {}
            self.api._disk_mods = lambda: active
            self.api._catalog_cache = {}
            with patch.object(core, 'repo_file_bytes', return_value=json.dumps(reg).encode()):
                result = self.api.check_compat()
            self.assertIn(('warn', 'exe reason'), [(i.get('severity'), i.get('reason'))
                                                   for i in result['items']])
            with patch.object(core, 'repo_file_bytes', side_effect=FileNotFoundError):
                self.assertFalse(self.api._registry_issues(active))

    def test_overlay_fails_closed_when_main_descriptor_fails(self):
        # F1230-la-d2-1 (AGY-D2-2): форк без base_sha256 не должен возвращаться при сбое main
        fork_desc = {'id': 'G/A', 'files': {'code': {'Mods/G/A/fix.scr': {'sha256': 'f' * 64}}, 'assets': {}}}
        with patch.object(core, 'descriptor_for', side_effect=[fork_desc, None]):
            desc, idx = self.api._overlay('G/A')
        self.assertIsNone(desc)
        self.assertIsNone(idx)

    def test_case_insensitive_fork_overlays(self):
        # F1230-la-d2-5 / RL-3: симметрия выбора файла форка во всех трёх ветках
        # (merge_descriptors, overlay_manifest/published_files, _overlay_theirs)
        # как с base_sha256, так и без него, включая добавление файла при разном регистре корня.
        sha = 'a' * 64
        fsha = 'f' * 64
        nsha = 'e' * 64
        mi_sha = '1' * 64
        main_raw = 'Mods/G/A/X.dat'
        fork_raw = 'mods/g/a/x.dat'
        new_fork_raw = 'mods/g/a/new.dat'
        base = {
            'Mods/G/A/ModuleInfo.txt': {'sha256': mi_sha},
            main_raw: {'sha256': sha},
        }
        main = {'id': 'G/A', 'files': {'code': base, 'assets': {}}}

        # 1) Условное исправление (с верным base_sha256)
        fmeta_guarded = {'sha256': fsha, 'base_sha256': sha}
        fork_guarded = {fork_raw: fmeta_guarded}
        fork_desc_g = {'id': 'G/A', 'files': {'code': fork_guarded, 'assets': {}}}
        merged_g = core.merge_descriptors([fork_desc_g, main], log=lambda *_: None)
        with patch.object(core, 'descriptor_for', return_value=fork_desc_g), \
             patch.object(core, 'load_chunk_index', return_value={}):
            updated_g, _ = self.api._overlay_theirs(main, None)
        self.api._fork_manifest = lambda *a: fork_guarded if a[-1] == 'code' else {}
        with patch.object(core, '_load_manifest', return_value=base):
            ff_g, _ = self.api._fork_unit_overlay('redux', 'fixes')
        pub_g = core.published_files(base, {}, ff_g)
        self.assertEqual(merged_g['files']['code'][main_raw]['sha256'], fsha)
        self.assertNotIn(fork_raw, merged_g['files']['code'])
        self.assertEqual(updated_g['files']['code'][main_raw]['sha256'], fsha)
        self.assertNotIn(fork_raw, updated_g['files']['code'])
        self.assertEqual(pub_g['G/A/X.dat'], fsha)
        self.assertEqual(len(pub_g), 2)

        # 2) Безусловное исправление (без base_sha256) + добавление нового файла под корнем в другом регистре
        fmeta_plain = {'sha256': fsha}
        fork_plain = {fork_raw: fmeta_plain, new_fork_raw: {'sha256': nsha}}
        fork_desc_p = {'id': 'G/A', 'files': {'code': fork_plain, 'assets': {}}}
        merged_p = core.merge_descriptors([fork_desc_p, main], log=lambda *_: None)
        with patch.object(core, 'descriptor_for', return_value=fork_desc_p), \
             patch.object(core, 'load_chunk_index', return_value={}):
            updated_p, _ = self.api._overlay_theirs(main, None)
        ov_man = core.overlay_manifest(
            {'Mods/G/A/ModuleInfo.txt': (mi_sha, 'code'), main_raw: (sha, 'code')},
            {fork_raw: (fsha, 'code'), new_fork_raw: (nsha, 'code')},
        )
        pub_p = core.published_files(base, {}, {fork_raw: (fsha, 'code'), new_fork_raw: (nsha, 'code')})
        # Все три ветки оставляют ровно 1 ключ для X.dat (оригинальный) с байтами форка и добавляют new.dat
        self.assertEqual(merged_p['files']['code'][main_raw]['sha256'], fsha)
        self.assertNotIn(fork_raw, merged_p['files']['code'])
        self.assertEqual(merged_p['files']['code'][new_fork_raw]['sha256'], nsha)
        self.assertEqual(updated_p['files']['code'][main_raw]['sha256'], fsha)
        self.assertNotIn(fork_raw, updated_p['files']['code'])
        self.assertEqual(updated_p['files']['code'][new_fork_raw]['sha256'], nsha)
        self.assertEqual(ov_man[main_raw][0], fsha)
        self.assertNotIn(fork_raw, ov_man)
        self.assertEqual(ov_man[new_fork_raw][0], nsha)
        self.assertEqual(pub_p['G/A/X.dat'], fsha)
        self.assertEqual(pub_p['g/a/new.dat'], nsha)

    def test_registry_case_insensitive_and_catalog_fallback(self):
        # F1230-la-d1-3 (AGY-D1-3): регистронезависимый путь и SHA-256 в верхнем регистре
        with tempfile.TemporaryDirectory() as tmp:
            mods = Path(tmp) / 'Mods'
            p = mods / 'ShusRangers' / 'ShuMercs' / 'x.scr'
            p.parent.mkdir(parents=True)
            p.write_bytes(b'patched')
            sh = hashlib.sha256(b'patched').hexdigest().upper()
            self.assertTrue(core._installed_patch(
                [{'file': 'Mods/ShusRangers/ShuMercs/x.scr', 'sha256': sh}],
                mods, {'shusrangers/shumercs'},
            ))
            exe = mods.parent / 'Rangers.exe'
            exe.write_bytes(b'exe-ok')
            exe_sh = hashlib.sha256(b'exe-ok').hexdigest().upper()
            rule = dict(id='exe', kind='mod_exe', mods=[dict(name='MercName')],
                        severity='fatal', reason='locked', allowed_exe_sha256=[exe_sh])
            cat = {'ShusRangers/ShuMercs': {'name': 'MercName'}}
            self.assertEqual([], core.registry_issues({'entries': [rule]}, ['ShusRangers/ShuMercs'],
                                                      mods, catalog=cat))
            exe.write_bytes(b'exe-bad')
            self.assertEqual(1, len(core.registry_issues({'entries': [rule]}, ['ShusRangers/ShuMercs'],
                                                         mods, catalog=cat)))

    def test_check_compat_part_mods_not_base(self):
        # F1230-la-d2-6 (AGY-D2-4): part='mods' не считается базовыми файлами игры
        with tempfile.TemporaryDirectory() as tmp:
            mods = Path(tmp) / 'Mods'
            mods.mkdir()
            self.api.profile = {
                'mods': [{'type': 'camp', 'camp': 'redux', 'part': app.PART_MODS}],
                'enabled': [],
            }
            self.api._mods_dir = lambda: mods
            self.api._name_of = lambda m: m.split('/')[-1]
            self.api._get_packs = lambda tok: {}
            self.api._disk_mods = lambda: {}
            self.api._catalog_cache = {}
            self.api._registry_issues = lambda en: []
            rep = self.api.check_compat()
            warns = [i['text'] for i in rep['items'] if i['level'] == 'warn']
            self.assertTrue(any('нет базы' in w for w in warns), warns)
            self.api.profile['mods'] = [{'type': 'camp', 'camp': 'redux', 'part': app.PART_BASE}]
            rep_base = self.api.check_compat()
            warns_base = [i['text'] for i in rep_base['items'] if i['level'] == 'warn']
            self.assertFalse(any('нет базы' in w for w in warns_base), warns_base)
