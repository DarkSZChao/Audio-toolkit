"""按清单从开头保留到指定时间。Windows / Python 3.12，依赖项目环境和 FFmpeg。"""
import csv
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import tempfile

from mutagen.id3 import TIT2
from mutagen.mp3 import MP3

from ..filetimes import install, stamp
from ..tags.metadata import edit_m4a, extra_frames, read_tags, values
from ..media import LIBRARY_FORMATS, probe, run as run_command, packets
from ..paths import REPORTS, batch_id


def seconds(value):
    if value is None:
        return None
    if not re.fullmatch(r'\d+:[0-5]\d', value):
        raise ValueError(f'请填写 分:秒，例如 4:06，收到 {value!r}')
    m, s = map(int, value.split(':'))
    if not (m or s):
        raise ValueError('截断点必须大于零')
    return 60 * m + s


def paths(root, filename, live):
    relative = Path(filename)
    if relative.anchor or '..' in relative.parts or relative.suffix.lower() not in LIBRARY_FORMATS:
        raise ValueError(f'需要根目录下的相对 MP3 / M4A 文件名 {filename}')
    requested = root / relative
    if requested.parent.resolve() != requested.parent:
        raise ValueError(f'跳过链接目录 {relative.parent}')
    title, sep, artists = requested.stem.rpartition(' - ')
    if not title or not sep or not artists:
        raise ValueError(f'文件名应为 歌名 - 歌手.mp3  {filename}')
    base = title.removesuffix(' (Live)')
    if live is not None:
        title = base + (' (Live)' if live else '')
    dest = requested.with_name(f'{title} - {artists}{requested.suffix}')
    # 使用精确文件名，防止选中同名歌曲的其他演唱版本。
    if requested != dest and os.path.lexists(requested) and os.path.lexists(dest):
        raise FileExistsError(f'新旧名称同时存在 {requested.name} 和 {dest.name}')
    source = requested if os.path.lexists(requested) else dest
    if source.is_symlink() or not source.is_file() or source.stat().st_nlink != 1:
        raise ValueError(f'文件不存在或是链接 {filename}')
    return source, dest, title


def command(*args):
    return run_command(list(args)).stdout


def decoded(path, end=None):
    """对解码得到的 PCM 计算指纹和实际播放时长，不将 PCM 写入音乐库。"""
    limit = [] if end is None else ['-t', str(end)]
    output = command('ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', path,
                     '-map', '0:a:0', *limit, '-c:a', 'pcm_s32le', '-progress', 'pipe:1',
                     '-f', 'hash', '-hash', 'sha256', '-')
    fields = dict(line.split('=', 1) for line in output.splitlines() if '=' in line)
    return int(fields['out_time_us']), fields['SHA256']


def packet_bounds(path):
    rows = list(packets(path))
    if not rows:
        raise ValueError('没有音频包')
    return rows[0][0], sum(rows[-1])


def tag_crc(data):
    """LAME 信息标签使用的 CRC-16。"""
    value = 0
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ (0xa001 if value & 1 else 0)
    return value


def set_end_padding(data, info, end):
    # FFmpeg 复制完整帧。只调整它新建的 Xing/Info 帧的末尾填充，保持音频帧不动。
    offsets = [i for i in (13, 21, 36) if data[i:i+4] in (b'Xing', b'Info')]
    if len(offsets) != 1:
        raise ValueError('找不到唯一的 Xing/Info 头')
    start = offsets[0]
    tag = start + 120  # 标志、帧数、字节数、100 字节 TOC 以及质量字段均存在
    if (int.from_bytes(data[start+4:start+8]) != 15 or data[tag:tag+4] != b'Lavf'
            or len(data) < 190):
        raise ValueError('FFmpeg 信息头布局不符，保留原件')
    # 部分 FFmpeg 版本固定校验前 190 字节。单声道或低采样率下
    # CRC 字段位于这段范围内，计算前先将它清零，并沿用原来的覆盖范围。
    offset = tag + 34
    expected = int.from_bytes(data[offset:offset+2])
    data[offset:offset+2] = bytes(2)
    length = next((n for n in (offset, 190) if tag_crc(data[:n]) == expected), None)
    if length is None:
        raise ValueError('FFmpeg 信息头校验不符，保留原件')
    frames = int.from_bytes(data[start+8:start+12])
    delay = int.from_bytes(data[tag+21:tag+24]) >> 12
    samples = 1152 if info.version == 1 else 576
    padding = frames * samples - delay - (round(end * 1000) * info.sample_rate + 500) // 1000
    if not 0 <= padding <= 4095:
        raise ValueError('无法用 MP3 尾部填充表示此截断点')
    data[tag+21:tag+24] = ((delay << 12) | padding).to_bytes(3)
    data[offset:offset+2] = tag_crc(data[:length]).to_bytes(2)


def cut_audio(source, tmp, end, original):
    command('ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-n', '-i', source,
            '-map', '0:a:0', '-t', str(end), '-c:a', 'copy', '-map_metadata', '-1',
            '-map_chapters', '-1', '-write_xing', '1', '-id3v2_version', '0',
            '-write_id3v1', '0', '-f', 'mp3', tmp)
    data = bytearray(tmp.read_bytes())
    set_end_padding(data, MP3(source).info, end)
    first, last = packet_bounds(source)
    audio, stop = packet_bounds(tmp)
    if data[audio:stop] != original[first:first + stop - audio]:
        raise ValueError('保留的 MP3 压缩音频帧与原件不一致')
    return data[:stop] + original[last:]  # 复制原文件的尾部标签


def prepare(source, staged, title, end):
    if source.suffix.lower() == '.m4a':
        from .export import clip_m4a
        from .segment import Segment
        stream = probe(source)
        if end is None:
            shutil.copyfile(source, staged)
        else:
            clip_m4a(source, staged, stream, Segment(0, end * 1000))
        edit_m4a(staged, title)
        return
    tags = read_tags(source)
    if tags.version[:2] not in ((2, 3), (2, 4)):
        raise ValueError('仅支持 ID3v2.3 或 ID3v2.4')
    old = source.read_bytes()
    body = old[tags.size:]
    if end is not None:
        body = cut_audio(source, staged.with_suffix('.audio'), end, old)
        if 'TLEN' in tags:
            tags['TLEN'].text = [str(end * 1000)]
    expected = extra_frames(tags)
    tags.add(TIT2(encoding=1 if tags.version[1] == 3 else 3, text=[title]))
    header = BytesIO()
    tags.save(header, v2_version=tags.version[1])
    with staged.open('xb') as f:
        f.write(header.getbuffer())
        f.write(body)
    saved = read_tags(staged)
    if (values(saved) != values(tags) or saved.version != tags.version
            or saved.unknown_frames != tags.unknown_frames or extra_frames(saved) != expected):
        raise ValueError('标题、歌手或其他标签核验失败')
    if end is None:
        if staged.read_bytes()[saved.size:] != body:
            raise ValueError('只改标签时音频内容发生变化')
    else:
        duration, fingerprint = decoded(staged)
        if duration != end * 1_000_000 or (duration, fingerprint) != decoded(source, end):
            raise ValueError(f'解码样本或时长不一致，实测 {duration / 1e6:.6f} 秒')


def run(root, jobs, dry_run):
    if os.name != 'nt':
        raise OSError('需要 Windows 的文件时间和无覆盖改名支持')
    root = Path(root).resolve(strict=True)
    history = REPORTS if root.drive == REPORTS.drive else root.parent / '.build' / 'reports'
    out = history / ('clip_' + batch_id())
    plans, occupied = [], set()
    for filename, until, live in jobs:
        source, dest, title = paths(root, filename, live)
        if occupied.intersection({source, dest}):
            raise ValueError(f'清单中有重复或冲突任务 {filename}')
        occupied.update({source, dest})
        original = stamp(source)
        end = seconds(until)
        duration = None
        if end is not None:
            duration, _ = decoded(source)
            if duration < end * 1_000_000:
                raise ValueError(f'{source.name} 只有 {duration / 1e6:.6f} 秒，不能延长到 {until}')
            if duration == end * 1_000_000:
                end = None
        if end is None and source == dest and values(read_tags(source))[0] == title:
            print(f'已一致  {source.name}')
            continue
        plans.append((source, dest, title, end, original, duration))
        print(f'{source.name} → {dest.name}  ' + (f'保留至 {until}' if end else '仅改标题和文件名'))
    if dry_run or not plans:
        print(f'待处理 {len(plans)} 首，未写入')
        return

    out.mkdir(parents=True)
    print(f'备份和记录  {out}')
    with (out / 'before.csv').open('x', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['原路径', '新路径', '原解码秒数', '截断秒数', '创建FILETIME', '修改FILETIME'])
        for source, dest, _, end, original, duration in plans:
            writer.writerow([source.relative_to(root), dest.relative_to(root),
                             duration / 1e6 if duration else '', end, *original[2]])
        f.flush()
        os.fsync(f.fileno())
    # 全部副本通过核验后才开始替换。原件保留在本次独立目录中。
    with tempfile.TemporaryDirectory(dir=out) as folder:
        for i, (source, dest, title, end, _, _) in enumerate(plans):
            prepare(source, Path(folder) / f'{i}{source.suffix}', title, end)
            print(f'[{i+1}/{len(plans)}] 副本核验通过  {dest.name}')
        for i, (source, dest, _, _, original, _) in enumerate(plans):
            install(source, Path(folder) / f'{i}{source.suffix}', dest,
                    out / 'originals' / source.relative_to(root), original)
            print(f'[{i+1}/{len(plans)}] 已完成  {dest.name}')
    print(f'完成 {len(plans)} 首，跳过 {len(jobs)-len(plans)} 首')
    return out
