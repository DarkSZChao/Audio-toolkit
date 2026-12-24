"""只用模拟资料库验证增量导入，不启动真实 iTunes。"""
import csv
from datetime import datetime, timedelta
import os
from pathlib import Path
import shutil
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from mutagen.id3 import ID3, TIT2, TPE1

from audio_toolkit import itunes
from tests.test_music import synth


class Tracks(list):
    @property
    def Count(self):
        return len(self)

    def Item(self, n):
        return self[n - 1]


class LocalLibrary:
    def __init__(self):
        self.Tracks = Tracks()
        self.calls = []

    def AddFile(self, path):
        self.calls.append(Path(path))
        from audio_toolkit.tags.metadata import read_tags, values
        title, artists = values(read_tags(Path(path)))
        track = SimpleNamespace(Kind=1, Name=title, Artist='\0'.join(artists),
                                Location=path, Duration=3, Genre=itunes.describe(Path(path)).genre,
                                TrackDatabaseID=len(self.Tracks) + 1,
                                DateAdded=datetime(2026, 1, 1) + timedelta(seconds=len(self.calls)))
        self.Tracks.append(track)
        return SimpleNamespace(InProgress=False, Tracks=Tracks([track]))


@unittest.skipUnless(os.name == 'nt', 'iTunes for Windows')
class ImportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.folder = self.root / '音乐'
        self.files = []
        for n, title in enumerate(('Z旧', 'B中', 'A新')):
            path = self.folder / ('专辑' if n == 1 else '') / (title + '.mp3')
            synth(path)
            tag = ID3(path)
            tag.add(TIT2(encoding=3, text=[title]))
            tag.add(TPE1(encoding=3, text=['甲', '乙']))
            tag.save(path)
            mtime = 1700000000 + n
            os.utime(path, (mtime, mtime))
            self.files.append(path)
        self.lib = LocalLibrary()
        self.app = SimpleNamespace(Sources=[], LibraryPlaylist=self.lib, ITObjectPersistentIDHigh=lambda _: 1,
                                   ITObjectPersistentIDLow=lambda _: 2)
        self.enterContext(patch.object(itunes, 'connect', return_value=self.app))
        self.sleep = self.enterContext(patch('audio_toolkit.itunes.time.sleep'))

    def scan(self, **kw):
        return itunes.incremental(self.folder, reports=self.root / 'reports', **kw)

    def prepare_playlist(self):
        from audio_toolkit import playlists
        self.enterContext(patch.object(playlists, 'REPORTS', self.root / 'reports'))
        pl = SimpleNamespace(Kind=2, Smart=False, SpecialKind=0, Name='常听',
                             Parent=None, Tracks=Tracks())
        def add(track):
            pl.Tracks.append(track)
            return track
        pl.AddTrack = Mock(side_effect=add)
        music = SimpleNamespace(Kind=2, Smart=True, SpecialKind=6, Tracks=self.lib.Tracks)
        self.app.Sources = [SimpleNamespace(Kind=2, Playlists=[SimpleNamespace()]),
                            SimpleNamespace(Kind=1, Playlists=[
                                SimpleNamespace(Kind=1), music, SimpleNamespace(Kind=2, Smart=True),
                                SimpleNamespace(Kind=2, Smart=False, SpecialKind=4), pl])]
        self.app.ITObjectPersistentIDLow = lambda obj: 3 if obj is pl else 2
        return pl

    def test_playlist_library_sync_and_recheck(self):
        pl = self.prepare_playlist()
        self.lib.AddFile(str(self.files[0]))
        prompts, _ = self.command([str(self.folder), 'y', '1', '1', 'y'])
        self.assertIn('常听', prompts[-1][0])
        self.assertIn(str(self.files[0]), prompts[-1][1])
        self.assertEqual(list(pl.Tracks), list(reversed(self.lib.Tracks)))
        _, out = self.command([str(self.folder), '1'])
        self.assertIn('没有待补歌曲', out)
        self.assertEqual(pl.AddTrack.call_count, 3)
        self.assertEqual(self.lib.calls, self.files)

    def test_playlist_only_new_then_fill_missing(self):
        pl = self.prepare_playlist()
        self.lib.AddFile(str(self.files[0]))
        self.command([str(self.folder), 'y', '1', '2', 'yes'])
        self.assertEqual(pl.Tracks, self.lib.Tracks[:0:-1])
        self.command([str(self.folder), '1', 'y'])
        self.assertEqual(pl.Tracks, self.lib.Tracks[::-1])
        self.assertEqual(pl.AddTrack.call_count, 3)

    def test_playlist_skip_and_preview(self):
        pl = self.prepare_playlist()
        self.command([str(self.folder), 'n'])
        self.assertFalse(self.lib.calls)
        self.command([str(self.folder), 'y', '1', '1', 'n'])
        self.assertEqual(self.lib.calls, self.files)
        self.command([str(self.folder), '99', ''])
        prompts, _ = self.command([], [str(self.folder)])
        self.assertFalse(prompts)
        pl.AddTrack.assert_not_called()

    def test_playlist_confirmation_revalidates_identity_and_members(self):
        from audio_toolkit import playlists
        pl = self.prepare_playlist()
        self.scan(approved=self.scan().pending)
        selection, _ = playlists.available(self.app)['1:3']
        plan = playlists.make_plan(self.app, '1:2', selection)
        def submit(lib='1:2'):
            return playlists.add_tracks(self.app, lib, selection, plan, self.root)
        with self.assertRaisesRegex(ValueError, '切换'):
            submit('1:0')
        pl.Name = '已改名'
        with self.assertRaisesRegex(ValueError, '改名'):
            submit()
        pl.Name = '常听'
        self.lib.Tracks[0].Name = '新标题'
        with self.assertRaisesRegex(ValueError, '曲目已变化'):
            submit()
        pl.AddTrack.assert_not_called()
        pl.Tracks.append(self.lib.Tracks[0])
        self.assertEqual(submit(), 2)
        self.assertEqual(submit(), 0)
        self.assertEqual(pl.Tracks.Count, 3)

    def test_genre_only_cached_file_preview_cancel_and_repeat(self):
        self.scan(approved=self.scan().pending)
        t = self.lib.Tracks[0]
        p = self.files[0]
        original = (itunes.stamp(p), itunes.fingerprint(p), t.DateAdded, t.TrackDatabaseID)
        t.Genre = 'Other'
        t.UpdateInfoFromFile = Mock()
        plan = self.scan()
        self.assertEqual(len(plan.pending), 1)
        self.assertTrue(plan.pending[0].genre_only)
        self.assertEqual(plan.pending[0].file_genre, '')
        prompts, _ = self.command([str(self.folder), 'n'])
        self.assertIn("类型 'Other' → 清空", prompts[-1][1])
        self.assertEqual(t.Genre, 'Other')
        result = self.scan(approved=plan.pending)
        self.assertEqual(result.statuses[p], '已刷新')
        self.assertEqual(t.Genre, '')
        self.assertEqual((itunes.stamp(p), itunes.fingerprint(p), t.DateAdded, t.TrackDatabaseID), original)
        t.UpdateInfoFromFile.assert_not_called()
        self.assertFalse(self.scan().pending)
        self.assertEqual(self.lib.calls, self.files)

    def test_genre_refresh_and_m4a(self):
        from mutagen.id3 import TCON
        from mutagen.mp4 import MP4
        p = self.folder / '第四 - 丙.m4a'
        synth(p, '-c:a', 'alac', '-metadata', 'artist=丙', '-metadata', 'title=第四')
        self.scan(approved=self.scan().pending)
        tags = ID3(self.files[0])
        tags.add(TCON(encoding=3, text=['Rock']))
        tags.save(self.files[0])
        song = MP4(p)
        song['©gen'] = ['Pop']
        song.save()
        for t in self.lib.Tracks:
            t.UpdateInfoFromFile = Mock()
        plan = self.scan().pending
        self.assertEqual(len(plan), 2)
        self.assertFalse(any(x.genre_only for x in plan))
        result = self.scan(approved=plan)
        self.assertEqual(list(result.statuses.values()), ['已刷新', '已刷新'])
        by_path = {Path(t.Location): t for t in self.lib.Tracks}
        self.assertEqual(by_path[p].Genre, 'Pop')
        self.assertEqual(by_path[self.files[0]].Genre, 'Rock')
        self.assertFalse(self.scan().pending)

    def test_genre_stale_plan_and_failed_readback(self):
        self.scan(approved=self.scan().pending)
        t = self.lib.Tracks[0]
        t.Genre = '0'
        plan = self.scan().pending
        t.Genre = 'Jazz'
        result = self.scan(approved=plan)
        self.assertIn('停止', result.statuses[self.files[0]])
        self.assertEqual(t.Genre, 'Jazz')
        with patch.object(itunes, 'set_library_genre'):
            result = self.scan(approved=self.scan().pending)
        self.assertIn('类型回读不一致', result.statuses[self.files[0]])
        self.assertEqual(len(self.scan().pending), 1)

    def test_added_date_change_stops_refresh(self):
        self.scan(approved=self.scan().pending)
        self.change_bytes(self.files[0])
        t = self.lib.Tracks[0]
        t.UpdateInfoFromFile = lambda: setattr(t, 'DateAdded', t.DateAdded + timedelta(seconds=1))
        result = self.scan(approved=self.scan().pending)
        self.assertIn('添加时间发生变化', result.statuses[self.files[0]])

    def test_mixed_formats(self):
        songs = list(self.files)
        for i, codec in enumerate(('aac', 'alac')):
            path = self.folder / f'{codec}.m4a'
            synth(path, '-c:a', codec, '-metadata', f'title={codec}', '-metadata', 'artist=甲')
            os.utime(path, (1700000003 + i,) * 2)
            songs.append(path)
        plan = self.scan()
        self.assertEqual([e.path for e in plan.pending], songs, plan.statuses)
        self.scan(approved=plan.pending)
        self.assertEqual(self.lib.calls, songs)
        self.assertFalse(self.scan().pending)

    def test_preview_skip_and_oldest_first(self):
        self.lib.AddFile(str(self.files[1]))
        self.lib.calls.clear()
        copy = self.folder / '副本.mp3'
        shutil.copyfile(self.files[0], copy)
        (self.folder / '损坏.mp3').write_bytes(b'not an MP3')
        plan = self.scan()
        self.assertFalse(self.lib.calls)
        self.assertEqual([e.path for e in plan.pending], self.files[::2])
        self.assertEqual(plan.statuses[copy], '本批疑似重复')
        self.assertEqual(plan.statuses[self.files[1]], '路径已存在')
        self.assertTrue(plan.statuses[self.folder / '损坏.mp3'].startswith('读取失败'))
        result = self.scan(approved=plan.pending)
        self.assertEqual(self.lib.calls, self.files[::2])
        self.assertTrue(result.report.is_file())
        self.assertEqual(self.sleep.call_count, 1)
        self.assertFalse(self.scan().pending)
        self.assertEqual(self.lib.Tracks.Count, 3)

    def test_rescan_during_commit_and_changed_file(self):
        plan = self.scan()
        self.lib.AddFile(str(self.files[0]))
        os.utime(self.files[1], (1600000000, 1600000000))
        result = self.scan(approved=plan.pending)
        self.assertEqual(result.statuses[self.files[0]], '路径已存在')
        self.assertIn('预览后文件已变动', result.statuses[self.files[1]])
        self.assertNotIn(self.files[2], result.statuses)
        self.assertEqual(self.lib.calls, self.files[:1])

    def test_cancel_and_resume(self):
        stop = threading.Event()
        result = self.scan(approved=self.scan().pending, cancel=stop, progress=lambda *args: stop.set())
        self.assertTrue(result.cancelled)
        self.assertEqual(self.lib.calls, self.files[:1])
        self.scan(approved=self.scan().pending)
        self.assertEqual(self.lib.calls, self.files)

    def change_bytes(self, path):
        times = path.stat()
        data = bytearray(path.read_bytes())
        data[-4] ^= 1
        path.write_bytes(data)
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))

    def command(self, answers, cli=None):
        from audio_toolkit import menu, __main__
        import io
        from contextlib import redirect_stdout
        stream = io.StringIO()
        answers = iter(answers)
        prompts = []
        original = itunes.incremental

        def answer(prompt):
            prompts.append((prompt, stream.getvalue()))
            return next(answers)

        def isolated(folder, **kw):
            return original(folder, reports=self.root / 'reports', **kw)

        folder = next(answers) if cli is None else None
        with patch('tkinter.Tk') as window, \
                patch('tkinter.filedialog.askdirectory', return_value=folder) as picker, \
                patch('builtins.input', side_effect=answer), redirect_stdout(stream), \
                patch.object(itunes, 'incremental', side_effect=isolated):
            code = menu.import_music() if cli is None else __main__.main(['itunes', *cli])
        if cli is None:
            picker.assert_called_once()
            self.assertTrue(picker.call_args.kwargs['mustexist'])
            self.assertNotIn('initialdir', picker.call_args.kwargs)
            window.return_value.destroy.assert_called_once_with()
        else:
            picker.assert_not_called()
        self.assertEqual(code, 0, stream.getvalue())
        return prompts, stream.getvalue()

    def test_blank_no_default_and_confirm_list(self):
        self.command([''])
        self.command([()])
        itunes.connect.assert_not_called()
        prompts, _ = self.command([str(self.folder), ''])
        self.assertIn('[y/N]', prompts[-1][0])
        for p in self.files:
            self.assertIn(str(p), prompts[-1][1])
        self.assertFalse(self.lib.calls)
        self.command([str(self.folder), 'Y'])
        self.assertEqual(self.lib.calls, self.files)
        prompts, _ = self.command([str(self.folder)])
        self.assertFalse(prompts)
        self.assertEqual(self.lib.calls, self.files)

    def test_cli_requires_path_and_confirmation(self):
        from audio_toolkit.__main__ import parser
        import io
        from contextlib import redirect_stderr
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser().parse_args(['itunes', '--apply'])
        prompts, out = self.command([], [str(self.folder)])
        self.assertFalse(prompts)
        self.assertIn('执行清单', out)
        self.command(['n'], [str(self.folder), '--apply'])
        self.assertFalse(self.lib.calls)
        self.command(['yes'], [str(self.folder), '--apply'])
        self.assertEqual(self.lib.calls, self.files)

    def test_fingerprint_despite_preserved_time_and_size(self):
        song = self.files[0]
        self.scan(approved=self.scan().pending)
        record = self.lib.Tracks[0]
        record.UpdateInfoFromFile = Mock()
        previous = itunes.stamp(song)
        self.change_bytes(song)
        self.assertEqual(previous, itunes.stamp(song))
        plan = self.scan()
        self.assertEqual(len(plan.pending), 1)
        self.assertEqual(plan.statuses[song], itunes.REFRESH)
        self.command([str(self.folder), 'n'])
        record.UpdateInfoFromFile.assert_not_called()
        self.assertEqual(self.scan(approved=plan.pending).statuses[song], '已刷新')
        record.UpdateInfoFromFile.assert_called_once()
        self.assertEqual(len(self.lib.Tracks), 3)
        self.assertFalse(self.scan().pending)

    def test_legacy_clip_refresh_not_added_again(self):
        song = self.files[0]
        self.lib.AddFile(str(song))
        old = self.lib.Tracks[0]
        old.Duration = 80
        old.Size = 999999
        def refresh():
            old.Duration = 3
            old.Size = song.stat().st_size
        old.UpdateInfoFromFile = Mock(side_effect=refresh)
        plan = self.scan()
        self.assertIn('时长', plan.pending[0].reason)
        self.assertEqual(plan.pending[0].state, itunes.REFRESH)
        self.scan(approved=plan.pending)
        old.UpdateInfoFromFile.assert_called_once()
        self.assertEqual(self.lib.calls, self.files)
        self.assertFalse(self.scan().pending)

    def test_modified_after_preview_or_library_switch(self):
        plan = self.scan()
        self.app.ITObjectPersistentIDHigh = lambda _: 20
        with self.assertRaisesRegex(ValueError, '切换'):
            self.scan(approved=plan.pending)
        self.app.ITObjectPersistentIDHigh = lambda _: 1
        self.change_bytes(self.files[0])
        result = self.scan(approved=plan.pending)
        self.assertIn('预览后文件已变动', result.statuses[self.files[0]])
        self.assertFalse(self.lib.calls)

    def test_lost_path_relink_only_if_selected_and_confirmed(self):
        song = self.files[0]
        self.lib.AddFile(str(song))
        old = self.lib.Tracks[0]
        missing = str(self.root / '丢失的歌.mp3')
        old.Location = missing
        old.UpdateInfoFromFile = Mock()
        self.assertEqual(self.scan().review[0].path, song)
        self.command([str(self.folder), '', 'y'])
        self.assertEqual(old.Location, missing)
        self.command([str(self.folder), 'L1', 'n'])
        self.assertEqual(old.Location, missing)
        old.UpdateInfoFromFile.assert_not_called()
        prompts, _ = self.command([str(self.folder), 'L1', 'y'])
        self.assertIn(missing, prompts[-1][1])
        self.assertIn(str(song), prompts[-1][1])
        self.assertEqual(old.Location, str(song))
        old.UpdateInfoFromFile.assert_called_once()
        self.assertEqual(self.lib.calls, self.files)
        self.assertFalse(self.scan().pending)

    def test_all_review_shortcuts_and_confirmation(self):
        # 两首需重新关联，一首正常新增。两种快捷键都只作用于前两首。
        for song in self.files[:2]:
            self.lib.AddFile(str(song))
            track = self.lib.Tracks[-1]
            track.Location = str(self.root / song.name)
            track.UpdateInfoFromFile = Mock()
        self.lib.calls.clear()
        old_paths = [t.Location for t in self.lib.Tracks]
        for command, action in [('L', itunes.RELINK), ('a', itunes.VERSION)]:
            prompts, _ = self.command([str(self.folder), command, 'n'])
            self.assertIn('L1', prompts[0][1])
            self.assertIn('A1', prompts[0][1])
            self.assertIn('[y/N]', prompts[-1][0])
            plan = prompts[-1][1].split('执行清单')[-1]
            self.assertEqual(plan.count(f'[{action}]'), 2)
            self.assertEqual(plan.count('[待导入]'), 1)
            self.assertEqual([t.Location for t in self.lib.Tracks], old_paths)
            self.assertFalse(self.lib.calls)
        self.command([str(self.folder), 'l', 'y'])
        self.assertEqual(self.lib.calls, self.files[2:])
        for i in range(2):
            self.assertEqual(self.lib.Tracks[i].Location, str(self.files[i]))
            self.lib.Tracks[i].UpdateInfoFromFile.assert_called_once()

    def test_all_versions_and_invalid_mix(self):
        for song in self.files:
            self.lib.AddFile(str(song))
            self.lib.Tracks[-1].Location = str(self.root / song.name)
        old_paths = [t.Location for t in self.lib.Tracks]
        self.lib.calls.clear()
        prompts, output = self.command([str(self.folder), 'L A1', 'A L', 'A1 L1', 'L4', '0'])
        self.assertEqual(output.count('输入无效'), 4)
        self.assertNotIn('执行清单', output)
        self.assertFalse(self.lib.calls)
        prompts, _ = self.command([str(self.folder), 'l1 a3', 'n'])
        plan = prompts[-1][1].split('执行清单')[-1]
        self.assertIn('[改用新路径]', plan)
        self.assertIn('[另加版本]', plan)
        self.assertNotIn(str(self.files[1]), plan)
        self.command([str(self.folder), 'A', 'y'])
        self.assertEqual(self.lib.calls, self.files)
        self.assertEqual([t.Location for t in self.lib.Tracks[:3]], old_paths)

    def test_existing_copy_and_optional_separate_version(self):
        song = self.files[0]
        old_file = self.root / '旧版本.mp3'
        shutil.copyfile(song, old_file)
        self.lib.AddFile(str(old_file))
        plan = self.scan()
        self.assertIn('相同文件', plan.statuses[song])
        self.assertFalse(plan.review)
        self.change_bytes(song)
        self.assertEqual(self.scan().review[0].path, song)
        self.command([str(self.folder), 'A1', 'y'])
        self.assertEqual(self.lib.Tracks[0].Location, str(old_file))
        self.assertEqual(self.lib.calls, [old_file, *self.files])
        self.assertFalse(self.scan().pending)

    def test_import_stops_on_non_increasing_date(self):
        add = self.lib.AddFile
        def duplicate_date(path):
            result = add(path)
            self.lib.Tracks[-1].DateAdded = self.lib.Tracks[0].DateAdded
            return result

        plan = self.scan()
        self.assertFalse(self.lib.calls)
        with patch.object(self.lib, 'AddFile', side_effect=duplicate_date):
            result = self.scan(approved=plan.pending, interval=1.5)
        self.assertEqual(self.lib.calls, self.files[:2])
        self.assertEqual(self.sleep.call_count, 1)
        report = result.report.read_text(encoding='utf-8-sig')
        self.assertNotIn('\0', report)
        self.assertIn('未递增', list(csv.reader(report.splitlines()))[-1][1])
        self.assertEqual([x.path for x in self.scan().pending], self.files[2:])

    def test_ambiguous_and_refresh_failure(self):
        self.lib.AddFile(str(self.files[0]))
        first = self.lib.Tracks[0]
        first.Duration = 50
        first.UpdateInfoFromFile = Mock()
        self.lib.AddFile(str(self.files[1]))
        self.lib.AddFile(str(self.files[1]))
        plan = self.scan()
        self.assertIn('多条记录', plan.statuses[self.files[1]])
        result = self.scan(approved=plan.pending)
        self.assertIn('时长尚未更新', result.statuses[self.files[0]])
        self.assertNotIn(self.files[2], self.lib.calls)

    def test_duration_estimate_needs_decoded_confirmation(self):
        song = self.files[0]
        self.lib.AddFile(str(song))
        record = self.lib.Tracks[0]
        record.UpdateInfoFromFile = Mock()
        read = itunes.describe

        def overestimate(path):
            from dataclasses import replace
            info = read(path)
            return replace(info, duration=5.4) if path == song else info

        with patch.object(itunes, 'describe', side_effect=overestimate):
            self.assertEqual(self.scan().statuses[song], '路径已存在')
            self.change_bytes(song)
            plan = self.scan()
            self.assertEqual(plan.pending[0].reason, '内容已变化')
            result = self.scan(approved=plan.pending[:1])
            self.assertEqual(result.statuses[song], '已刷新')
            record.UpdateInfoFromFile.assert_called_once()
            self.assertEqual(self.scan().statuses[song], '路径已存在')

    def test_failed_duration_check_does_not_request_refresh(self):
        song = self.files[0]
        self.lib.AddFile(str(song))
        self.lib.Tracks[0].Duration = 10
        with patch.object(itunes.media, 'decoded_duration_ms', side_effect=RuntimeError('测试')):
            preview = self.scan()
        self.assertIn('无法复核音频时长', preview.statuses[song])
        self.assertNotIn(song, [x.path for x in preview.pending])
