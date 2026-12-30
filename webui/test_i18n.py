"""Language switching, safe substitutions and translated user workflows."""
import json
import re
import unittest
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

import app
import test_playwright as fixtures
from playwright.sync_api import sync_playwright


class HtmlStructure(HTMLParser):
    def __init__(self, value):
        super().__init__()
        self.tags = []
        self.feed(value)

    def handle_starttag(self, tag, attrs):
        self.tags.append(('start', tag, sorted((k, v) for k, v in attrs
                         if k not in ('title', 'placeholder', 'aria-label'))))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        self.tags.append(('end', tag))


class CatalogTest(unittest.TestCase):
    def test_translation_keeps_placeholders_and_html_controls(self):
        source = (Path(__file__).parent / 'web/en.js').read_text(encoding='utf-8')
        catalog = json.loads(source[source.index('{'):source.rindex('}') + 1])
        for original, translated in catalog.items():
            with self.subTest(original=original):
                self.assertTrue(translated.strip())
                self.assertEqual(Counter(re.findall(r'\{\d+\}', original)),
                                 Counter(re.findall(r'\{\d+\}', translated)))
                self.assertEqual(HtmlStructure(original).tags, HtmlStructure(translated).tags)
                self.assertIsNone(re.search('[А-Яа-яЁё]', translated))
        for required_key in (
            'Загрузка каталога…',
            'Ничего не найдено.',
            'Завершено с ошибками',
            'удалено {0} {1}',
            '⚠ Не удалось прочитать описи части паков ({0}) — часть обновлений может быть не видна.',
            '⚠ {0}: не удалось получить версию с сервера для авто-слияния — требуется ваше решение',
            'ОШИБКА сохранения состояния после обновления {0}: {1}',
            'ОШИБКА сохранения профиля после установки: {0}',
            'Идёт операция — профиль можно сменить после её окончания.',
            'Не удалось сохранить настройки: {0}',
            'Не удалось удалить файл профиля: {0}',
        ):
            self.assertIn(required_key, catalog)
            self.assertTrue(catalog[required_key].strip())

    def test_en_runtime_message_translations_via_node(self):
        # RL-21 / RL-22: реальные строки журнала и тоста переводятся LauncherI18n.message без русских остатков
        import shutil
        import subprocess
        node = shutil.which('node')
        if not node:
            self.skipTest('node not available')
        web_dir = (Path(__file__).parent / 'web').resolve()
        samples = [
            '⚠ Не удалось прочитать описи части паков (2) — часть обновлений может быть не видна.',
            '⚠ G/A/a.txt: не удалось получить версию с сервера для авто-слияния — требуется ваше решение',
            'ОШИБКА сохранения состояния после обновления G/A: locked',
            'ОШИБКА сохранения профиля после установки: locked',
            'удалено 1 файл',
            'удалено 3 файла',
            '⚠ G/A: снимок прошлой установки повреждён — ваши правки сохранены по умолчанию, проверьте конфликты.',
            'Идёт операция — профиль можно сменить после её окончания.',
        ]
        script = (
            "const fs = require('fs'), vm = require('vm'), path = require('path');\n"
            "const web = process.argv[1];\n"
            "const samples = JSON.parse(process.argv[2]);\n"
            "const ctx = { window: {}, document: { documentElement: {} }, NodeFilter: { SHOW_TEXT: 4 } };\n"
            "vm.createContext(ctx);\n"
            "vm.runInContext(fs.readFileSync(path.join(web, 'en.js'), 'utf8'), ctx);\n"
            "vm.runInContext(fs.readFileSync(path.join(web, 'i18n.js'), 'utf8'), ctx);\n"
            "ctx.window.LauncherI18n.setLanguage('en');\n"
            "const out = samples.map(s => ctx.window.LauncherI18n.message(s));\n"
            "process.stdout.write(JSON.stringify(out));\n"
        )
        proc = subprocess.run([node, '-e', script, str(web_dir), json.dumps(samples, ensure_ascii=False)],
                              capture_output=True, text=True, encoding='utf-8', check=True)
        translated = json.loads(proc.stdout)
        for src, tr in zip(samples, translated):
            with self.subTest(src=src):
                self.assertNotEqual(src, tr)
                self.assertIsNone(re.search('[А-Яа-яЁё]', tr), f'Untranslated Cyrillic in: {tr}')
        self.assertEqual(translated[4], 'removed 1 file')
        self.assertEqual(translated[5], 'removed 3 files')

    def test_js_pick_profile_and_save_settings_failure_handling(self):
        # RL-16 / RL-25: реальные обработчики pickProfile и saveSettings в app.js
        import shutil
        import subprocess
        node = shutil.which('node')
        if not node:
            self.skipTest('node not available')
        web_dir = (Path(__file__).parent / 'web').resolve()
        app_js = (web_dir / 'app.js').read_text(encoding='utf-8')
        # Извлечь функции pickProfile и saveSettings из настоящего app.js и прогнать с заглушками DOM/API
        script = (
            "const fs = require('fs'), vm = require('vm'), path = require('path');\n"
            "const src = fs.readFileSync(path.join(process.argv[1], 'app.js'), 'utf8');\n"
            "function extractFn(name) {\n"
            "  const re = new RegExp('async function ' + name + '\\\\([\\\\s\\\\S]*?\\\\n\\\\}');\n"
            "  const m = re.exec(src); if (!m) throw new Error('missing ' + name); return m[0];\n"
            "}\n"
            "const toasts = [], hidden = [], refreshed = [];\n"
            "const inputs = { setToken: { value: '' }, setGamePath: { value: 'D:/New' }, setRepo: { value: 'new/r' }, setBase: { value: 'redux' } };\n"
            "const ctx = {\n"
            "  STATE: { current_profile: 'old', profiles: ['old', 'next'] },\n"
            "  FORKS: [{ repo: 'f/1', token: '' }],\n"
            "  selected: new Set(['d:G/A']), activeIid: 'd:G/A', relMid: 'G/A',\n"
            "  $: id => inputs[id],\n"
            "  trUI: (s, ...v) => Array.isArray(s) ? s.map((p, i) => p + (i < v.length ? v[i] : '')).join('') : s,\n"
            "  toast: (msg, kind) => toasts.push([msg, kind]),\n"
            "  hide: id => hidden.push(id),\n"
            "  applyState: () => {}, renderRelList: () => {}, renderProfList: () => {},\n"
            "  refreshTree: () => refreshed.push(1),\n"
            "  api: () => ({\n"
            "    switch_profile: async () => ({ current_profile: 'old', ok: false, busy: true, error: 'busy' }),\n"
            "    save_settings: async () => ({ ok: false, error: 'write failed' }),\n"
            "  }),\n"
            "};\n"
            "vm.createContext(ctx);\n"
            "vm.runInContext(extractFn('pickProfile') + '\\n' + extractFn('saveSettings'), ctx);\n"
            "(async () => {\n"
            "  await ctx.pickProfile('next');\n"
            "  const afterPick = { cur: ctx.STATE.current_profile, sel: ctx.selected.size, active: ctx.activeIid, toasts: toasts.slice() };\n"
            "  toasts.length = 0;\n"
            "  await ctx.saveSettings();\n"
            "  const afterSave = { hidden: hidden.slice(), toasts: toasts.slice(), refreshed: refreshed.length };\n"
            "  process.stdout.write(JSON.stringify({ afterPick, afterSave }));\n"
            "})();\n"
        )
        proc = subprocess.run([node, '-e', script, str(web_dir)],
                              capture_output=True, text=True, encoding='utf-8', check=True)
        res = json.loads(proc.stdout)
        # RL-25: при busy=True выделение не сброшено, показан красный тост, профиль остался 'old'
        self.assertEqual(res['afterPick']['cur'], 'old')
        self.assertEqual(res['afterPick']['sel'], 1)
        self.assertEqual(res['afterPick']['active'], 'd:G/A')
        self.assertEqual(res['afterPick']['toasts'], [['busy', 'err']])
        # RL-16: при ошибке save_settings форма не закрыта, показан красный тост
        self.assertEqual(res['afterSave']['hidden'], [])
        self.assertEqual(res['afterSave']['refreshed'], 0)
        self.assertEqual(res['afterSave']['toasts'], [['write failed', 'err']])

    def test_language_is_saved_and_native_file_filters_follow_it(self):
        api = app.Api.__new__(app.Api)
        api.config = {}
        saved = []
        api._save_config = lambda: saved.append(dict(api.config))
        self.assertFalse(api.set_language('unknown')['ok'])
        self.assertEqual(saved, [])
        self.assertTrue(api.set_language('en')['ok'])
        self.assertEqual(saved[-1]['language'], 'en')
        self.assertEqual(api._file_types('Профиль (*.json)', 'Все файлы (*.*)'),
                         ('Profile (*.json)', 'All files (*.*)'))
        api.set_language('ru')
        self.assertEqual(api._file_types('Текстовый файл (*.txt)'), ('Текстовый файл (*.txt)',))


class EnglishUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, _ = fixtures.start_server(0)
        cls.url = 'http://127.0.0.1:' + str(cls.server.server_port)
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        previous = dict(fixtures.MOCK_DISPATCH)
        self.addCleanup(lambda: (fixtures.MOCK_DISPATCH.clear(), fixtures.MOCK_DISPATCH.update(previous)))
        self.state = fixtures._mock_state()
        fixtures.MOCK_DISPATCH['get_state'] = lambda args: self.state
        fixtures.MOCK_DISPATCH['set_language'] = lambda args: (self.state.update(language=args[0]) or {'ok': True})
        self.page = self.browser.new_page(viewport={'width': 1024, 'height': 768})
        self.addCleanup(self.page.close)
        fixtures.init_page(self.page, self.url)

    def switch(self, language):
        self.page.evaluate('openSettings()')
        self.page.locator('#setLanguage').select_option(language)
        self.page.wait_for_function('language => document.documentElement.lang === language', arg=language)
        self.page.wait_for_function('!document.getElementById("settingsOverlay").classList.contains("hidden")')

    def test_universe_mercs_search_and_confirmation(self):
        calls = []
        names = ['ShuMercs', 'ShuMercsHQ', 'RiseOfTheProtectorate', 'ProtNotSoMiniIcons']
        pack = {'id': 'author:universe_mercs', 'name': 'Universe Mercs',
                'authorPack': True, 'desc': ', '.join(names), 'revision': 'main'}
        fixtures.MOCK_DISPATCH['get_all_mods'] = lambda args: {'ok': True, 'mods': [pack]}
        fixtures.MOCK_DISPATCH['install_universe_mercs'] = lambda args: (
            calls.append(args) or {'ok': True})
        self.page.locator('#addBtn').click()
        self.page.locator('#addModeSeg [data-amode="search"]').click()
        button = self.page.locator('[data-id="author:universe_mercs"]')
        for query in ['Universe Mercs', *names]:
            self.page.locator('#addSearchInp').fill(query.lower())
            button.wait_for(state='visible', timeout=3000)
        button.click()
        self.page.locator('#addOkBtn').click()
        self.page.locator('#confirmBody').wait_for(state='visible', timeout=3000)
        body = self.page.locator('#confirmBody').inner_text()
        for text in [*names, 'ZelDomiks', 'AMod_Invaders', 'Rangers.exe', 'DLL']:
            self.assertIn(text, body)
        self.assertEqual(calls, [])
        self.page.locator('#confirmCancel').click()
        self.assertEqual(calls, [])
        self.page.locator('#addOkBtn').click()
        self.page.locator('#confirmOk').click()
        self.page.locator('#addOverlay').wait_for(state='hidden', timeout=3000)
        self.assertEqual(calls, [[pack['revision']]])

    def test_switch_persists_and_restores_russian(self):
        self.switch('en')
        self.assertIn('Add mod', self.page.locator('#addBtn').inner_text())
        self.assertIn('GB', self.page.locator('#queueLbl').inner_text())
        self.assertIsNone(re.search('[А-Яа-яЁё]', self.page.locator('#settingsOverlay').inner_text().replace('Русский', '')))
        self.page.reload()
        self.page.evaluate("window.dispatchEvent(new Event('pywebviewready'))")
        fixtures.wait_tree(self.page)
        self.assertEqual(self.page.locator('html').get_attribute('lang'), 'en')
        self.assertIn('Add mod', self.page.locator('#addBtn').inner_text())
        self.switch('ru')
        self.assertIn('Добавить мод', self.page.locator('#addBtn').inner_text())

    def test_status_logs_and_values_have_separate_languages(self):
        self.switch('en')
        row = self.page.locator('.leaf[data-mid="FairansVision/FairansBalance"]')
        self.assertIn('update', row.locator('.badge').inner_text())
        self.assertIn('Любимое', row.inner_text())
        self.page.evaluate("appendLog('Установка закончена. Обработано пунктов набора: 12.', 'ok'); onOpBegin(); onOpPaused({paused:true})")
        self.assertIn('Installation complete. Processed 12 profile items.', self.page.locator('#logBox').inner_text())
        self.assertIn('Resume', self.page.locator('#pauseBtn').inner_text())
        cases = [
            ('Моду «Ошибка» нужен «МодДва», которого нет ни в профиле, ни в каталоге, ни на диске.', 'Mod “Ошибка” requires “МодДва”, which is absent from the profile, catalogue and disk.'),
            ('Папка игры недоступна: D:\\Игры\\Ошибка\nПроверьте, что диск подключён и путь верный, затем повторите.', 'Game folder unavailable: D:\\Игры\\Ошибка\nCheck the drive connection and path, then try again.'),
            ('Проверка закончена: обновить можно 2 мода.', 'Check complete: 2 mods can be updated.'),
        ]
        for original, translated in cases:
            with self.subTest(original=original):
                self.assertEqual(self.page.evaluate('value => uiMessage(value)', original), translated)

    def test_full_and_basic_tours_are_english_and_fit_at_large_scale(self):
        self.switch('en')
        self.page.evaluate("hide('settingsOverlay'); STATE.ui_scale=160; STATE.text_scale=170; applyView()")
        for tour in ['basic', 'full']:
            self.page.evaluate('tour => startTour(tour)', tour)
            for _ in range(self.page.evaluate('tourSteps.length')):
                self.page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
                self.assertIsNone(re.search('[А-Яа-яЁё]', self.page.locator('#tourTip').inner_text()))
                box = self.page.locator('#tourNext').bounding_box()
                self.assertGreaterEqual(box['y'], 0)
                self.assertLessEqual(box['y'] + box['height'], 769)
                self.page.locator('#tourNext').click()

    def test_silent_update_summary_translates_counts_and_keeps_mod_name(self):
        self.switch('en')
        self.page.evaluate("onMergeSilent({text:'МойМод обновлён', sub:'обновлено 2 файла · добавлено 1 файл', sub_parts:['обновлено 2 файла','добавлено 1 файл']})")
        text = self.page.locator('.toast').last.inner_text()
        self.assertIn('МойМод updated', text)
        self.assertIn('updated 2 files', text)
        self.assertIn('added 1 file', text)

    def test_update_decisions_and_plan_translate_without_changing_paths(self):
        self.switch('en')
        self.page.evaluate("hide('settingsOverlay'); onMergePlan({id:'МойМод', summary:{}, labels:{add:'➕ добавляется новый файл'}, groups:{add:['Папка/Файл.txt']}, conflicts:[{status:'conflict_text', relpath:'Папка/Файл.txt', display:'Папка/Файл.txt', default:'mine', options:[{code:'mine',label:'оставить мой'},{code:'theirs',label:'взять новый'}]}]})")
        body = self.page.locator('#mergeOverlay').inner_text()
        self.assertIn('keep mine', body)
        self.assertIn('Папка/Файл.txt', body)
        self.assertNotIn('и вы, и мод', body)
        self.page.evaluate("hide('mergeOverlay'); onPreviewPlan({id:'МойМод', files:[{status:'add', path:'Папка/Файл.txt', source:'developer', new_size:2048}], summary:{add:1}}); show('planOverlay')")
        body = self.page.locator('#planOverlay').inner_text()
        self.assertIn('ACTION', body)
        self.assertIn('Папка/Файл.txt', body)
        self.assertNotIn('добавится', body)


if __name__ == '__main__':
    unittest.main()
