"""不读取个人音乐库，全部样本在临时目录生成。"""
import contextlib
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from mutagen.id3 import ID3, APIC, TPE1, TXXX, USLT, TDRC
from mutagen.apev2 import APEv2
from mutagen.flac import FLAC
from mutagen.mp4 import MP4, MP4Cover
from mutagen.mp3 import MP3

from audio_toolkit import media as audio
from audio_toolkit.volume import batch as modify, mp3_gain, peak_control


def synth(path, *options, signal='sine=frequency=997:sample_rate=44100:duration=3'):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', signal,
                    '-metadata', 'title=测试', *options, path], check=True)


class MusicTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.src = Path(folder.name) / '来源'
        self.src.mkdir()
        self.dest = self.src / '结果'

    def batch(self, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            rows = modify.batch_normalize_music(self.src, self.dest, **kwargs)
        return {row['文件']: row for row in rows}

    def check_output(self, row):
        self.assertEqual(row['状态'], '成功', row)
        self.assertLessEqual(abs(row['输出响度_LUFS'] + 16), 0.80001)
        self.assertLessEqual(row['输出真峰值_dBTP'], -1.5)
        self.assertAlmostEqual(row['原时长_s'], row['输出时长_s'], delta=0.1)

    def test_plan_and_limits(self):
        f = Path('x.mp3')
        config = modify.Settings()
        for codec in ('mp3', 'aac', 'alac'):
            for loudness in (-16.8, -16.0, -15.2):
                before = audio.Measurement(loudness, 1.5, 2, 10)
                stream = {'codec_name': codec}
                self.assertEqual(modify.plan(f, before, config, stream), ('已在响度范围内', 0))
                self.assertFalse(modify.peak_candidate(stream, before, config, 0))
        with self.assertRaises(ValueError):
            modify.Settings(float('nan'))
        with self.assertRaises(ValueError):
            modify.batch_normalize_music(self.src, self.src)

    def test_mp3_frame_gain_mono_stereo_and_reverse(self):
        for channels in (1, 2):
            src = self.src / f'{channels}.mp3'
            synth(src, '-ac', str(channels), '-b:a', '192k', '-af', 'volume=8dB')
            adjusted = self.src.parent / '调整.mp3'
            restored = self.src.parent / '还原.mp3'
            self.assertTrue(mp3_gain.write_adjusted(src, adjusted, -4))
            self.assertTrue(mp3_gain.write_adjusted(adjusted, restored, 4))
            self.assertEqual(src.read_bytes(), restored.read_bytes())
            before, after = audio.measure(src), audio.measure(adjusted)
            self.assertAlmostEqual(after.lufs - before.lufs, -4 * mp3_gain.STEP_DB, delta=0.11)
            self.assertAlmostEqual(after.peak - before.peak, -4 * mp3_gain.STEP_DB, delta=0.11)

    def test_hybrid_repair_and_opt_out(self):
        src = self.src / '立体声.MP3'
        synth(src, '-ac', '2', '-b:a', '320k',
              signal=r'aevalsrc=if(lt(t\,0.01)\,0.98\,0.05)*sin(2*PI*440*t):d=4')
        tags = ID3(src)
        tags.add(TPE1(encoding=3, text=['甲', '乙']))
        tags.add(USLT(encoding=3, lang='chi', text='歌词'))
        tags.add(TXXX(encoding=3, desc='REPLAYGAIN_TRACK_GAIN', text=['+8 dB']))
        cover = subprocess.check_output(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                                         'color=red:s=32x32', '-frames:v', '1', '-c:v', 'png',
                                         '-f', 'image2pipe', '-'])
        tags.add(APIC(encoding=3, mime='image/png', type=3, data=cover))
        tags.save(src)
        original = src.read_bytes()
        row = self.batch(peak_repair=False)[src.name]
        self.assertEqual(row['状态'], '保留动态', row)
        self.assertEqual(row['处理方式'], 'MP3 帧增益')
        self.assertLessEqual(row['波形差值峰值_dBFS'], -100)
        self.assertLessEqual(row['输出真峰值_dBTP'], -1.5)
        self.assertLess(row['输出响度_LUFS'], -17)
        self.assertEqual(src.read_bytes(), original)
        output_tags = ID3(self.dest / src.name)
        self.assertEqual(output_tags['TPE1'].text, ['甲', '乙'])
        self.assertEqual(output_tags.getall('USLT')[0].text, '歌词')
        self.assertEqual(output_tags.getall('APIC')[0].data, cover)
        self.assertNotIn('TXXX:REPLAYGAIN_TRACK_GAIN', output_tags)
        old_output = (self.dest / src.name).read_bytes()
        preview = self.batch(mode='analyze')[src.name]
        self.assertGreater(preview['局部处理段数'], 0)
        self.assertEqual((self.dest / src.name).read_bytes(), old_output)
        new = self.batch(overwrite=True)[src.name]
        self.check_output(new)
        self.assertEqual(new['处理方式'], '局部压峰 + MP3 转码')
        self.assertEqual(new['输出码率_kbps'], 320)
        self.assertEqual(new['波形差值峰值_dBFS'], '')
        self.assertLess(new['局部处理总长_ms'], 100)
        self.assertEqual(ID3(self.dest / src.name), output_tags)
        self.assertEqual(src.read_bytes(), original)

    def test_normal_mp3_does_not_enter_encoder(self):
        src = self.src / '普通.mp3'
        synth(src, '-af', 'volume=6dB', '-b:a', '128k')
        with patch('audio_toolkit.volume.peak_control.prepare', side_effect=AssertionError), \
                patch('audio_toolkit.volume.peak_control.encode', side_effect=AssertionError):
            row = self.batch()[src.name]
        self.check_output(row)
        self.assertEqual(row['处理方式'], 'MP3 帧增益')
        self.assertEqual(row['原码率_kbps'], row['输出码率_kbps'])
        self.assertLessEqual(row['波形差值峰值_dBFS'], -100)
        preview = self.batch(mode='analyze', scan_peaks=True)[src.name]
        self.assertEqual(preview['状态'], '预估')
        self.assertGreaterEqual(preview['最高峰_秒'], 0)
        self.assertEqual(preview['局部处理段数'], 0)

    def test_precise_gain_only_for_brief_peaks_blocking_frame_gain(self):
        levels = np.full(20000, -40, dtype=np.float32)
        levels[500] = 0.2
        profile = peak_control.Profile(levels, 0.25, 0.02, 0)
        before = audio.Measurement(-14.1, 0.2, 5, 10)
        args = (Path('音乐.mp3'), before, {'channels': 2}, modify.Settings())
        with patch('audio_toolkit.volume.peak_control.scan', return_value=profile):
            _, env, _ = peak_control.prepare(*args)
            self.assertEqual(env.count, 0)
            levels[500:1500] = 0.2
            _, env, _ = peak_control.prepare(*args)
            self.assertIsNone(env)
            self.assertEqual(peak_control.fields(profile, env)['局部处理段数'], 0)

    def test_envelope_is_local_and_stereo_linked(self):
        levels = np.full(4000, -80, dtype=np.float32)
        levels[2000:2002] = 0.5
        profile = peak_control.Profile(levels, 1, 0, 0)
        env = peak_control.envelope(profile, -1.5, 0.3)
        self.assertEqual(env.count, 1)
        self.assertTrue(env.sparse)
        self.assertAlmostEqual(float(env.reduction.max()), 2.3, places=5)
        x = np.tile(np.array([0.8, -0.4], dtype=np.float32), (96000, 1))
        y = peak_control.apply_envelope(x, 0, 48000, env, 0)
        separate = np.vstack([peak_control.apply_envelope(x[:48000], 0, 48000, env, 0),
                              peak_control.apply_envelope(x[48000:], 48000, 48000, env, 0)])
        np.testing.assert_array_equal(y, separate)
        np.testing.assert_array_equal(y[:47000], x[:47000])
        np.testing.assert_array_equal(y[49000:], x[49000:])
        np.testing.assert_array_equal(y[:, 0], -2*y[:, 1])
        self.assertLess(y[48000, 0], x[48000, 0])
        self.assertLess(np.max(np.abs(np.diff(y[:, 0]))), 0.005)

    def test_sustained_peak_uses_lossless_path(self):
        levels = np.full(20000, -50, dtype=np.float32)
        levels[1000:1600] = 0
        env = peak_control.envelope(peak_control.Profile(levels, 0.5, 0, 0), -1.5, 0.3)
        self.assertFalse(env.sparse)
        f = Path('测试.mp3')
        before = audio.Measurement(-20, 0, 3, 100)
        stream = {'codec_name': 'mp3'}
        config = modify.Settings()
        method, gain = modify.plan(f, before, config, stream)
        self.assertTrue(modify.peak_candidate(stream, before, config, gain))
        self.assertFalse(modify.peak_candidate(stream, before, modify.Settings(peak_repair=False), gain))
        # 即使原曲有高峰，只要正常降音量能达标，就保留帧增益。
        self.assertFalse(modify.peak_candidate(stream, audio.Measurement(-9, 1, 4, 100), config, -7.526))
        # 个别文件只受增益档位限制，无需改动瞬态。
        quiet = peak_control.envelope(peak_control.Profile(np.full(100,-3), 0, 0, 0), -1.5, 0)
        self.assertEqual(quiet.count, 0)
        self.assertEqual(modify.repair_method(quiet), '精确增益 + MP3 转码')

    def test_formats_subfolders_and_rerun(self):
        files = [('专辑/音乐.flac', 'flac'), ('音乐.wav', 'pcm_s24le'),
                 ('有损.m4a', 'aac'), ('无损.m4a', 'alac')]
        for index, (name, codec) in enumerate(files):
            synth(self.src / name, '-af', f'volume={-6 - index}dB', '-c:a', codec)
        flac = FLAC(self.src / files[0][0])
        flac['artist'] = ['甲', '乙']
        flac['REPLAYGAIN_TRACK_GAIN'] = ['-3 dB']
        flac.save()
        aac = MP4(self.src / files[2][0])
        aac['©lyr'] = ['歌词']
        aac['©ART'] = ['甲', '乙']
        aac['trkn'] = [(3, 12)]
        cover = subprocess.check_output(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                                         'color=red:s=32x32', '-frames:v', '1', '-c:v', 'png',
                                         '-f', 'image2pipe', '-'])
        aac['covr'] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_PNG)]
        aac['----:com.apple.iTunes:iTunNORM'] = [b'old']
        aac.save()
        planned = self.batch(mode='analyze')
        self.assertEqual(len(planned), len(files))
        self.assertFalse(list(self.dest.rglob('*.m4a')))
        actual = self.batch()
        for name, codec in files:
            output = self.dest / name
            row = actual[str(Path(name))]
            if codec in ('aac', 'alac'):
                self.check_output(row)
                self.assertIn(row['处理方式'], ('AAC 帧增益', 'ALAC 增益'))
                self.assertEqual(row['输出文件'], output.name)
                self.assertLessEqual(row['波形差值峰值_dBFS'], -100)
                self.assertIn(audio.probe(output)['codec_name'], (codec, 'alac'))
            else:
                self.assertEqual(row['状态'], '仅标签', row)
                self.assertEqual(row['波形差值峰值_dBFS'], float('-inf'))
                self.assertEqual(row['输出响度_LUFS'], row['原响度_LUFS'])
                self.assertEqual(audio.probe(output)['codec_name'], codec)
        flac = FLAC(self.dest / files[0][0])
        self.assertEqual(flac['title'], ['测试'])
        self.assertEqual(flac['artist'], ['甲', '乙'])
        self.assertNotEqual(flac['REPLAYGAIN_TRACK_GAIN'], ['-3 dB'])
        tags = MP4(self.dest / '有损.m4a')
        self.assertEqual(tags['©nam'], ['测试'])
        self.assertEqual(tags['©ART'], ['甲', '乙'])
        self.assertEqual(tags['©lyr'], ['歌词'])
        self.assertEqual(tags['trkn'], [(3, 12)])
        self.assertEqual(tags['covr'][0], cover)
        self.assertFalse(any(audio.is_gain_tag(k) for k in tags))
        second = self.batch()
        self.assertEqual(len(second), len(files))
        self.assertTrue(all(r['状态'] == '跳过' for r in second.values()))

    def test_rejects_video(self):
        import json
        from types import SimpleNamespace
        source = Path('song.m4a')
        data = {'format': {'format_name': 'mov,mp4,m4a'}, 'streams': [
            {'codec_type': 'audio', 'codec_name': 'aac', 'channels': 2},
            {'codec_type': 'video', 'disposition': {'attached_pic': 0}}]}
        with patch.object(audio, 'run', return_value=SimpleNamespace(stdout=json.dumps(data))):
            with self.assertRaisesRegex(ValueError, '视频轨'):
                audio.probe(source)
        data['streams'][1]['disposition']['attached_pic'] = 1
        with patch.object(audio, 'run', return_value=SimpleNamespace(stdout=json.dumps(data))):
            self.assertEqual(audio.probe(source)['codec_name'], 'aac')

    def test_raw_aac_requires_format_repair(self):
        src = self.src / '同名.aac'
        synth(src, '-c:a', 'aac', '-f', 'adts')
        synth(src.with_suffix('.mp3'))
        rows = self.batch()
        self.assertIn('第 1 项', rows[src.name]['备注'])
        self.assertTrue((self.dest / '同名.mp3').is_file())

    def test_fallback_and_existing_output(self):
        src = self.src / '低采样率.m4a'
        synth(src, '-ar', '24000', '-c:a', 'aac', '-af', 'volume=-7dB')
        with patch.object(modify, 'BUILD', self.src):
            row = self.batch()[src.name]
        self.check_output(row)
        dest = self.dest / src.name
        self.assertEqual(audio.probe(dest)['codec_name'], 'alac')
        self.assertEqual(audio.probe(dest)['sample_rate'], '24000')
        original = dest.read_bytes()
        with patch.object(modify, 'verify', side_effect=ValueError('测试回滚')):
            self.assertEqual(self.batch(overwrite=True)[src.name]['状态'], '失败')
        self.assertEqual(dest.read_bytes(), original)

    def test_aac_gain_rejects_partial_writes(self):
        # 模拟外部工具返回成功，但没按要求调整所有帧。
        from types import SimpleNamespace
        src = self.src / '测试.m4a'
        synth(src, '-c:a', 'aac', '-af', 'volume=-5dB')
        helper = self.src / 'bin' / 'mp3rgain.exe'
        helper.parent.mkdir()
        helper.touch()
        run = audio.run
        calls = []

        def no_change(args):
            if args[0] == helper:
                calls.append(args)
                return SimpleNamespace(returncode=0)
            return run(args)

        with (patch.object(modify, 'BUILD', self.src),
              patch.object(modify.mp3rgain, 'verified', return_value=True),
              patch.object(audio, 'run', side_effect=no_change)):
            row = self.batch()[src.name]
        self.assertEqual(len(calls), 1)
        self.check_output(row)
        self.assertIn('波形差值', row['备注'])
        self.assertEqual(audio.probe(self.dest / src.name)['codec_name'], 'alac')

    def test_m4a_peaks(self):
        for codec in ('aac', 'alac'):
            synth(self.src / (codec + '.m4a'), '-ac', '2', '-c:a', codec,
                  signal=r'aevalsrc=if(between(t\,1\,1.01)\,0.98\,0.05)*sin(2*PI*440*t):d=4')
        for row in self.batch().values():
            self.check_output(row)
            self.assertEqual(row['处理方式'], '局部压峰 + ALAC')
            self.assertAlmostEqual(row['最高峰_秒'], 1, delta=0.02)
            self.assertTrue(0 < row['局部处理总长_ms'] < 100)
            self.assertEqual(audio.probe(self.dest / row['输出文件'])['codec_name'], 'alac')

    def test_in_range_high_peak_unchanged(self):
        for codec, ext in [('aac', 'm4a'), ('alac','m4a'), ('libmp3lame','mp3')]:
            path = self.src / f'{codec}.{ext}'
            synth(path, '-c:a', codec,
                  signal=r'aevalsrc=if(between(t\,1\,1.001)\,1\,0.16)*sin(2*PI*997*t):d=4')
            before = audio.measure(path)
            self.assertTrue(modify.Settings().in_range(before.lufs))
            self.assertGreater(before.peak, -1.5)
            with patch.object(peak_control, 'prepare', side_effect=AssertionError):
                row = modify.process_track(path, Path(path.name), self.dest,
                                           modify.Settings())
            self.assertEqual(row['状态'], '成功', row)
            self.assertEqual(row['增益_dB'], 0)
            self.assertEqual(path.read_bytes(), (self.dest / path.name).read_bytes())

    def test_bad_files_do_not_block_good_tracks(self):
        synth(self.src / '静音.wav', signal='anullsrc=r=44100:cl=stereo:d=2')
        (self.src / '损坏.mp3').write_bytes(b'not music')
        synth(self.src / '正常.mp3')
        rows = self.batch()
        self.check_output(rows['正常.mp3'])
        for name in ('静音.wav', '损坏.mp3'):
            self.assertEqual(rows[name]['状态'], '失败')
            self.assertFalse((self.dest / name).exists())

    def test_already_normalized_and_no_nested_outputs(self):
        file = self.src / '歌.wav'
        synth(file, '-af', 'volume=2.1dB')
        row = self.batch()[file.name]
        self.check_output(row)
        self.assertEqual(row['处理方式'], '已在响度范围内')
        self.assertEqual(file.read_bytes(), (self.dest / file.name).read_bytes())
        self.assertEqual(len(self.batch(overwrite=True)), 1)
        self.assertFalse((self.dest / self.dest.name).exists())

    def test_louder_chorus_stays_louder(self):
        song = self.src / '主歌和副歌.mp3'
        synth(song, signal=r'aevalsrc=if(lt(t\,5)\,0.03\,0.12)*sin(2*PI*440*t):d=10')
        row = self.batch()[song.name]
        self.check_output(row)
        self.assertEqual(row['处理方式'], 'MP3 帧增益')
        self.assertLessEqual(row['波形差值峰值_dBFS'], -100)

        def contrast(track):
            levels = []
            for start in ('1', '6'):
                clip = self.src.parent / f'{start}.mp3'
                subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-ss', start,
                                '-i', track, '-t', '3', '-c:a', 'copy', clip], check=True)
                levels.append(audio.measure(clip).lufs)
            return levels[1] - levels[0]

        original = contrast(song)
        self.assertAlmostEqual(original, 12, delta=0.15)
        self.assertAlmostEqual(contrast(self.dest / song.name), original, delta=0.15)

    def test_low_sample_rates_and_no_recompression(self):
        for rate in (11025, 22050, 32000, 48000):
            src = self.src / f'{rate}.mp3'
            synth(src, '-ar', str(rate), '-ac', '2', '-af', 'volume=7dB')
            adjusted, original = self.src.parent / '输出.mp3', self.src.parent / '原样.mp3'
            self.assertTrue(mp3_gain.write_adjusted(src, adjusted, -3))
            self.assertTrue(mp3_gain.write_adjusted(adjusted, original, 3))
            self.assertEqual(original.read_bytes(), src.read_bytes())
            after = audio.measure(adjusted, reference=src, gain_db=-3*mp3_gain.STEP_DB)
            self.assertLessEqual(after.residual_db, -100)

    def test_invalid_frame_and_crc(self):
        # MPEG-1 Layer III，128 kbps、44100 Hz、带 CRC 的单声道帧。
        data = bytearray(417)
        data[:4] = bytes.fromhex('fffa90c0')
        data[6:23] = ((1 << 106) | (150 << 89)).to_bytes(17)
        data[4:6] = mp3_gain.crc16(data[2:4] + data[6:23])
        original = bytes(data)
        self.assertFalse(mp3_gain.adjust_frame(data, 0, 417, -151))
        self.assertEqual(original, data)
        self.assertTrue(mp3_gain.adjust_frame(data, 0, 417, -1))
        self.assertNotEqual(original[4:6], data[4:6])
        self.assertTrue(mp3_gain.adjust_frame(data, 0, 417, 1))
        self.assertEqual(original, data)
        data[4] ^= 1
        self.assertFalse(mp3_gain.adjust_frame(data, 0, 417, 1))

    def test_gain_metadata_does_not_truncate_lyrics_or_time(self):
        p = self.src / '日期.mp3'
        synth(p)
        tags = ID3(p)
        tags.add(TDRC(encoding=1, text=['2008-02-06 08:00']))
        tags.add(TXXX(encoding=1, desc='iTunNORM', text=['old']))
        tags.save(p, v2_version=3)
        ape = APEv2()
        ape['Title'] = '日期'
        ape['REPLAYGAIN_TRACK_GAIN'] = '0 dB'
        ape.save(p)
        tail = b'TAG' + b' ' * 125
        with p.open('ab') as output:
            output.write(tail)
        audio.clear_mp3_gain(p)
        self.assertTrue(p.read_bytes().endswith(tail))
        self.assertEqual(str(ID3(p)['TDRC']), '2008-02-06 08:00')
        self.assertNotIn('TXXX:iTunNORM', ID3(p))
        self.assertEqual(list(APEv2(p).keys()), ['Title'])

    def test_no_encoder_fallback(self):
        src = self.src / '不可修改.mp3'
        synth(src, '-af', 'volume=6dB')
        with patch('audio_toolkit.volume.mp3_gain.write_adjusted', return_value=False):
            result = self.batch()[src.name]
        self.assertEqual(result['状态'], '失败')
        self.assertFalse((self.dest / src.name).exists())

    def test_nonuniform_change_fails_waveform_check(self):
        original = self.src / 'a.wav'
        different = self.src / 'b.wav'
        synth(original)
        synth(different, '-af', "volume=0.9:enable='gt(t,2)'")
        with self.assertRaisesRegex(ValueError, '波形差值'):
            audio.measure(different, reference=original)

    def test_failed_verification_keeps_previous_output(self):
        src = self.src / '歌曲.mp3'
        synth(src)
        self.dest.mkdir()
        prior = self.dest / src.name
        prior.write_bytes(b'previous')
        with patch('audio_toolkit.volume.batch.verify', side_effect=ValueError('波形差值过大')):
            row = self.batch(overwrite=True)[src.name]
        self.assertEqual(row['状态'], '失败')
        self.assertEqual(prior.read_bytes(), b'previous')
        self.assertFalse(list(self.dest.glob('.normalize-*')))


if __name__ == '__main__':
    unittest.main()
