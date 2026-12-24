"""第 2 项的类型规则、封面兼容性及重复运行测试。"""
import os
import tempfile
import unittest
from pathlib import Path

from mutagen.apev2 import APEv2
from mutagen.id3 import APIC, ID3, TCON, TPE1, TALB
from mutagen.mp4 import MP4

from audio_toolkit import m4a
from audio_toolkit.filetimes import stamp
from audio_toolkit.tags.cleanup import genre
from audio_toolkit.tags.metadata import sync_tags
from tests.test_music import synth


class GenreTests(unittest.TestCase):
    def test_unknown(self):
        for raw in ('', '  ', '0', '12', '(13)', '１６', 'Поп-музыка',
                    '其他', '其它', 'oThEr', 'Unknown', 'null', 'junk.example'):
            self.assertEqual(genre([raw]), '', raw)

    def test_known(self):
        self.assertEqual(genre(['流行音乐', 'POP', '其他', '蓝调音乐；另类音乐']),
                         'Pop, Blues, Alternative')
        self.assertEqual(genre(['Dance , Club , Pop']), 'Dance, Club, Pop')
        self.assertEqual(genre(['Soul and R&B', 'hip hop', 'R&B']), 'Soul and R&B, Hip-Hop, R&B')


@unittest.skipUnless(os.name == 'nt', '需要 Windows 文件时间')
class TagCleanupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def mp3(self):
        path = self.folder / '测试 - 甲.mp3'
        synth(path)
        tags = ID3(path)
        tags.add(TPE1(encoding=1, text=['甲']))
        tags.save(path, v2_version=3)
        return path

    def test_cover_only(self):
        p = self.mp3()
        tags = ID3(p)
        tags.add(TALB(encoding=1, text=['专辑']))
        tags.add(APIC(encoding=1, mime='image/jpeg', type=3, desc='', data=b'front'))
        tags.add(APIC(encoding=0, mime='image/jpeg', type=4, desc='Cover', data=b'back'))
        tags.save(p, v2_version=3)
        before = stamp(p)
        audio = p.read_bytes()[ID3(p).size:]
        self.assertEqual(sync_tags(p, update_metadata=False), '已一致')
        self.assertEqual(sync_tags(p, dry_run=True), '待更新')
        self.assertEqual(stamp(p), before)
        self.assertEqual(sync_tags(p), '已更新')
        saved = ID3(p, translate=False)
        self.assertEqual(saved.version, (2, 3, 0))
        self.assertEqual(str(saved['TALB']), '专辑')
        self.assertEqual(saved['APIC:Cover'].data, b'back')
        front = next(a for a in saved.getall('APIC') if a.type == 3)
        self.assertEqual((front.data, front.encoding), (b'front', 0))
        self.assertTrue(front.desc)
        self.assertEqual(p.read_bytes()[saved.size:], audio)
        self.assertEqual(stamp(p)[2], before[2])
        self.assertEqual(sync_tags(p), '已一致')

    def test_legacy_genre_does_not_return(self):
        p = self.mp3()
        tags = ID3(p)
        tags.add(TCON(encoding=0, text=['(12)']))
        tags.save(p, v2_version=3)
        ape = APEv2()
        ape['Genre'] = 'Other'
        ape['Artist'] = '甲'
        ape.save(p)
        trailer = b'TAG' + b'A' * 124 + b'\x0c'
        with p.open('ab') as f:
            f.write(trailer)
        self.assertEqual(sync_tags(p), '已更新')
        self.assertNotIn('TCON', ID3(p))
        self.assertEqual(str(APEv2(p)['Artist']), '甲')
        self.assertNotIn('Genre', APEv2(p))
        self.assertEqual(p.read_bytes()[-128:], trailer[:-1] + b'\xff')
        self.assertEqual(sync_tags(p), '已一致')

    def test_genre_alone_mp3(self):
        p = self.mp3()
        tags = ID3(p)
        tags.add(TCON(encoding=1, text=['流行音乐']))
        tags.save(p, v2_version=3)
        self.assertEqual(sync_tags(p), '已更新')
        self.assertEqual(ID3(p)['TCON'].text, ['Pop'])
        self.assertEqual(sync_tags(p), '已一致')

    def test_genre_alone_m4a(self):
        p = self.folder / '测试 - 甲.m4a'
        synth(p, '-c:a', 'aac', '-metadata', 'artist=甲')
        before = m4a.fingerprint(p)
        for raw, expected in [(['其他', '蓝调音乐'], ['Blues']), (['0', 'Other'], None)]:
            song = MP4(p)
            song['©gen'] = raw
            song.save()
            self.assertEqual(sync_tags(p), '已更新')
            self.assertEqual(MP4(p).tags.get('©gen'), expected)
            self.assertEqual(m4a.fingerprint(p), before)
            self.assertEqual(sync_tags(p), '已一致')
