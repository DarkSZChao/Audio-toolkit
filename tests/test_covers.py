"""离线验证公开链接解析、剪贴板格式、尺寸限制和封面写入。"""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import os

from mutagen.id3 import APIC, ID3, TALB
from mutagen.mp4 import MP4

from audio_toolkit import filetimes, m4a
from audio_toolkit.covers import art, links
from audio_toolkit.tags.metadata import embedded_cover
from tests.test_music import synth


def picture(size='340x180', codec='png', color='red'):
    return subprocess.check_output(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                                    f'color={color}:s={size}', '-frames:v', '1', '-c:v', codec,
                                    '-f', 'image2pipe', '-'])


class LinkTests(unittest.TestCase):
    def test_youtube_variants(self):
        for url in ['https://youtube.com/watch?list=example&v=abc_dE-1234',
                    'youtu.be/abc_dE-1234?si=123', 'https://www.youtube.com/shorts/abc_dE-1234',
                    'https://music.youtube.com/watch?v=abc_dE-1234',
                    'https://m.youtube.com/live/abc_dE-1234', 'www.youtube.com/embed/abc_dE-1234']:
            self.assertEqual(links.identify(url), ('youtube', 'abc_dE-1234'))

    def test_reject_other_sources(self):
        for text in ['file:///test', 'https://example.com/watch?v=abc_dE-1234',
                     'https://www.youtube.com.evil.example/watch?v=abc_dE-1234',
                     'https://youtube.com/playlist?list=abc_dE-1234']:
            with self.assertRaises(ValueError), patch.object(links, '_get', side_effect=AssertionError):
                links.fetch(text)

    def test_lower_resolution(self):
        with patch.object(links, '_get', side_effect=[OSError(), OSError(), b'jpg']) as request:
            self.assertEqual(links.fetch('https://youtu.be/abc_dE-1234'), b'jpg')
            self.assertEqual([Path(c.args[0]).stem for c in request.call_args_list],
                             ['maxresdefault', 'sddefault', 'hqdefault'])

    def test_bili_full_and_short(self):
        url = 'https://www.bilibili.com/video/BV1234567890'
        self.assertEqual(links.identify(url + '，'), ('bili', 'BV1234567890'))
        page = b'<meta content="https://i0.hdslb.com/bfs/archive/test.jpg@600w" property="og:image">'
        with patch.object(links, '_get', side_effect=[url.encode(), page, b'jpg']) as request:
            self.assertEqual(links.fetch('分享 https://b23.tv/abcd1 请查收'), b'jpg')
            request.assert_called_with('https://i0.hdslb.com/bfs/archive/test.jpg')
        with patch.object(links, '_get', side_effect=[OSError(), b'{"data":{"pic":"//i1.hdslb.com/bfs/a.png"}}',
                                                     b'png']) as request:
            self.assertEqual(links.fetch('https://m.bilibili.com/video/av12345'), b'png')
            request.assert_called_with('https://i1.hdslb.com/bfs/a.png')


class ImageTests(unittest.TestCase):
    def test_scale_and_passthrough(self):
        for source, target in [('1920x1080', (1280, 720)), ('1080x1920', (720, 1280)),
                               ('1400x1400', (1280, 1280)), ('200x120', (200, 120))]:
            pic = art.prepare(picture(source))
            self.assertEqual(art.dimensions(pic.jpeg), target)
            self.assertTrue(pic.preview.startswith(b'\x89PNG'))
            self.assertEqual(art.prepare(pic.jpeg).jpeg, pic.jpeg)

    def test_dib_and_webp(self):
        for data in (art.dib_to_bmp(picture(codec='bmp')[14:]), picture(codec='libwebp')):
            self.assertEqual(art.dimensions(art.prepare(data).jpeg), (340, 180))

    def test_invalid_data(self):
        with self.assertRaises(ValueError):
            art.prepare(b'<html>')
        with self.assertRaises(ValueError):
            art.dib_to_bmp(b'bad')

    @unittest.skipUnless(os.name == 'nt', 'Windows 剪贴板')
    def test_clipboard_routes(self):
        from unittest.mock import Mock
        import sys
        cb = Mock(CF_DIB=8, CF_UNICODETEXT=13, CF_HDROP=15)
        cb.RegisterClipboardFormat.return_value = 49152
        png = picture()
        dib = picture(codec='bmp')[14:]
        with patch.dict(sys.modules, {'win32clipboard': cb}):
            for fmt, data, result in [(49152, png, png), (8, dib, art.dib_to_bmp(dib)),
                                      (13, ' url ', 'url'), (15, ('song.png',), Path('song.png'))]:
                cb.IsClipboardFormatAvailable.side_effect = lambda item: item == fmt
                cb.GetClipboardData.return_value = data
                self.assertEqual(art.clipboard(), result)
            self.assertEqual(cb.CloseClipboard.call_count, 4)


@unittest.skipUnless(os.name == 'nt', 'Windows 原地替换')
class SaveTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.music = root / 'music'
        self.backups = root / 'backups'
        self.jpeg = picture(codec='mjpeg')

    def save(self, song, data):
        return art.save(song, self.music, filetimes.stamp(song), data, backups=self.backups)

    def test_insert_replace_and_repeat(self):
        second = picture(codec='mjpeg', color='blue')
        for codec, ext in [('libmp3lame', 'mp3'), ('aac', 'm4a'), ('alac', 'm4a')]:
            song = self.music / '专辑' / f'{codec} - 甲.{ext}'
            synth(song, '-c:a', codec)
            if ext == 'mp3':
                tags = ID3(song)
                tags.add(APIC(type=4, mime='image/jpeg', desc='Cover', data=picture(codec='mjpeg', color='green')))
                tags.add(TALB(encoding=1, text=['专辑']))
                tags.save(song, v2_version=3)
            else:
                audio = MP4(song)
                audio['©lyr'] = ['歌词']
                audio.save()
            original, times = song.read_bytes(), filetimes.file_times(song)
            fingerprint = m4a.fingerprint(song, decoded=True)
            backup = self.save(song, self.jpeg)
            self.assertEqual(backup.read_bytes(), original)
            self.assertEqual(embedded_cover(song), self.jpeg)
            self.assertIsNone(self.save(song, self.jpeg))
            self.save(song, second)
            self.assertEqual(embedded_cover(song), second)
            self.assertEqual(filetimes.file_times(song), times)
            self.assertEqual(m4a.fingerprint(song, decoded=True), fingerprint)
            if ext == 'mp3':
                tags = ID3(song, translate=False)
                self.assertEqual(str(tags['TALB']), '专辑')
                self.assertEqual(tags.version[1], 3)
                self.assertCountEqual([int(pic.type) for pic in tags.getall('APIC')], [3, 4])
            else:
                self.assertEqual(MP4(song)['©lyr'], ['歌词'])

    def test_stale_and_mismatch(self):
        song = self.music / '甲.mp3'
        synth(song)
        before = filetimes.stamp(song)
        with song.open('ab') as out:
            out.write(b'new')
        original = song.read_bytes()
        with self.assertRaisesRegex(ValueError, '变化'):
            art.save(song, self.music, before, self.jpeg, backups=self.backups)
        with patch.object(m4a, 'fingerprint', side_effect=['one', 'two']), self.assertRaises(ValueError):
            self.save(song, self.jpeg)
        self.assertEqual(song.read_bytes(), original)
        self.assertFalse(self.backups.exists())
