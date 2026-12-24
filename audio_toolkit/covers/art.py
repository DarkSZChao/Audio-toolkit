"""封面转换、剪贴板读取、备份和只改标签的写入。"""
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

from mutagen.id3 import APIC
from mutagen.mp4 import MP4, MP4Cover

from .. import filetimes, m4a, media, paths
from ..tags.metadata import read_tags, embedded_cover
from .links import MAX_BYTES


@dataclass(frozen=True)
class Picture:
    jpeg: bytes
    preview: bytes
    width: int
    height: int


def read_file(path):
    with Path(path).open('rb') as f:
        return f.read(MAX_BYTES + 1)


def dib_to_bmp(dib):
    """Windows CF_DIB 缺少 BMP 的 14 字节文件头，保留色表和通道掩码。"""
    if len(dib) < 40:
        raise ValueError('剪贴板位图不完整')
    size, _, _, _, bits, compression = struct.unpack_from('<IiiHHI', dib)
    colors = struct.unpack_from('<I', dib, 32)[0] or (1 << bits if bits <= 8 else 0)
    offset = size + colors * 4
    if size == 40 and compression in (3, 6):
        offset += 12 if compression == 3 else 16
    if size < 40 or offset >= len(dib):
        raise ValueError('剪贴板位图格式不支持')
    return struct.pack('<2sIHHI', b'BM', len(dib) + 14, 0, 0, offset + 14) + dib


def clipboard():
    import win32clipboard as cb
    png = cb.RegisterClipboardFormat('PNG')
    cb.OpenClipboard()
    try:
        if cb.IsClipboardFormatAvailable(png):
            return bytes(cb.GetClipboardData(png))
        if cb.IsClipboardFormatAvailable(cb.CF_DIB):
            return dib_to_bmp(cb.GetClipboardData(cb.CF_DIB))
        if cb.IsClipboardFormatAvailable(cb.CF_HDROP):
            return Path(cb.GetClipboardData(cb.CF_HDROP)[0])
        if cb.IsClipboardFormatAvailable(cb.CF_UNICODETEXT):
            return cb.GetClipboardData(cb.CF_UNICODETEXT).strip()
    finally:
        cb.CloseClipboard()
    raise ValueError('剪贴板里没有图片或链接')


def _convert(data, *args):
    proc = subprocess.run([*media.FFMPEG, '-v', 'error', '-xerror', '-protocol_whitelist', 'pipe',
                           '-max_pixels', '50000000', '-i', 'pipe:0', '-frames:v', '1',
                           *args, '-f', 'image2pipe', 'pipe:1'], input=data, capture_output=True,
                          timeout=15)
    if proc.returncode or not proc.stdout:
        raise ValueError('图片无法解码，请尝试其他 JPG、PNG、WebP 或 BMP 图片')
    return proc.stdout


def _scale(width, height):
    return (f"scale=w='min(iw,{width})':h='min(ih,{height})':"
            "force_original_aspect_ratio=decrease:flags=lanczos,setsar=1")


def dimensions(data):
    if not data or len(data) > MAX_BYTES:
        raise ValueError('请选择 20 MB 以内的非空图片')
    if not (data.startswith((b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n', b'BM'))
            or data.startswith(b'RIFF') and data[8:12] == b'WEBP'):
        raise ValueError('请使用 JPG、PNG、WebP 或 BMP 图片')
    proc = subprocess.run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'pipe',
                           '-max_pixels', '50000000', '-i', 'pipe:0', '-select_streams', 'v:0',
                           '-show_entries', 'stream=width,height', '-of', 'csv=p=0'],
                          input=data, capture_output=True, timeout=10)
    if proc.returncode or not proc.stdout.strip():
        raise ValueError('无法读取图片尺寸')
    width, height = map(int, proc.stdout.strip().split(b','))
    if min(width, height) < 1 or width * height > 50_000_000:
        raise ValueError('图片尺寸无效或过大')
    return width, height


def prepare(data):
    width, height = dimensions(data)
    if max(width, height) > 1280 or not data.startswith(b'\xff\xd8\xff'):
        data = _convert(data, '-vf', _scale(1280, 1280), '-c:v', 'mjpeg', '-q:v', '2',
                        '-pix_fmt', 'yuvj444p')
        width, height = dimensions(data)
    if max(width, height) > 1280:
        raise ValueError('封面尺寸核验失败')
    preview = _convert(data, '-vf', _scale(500, 278), '-c:v', 'png')
    return Picture(data, preview, width, height)


def _mp3(source, staged, jpeg):
    tags = read_tags(source)
    offset = tags.size or 0
    version = tags.version[1]
    for frame in tags.getall('APIC'):
        if frame.type in (0, 3):
            del tags[frame.HashKey]
    desc = 'Cover'
    while 'APIC:' + desc in tags:
        desc += ' (Front)'
    tags.add(APIC(encoding=1 if version == 3 else 3, mime='image/jpeg',
                  type=3, desc=desc, data=jpeg))
    header = BytesIO()
    tags.save(header, v2_version=version)
    with source.open('rb') as src, staged.open('xb') as dest:
        dest.write(header.getbuffer())
        src.seek(offset)
        shutil.copyfileobj(src, dest)
    saved = read_tags(staged)
    if saved != tags or saved.unknown_frames != tags.unknown_frames or saved.version != tags.version:
        raise ValueError('MP3 标签回读不一致')


def save(source, folder, expected, jpeg, *, backups=paths.BACKUPS):
    """仅写预览时选定的文件。写入之前及替换时均核对原件。"""
    if (not source.is_relative_to(folder) or source.resolve() != source
            or source.stat().st_nlink != 1 or filetimes.stamp(source) != expected):
        raise ValueError('歌曲已变化或含链接，请刷新后重新选择')
    if not jpeg.startswith(b'\xff\xd8\xff') or max(dimensions(jpeg)) > 1280:
        raise ValueError('请选择有效的 JPEG 封面，最长边不超过 1280 像素')
    if source.suffix.lower() not in media.LIBRARY_FORMATS:
        raise ValueError('仅支持 MP3 或 M4A')
    stream = media.probe(source)
    if embedded_cover(source) == jpeg:
        return None
    if backups.drive != source.drive:
        backups = folder / '.build' / 'backups'
    backup = backups / ('cover_' + paths.batch_id()) / source.relative_to(folder)
    with tempfile.TemporaryDirectory(dir=source.parent, prefix='.normalize-') as tmp:
        staged = Path(tmp) / source.name
        if stream['codec_name'] == 'mp3':
            _mp3(source, staged, jpeg)
        else:
            shutil.copy2(source, staged)
            song = MP4(staged)
            if song.tags is None:
                song.add_tags()
            song['covr'] = [MP4Cover(jpeg, imageformat=MP4Cover.FORMAT_JPEG),
                            *song.get('covr', [])[1:]]
            song.save()
            if MP4(staged).tags != song.tags:
                raise ValueError('M4A 标签回读不一致')
        if embedded_cover(staged) != jpeg or m4a.fingerprint(staged) != m4a.fingerprint(source):
            raise ValueError('封面或音频包核验失败，原文件未改动')
        filetimes.install(source, staged, source, backup, expected)
    return backup
