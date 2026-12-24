"""合并后的命令、输出隔离、时间和同名冲突。"""
import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from audio_toolkit import filetimes, media
from audio_toolkit.__main__ import main
from audio_toolkit.clip.trim import decoded
from audio_toolkit.tags.metadata import read_tags, values
from tests.test_music import synth


@unittest.skipUnless(os.name == 'nt', '需要 Windows 文件时间')
class ToolkitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.inbox = self.root / '有 空格 & 中文'
        self.inbox.mkdir()
        self.output = self.root / '成品'
        self.reports = self.root / '报告'
        redirects = [
            patch.multiple('audio_toolkit.__main__', MUSIC=self.inbox,
                           EXPORTS=self.output, REPORTS=self.reports),
            patch('audio_toolkit.clip.trim.REPORTS', self.reports),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ]
        for ctx in redirects:
            self.enterContext(ctx)

    def test_process_no_files_and_new_music(self):
        self.assertEqual(main(['process', '-o', str(self.output)]), 0)
        self.assertFalse(self.output.exists())
        src = self.inbox / '专辑' / '歌曲 - 张杰&A-Lin.MP3'
        synth(src, '-b:a', '192k')
        original = src.read_bytes(), filetimes.file_times(src)
        self.assertEqual(main(['process', '-o', str(self.output)]), 0)
        out = self.output / '专辑' / '歌曲 - A-Lin & 张杰.mp3'
        self.assertEqual(values(read_tags(out)), ('歌曲', ['A-Lin', '张杰']))
        self.assertEqual(filetimes.file_times(out), original[1])
        self.assertEqual((src.read_bytes(), filetimes.file_times(src)), original)
        self.assertFalse(list(self.output.rglob('*.csv')))
        self.assertEqual(len(list(self.reports.glob('*.csv'))), 1)
        snapshot = filetimes.stamp(out)
        self.assertEqual(main(['process', '-o', str(self.output)]), 0)
        self.assertEqual(filetimes.stamp(out), snapshot)

    def test_duplicate_normalized_names_are_not_overwritten(self):
        for name in ['歌 - 乙&甲.mp3', '歌 - 甲 & 乙.mp3']:
            synth(self.inbox / name)
        self.assertEqual(main(['process', '-o', str(self.output)]), 1)
        self.assertFalse(list(self.output.rglob('*.mp3')))

    def test_aac_and_mp3_keep_separate_names_and_tags(self):
        synth(self.inbox / '歌 - 张杰&A-Lin.m4a', '-c:a', 'aac', '-b:a', '128k')
        synth(self.inbox / '歌 - A-Lin & 张杰.mp3')
        self.assertEqual(main(['process', str(self.inbox), '-o', str(self.output)]), 0)
        outputs = [x for x in self.output.iterdir() if x.suffix in media.LIBRARY_FORMATS]
        self.assertEqual({p.name for p in outputs}, {'歌 - A-Lin & 张杰.mp3', '歌 - A-Lin & 张杰.m4a'})
        for p in outputs:
            self.assertEqual(values(read_tags(p)), ('歌', ['A-Lin', '张杰']))

    def test_preview_keeps_original_and_unknown_name(self):
        src = self.inbox / '爱歌.mp3'
        synth(src)
        self.assertEqual(main(['analyze']), 0)
        self.assertFalse(self.output.exists())
        self.assertEqual(main(['process', '-o', str(self.output)]), 0)
        self.assertEqual(values(read_tags(self.output / src.name)), values(read_tags(src)))
        self.assertEqual(media.probe(src)['codec_name'], 'mp3')

    def test_tags_dry_run_and_index(self):
        path = self.inbox / '唱歌 - 张杰&A-Lin.mp3'
        synth(path)
        before = filetimes.stamp(path)
        self.assertEqual(main(['tags', str(self.inbox)]), 0)
        self.assertEqual(filetimes.stamp(path), before)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['tags', str(self.inbox), '--apply']), 0)
        self.assertIn('1 首音乐缺少内嵌封面', output.getvalue())
        self.assertIn('唱歌 - A-Lin & 张杰.mp3', output.getvalue().split('缺少内嵌封面')[-1])
        renamed = self.inbox / '唱歌 - A-Lin & 张杰.mp3'
        self.assertEqual(filetimes.file_times(renamed), before[2])
        self.assertEqual(main(['index', str(self.inbox)]), 0)
        for f in self.reports.rglob('*.m3u8'):
            self.assertIn(str(renamed), f.read_text(encoding='utf8'))

    def test_clip_preview_backup_and_preserve_live(self):
        src = self.inbox / '歌曲 (Live) - 甲.mp3'
        synth(src, '-b:a', '192k')
        before = src.read_bytes()
        args = ['clip', str(src), '--end', '0:02']
        self.assertEqual(main(args), 0)
        self.assertEqual(src.read_bytes(), before)
        self.assertEqual(main([*args, '--apply']), 0)
        self.assertEqual(decoded(src)[0], 2_000_000)
        backup, = self.reports.rglob('*.mp3')
        self.assertEqual(backup.read_bytes(), before)
