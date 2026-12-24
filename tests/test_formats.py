"""用临时音频验证格式检测、菜单确认和原件保护。"""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from audio_toolkit import formats, menu, media, m4a
from audio_toolkit.filetimes import file_times, stamp
from tests.test_music import synth


@unittest.skipUnless(os.name == 'nt', 'Windows 文件时间')
class FormatTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.music = self.root / 'music'
        self.music.mkdir()
        self.backups = self.root / 'backups'
        self.reports = self.root / 'reports'

    def finish(self, items, confirmed=True):
        return formats.finish(self.music, items, confirmed=confirmed, reports=self.reports,
                              backups=self.backups)

    def test_menu_one_preview_confirm_and_repeat(self):
        song = self.music / '子目录' / '未整理.mp3'
        synth(song, '-c:a', 'aac', '-f', 'mp4')
        original, times = song.read_bytes(), file_times(song)
        output = io.StringIO()
        finish = formats.finish
        def isolated(*args, **kw):
            return finish(*args, **kw, reports=self.reports, backups=self.backups)
        with patch.object(formats, 'finish', side_effect=isolated), redirect_stdout(output):
            with patch('builtins.input', side_effect=['1', '', '0']):
                menu.run(self.music)
            self.assertIn('[1]  格式检测与修复', output.getvalue())
            self.assertIn('未整理.mp3 → 未整理.m4a', output.getvalue())
            self.assertFalse(self.backups.exists())
            self.assertEqual(song.read_bytes(), original)
            with patch('builtins.input', side_effect=['1', 'y', '1', '0']):
                menu.run(self.music)
        self.assertFalse(song.exists())
        fixed = song.with_suffix('.m4a')
        self.assertEqual((fixed.read_bytes(), file_times(fixed)), (original, times))
        backup, = self.backups.rglob('*.mp3')
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(len(list(self.reports.glob('formats_*.csv'))), 3)
        self.assertIn('待修复 0', output.getvalue())

    def test_actual_containers(self):
        for name, codec, fmt, expected in [
            ('mp3.wav', 'libmp3lame', 'mp3', '.mp3'),
            ('aac.m4a', 'aac', 'adts', '.m4a'),
            ('alac.mp3', 'alac', 'ipod', '.m4a'),
            ('flac.mp3', 'flac', 'flac', '.m4a'),
            ('pcm.flac', 'pcm_s16le', 'wav', '.m4a'),
        ]:
            song = self.music / name
            synth(song, '-c:a', codec, '-f', fmt)
            item = formats._inspect(song)
            self.assertEqual(item.state, formats.PENDING, item.reason)
            self.assertEqual(item.target, song.with_suffix(expected))
        self.finish(formats.scan(self.music))
        self.assertTrue(all(x.state == formats.OK for x in formats.scan(self.music)))
        for name in ('aac', 'alac', 'flac', 'pcm'):
            stream = formats.media.probe(self.music / f'{name}.m4a')
            self.assertEqual(stream['codec_name'], 'aac' if name == 'aac' else 'alac')

    def video(self, name, codec='aac', tracks=1):
        song = self.music / name
        maps = ['-map', '1:a'] * tracks
        media.run([*media.FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:s=64x64:d=2',
                   '-f', 'lavfi', '-i', 'sine=frequency=444:duration=2', '-map', '0:v',
                   *maps, '-c:v', 'mpeg4', '-c:a', codec, '-metadata', 'title=测试', song])
        return song

    def test_video_audio_copy_preserves_packets_pcm_and_filetimes(self):
        for codec, expected in [('aac', 'aac'), ('alac', 'alac'), ('libmp3lame', 'mp3')]:
            src = self.video(f'测试 - {codec}.MP4', codec)
            file_times(src, (file_times(src)[0], 133732860380406445))
            original = stamp(src)
            data = src.read_bytes()
            with self.assertRaisesRegex(ValueError, '视频轨'):
                media.probe(src)
            item = formats._inspect(src)
            self.assertEqual(item.state, formats.PENDING, item.reason)
            self.assertIn('提取', item.reason)
            self.assertEqual(item.target, src.with_suffix('.mp3' if expected == 'mp3' else '.m4a'))
            self.finish([item], confirmed=False)
            self.assertEqual(stamp(src), original)
            self.assertFalse(item.target.exists())
            self.finish([item])
            self.assertEqual(item.state, formats.FIXED, item.reason)
            self.assertFalse(src.exists())
            self.assertEqual(file_times(item.target), original[2])
            self.assertEqual(item.backup.read_bytes(), data)
            result = media.probe(item.target)
            self.assertEqual(result['codec_name'], expected)
            self.assertFalse(result['has_video'])
            for decoded in (False, True):
                self.assertEqual(m4a.fingerprint(item.backup, decoded=decoded),
                                 m4a.fingerprint(item.target, decoded=decoded))
            self.assertEqual(formats._inspect(item.target).state, formats.OK)

    def test_video_collision_ambiguous_and_empty(self):
        src = self.video('同名.mp4')
        target = src.with_suffix('.m4a')
        synth(target, '-c:a', 'aac')
        self.assertEqual(formats._inspect(src).state, formats.SKIP)
        for tracks in (0, 2):
            path = self.video(f'音轨{tracks}.mp4', tracks=tracks)
            self.assertNotEqual(formats._inspect(path).state, formats.PENDING)
        original = {path: path.read_bytes() for path in self.music.iterdir()}
        self.finish(formats.scan(self.music))
        self.assertEqual(original, {p: p.read_bytes() for p in self.music.iterdir()})
        self.assertFalse(self.backups.exists())

    def test_extraction_verification_failure_keeps_video(self):
        src = self.video('核验.mp4')
        item = formats._inspect(src)
        original = src.read_bytes()
        with patch.object(m4a, 'fingerprint', side_effect=['pcm', 'pcm', 'a', 'b']):
            self.finish([item])
        self.assertEqual(item.state, '修复失败')
        self.assertIn('音频包', item.reason)
        self.assertEqual(src.read_bytes(), original)
        self.assertFalse(item.target.exists())
        self.assertFalse(self.backups.exists())

    def test_conflicts_and_corrupt_input(self):
        src = self.music / '冲突.mp3'
        synth(src, '-c:a', 'aac', '-f', 'mp4')
        shutil.copyfile(src, self.music / '冲突.wav')
        shutil.copyfile(src, self.music / '已有.mp3')
        shutil.copyfile(src, self.music / '已有.m4a')
        (self.music / '坏.mp3').write_bytes(b'not audio')
        (self.music / '说明.txt').write_text('test')
        items = formats.scan(self.music)
        self.assertCountEqual([i.state for i in items], [formats.SKIP]*3 + [formats.OK, formats.FAILED])
        self.finish(items)
        self.assertFalse(self.backups.exists())
        self.assertTrue(all(i.source.exists() for i in items))

    def test_stale_content_and_late_collision(self):
        song = self.music / '修改.mp3'
        synth(song, '-c:a', 'aac', '-f', 'mp4')
        other = self.music / '重名.mp3'
        shutil.copyfile(song, other)
        items = formats.scan(self.music)
        before = stamp(song)
        data = song.read_bytes()
        song.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        file_times(song, before[2])
        self.assertEqual(stamp(song), before)
        target = other.with_suffix('.m4a')
        target.write_bytes(b'existing')
        self.finish(items)
        self.assertEqual([i.state for i in items], ['修复失败', '修复失败'])
        self.assertTrue(song.exists() and other.exists())
        self.assertEqual(target.read_bytes(), b'existing')
        self.assertFalse(self.backups.exists())
