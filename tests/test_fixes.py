import asyncio
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zipfile import ZipFile

from PIL import Image, ImageDraw
from playwright.async_api import async_playwright

import main
from exporter import export_epub, export_txt, save_chapter
from gui import CiweimaoApp
from browser import apply_reader_font_size


class FixTests(unittest.IsolatedAsyncioTestCase):
    def test_epub_slices_avoid_ink_and_preserve_every_pixel(self):
        for background, ink in [('white', 'black'), ('black', 'white')]:
            with self.subTest(background=background), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                image = Image.new('RGB', (800, 3200), background)
                draw = ImageDraw.Draw(image)
                for top in (1180, 2380):
                    draw.rectangle((30, top, 770, top + 45), fill=ink)
                source = io.BytesIO()
                image.save(source, 'PNG')
                folder = root / 'chapters'
                chapter = dict(id='1', title='test')
                save_chapter(folder, chapter, image=source.getvalue())
                path, _ = export_epub(dict(id='100', title='test'), [chapter], folder, root)
                with ZipFile(path) as archive:
                    slices = []
                    for name in archive.namelist():
                        if name.startswith('OEBPS/images/'):
                            with Image.open(io.BytesIO(archive.read(name))) as part:
                                slices.append(part.copy())
                combined = Image.new('RGB', image.size)
                top = 0
                for part in slices:
                    combined.paste(part, (0, top))
                    top += part.height
                    if top < image.height:
                        self.assertEqual(image.getpixel((40, top - 1)), image.getpixel((0, 0)))
                        self.assertEqual(image.getpixel((40, top)), image.getpixel((0, 0)))
                self.assertEqual(top, image.height)
                self.assertEqual(combined.tobytes(), image.tobytes())

    async def test_real_edge_restores_cookie_after_cancellation(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel='msedge', headless=True)
            try:
                context = await browser.new_context()
                original = dict(name='bookReadTheme', value='default,0,16,0,0,0',
                                domain='www.ciweimao.com', path='/', secure=True, sameSite='Strict')
                await context.add_cookies([original])
                before = await context.cookies('https://www.ciweimao.com')
                ready = asyncio.Event()
                async def work():
                    async with apply_reader_font_size(context, 28):
                        ready.set()
                        await asyncio.sleep(60)
                task = asyncio.create_task(work())
                await ready.wait()
                self.assertIn(',28,', (await context.cookies('https://www.ciweimao.com'))[0]['value'])
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(await context.cookies('https://www.ciweimao.com'), before)
            finally:
                await browser.close()

    async def test_cancel_removes_temporary_cookie_when_original_was_absent(self):
        context = AsyncMock()
        context.cookies.return_value = []
        ready = asyncio.Event()
        async def work():
            async with apply_reader_font_size(context, 28):
                ready.set()
                await asyncio.sleep(60)
        task = asyncio.create_task(work())
        await ready.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        context.clear_cookies.assert_awaited_once_with(name='bookReadTheme')

    async def test_failed_refresh_keeps_old_content_but_reports_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chapter = dict(id='1', title='test', url='https://www.ciweimao.com/chapter/1')
            book = dict(id='100', title='test', author='')
            folder = root / '100' / 'chapters'
            buffer = io.BytesIO()
            Image.new('RGB', (800, 1200), 'white').save(buffer, 'PNG')
            save_chapter(folder, chapter, image=buffer.getvalue())
            failures = {'1': 'refresh failed'}
            epub, missing = export_epub(book, [chapter], folder, root, failures)
            self.assertEqual(missing, 0)
            self.assertIn('未完整', epub.name)
            with ZipFile(epub) as archive:
                self.assertIn('【使用旧缓存】', archive.read('OEBPS/chapter-1.xhtml').decode())
            txt, missing = export_txt(book, [chapter], folder, root, failures,
                                      ocr_fn=lambda *args: ['old content'])
            self.assertIn('未完整', txt.name)
            self.assertIn('【使用旧缓存】', txt.read_text(encoding='utf-8'))
            self.assertIn('old content', txt.read_text(encoding='utf-8'))

            context = AsyncMock()
            context.pages = [AsyncMock()]
            playwright = MagicMock()
            playwright.chromium.launch_persistent_context = AsyncMock(return_value=context)
            manager = MagicMock()
            manager.__aenter__ = AsyncMock(return_value=playwright)
            manager.__aexit__ = AsyncMock(return_value=False)
            args = SimpleNamespace(url='https://www.ciweimao.com/book/100', output=root,
                profile=root / 'profile', headless=True, no_prompt=True, start=1, limit=None,
                font_size=0, workers=1, delay=1, force_redownload_images=True,
                txt_only=False, txt=False)
            with patch.object(main, 'async_playwright', return_value=manager), \
                 patch.object(main, 'logged_in', AsyncMock(return_value=True)), \
                 patch.object(main, 'discover', AsyncMock(return_value=(book, [chapter]))), \
                 patch.object(main, 'download', AsyncMock(return_value=failures)):
                self.assertEqual(await main.run(args), 2)

    def test_gui_stop_requests_cleanup_before_termination(self):
        app = SimpleNamespace(process=MagicMock(), _stopping=False,
            _append_log=MagicMock(), status_label=MagicMock(), after=MagicMock())
        app.process.poll.return_value = None
        CiweimaoApp._stop(app)
        app.process.stdin.write.assert_called_once_with('STOP\n')
        app.process.terminate.assert_not_called()

    def test_gui_close_waits_for_cleanup(self):
        app = SimpleNamespace(process=MagicMock(), _closing=False, _stop=MagicMock(),
                              destroy=MagicMock())
        app.process.poll.return_value = None
        CiweimaoApp._on_close(app)
        app._stop.assert_called_once()
        app.destroy.assert_not_called()

    def test_force_stop_only_terminates_the_original_process(self):
        original = MagicMock()
        original.poll.return_value = None
        app = SimpleNamespace(process=original, _append_log=MagicMock())
        CiweimaoApp._force_stop(app, original)
        original.terminate.assert_called_once()
        original.terminate.reset_mock()
        app.process = MagicMock()
        CiweimaoApp._force_stop(app, original)
        original.terminate.assert_not_called()

    def test_stop_subprocess_restores_font_cookie(self):
        script = '''
import asyncio
from unittest.mock import AsyncMock
from browser import apply_reader_font_size
from control import start_control
async def work():
    start_control()
    context = AsyncMock()
    original = {'name':'bookReadTheme','value':'default,0,14,0,0,0','domain':'www.ciweimao.com','path':'/'}
    context.cookies.return_value = [original]
    try:
        async with apply_reader_font_size(context, 28):
            print('READY', flush=True)
            await asyncio.sleep(60)
    finally:
        assert context.add_cookies.call_args.args[0][0]['value'] == original['value']
        print('RESTORED', flush=True)
try:
    asyncio.run(work())
except asyncio.CancelledError:
    raise SystemExit(130)
'''
        env = dict(os.environ, CIWEIMAO_GUI_CONTROL='1', PYTHONIOENCODING='utf-8')
        process = subprocess.Popen([sys.executable, '-u', '-c', script], cwd=Path(__file__).resolve().parents[1],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8')
        try:
            self.assertEqual(process.stdout.readline().strip(), 'READY')
            stdout, stderr = process.communicate('STOP\n', timeout=15)
            self.assertIn('RESTORED', stdout)
            self.assertEqual(process.returncode, 130, stderr)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate()


if __name__ == '__main__':
    unittest.main()
