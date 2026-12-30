"""Offline release checks. No executable build needed."""
import ast
import unittest
from pathlib import Path
from unittest.mock import patch

import make_notices as notices


class NoticesTests(unittest.TestCase):
    def test_license_names(self):
        root = Path('example.dist-info/licenses')
        for name in ('LICENSE-APACHE', 'LICENSE-MIT.txt', 'COPYING-MIT', 'NOTICE_EXTRA', 'NOTICE-abc',
                     'AUTHORS.md', 'License_BSD.txt'):
            self.assertTrue(notices.license_file(root / name), name)
        self.assertFalse(notices.license_file(root / 'licensed.py'))
        self.assertFalse(notices.license_file(Path('pkg/LICENSE-MIT')))

    def test_webview2_version_mismatch_and_absent_core(self):
        with patch.object(notices, 'dll_version', return_value='1.0.0.1'):
            with self.assertRaisesRegex(ValueError, 'WebView2.*1.0.0.1'):
                notices.check_webview2()
        with patch.object(notices, 'distribution') as dist:
            dist.return_value.files = []
            with self.assertRaisesRegex(ValueError, 'Missing WebView2'):
                notices.check_webview2()

    def test_generated_file(self):
        text = notices.OUTPUT.read_text(encoding='utf-8')
        self.assertEqual(text, notices.render())
        for component in (*notices.PACKAGES, 'CPython', 'OpenSSL License', 'libffi',
                          'Microsoft WebView2 SDK', 'Golos', 'Benedikt Reinartz',
                          'Jonathan Tushman', 'the contributors of the Python.NET project'):
            self.assertIn(component + ' ' if component in notices.PACKAGES else component, text)
        self.assertIn("('THIRD_PARTY_NOTICES.txt', '.')",
                      (notices.HERE / 'SRModsLauncher.spec').read_text(encoding='utf-8'))

    def test_missing_component(self):
        with self.assertRaisesRegex(ValueError, 'unlisted'):
            notices.check_analysis([('mod', 'python/site-packages/unlisted/a.py', 'PYMODULE')])

    def test_saved_analysis_if_available(self):
        toc = notices.HERE / 'build/SRModsLauncher/Analysis-00.toc'
        if toc.exists():
            groups = ast.literal_eval(toc.read_text(encoding='utf-8'))
            notices.check_analysis(entry for group in groups if isinstance(group, list)
                                   for entry in group if isinstance(entry, tuple) and len(entry) == 3)


if __name__ == '__main__':
    unittest.main()

