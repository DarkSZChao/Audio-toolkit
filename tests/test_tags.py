"""文件名整理和时间索引的回归测试。"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from audio_toolkit import music_index
from audio_toolkit.tags.names import parse_name, normalized_path, plan_names


class WorkflowTests(unittest.TestCase):
    def test_filenames(self):
        self.assertEqual(parse_name(Path('爱，存在 - A-Lin&姚晓棠＆第三位.MP3')),
                         ('爱，存在', ['A-Lin', '第三位', '姚晓棠']))
        for bad in ('歌-歌手', '歌 - A&&B', '歌 - A - B', '歌 - &A'):
            with self.assertRaises(ValueError):
                parse_name(Path(bad + '.mp3'))

    def test_order_and_collision(self):
        src = Path('歌  -  张杰&sia&陈冰＆A-Lin&单依纯&林俊杰 .MP3')
        target = parse_name(src, {'单依纯': 'shanyichun'})
        self.assertEqual(target[1], ['A-Lin', 'sia', '陈冰', '林俊杰', '单依纯', '张杰'])
        dest = normalized_path(src, target)
        self.assertEqual(dest.name, '歌 - A-Lin & sia & 陈冰 & 林俊杰 & 单依纯 & 张杰.mp3')
        files = [SimpleNamespace(path=p) for p in [src, dest]]
        self.assertEqual(set(plan_names(files, True, {'单依纯': 'shanyichun'})[1]), {src, dest})
        self.assertFalse(plan_names(files, False, None)[1])

    def test_index(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            a = root / 'A.mp3'
            b = root / 'B.mp3'
            t = 134423303404879852
            entries = [music_index.Entry(p, (1, 1, (x, y)), x, y)
                       for p, x, y in [(a, t, t + 1), (b, t + 1, t)]]
            index = root / 'times.csv'
            music_index.save_index(index, root, entries)
            with self.assertRaises(FileExistsError):
                music_index.save_index(index, root, entries)
            current = [music_index.Entry(e.path, e.original, 0, 0) for e in entries]
            ordered = music_index.ordered(current, root, 'modified_time', index)
            self.assertEqual(ordered, entries[::-1])
            self.assertEqual(music_index.ordered(current, root, 'created_time', index), entries)
            with self.assertRaises(ValueError):
                music_index.ordered(current[:1], root, 'created_time', index)

if __name__ == '__main__':
    unittest.main()
