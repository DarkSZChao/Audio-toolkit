"""组合功能与时间选区。仅使用临时生成的音乐。"""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from audio_toolkit import jobs
from audio_toolkit.__main__ import main
from audio_toolkit.clip import export
from audio_toolkit.clip.segment import Segment, parse_time, timestamp, waveform
from audio_toolkit.paths import MUSIC, ROOT
from audio_toolkit.tags.metadata import read_tags, values
from tests.test_music import synth


class TimeTests(unittest.TestCase):
    def test_timestamps(self):
        for text, ms in [('00:01:02.125', 62125), ('1：02.1', 62100), ('62', 62000),
                         ('0.001', 1), ('120:01', 7201000)]:
            self.assertEqual(parse_time(text), ms)
            self.assertEqual(parse_time(timestamp(ms)), ms)
        for invalid in ('-1', '', '1:60', '1:0:99', '1.2345', 'NaN', '1::2'):
            with self.assertRaises(ValueError):
                parse_time(invalid)
        for a,b in [(-1, 5), (0,0), (5,2), (0,6)]:
            with self.assertRaises(ValueError):
                Segment(a,b).validate(5)

    def test_launcher(self):
        self.assertEqual(MUSIC, ROOT / 'music')
        with patch('audio_toolkit.menu.run', return_value=0) as menu:
            self.assertEqual(main([]), 0)
            menu.assert_called_once_with(MUSIC)
        with patch('audio_toolkit.gui.launch', return_value=0) as launch:
            self.assertEqual(main([str(ROOT)]), 0)
            launch.assert_called_once_with(ROOT)


@unittest.skipUnless(os.name == 'nt', '需要 Windows')
class EditorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.folder = self.base / 'inbox'
        self.source = self.folder / '歌 - 张杰&A-Lin.mp3'
        synth(self.source, '-b:a', '192k')
        self.original = self.source.read_bytes()

    def process(self, flags, segment=None, files=None, sub='out'):
        output = self.base / sub
        rows, report = jobs.run(self.folder, files or [self.source], output, flags,
                                {self.source: segment}, reports=self.base / 'reports')
        self.assertTrue(report.is_file())
        self.assertEqual(self.original, self.source.read_bytes())
        return rows, output

    def test_all_combinations(self):
        for n in range(1,8):
            tags, volume, clip = (bool(n & bit) for bit in (1, 2, 4))
            with self.subTest(tags=tags, volume=volume, clip=clip):
                rows, output = self.process(jobs.Options(tags, volume, clip),
                                            Segment(250,2125), sub=f'out{n}')
                self.assertEqual(rows[0]['状态'], '成功', rows)
                file, = output.glob('*.mp3')
                self.assertEqual(file.stem, '歌 - A-Lin & 张杰' if tags else self.source.stem)
                self.assertEqual(values(read_tags(file))[0], '歌' if tags else '测试')
                self.assertEqual(export.duration(file), 1875 if clip else 3000)
                if volume:
                    self.assertLessEqual(abs(float(rows[0]['输出响度_LUFS']) + 16), 0.80001)
                if not volume and not clip:
                    self.assertEqual(export.trim.decoded(file), export.trim.decoded(self.source))

    def test_fractional_lossless_trim(self):
        selected = Segment(0, 2125)
        out = self.base / 'fractional.mp3'
        export.lossless_tail(self.source, out, selected)
        self.assertEqual(export.trim.decoded(out), export.trim.decoded(self.source, 2.125))

    def test_tail_skip_and_conflict(self):
        opts = jobs.Options(False, False, True)
        seg = Segment(0,2000)
        rows, folder = self.process(opts, seg)
        self.assertEqual(rows[0]['处理方式'], '无损截尾', rows)
        dest = folder / self.source.name
        self.assertEqual(export.trim.decoded(dest), export.trim.decoded(self.source, 2))
        snapshot = dest.read_bytes()
        rows, _ = self.process(opts, Segment(500, 2000))
        self.assertEqual(rows[0]['状态'], '跳过')
        rows, _ = self.process(jobs.Options(False, False, True, True), Segment(0, 9000))
        self.assertEqual(rows[0]['状态'], '失败')
        self.assertEqual(dest.read_bytes(), snapshot)

    def test_missing_selection_and_waveform(self):
        length, peaks = waveform(self.source)
        self.assertEqual(length, 3000)
        self.assertTrue(0 < max(peaks) <= 1)
        rows, folder = self.process(jobs.Options(True, True, True))
        self.assertEqual(rows[0]['状态'], '跳过')
        self.assertFalse(list(folder.glob('*.mp3')))

    def test_selected_pcm_matches_original(self):
        wav = self.folder / '测试.wav'
        synth(wav, '-c:a', 'pcm_s16le')
        selected = Segment(200,2000)
        dest = self.base / 'clip.wav'
        export.extract(wav, dest, export.media.probe(wav), selected)
        import wave
        with wave.open(str(wav)) as original, wave.open(str(dest)) as result:
            original.setpos(8820)
            self.assertEqual(result.readframes(result.getnframes()), original.readframes(79380))
