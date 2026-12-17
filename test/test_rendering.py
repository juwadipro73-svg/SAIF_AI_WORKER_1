import importlib
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'worker'))
for key in ('FIREBASE_DB_URL', 'FIREBASE_DB_SECRET', 'USER_ID', 'JOB_ID', 'TASK_TYPE'):
    os.environ.setdefault(key, 'test')
runner = importlib.import_module('runner')


class RunnerTests(unittest.TestCase):
    def test_subprocess_timeout_even_if_output_closes(self):
        with self.assertRaisesRegex(RuntimeError, 'timed out'):
            runner.run([sys.executable, '-c', 'import os,time; os.close(1); os.close(2); time.sleep(10)'], timeout=0.2)

    def test_subprocess_timeout_kills_active_output(self):
        with patch('builtins.print'):
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                runner.run([sys.executable, '-c', 'import time\nwhile True: print("line", flush=True); time.sleep(.001)'], timeout=0.2)

    def test_invalid_zip_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            source = pathlib.Path(d) / 'bad.zip'
            source.write_bytes(b'not an archive')
            with self.assertRaisesRegex(ValueError, 'valid ZIP'):
                runner.safe_extract(source, pathlib.Path(d) / 'extract')

    def test_motion_accepts_raw_html_and_selects_default_fps(self):
        with tempfile.TemporaryDirectory() as d, patch.object(runner, 'WORK', pathlib.Path(d)):
            def download(file_id, destination, token):
                destination.write_text('<!doctype html><canvas></canvas>', encoding='utf8')
                return destination
            with patch.object(runner, 'download_drive', side_effect=download), patch.object(runner, 'run') as run, \
                 patch.object(runner, 'check_duration'):
                runner.render_motion_graphics({'bundleFileId':'a', 'durationSec':31}, {}, pathlib.Path(d) / 'out.mp4')
                self.assertEqual((pathlib.Path(d) / 'motion/index.html').read_text(), '<!doctype html><canvas></canvas>')
                self.assertEqual(run.call_args.kwargs['env']['FPS'], '24')
                self.assertNotIn('FRAMES_DIR', run.call_args.kwargs['env'])

    def test_motion_zip_and_explicit_fps(self):
        with tempfile.TemporaryDirectory() as d, patch.object(runner, 'WORK', pathlib.Path(d)):
            def download(file_id, destination, token):
                with zipfile.ZipFile(destination, 'w') as z: z.writestr('index.html', '<html></html>')
                return destination
            with patch.object(runner, 'download_drive', side_effect=download), patch.object(runner, 'run') as run, \
                 patch.object(runner, 'check_duration'):
                runner.render_motion_graphics({'bundleFileId':'a', 'durationSec':31, 'fps': 30}, {}, pathlib.Path(d) / 'out.mp4')
                self.assertEqual(run.call_args.kwargs['env']['FPS'], '30')

    def test_motion_rejects_non_html_non_zip(self):
        with tempfile.TemporaryDirectory() as d, patch.object(runner, 'WORK', pathlib.Path(d)):
            def download(file_id, destination, token):
                destination.write_bytes(b'not html or zip')
                return destination
            with patch.object(runner, 'download_drive', side_effect=download), self.assertRaisesRegex(ValueError, 'neither'):
                runner.render_motion_graphics({'bundleFileId':'a', 'durationSec':1}, {}, pathlib.Path(d) / 'out.mp4')


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg and ffprobe required')
class FFmpegIntegrationTests(unittest.TestCase):
    def test_stitch_image_silent_clip_and_audio_clip(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            ffmpeg = shutil.which('ffmpeg')
            def make(*args):
                subprocess.run([ffmpeg, '-v', 'error', '-y', *args], check=True, timeout=30)
            image, silent, voiced = root/'img.jpg', root/'silent.mp4', root/'voiced.mp4'
            make('-f','lavfi','-i','color=c=red:s=320x240:r=30','-frames:v','1',str(image))
            make('-f','lavfi','-i','color=c=blue:s=320x240:r=30:d=0.5','-c:v','libx264','-pix_fmt','yuv420p',str(silent))
            make('-f','lavfi','-i','color=c=green:s=320x240:r=30:d=0.5','-f','lavfi','-i','sine=frequency=440:duration=0.5',
                 '-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac','-shortest',str(voiced))
            music = root/'music.wav'
            make('-f','lavfi','-i','sine=frequency=330:duration=0.25',str(music))
            sources = {'image':image, 'silent':silent, 'voice':voiced, 'music':music}
            payload = {'durationSec': 3, 'assets': [
                {'fileId':'image','type':'image','durationSec':0.5,'order':0},
                {'fileId':'silent','type':'video','order':1},
                {'fileId':'voice','type':'video','order':2},
                {'fileId':'music','type':'audio','order':3}]}
            work = root/'work'; work.mkdir()
            def download(file_id, destination, token):
                shutil.copy(sources[file_id], destination)
                return destination
            output = work/'final.mp4'
            with patch.object(runner, 'WORK', work), patch.object(runner, 'download_drive', side_effect=download):
                runner.compile_video_assets(payload, {}, output)
                runner.validate_final_video(output)
                self.assertAlmostEqual(runner.check_duration(output), 1.5, delta=0.15)

    def test_pipe_encoder_with_mock_playwright_frames(self):
        if not shutil.which('node'): self.skipTest('node required')
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            screenshot = root/'frame.jpg'
            subprocess.run([shutil.which('ffmpeg'), '-v', 'error', '-y', '-f', 'lavfi', '-i',
                            'color=c=red:s=320x240:r=30', '-frames:v', '1', str(screenshot)], check=True, timeout=30)
            module = root/'playwright'; module.mkdir()
            (module/'index.js').write_text("const fs=require('fs'); exports.chromium={launch:async()=>({newPage:async()=>({goto:async()=>{},evaluate:async()=>{},screenshot:async()=>fs.readFileSync(process.env.FRAME)}),close:async()=>{}})};")
            html = root/'index.html'; html.write_text('<html></html>')
            audio = root/'audio.wav'
            subprocess.run([shutil.which('ffmpeg'), '-v', 'error', '-y', '-f', 'lavfi', '-i',
                            'sine=frequency=330:duration=0.2', str(audio)], check=True, timeout=30)
            out = root/'out.mp4'
            env = os.environ.copy(); env.update({'NODE_PATH': str(root), 'FRAME':str(screenshot), 'HTML_FILE':str(html),
                'OUTPUT_FILE':str(out), 'WIDTH':'320', 'HEIGHT':'240', 'FPS':'24', 'FRAME_COUNT':'12',
                'FFMPEG':shutil.which('ffmpeg'), 'AUDIO_FILE':str(audio)})
            subprocess.run(['node', str(pathlib.Path(runner.__file__).with_name('capture-motion.cjs'))],
                           env=env, check=True, timeout=30)
            runner.validate_final_video(out)
            self.assertGreater(runner.check_duration(out), 0.4)

    def test_pipe_encoder_failure_does_not_hang(self):
        if not shutil.which('node'): self.skipTest('node required')
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            module = root/'playwright'; module.mkdir()
            (module/'index.js').write_text("exports.chromium={launch:async()=>({newPage:async()=>({goto:async()=>{},evaluate:async()=>{},screenshot:async()=>Buffer.alloc(4096)}),close:async()=>{}})};")
            encoder = root/'ffmpeg'; encoder.write_text('#!/bin/sh\nexit 2\n'); encoder.chmod(0o755)
            html = root/'index.html'; html.write_text('<html></html>')
            env = os.environ.copy(); env.update({'NODE_PATH':str(root), 'HTML_FILE':str(html), 'OUTPUT_FILE':str(root/'out.mp4'),
                'WIDTH':'320', 'HEIGHT':'240', 'FPS':'24', 'FRAME_COUNT':'300', 'FFMPEG':str(encoder), 'AUDIO_FILE':''})
            result = subprocess.run(['node', str(pathlib.Path(runner.__file__).with_name('capture-motion.cjs'))],
                                    env=env, capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)


if __name__ == '__main__': unittest.main()
