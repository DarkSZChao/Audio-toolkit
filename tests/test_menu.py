"""用临时音频验证菜单、原地保存和故障保护。"""
import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from audio_toolkit import jobs, menu, filetimes, formats, m4a, media
from audio_toolkit.clip.segment import Segment
from audio_toolkit.clip.export import duration
from audio_toolkit.tags.metadata import read_tags, values
from tests.test_music import synth


@unittest.skipUnless(os.name == 'nt', '需要 Windows')
class MenuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.music = self.root / 'music'
        self.music.mkdir()
        self.backups = self.root / 'backups'
        self.reports = self.root / 'reports'
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        run = jobs.run

        def isolated(*args, **kwargs):
            return run(*args, **kwargs, backups=self.backups, reports=self.reports)
        self.enterContext(patch.object(jobs, 'run', side_effect=isolated))

    def test_repeat_and_exit(self):
        with patch('builtins.input', side_effect=['x', '1', '2', '3', '4', '5', '6', '0']), \
                patch('audio_toolkit.covers.window.launch') as covers, \
                patch('audio_toolkit.gui.launch') as launch, patch.object(menu, 'import_music') as add, \
                patch.object(menu, 'check_formats') as check:
            self.assertEqual(menu.run(self.music), 0)
            check.assert_called_once_with(self.music)
            covers.assert_called_once_with(self.music)
            launch.assert_called_once_with(self.music)
            add.assert_called_once_with()
        self.assertEqual(self.output.getvalue().count('Audio Toolkit'), 8)

    def test_space_after_task(self):
        with patch('builtins.input', side_effect=['6', '0']), \
                patch.object(menu, 'import_music', side_effect=lambda: print('处理完成')):
            self.assertEqual(menu.run(self.music), 0)
        self.assertIn('处理完成\n\n\n\n  Audio Toolkit', self.output.getvalue())

    def test_cancel_folder_picker_returns_to_menu(self):
        with patch('builtins.input', side_effect=['6', '6', '0']), \
                patch('tkinter.Tk'), patch('tkinter.filedialog.askdirectory', return_value='') as picker, \
                patch('audio_toolkit.itunes.incremental') as scan:
            self.assertEqual(menu.run(self.music), 0)
        self.assertEqual(picker.call_count, 2)
        scan.assert_not_called()
        self.assertEqual(self.output.getvalue().count('已取消，未扫描'), 2)

    def test_tags_volume_and_repeat(self):
        src = self.music / '专辑' / '新歌 - 张杰&A-Lin.mp3'
        synth(src, '-b:a', '192k', '-af', 'volume=8dB')
        original = src.read_bytes()
        times = filetimes.file_times(src)
        with patch('builtins.input', side_effect=['2','4','2','4','0']):
            menu.run(self.music)
        dest = src.with_name('新歌 - A-Lin & 张杰.mp3')
        self.assertFalse(src.exists())
        self.assertEqual(values(read_tags(dest)), ('新歌', ['A-Lin', '张杰']))
        self.assertEqual(filetimes.file_times(dest), times)
        self.assertEqual(len(list(self.music.rglob('*.mp3'))), 1)
        saved = list(self.backups.rglob('*.mp3'))
        self.assertEqual(len(saved), 2, self.output.getvalue())
        self.assertIn(original, [p.read_bytes() for p in saved])
        self.assertEqual(len(list(self.reports.glob('*.csv'))), 4)
        self.assertEqual(self.output.getvalue().count('缺少内嵌封面'), 2)

    def test_cover_warning_once_after_tags(self):
        from mutagen.id3 import ID3, APIC
        from mutagen.mp4 import MP4, MP4Cover
        import subprocess

        image = subprocess.check_output(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                                         'color=blue:s=32x32', '-frames:v', '1',
                                         '-c:v', 'png', '-f', 'image2pipe', '-'])
        mp3 = self.music / '已有封面 - 甲.mp3'
        synth(mp3)
        tags = ID3(mp3)
        tags.add(APIC(encoding=3, mime='image/png', type=3, data=image))
        tags.save(mp3)
        m4a_file = self.music / '无损 - 乙.m4a'
        synth(m4a_file, '-c:a', 'alac')
        song = MP4(m4a_file)
        song['covr'] = [MP4Cover(image, imageformat=MP4Cover.FORMAT_PNG)]
        song.save()
        synth(self.music / '专辑' / '新歌 - 张杰&A-Lin.mp3')
        synth(self.music / '合唱 - 乙.m4a', '-c:a', 'aac')
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(menu.run_files(self.music, jobs.Options(True, False)), 0)
            before, warning = out.getvalue().split('警告  2 首音乐缺少内嵌封面')
            self.assertIn('处理完成', before)
            self.assertIn('报告', before)
            self.assertCountEqual([line.strip() for line in warning.splitlines() if line.strip()],
                                  [str(Path('专辑') / '新歌 - A-Lin & 张杰.mp3'), '合唱 - 乙.m4a'])
        self.assertEqual(MP4(m4a_file)['covr'][0], image)
        self.assertEqual(ID3(mp3).getall('APIC')[0].data, image)

    def test_ape_cover_and_unreadable_file(self):
        from mutagen.apev2 import APEv2
        from audio_toolkit.tags.metadata import warn_missing_covers
        song = self.music / '尾部标签 - 甲.mp3'
        synth(song)
        ape = APEv2()
        ape['Cover Art (Front)'] = b'cover.jpg\0\xff\xd8\xff\xd9'
        ape.save(song)
        before = filetimes.stamp(song)
        warn_missing_covers(self.music, [song])
        self.assertEqual(self.output.getvalue(), '')
        warn_missing_covers(self.music, [self.music / '不存在.m4a'])
        self.assertIn('无法检查封面', self.output.getvalue())
        self.assertNotIn('缺少内嵌封面', self.output.getvalue())
        self.assertEqual(before, filetimes.stamp(song))

    def test_mp4_named_mp3_tags_then_volume(self):
        src = self.music / '错后缀 - 甲.mp3'
        synth(src, '-c:a', 'aac', '-b:a', '112k', '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4')
        original = src.read_bytes()
        audio = m4a.fingerprint(src, decoded=True)
        times = filetimes.file_times(src)
        self.assertEqual(menu.run_files(self.music, jobs.Options(False, True)), 1)
        self.assertEqual(src.read_bytes(), original)
        items = formats.scan(self.music)
        formats.finish(self.music, items, confirmed=True, reports=self.reports, backups=self.backups)
        self.assertEqual(items[0].state, formats.FIXED, items[0].reason)
        self.assertEqual(menu.run_files(self.music, jobs.Options(True, False)), 0)
        corrected = src.with_suffix('.m4a')
        self.assertFalse(src.exists())
        self.assertEqual(values(read_tags(corrected)), ('错后缀', ['甲']))
        self.assertEqual(m4a.fingerprint(corrected, decoded=True), audio)
        self.assertEqual(filetimes.file_times(corrected), times)
        self.assertEqual(next(self.backups.rglob('*.mp3')).read_bytes(), original)
        self.assertEqual(menu.run_files(self.music, jobs.Options(False, True)), 0)
        self.assertFalse(src.exists())
        self.assertIn(media.probe(corrected)['codec_name'], ('aac', 'alac'))
        self.assertEqual(values(read_tags(corrected)), ('错后缀', ['甲']))
        self.assertEqual(filetimes.file_times(corrected), times)

    def test_aligned_aac_tail_keeps_aac(self):
        song = self.music / '整帧.m4a'
        synth(song, '-ac', '2', '-c:a', 'aac', signal='sine=frequency=997:sample_rate=48000:duration=4')
        sel = Segment(0, 1024)
        expected = m4a.fingerprint(song, decoded=True, filters=sel.filter(48000))
        rows, _ = jobs.run(self.music, [song], None, jobs.Options(False, False, True), {song: sel})
        self.assertEqual(rows[0]['状态'], '成功', rows)
        self.assertEqual(media.probe(song)['codec_name'], 'aac')
        self.assertEqual(m4a.fingerprint(song, decoded=True), expected)

    def test_aac_bitrate_step(self):
        for source, target in [(97796, 128), (96000, 128), (128471, 160), (192000, 224),
                               (256000, 320), (None, 128), ('N/A', 128)]:
            self.assertEqual(m4a.aac_kbps({'bit_rate': source}), target)

    def test_aac_padding_is_limited_to_one_frame(self):
        stream = {'codec_name': 'aac', 'sample_rate': '48000', 'duration': '302.190'}
        self.assertEqual(m4a.playback_ms(stream, 302208), 302190)
        self.assertEqual(m4a.playback_ms(stream, 303000), 303000)

    def test_m4a_clip(self):
        for codec in ('aac', 'alac'):
            song = self.music / (codec + ' - 乙.m4a')
            synth(song, '-c:a', codec)
            rows, _ = jobs.run(self.music, [song], None, jobs.Options(True, False, True),
                               {song: Segment(351, 2151)})
            self.assertEqual(rows[0]['状态'], '成功', rows)
            dest = self.music / rows[0]['输出文件']
            self.assertEqual(duration(dest), 1800)
            self.assertEqual(media.probe(dest)['codec_name'], codec)
            if codec == 'aac':
                self.assertIn('有损重编码', rows[0]['处理方式'])
                self.assertGreater(rows[0]['输出码率_kbps'], 0)
                from audio_toolkit.clip.segment import waveform
                self.assertEqual(waveform(dest)[0], 1800)
            self.assertEqual(values(read_tags(dest)), (dest.stem.split(' - ')[0], ['乙']))

    def test_already_normalized_no_backup(self):
        from audio_toolkit.volume.batch import Settings
        for codec, ext in [('aac', 'm4a'), ('alac', 'm4a'), ('libmp3lame', 'mp3')]:
            song = self.music / f'{codec}.{ext}'
            synth(song, '-c:a', codec)
            original = filetimes.stamp(song)
            rows, _ = jobs.run(self.music, [song], None, jobs.Options(False, True), {},
                               settings=Settings(target=media.measure(song).lufs))
            self.assertEqual(rows[0]['状态'], '已一致', rows)
            self.assertEqual(original, filetimes.stamp(song))
        self.assertFalse(self.backups.exists())

    def test_clip_and_stale_input(self):
        song = self.music / '曲.mp3'
        synth(song)
        initial = song.read_bytes()
        stamp = filetimes.stamp(song)

        def clip():
            rows, _ = jobs.run(self.music, [song], None, jobs.Options(False,False,True),
                               {song: Segment(350,2150)}, snapshots={song: stamp})
            return rows[0]
        result = clip()
        self.assertEqual(result['状态'], '成功', result)
        self.assertEqual(duration(song), 1800)
        self.assertEqual(Path(result['备份']).read_bytes(), initial)
        self.assertEqual(clip()['状态'], '失败')
        self.assertEqual(duration(song), 1800)

    def test_install_failure_rolls_back(self):
        song = self.music / '曲.mp3'
        song.write_bytes(b'original')
        staged = self.root / 'temp.mp3'
        staged.write_bytes(b'new')
        backup = self.backups / song.name
        original = filetimes.stamp(song)
        real = filetimes.restore_and_check
        def fail_once(path, times):
            if path == song and path.read_bytes() == b'new':
                raise OSError('模拟核验失败')
            real(path, times)
        with patch.object(filetimes, 'restore_and_check', side_effect=fail_once):
            with self.assertRaises(OSError):
                filetimes.install(song, staged, song, backup, original)
        self.assertEqual(song.read_bytes(), b'original')
        self.assertEqual(filetimes.stamp(song), original)


class PlaybackTests(unittest.TestCase):
    def test_seek_resumes_only_when_playing_and_preserves_cut(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from audio_toolkit.gui import Studio
        from audio_toolkit.clip.timeline import SeekBar

        studio = Studio.__new__(Studio)
        studio.busy = False
        studio.selection_only = True
        studio.wave = SimpleNamespace(duration=6000, segment=Segment(1000,4000))
        studio.player = object()
        studio.stop = Mock()
        studio.locate = Mock()
        studio.play = Mock()
        bar = SeekBar.__new__(SeekBar)
        bar.seek = studio.seek
        bar.duration = studio.wave.duration
        bar.dragging = False
        bar.focus_set = Mock()
        bar.winfo_width = lambda: 620
        bar.press(SimpleNamespace(x=210))
        bar.move(SimpleNamespace(x=510))
        studio.play.assert_not_called()
        bar.release(SimpleNamespace(x=510))
        studio.locate.assert_called_with(5000)
        studio.play.assert_called_once()
        self.assertFalse(studio.selection_only)
        self.assertEqual(studio.wave.segment, Segment(1000,4000))
        studio.player = None
        bar.press(SimpleNamespace(x=120))
        bar.release(SimpleNamespace(x=135))
        studio.locate.assert_called_with(1250)
        studio.play.assert_called_once()
        self.assertEqual(studio.wave.segment, Segment(1000,4000))


class ConsoleTests(unittest.TestCase):
    def test_colors_and_prompts(self):
        from audio_toolkit import console
        output = io.StringIO()
        with patch.dict(os.environ, {'NO_COLOR': '', 'TERM': 'xterm'}), \
                contextlib.redirect_stdout(output), \
                patch.object(output, 'isatty', return_value=True), \
                patch.object(output, 'fileno', return_value=1), \
                patch.object(console, 'enable_ansi', return_value=True), \
                patch('builtins.input', return_value='0') as prompt, \
                patch.object(menu, 'check_folder'):
            self.assertEqual(menu.run(), 0)
            self.assertNotIn('\033', prompt.call_args.args[0])
            self.assertIn(f'\033[96m{menu.MENU_OPTIONS}\033[0m', output.getvalue())
            for key in range(7):
                self.assertIn(f'[{key}]', menu.MENU_OPTIONS)
            console.progress(1, 2, '成功', '歌曲.mp3', '已保存')
            self.assertIn('\033[92m成功\033[0m', output.getvalue())
            console.ask('确认写入？')
            self.assertIn('\033[92m', prompt.call_args.args[0])
            for text in ('跳过', '待导入'):
                self.assertEqual(console.status(text), text)
            for text, color in [('失败', 91), ('待刷新', 93), ('已刷新', 92), ('已导入', 92), ('已一致', 92)]:
                self.assertEqual(console.status(text), f'\033[{color}m{text}\033[0m')
            with patch.dict(os.environ, {'NO_COLOR': '1'}):
                self.assertEqual(console.status('失败'), '失败')

    def test_redirected_progress_has_no_control_sequences(self):
        from audio_toolkit import console
        with contextlib.redirect_stdout(io.StringIO()) as output:
            console.progress(1, 2, '失败', '音乐.mp3', '文件不存在')
        self.assertNotIn('\033', output.getvalue())
        self.assertIn('失败  音乐.mp3  文件不存在', output.getvalue())
