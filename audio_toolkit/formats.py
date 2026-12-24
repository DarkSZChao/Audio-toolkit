"""检测容器、编码和扩展名。校正后缀、提取 MP4 音轨、无损封装和转换。"""
from collections import Counter
import csv
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shutil
import tempfile

from . import m4a, media
from .filetimes import install, stamp, RecoveryError
from .paths import BACKUPS, REPORTS, batch_id, walk_music

SCAN_EXTENSIONS = media.FORMATS | {'.mp4', '.adts', '.alac', '.wave', '.mpga', '.ogg', '.opus', '.wma', '.ape'}
OK, PENDING, SKIP, FAILED, FIXED = '格式匹配', '待修复', '跳过', '检测失败', '已修复'


@dataclass
class Check:
    source: Path
    state: str
    codec: str = ''
    container: str = ''
    target: Path | None = None
    reason: str = ''
    original: tuple | None = None
    digest: bytes = b''
    backup: Path | None = None
    convert: bool = False


def _digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').digest()


def _inspect(path):
    item = Check(path, OK)
    try:
        item.original = stamp(path)
        stream = media.inspect_audio(path, allow_mp4_video=True)
        item.codec = stream['codec_name'].upper()
        item.container = stream['container']
        suffix = media.audio_suffix(stream)
        in_mp4 = 'mp4' in item.container.split(',')
        if in_mp4 and (stream['has_video'] or stream['codec_name'] == 'mp3'):
            # MP4 即使内含 MP3 也不能只改后缀，必须分离音轨。
            codec = stream['codec_name']
            if codec in ('aac', 'alac', 'mp3'):
                suffix = '.mp3' if codec == 'mp3' else '.m4a'
                item.reason = f'提取 {item.codec} 音轨，不重新编码，保留文件时间'
            elif codec == 'flac' or codec.startswith('pcm_'):
                suffix = '.m4a'
                item.reason = '提取音轨并无损转 ALAC，逐样本核验，保留文件时间'
            else:
                item.state, item.reason = SKIP, '该 MP4 音轨暂不支持无损提取，保留原件'
                return item
            item.convert = True
        elif not suffix:
            item.state, item.reason = SKIP, '该容器与编码组合暂不支持自动修复'
            return item
        elif suffix in ('.flac', '.wav'):
            suffix, item.convert, item.reason = '.m4a', True, '无损转 ALAC，逐样本核验'
        elif suffix == '.aac':
            suffix, item.convert, item.reason = '.m4a', True, 'AAC 重新封装，不重新编码'
        elif suffix == '.m4a' and m4a.fragmented(path):
            item.convert, item.reason = True, '分片 M4A 重新封装，不重新编码'
        if item.convert or suffix != path.suffix.lower():
            item.target = path.with_suffix(suffix)
            if not item.convert:
                item.reason = '只校正扩展名'
            if item.target != path and os.path.lexists(item.target):
                item.state, item.reason = SKIP, '目标已存在，不覆盖'
            elif path.stat().st_nlink != 1 or path.resolve() != path:
                item.state, item.reason = SKIP, '文件包含链接'
            else:
                # 对异常文件完整解码，避免给截断或不可解码的文件换后缀。
                media.run([*media.FFMPEG, '-v', 'error', '-xerror', '-abort_on', 'empty_output',
                           '-i', path, '-map', '0:a:0', '-f', 'null', '-'])
                item.digest = _digest(path)
                if stamp(path) != item.original:
                    raise ValueError('检测期间文件已变动')
                item.state = PENDING
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        item.state, item.reason = FAILED, str(exc).strip().replace('\n', ' ')
    return item


def scan(folder):
    items = [_inspect(path) for path in walk_music(folder, SCAN_EXTENSIONS)]
    counts = Counter(x.target for x in items if x.state == PENDING)
    for item in items:
        if item.state == PENDING and counts[item.target] > 1:
            item.state, item.reason = SKIP, '多个文件将改成同一名称'
    return items


def _convert(src, staged):
    stream = media.inspect_audio(src, allow_mp4_video=True)
    if staged.suffix.lower() == '.mp3':
        media.run([*media.FFMPEG, '-v', 'error', '-xerror', '-abort_on', 'empty_output',
                   '-n', '-i', src, '-map', '0:a:0', '-map_metadata', '0', '-map_chapters', '-1',
                   '-c:a', 'copy', '-write_xing', '1', staged])
        actual = media.probe(staged)
        if any(actual[k] != stream[k] for k in ('codec_name', 'sample_rate', 'channels')):
            raise ValueError('提取后的 MP3 编码、采样率或声道数不符')
        if m4a.fingerprint(src, decoded=True) != m4a.fingerprint(staged, decoded=True):
            raise ValueError('提取后的 MP3 解码样本不一致，原件保留')
    else:
        m4a.write(src, staged, stream)
    if 'mp4' in stream['container'].split(',') and stream['codec_name'] in ('mp3', 'aac', 'alac'):
        if m4a.fingerprint(src) != m4a.fingerprint(staged):
            raise ValueError('提取前后音频包不一致，原件保留')


def _repair(item, backup):
    src, dest = item.source, item.target
    if src.resolve() != src or stamp(src) != item.original or src.stat().st_nlink != 1:
        raise ValueError('预览后文件变动，请重新检测')
    if dest != src and os.path.lexists(dest):
        raise FileExistsError('目标已存在，不覆盖')
    with tempfile.TemporaryDirectory(dir=src.parent, prefix='.normalize-') as tmp:
        staged = Path(tmp) / dest.name
        if item.convert:
            if _digest(src) != item.digest:
                raise ValueError('文件内容与预览不一致，请重新检测')
            _convert(src, staged)
        else:
            shutil.copy2(src, staged)
        if _digest(src if item.convert else staged) != item.digest:
            raise ValueError('文件内容与预览不一致，请重新检测')
        install(src, staged, dest, backup, item.original)
    item.state, item.backup = FIXED, backup


def finish(folder, items, *, confirmed, reports=REPORTS, backups=BACKUPS):
    """仅执行确认过的清单，逐项记录。检测报告包含所有扫描结果。"""
    batch = batch_id()
    reports.mkdir(parents=True, exist_ok=True)
    if backups.drive != folder.drive:
        backups = folder / '.build' / 'backups'
    report = reports / f'formats_{batch}.csv'
    with report.open('x', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['文件', '容器', '音频编码', '建议文件名', '状态', '说明', '备份'])
        for item in items:
            relative = item.source.relative_to(folder)
            if confirmed and item.state == PENDING:
                try:
                    _repair(item, backups / batch / relative)
                except RecoveryError:
                    raise
                except Exception as exc:
                    item.state, item.reason = '修复失败', str(exc)
            writer.writerow([relative, item.container, item.codec, item.target.name if item.target else '',
                             item.state, item.reason, item.backup or ''])
            f.flush()
    return report
