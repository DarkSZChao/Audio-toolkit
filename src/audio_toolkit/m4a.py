"""M4A 共用的标签、无损封装、ALAC 编码和音频核验。"""
from mutagen.flac import FLAC
from mutagen.id3 import ID3, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4Cover
from mutagen.wave import WAVE

from . import media


def fragmented(path):
    """流媒体下载的分片 MP4 可能没有常规采样表，先重封装便于索引和调增益。"""
    with path.open('rb') as f:
        while len(header := f.read(8)) == 8:
            if header[4:] == b'moof':
                return True
            size = int.from_bytes(header[:4])
            if size == 1:
                size = int.from_bytes(f.read(8)) - 8
            if size < 8:
                break
            f.seek(size - 8, 1)
    return False


def fingerprint(path, *, decoded=False, filters=None, pcm24=False):
    args = ['-af', filters] if filters else []
    codec = 'pcm_s32le' if decoded else 'copy'
    if pcm24:
        codec = 'pcm_s24le'
    result = media.run([*media.FFMPEG, '-v', 'error', '-xerror', '-abort_on', 'empty_output',
                        '-i', path, '-map', '0:a:0', *args, '-c:a', codec,
                        '-f', 'hash', '-hash', 'sha256', '-'])
    value = result.stdout.strip()
    if not value.startswith('SHA256=') or len(value) != 71:
        raise ValueError('无法核验音频内容')
    return value


def _foreign_tags(source, container):
    # FFmpeg 已迁移可识别的普通字段。这里补齐多值歌手、歌词和封面。
    fields = {}
    if container == 'flac':
        audio = FLAC(source)
        for key, atom in [('title', '©nam'), ('artist', '©ART'), ('album', '©alb'),
                          ('albumartist', 'aART'), ('lyrics', '©lyr'), ('date', '©day'),
                          ('genre', '©gen'), ('composer', '©wrt'), ('comment', '©cmt')]:
            if audio.get(key):
                fields[atom] = list(audio[key])
        pictures = audio.pictures
    else:
        try:
            tags = WAVE(source).tags if container == 'wav' else ID3(source)
        except ID3NoHeaderError:
            return fields
        if not tags:
            return fields
        for key, atom in [('TIT2', '©nam'), ('TPE1', '©ART'), ('TPE2', 'aART'),
                          ('TALB', '©alb'), ('TCON', '©gen'), ('TDRC', '©day'), ('TCOM', '©wrt')]:
            if key in tags:
                fields[atom] = list(map(str, tags[key].text))
        if lyrics := tags.getall('USLT'):
            fields['©lyr'] = [x.text for x in lyrics]
        pictures = tags.getall('APIC')
    for pic in pictures:
        fmt = {'image/png': MP4Cover.FORMAT_PNG, 'image/jpeg': MP4Cover.FORMAT_JPEG}.get(pic.mime)
        if fmt:
            fields.setdefault('covr', []).append(MP4Cover(pic.data, imageformat=fmt))
    return fields


def copy_tags(source, dest, stream, *, changed=False):
    container = stream['container']
    if 'mp4' in container.split(','):
        fields = dict(MP4(source).tags or {})
    else:
        fields = _foreign_tags(source, container)
    output = MP4(dest)
    if output.tags is None:
        output.add_tags()
    output.tags.update(fields)
    if changed:
        media.clean_tags(output.tags)
        output.tags.pop('----:com.apple.iTunes:iTunSMPB', None)
    output.save()


def check_output(path, stream, codec):
    actual = media.probe(path)
    if (actual['codec_name'] != codec or actual['channels'] != stream['channels']
            or actual['sample_rate'] != stream['sample_rate']):
        raise ValueError('M4A 编码、采样率或声道数核验失败')


# 采用常用 AAC-LC 目标码率；根据整条音轨而非文件大小估算，避免计入封面。
AAC_RATES = (48, 64, 80, 96, 128, 160, 192, 224, 256, 320, 384, 448, 512)


def aac_kbps(stream):
    bps = stream.get('bit_rate')
    if not str(bps).isdigit() or int(bps) <= 0:
        return 128
    # 可变码率会在标称值附近波动。例如 98 kbps 属于约 96 kbps 的音源。
    nearest = min(range(len(AAC_RATES)), key=lambda i: abs(AAC_RATES[i] * 1000 - int(bps)))
    return AAC_RATES[min(nearest + 1, len(AAC_RATES) - 1)]


def aac_args(rate, kbps):
    return ['-c:a', 'aac', '-profile:a', 'aac_low', '-b:a', f'{kbps}k',
            '-movie_timescale', str(rate), '-movflags', '+faststart']


def encode_aac(source, dest, stream, filters, *, tags_from=None):
    """精确选区或其他波形处理后，直接从原音轨生成一次 AAC-LC。"""
    kbps = aac_kbps(stream)
    media.run([*media.FFMPEG, '-v', 'error', '-xerror', '-abort_on', 'empty_output',
               '-y', '-i', source, '-map', '0:a:0', '-map_metadata', '-1', '-map_chapters', '-1',
               '-af', filters, *aac_args(stream['sample_rate'], kbps), dest])
    copy_tags(tags_from or source, dest, stream, changed=True)
    check_output(dest, stream, 'aac')
    return kbps


def playback_ms(stream, decoded_ms):
    # AAC 最后一帧可能含填充，播放器按 MP4 音轨的有效时长停止。
    # 只接受一个 AAC 帧以内的尾差，防止错误时长标签掩盖截断。
    if stream['codec_name'] == 'aac' and stream.get('duration') not in (None, 'N/A'):
        expected = round(float(stream['duration']) * 1000)
        if expected > 0 and 0 <= decoded_ms - expected <= 1024 * 1000 / int(stream['sample_rate']) + 1:
            return expected
    return decoded_ms


def write(source, dest, stream, *, filters=None, exact=True):
    """无滤镜时复制 AAC/ALAC 音轨。PCM/FLAC 用 ALAC，逐样本核验后才可替换。"""
    copy = not filters and stream['codec_name'] in ('aac', 'alac')
    codec = stream['codec_name'] if copy else 'alac'
    # 位深不超过 16 的无损源保留 16 位。浮点运算和 AAC 精确裁剪使用 24 位。
    narrow = (stream['codec_name'] == 'pcm_s16le' or stream.get('bits_per_raw_sample') == '16')
    fmt = 's16p' if narrow and exact else 's32p'
    args = ['-c:a', 'copy'] if copy else ['-c:a', 'alac', '-sample_fmt', fmt]
    if filters:
        args += ['-af', filters]
    media.run([*media.FFMPEG, '-v', 'error', '-xerror', '-abort_on', 'empty_output',
               '-y', '-i', source, '-map', '0:a:0', '-map_metadata', '0', '-map_chapters', '-1',
               *args, '-movflags', '+faststart', dest])
    copy_tags(source, dest, stream, changed=bool(filters))
    check_output(dest, stream, codec)
    if not exact:
        return  # 整曲增益会另行核验波形差值。
    # AAC 解码为浮点，精确裁剪按目标 24 位精度对比，其余无损操作按完整位深对比。
    pcm24 = bool(filters and stream['codec_name'] == 'aac')
    reference = filters + ',aformat=sample_fmts=s32p' if pcm24 else filters
    expected = fingerprint(source, decoded=True, filters=reference, pcm24=pcm24)
    if expected != fingerprint(dest, decoded=True, pcm24=pcm24):
        raise ValueError('解码后样本不一致，原件保留。请检查源音频位深是否超过 ALAC 编码器能力')
