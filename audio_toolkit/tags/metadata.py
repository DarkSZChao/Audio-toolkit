"""更新 MP3 / M4A 标题和多值歌手，验证音频不变。"""
from io import BytesIO
import os
from pathlib import Path
import shutil
import tempfile

from mutagen import MutagenError
from mutagen.apev2 import APEv2, APENoHeaderError
from mutagen.id3 import TIT2, TPE1
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Tags

from .. import m4a, media
from ..console import paint, YELLOW
from ..filetimes import RecoveryError, commit, restore_and_check, stamp
from .cleanup import clean_fields, legacy_genres, write_legacy
from .names import parse_name


def read_tags(path):
    if path.suffix.lower() == '.m4a':
        song = MP4(path)
        return song.tags if song.tags is not None else MP4Tags()
    song = MP3(path, translate=False)
    if song.tags is None:
        song.add_tags()
    tags = song.tags
    if tags.version[:2] == (2, 2):
        raise ValueError("旧版 ID3v2.2，跳过以避免转换其他字段")
    return tags


def embedded_cover(path):
    tags = read_tags(path)
    if isinstance(tags, MP4Tags):
        return next((bytes(image) for image in tags.get('covr', []) if image), None)
    pictures = [pic for pic in tags.getall('APIC') if pic.data and pic.mime != '-->']
    if pictures:
        return min(pictures, key=lambda pic: pic.type != 3).data
    # 部分 MP3 仅在文件尾的 APEv2 标签中嵌入图片。
    try:
        ape = APEv2(path)
    except APENoHeaderError:
        return None
    for key in ape:
        if key.lower().startswith('cover art ('):
            data = bytes(ape[key]).partition(b'\0')[2]
            if data:
                return data
    return None


def has_cover(path):
    return bool(embedded_cover(path))


def warn_missing_covers(root, paths):
    """整理完成后只读检查，按最终相对路径集中提示，不改变处理状态。"""
    missing, unreadable = [], []
    for path in paths:
        if path.suffix.lower() not in media.LIBRARY_FORMATS:
            continue
        try:
            if not has_cover(path):
                missing.append(path.relative_to(root))
        except (MutagenError, OSError, ValueError, TypeError):
            unreadable.append(path.relative_to(root))
    for label, files in (('缺少内嵌封面', missing), ('无法检查封面', unreadable)):
        if files:
            print(paint(f'警告  {len(files)} 首音乐{label}', YELLOW))
            for name in sorted(files):
                print(paint(f'  {name}', YELLOW))


def values(tags):
    if isinstance(tags, MP4Tags):
        return (tags.get('©nam') or [''])[0], list(tags.get('©ART', []))
    return str(tags.get('TIT2', '')), list(tags['TPE1'].text) if 'TPE1' in tags else []


def extra_frames(tags):
    return {key: (frame.pprint(), getattr(frame, 'data', None))
            for key, frame in tags.items() if key not in ('TIT2', 'TPE1')
            # Mutagen 保存时省略完全空白的专辑帧，非空专辑仍逐项核对。
            and not (key == 'TALB' and not str(frame))}


def edit_m4a(path, title, artists=None, *, clean=False):
    # 仅对暂存副本操作。保留专辑、歌词、封面和其他自定义字段。
    song = MP4(path)
    if song.tags is None:
        song.add_tags()
    song.tags['©nam'] = [title]
    if artists is not None:
        song.tags['©ART'] = list(artists)
    if clean:
        clean_fields(song.tags)
    song.save()
    saved = MP4(path).tags
    if saved != song.tags or values(saved) != values(song.tags):
        raise ValueError('M4A 标签回读不一致')


def update(path, target, original, preserve_file_time, tags, legacy):
    # 在同一目录的副本上写入，验证成功后才替换原文件。
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        if path.suffix.lower() == '.m4a':
            shutil.copyfile(path, tmp)
            edit_m4a(tmp, *target, clean=True)
            if m4a.fingerprint(tmp) != m4a.fingerprint(path) or stamp(path) != original:
                raise ValueError('M4A 音频包或原文件发生变化，保留原件')
            shutil.copymode(path, tmp)
            commit(path, tmp, original[2], preserve_file_time)
            return
        old_size = tags.size
        version = 3 if tags.version[1] == 3 and len(target[1]) == 1 else 4
        if version == 4 and tags.version[1] == 3:
            # 转换会丢弃无法映射的帧，遇到这类情况保留原文件。
            unsupported = set(tags) & {'RVAD', 'EQUA', 'TRDA', 'TSIZ'}
            if unsupported or tags.unknown_frames:
                raise ValueError(f'ID3v2.4 无法无损转换旧帧 {unsupported or "未知帧"}')
            keys = set(tags)
            tags.update_to_v24()
            conversions = {'TYER': 'TDRC', 'TDAT': 'TDRC', 'TIME': 'TDRC',
                           'TORY': 'TDOR', 'IPLS': 'TIPL'}
            if any(conversions.get(key) not in tags for key in keys - tags.keys()):
                raise ValueError('转换 ID3 版本将丢失其他字段')
        expected_frames = extra_frames(tags)
        encoding = 1 if version == 3 else 3
        tags.setall('TIT2', [TIT2(encoding=encoding, text=[target[0]])])
        tags.setall('TPE1', [TPE1(encoding=encoding, text=target[1])])
        # 原样复制音频和尾部，单独处理旧标签的类型。
        header = BytesIO()
        # 保留原有 v2.3 多值文本分隔，不将网址等合并为一个字符串。
        tags.save(header, v2_version=version, v23_sep=None)
        with path.open('rb') as source, tmp.open('wb') as dest:
            dest.write(header.getbuffer())
            source.seek(old_size)
            shutil.copyfileobj(source, dest)
        write_legacy(tmp, *legacy)
        saved = read_tags(tmp)
        if values(saved) != target or clean_fields(saved) or legacy_genres(tmp, saved) != (False, None):
            raise ValueError("标签回读验证失败")
        if extra_frames(saved) != expected_frames or tags.unknown_frames != saved.unknown_frames:
            raise ValueError('其他标签回读不一致，已保留原文件')
        if path.is_symlink() or stamp(path) != original:
            raise ValueError("处理期间文件发生变化，请重新运行")
        shutil.copymode(path, tmp)
        commit(path, tmp, original[2], preserve_file_time)
    finally:
        tmp.unlink(missing_ok=True)


def sync_tags(path, dry_run=False, preserve_file_time=True, original=None, *,
             target=None, dest=None, update_metadata=True, notes=None):
    target = target or parse_name(path)
    dest = dest or path
    rename = path.name != dest.name
    original = original or stamp(path)
    is_m4a = path.suffix.lower() == '.m4a'
    if is_m4a and media.audio_suffix(media.probe(path)) != '.m4a':
        raise ValueError('请先执行格式检测与修复')
    write = False
    legacy = (False, None)
    if update_metadata:
        tags = read_tags(path)
        had_genre = not is_m4a and 'TCON' in tags
        changes = clean_fields(tags)
        if not is_m4a:
            legacy = legacy_genres(path, tags, had_genre)
            if legacy[0] or legacy[1] is not None:
                changes.append('清理旧版类型标签')
        if notes is not None:
            notes.extend(changes)
        write = bool(changes) or values(tags) != target or (
            not is_m4a and (tags.version[0] != 2 or (len(target[1]) > 1 and tags.version[1] != 4)))
    if not rename and not write:
        return '已一致'
    if os.name != 'nt':
        raise OSError('需要 Windows 的无覆盖重命名和 FILETIME 支持')
    if path.is_symlink() or path.stat().st_nlink != 1 or stamp(path) != original:
        raise ValueError('检测到链接或文件发生变化')
    action = ('改名并更新' if write else '改名') if rename else '更新'
    if dry_run:
        return '待' + action
    if rename:
        path.rename(dest)  # Windows 上若目标已存在则失败，绝不覆盖
    try:
        if rename and preserve_file_time:
            restore_and_check(dest, original[2])
        if write:
            update(dest, target, original, preserve_file_time, tags, legacy)
    except RecoveryError:
        raise
    except Exception:
        if rename:
            try:
                dest.rename(path)
                restore_and_check(path, original[2])
            except OSError as exc:
                raise RecoveryError(f'改名回滚失败，请检查 {path} 和 {dest}  {exc}') from exc
        raise
    return '已' + action
