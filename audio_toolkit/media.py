"""FFmpeg 测量、波形复核和回放标签处理。"""
from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess

from mutagen.apev2 import APEv2, APEBadItemError, APENoHeaderError
from mutagen.id3 import ID3, ID3NoHeaderError, TXXX
from mutagen.wave import WAVE
from mutagen.flac import FLAC
from mutagen.mp4 import MP4

LIBRARY_FORMATS = {'.mp3', '.m4a'}
FORMATS = LIBRARY_FORMATS | {'.flac', '.wav', '.aac'}
FFMPEG = ['ffmpeg', '-nostdin', '-hide_banner', '-nostats', '-filter_threads', '1']


@dataclass(frozen=True)
class Measurement:
    lufs: float
    peak: float
    lra: float
    seconds: float
    warning: str = ''
    residual_db: float | None = None


def run(args):
    result = subprocess.run(args, capture_output=True, encoding='utf-8', errors='replace')
    if result.returncode:
        errors = [s for s in result.stderr.splitlines() if '[error]' in s]
        raise RuntimeError((errors[0] if errors else result.stderr.strip()[-500:]) or
                           f'{args[0]} 失败，退出码 {result.returncode}')
    return result


def decoded_duration_ms(path):
    """按解码样本数计时，避免把 MP3 尾部的非音频数据算入时长。"""
    info = run([*FFMPEG, '-v', 'error', '-max_error_rate', '0.001', '-i', path,
                '-map', '0:a:0', '-af', 'asetpts=N/SR/TB', '-progress', 'pipe:1',
                '-f', 'null', '-'])
    values = [int(line[12:]) for line in info.stdout.splitlines()
              if line.startswith('out_time_us=') and line[12:].isdigit()]
    if not values:
        raise ValueError('无法取得解码时长')
    return round(values[-1] / 1000)


def packets(path):
    """MP3 调增益和截尾共用音频包位置，拒绝损坏的偏移记录。"""
    result = run(['ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_entries',
                  'packet=pos,size', '-of', 'csv=p=0', path])
    for line in result.stdout.splitlines():
        if not line:
            continue
        fields = line.split(',')
        if len(fields) < 2 or not all(f.isdigit() for f in fields[:2]):
            raise ValueError('FFprobe 未返回有效音频包位置')
        size, pos = map(int, fields[:2])
        yield pos, size


def inspect_audio(path: Path, *, allow_mp4_video=False):
    """只按文件内容识别音轨，不要求后缀正确。"""
    info = run(['ffprobe', '-v', 'error', '-show_entries',
                'stream=codec_type,codec_name,profile,sample_rate,channels,bit_rate,bits_per_raw_sample,duration:'
                'stream_disposition=attached_pic:format=format_name', '-of', 'json', path])
    data = json.loads(info.stdout)
    container = data['format']['format_name']
    video = any(t['codec_type'] == 'video' and not t.get('disposition', {}).get('attached_pic')
                for t in data['streams'])
    # 只有格式修复允许从真实 MP4 视频取音轨，其他处理入口继续拒绝视频。
    if video and not (allow_mp4_video and path.suffix.lower() == '.mp4' and 'mp4' in container.split(',')):
        raise ValueError('文件含视频轨，已保留原文件')
    streams = [t for t in data['streams'] if t['codec_type'] == 'audio']
    if len(streams) != 1 or streams[0]['channels'] not in (1, 2):
        raise ValueError('仅处理单音轨的单声道或立体声音乐')
    stream = streams[0]
    stream['container'] = container
    stream['has_video'] = video
    return stream


def audio_suffix(stream):
    """从容器与编码共同确定后缀，不能把 MP4 中的 AAC 当成裸 AAC。"""
    codec, container = stream['codec_name'], stream['container']
    if codec in ('aac', 'alac') and 'mp4' in container.split(','):
        return '.m4a'
    if codec == container and codec in ('mp3', 'aac', 'flac'):
        return '.' + codec
    if container == 'wav' and codec.startswith('pcm_'):
        return '.wav'
    return None


def probe(path: Path):
    stream = inspect_audio(path)
    suffix = path.suffix.lower()
    expected = audio_suffix(stream)
    if suffix != expected or expected == '.aac':
        raise ValueError(f"请先执行第 1 项格式检测及修复（{suffix} / {stream['codec_name']}）")
    return stream


def measure(path: Path, *, strict=False, reference=None, gain_db=0.0) -> Measurement:
    """以解码样本计时。复测时计算 成品 - 原曲 × 整曲增益 的最大绝对误差。"""
    flags = ['-xerror'] if strict else ['-max_error_rate', '0.001']
    meter = 'asetpts=N/SR/TB,ebur128=peak=true:dualmono=true:framelog=verbose'
    args = [*FFMPEG, '-loglevel', 'level+info', *flags, '-i', path]
    if reference is None:
        args += ['-map', '0:a:0', '-af', meter]
    else:
        graph = (
            f'[0:a:0]asplit=2[actual][meter];[meter]{meter}[out];'
            f'[1:a:0]asetpts=N/SR/TB,volume={-10 ** (gain_db / 20)}:precision=double[inverse];'
            '[actual]asetpts=N/SR/TB[aligned];'
            '[inverse][aligned]amix=inputs=2:normalize=0:duration=longest,'
            'astats=measure_perchannel=none:measure_overall=Peak_level,anullsink'
        )
        args += ['-i', reference, '-filter_complex_threads', '1', '-filter_complex', graph, '-map', '[out]']
    result = run([*args, '-map_metadata', '-1', '-progress', 'pipe:1', '-f', 'null', '-'])
    residual = None
    if reference is not None:
        peaks = re.findall(r'Peak level dB:\s*(\S+)', result.stderr)
        if not peaks:
            raise ValueError('未取得波形差值')
        residual = float(peaks[-1])
        # MP3 浮点解码存在舍入误差。若有局部限峰、变速或错帧，拒绝发布。
        if not residual <= -100:
            raise ValueError(f'波形差值峰值 {residual:.1f} dBFS，未通过整曲等比例校验')
    summary = result.stderr.rsplit('Summary:', 1)[-1]
    times = re.findall(r'^out_time_us=(\d+)', result.stdout, re.M)
    values = re.findall(r'\b(I|LRA|Peak):\s*(-?\d+(?:\.\d+)?)\s+(?:LUFS|LU|dBFS)', summary)
    stats = {key: float(value) for key, value in values}
    if 'I' in stats and stats['I'] <= -70:
        raise ValueError('静音、过短或低于响度测量门限')
    if not times or len(stats) != 3:
        raise ValueError('无法取得有效的整曲响度和真峰值')
    warning = ''
    if '[error]' in result.stderr:
        if strict:
            raise ValueError('成品存在解码错误')
        warning = '原曲存在少量解码错误，请试听核对'
    return Measurement(stats['I'], stats['Peak'], stats['LRA'], int(times[-1]) / 1e6, warning, residual)


def is_gain_tag(key):
    key = key.lower()
    for prefix in ('txxx:', 'comm:', '----:com.apple.itunes:'):
        key = key.removeprefix(prefix)
    return key.startswith(('replaygain_', 'mp3gain_', 'mp3rgain_', 'itunnorm', 'rva2:', 'rva:', 'r128_'))


def clean_tags(tags):
    stale = [k for k in tags.keys() if is_gain_tag(k)]
    for key in stale:
        del tags[key]
    return bool(stale)


def clear_mp3_gain(path, notes=None):
    """只清理副本上的旧回放增益、撤销信息，避免播放器重复调整。"""
    try:
        tags = ID3(path, translate=False)
    except ID3NoHeaderError:
        pass
    else:
        if clean_tags(tags):
            # 只替换 ID3v2 区域，避免转换 v2.3 日期和尾部 ID3v1。
            raw = path.read_bytes()
            buf = BytesIO(raw[:tags.size])
            tags.save(buf, v2_version=3 if tags.version[1] == 3 else 4)
            path.write_bytes(buf.getvalue() + raw[tags.size:])
    try:
        ape = APEv2(path)
    except APENoHeaderError:
        return
    except APEBadItemError:
        # 部分旧 MP3 把二进制封面误标为 UTF-8 文本。保留整个 APE 区域。
        if notes is not None:
            notes.append('原 APE 标签无法解析，已原样保留，请核对播放器是否另加增益')
        return
    if clean_tags(ape):
        replace_ape(path, ape)


def replace_ape(path, ape):
    # APEv2.save 会截去后续 Lyrics3 和 ID3v1，因此在内存中单独替换标签。
    raw = path.read_bytes()
    footer = raw.rfind(b'APETAGEX')
    if footer < 0 or footer + 32 > len(raw):
        raise ValueError('缺少完整的 APEv2 尾部')
    size = int.from_bytes(raw[footer+12:footer+16], 'little')
    start = footer + 32 - size
    if size < 32 or start < 0:
        raise ValueError('APEv2 标签长度异常')
    if start >= 32 and raw[start-32:start-24] == b'APETAGEX':
        start -= 32
    buf = BytesIO()
    if ape:
        ape.save(buf)
    path.write_bytes(raw[:start] + buf.getvalue() + raw[footer+32:])


def copy_mp3_tags(source, dest):
    """为新编码的 MP3 迁移歌词、封面、多值歌手等，排除旧增益和编码延时。"""
    try:
        tags = ID3(source, translate=False)
    except ID3NoHeaderError:
        pass
    else:
        clean_tags(tags)
        tags.delall('COMM:iTunSMPB')
        tags.delall('TXXX:iTunSMPB')
        tags.save(dest, v2_version=3 if tags.version[1] == 3 else 4)
    try:
        ape = APEv2(source)
    except APENoHeaderError:
        return
    clean_tags(ape)
    if ape:
        ape.save(dest)


def playback_tags(path, gain_db=None, peak_db=None):
    """无帧增益路径时，只写回放标签。gain_db 为 None 时只清理旧增益。"""
    suffix = path.suffix.lower()
    audio = {'.flac': FLAC, '.wav': WAVE, '.m4a': MP4}[suffix](path)
    if audio.tags is None:
        if gain_db is None:
            return
        audio.add_tags()
    changed = clean_tags(audio.tags)
    if gain_db is not None:
        values = {'REPLAYGAIN_TRACK_GAIN': f'{gain_db:+.2f} dB',
                  'REPLAYGAIN_TRACK_PEAK': f'{10 ** (peak_db / 20):.8f}'}
        for key, value in values.items():
            if suffix == '.wav':
                audio.tags.add(TXXX(encoding=3, desc=key, text=[value]))
            elif suffix == '.m4a':
                audio.tags['----:com.apple.iTunes:' + key.lower()] = [value.encode('ascii')]
            else:
                audio.tags[key] = [value]
    if changed or gain_db is not None:
        audio.save()
