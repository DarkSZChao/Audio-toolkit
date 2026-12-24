"""裁剪先于响度处理。已需转码的区间从 PCM 直接生成最终 MP3。"""
from mutagen.id3 import ID3, ID3NoHeaderError

from .. import media, m4a
from ..volume import mp3_gain, peak_control
from . import trim


def duration(path):
    decoded_ms = media.decoded_duration_ms(path)
    if path.suffix.lower() == '.m4a':
        return m4a.playback_ms(media.probe(path), decoded_ms)
    return decoded_ms


def check_duration(path, selected):
    actual = duration(path)
    if abs(actual - selected.length) > 2:
        raise ValueError(f'裁剪时长核对失败，期望 {selected.length} ms，实际 {actual} ms')
    return actual


def refresh_length(path, length):
    try:
        tags = ID3(path, translate=False)
    except ID3NoHeaderError:
        return
    if 'TLEN' in tags:
        tags['TLEN'].text = [str(length)]
        tags.save(path, v2_version=3 if tags.version[1] == 3 else 4)


def lossless_tail(source, dest, selected):
    """沿用旧截尾算法，额外支持没有标准文件名或标签的 MP3。"""
    end = selected.end / 1000
    original = source.read_bytes()
    body = trim.cut_audio(source, dest.with_suffix('.audio'), end, original)
    try:
        prefix = original[:ID3(source, translate=False).size]
    except ID3NoHeaderError:
        prefix = b''
    dest.write_bytes(prefix + body)
    refresh_length(dest, selected.length)
    if trim.decoded(dest) != trim.decoded(source, end):
        raise ValueError('音频样本与原曲开头不一致')
    check_duration(dest, selected)


def extract(source, dest, stream, selected, *, floating=False):
    codec = 'pcm_f32le' if floating else stream['codec_name']
    args = [*media.FFMPEG, '-v', 'error', '-max_error_rate', '0.001', '-i', source,
            '-map', '0:a:0', '-af', selected.filter(int(stream['sample_rate'])), '-c:a', codec,
            '-map_chapters', '-1']
    if not floating and codec in ('flac', 'alac'):
        args.extend(['-map', '0:v?', '-c:v', 'copy', '-disposition:v', 'attached_pic'])
    if floating:
        args.extend(['-map_metadata', '-1', '-rf64', 'auto'])
    media.run([*args, '-n', dest])
    check_duration(dest, selected)


def clip_m4a(source, dest, stream, selected):
    filters = selected.filter(int(stream['sample_rate']))
    aac = stream['codec_name'] == 'aac'
    if aac:
        # AAC 有编码延迟和帧间重叠，只有解码样本与选区完全相同才接受音轨复制。
        try:
            # 从零开始时保留首帧的编码延迟信息，不能显式 seek 到 0。
            seek = ['-ss', str(selected.start / 1000)] if selected.start else []
            media.run([*media.FFMPEG, '-v', 'error', '-xerror', '-n', *seek, '-i', source,
                       '-t', str(selected.length / 1000), '-map', '0:a:0',
                       '-c:a', 'copy', '-map_chapters', '-1', dest])
            m4a.copy_tags(source, dest, stream, changed=True)
            m4a.check_output(dest, stream, 'aac')
            check_duration(dest, selected)
            if m4a.fingerprint(source, decoded=True, filters=filters) == m4a.fingerprint(dest, decoded=True):
                return 'AAC 无损裁剪'
        except (RuntimeError, ValueError):
            pass
        kbps = m4a.encode_aac(source, dest, stream, filters)
        check_duration(dest, selected)
        return f'AAC 精确裁剪（有损重编码，目标 {kbps} kbps）'
    m4a.write(source, dest, stream, filters=filters)
    check_duration(dest, selected)
    return 'ALAC 无损裁剪'


def encode_clip(source, dest, stream, selected, settings, loudness):
    if stream['codec_name'] != 'mp3':
        raise ValueError('仅 MP3 可使用此编码路径')
    pcm = dest.with_name('selection.wav')
    extract(source, pcm, stream, selected, floating=True)
    kbps, rate = mp3_gain.output_params(320000, int(stream['sample_rate']))
    notes = [f'精确裁剪，转码为 {kbps} kbps MP3']
    gain = margin = 0.0
    profile = before = after = env = None
    if loudness:
        before = media.measure(pcm)
        loudness = not settings.in_range(before.lufs)
        gain = settings.target - before.lufs if loudness else 0.0
        if loudness and before.peak + gain > settings.peak:
            margin = 0.3
            profile = peak_control.scan(pcm, stream['channels'], settings.peak - gain)
    for attempt in range(3):
        env = None
        if profile is not None:
            env = peak_control.envelope(profile, settings.peak - gain, margin)
            if not env.sparse or not settings.peak_repair:
                env = None
                gain = min(gain, settings.peak - max(before.peak, profile.peak) - margin)
        if env is not None and env.count and rate == int(stream['sample_rate']):
            peak_control.encode(pcm, dest, rate, stream['channels'], kbps, env, gain, copy_tags=False)
        else:
            if env is not None and env.count:
                gain = min(gain, settings.peak - before.peak - margin)
                env = None
            media.run([*media.FFMPEG, '-v', 'error', '-xerror', '-y', '-i', pcm, '-map', '0:a:0',
                       '-af', f'volume={gain:.6f}dB:precision=float', '-ar', str(rate),
                       '-c:a', 'libmp3lame', '-b:a', f'{kbps}k', '-compression_level', '2',
                       '-map_metadata', '-1', '-id3v2_version', '0', '-write_xing', '1', dest])
        if not loudness:
            break
        after = media.measure(dest, strict=True)
        if after.peak <= settings.peak:
            break
        margin += after.peak - settings.peak + 0.2
        if profile is None:
            profile = peak_control.scan(pcm, stream['channels'], settings.peak - gain)
    else:
        raise ValueError('压峰后仍超限，未写入成品')
    media.copy_mp3_tags(source, dest)
    refresh_length(dest, selected.length)
    check_duration(dest, selected)
    result = {'处理方式': '区间转码', '输出码率_kbps': kbps, '状态': '成功'}
    if loudness:
        if env and env.count:
            notes.append(f'局部压峰 {env.count} 段')
            result.update(peak_control.fields(profile, env))
        if not settings.accepts(after.lufs, after.peak):
            result['状态'] = '保留动态'
        result.update(原响度_LUFS=before.lufs, 输出响度_LUFS=after.lufs,
                      增益_dB=round(gain, 3), 输出真峰值_dBTP=after.peak, 目标_LUFS=settings.target)
    result['备注'] = '，'.join(notes)
    return result
