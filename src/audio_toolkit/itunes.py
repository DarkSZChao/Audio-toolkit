"""iTunes 本机接口。添加和刷新须经清单确认，不删除曲目或同步设备。"""
import csv
import hashlib
import math
import os
import re
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import media, music_index
from .filetimes import stamp
from .paths import REPORTS, batch_id

from mutagen import MutagenError
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from .tags.metadata import values


def connect():
    try:
        from win32com.client import dynamic
    except ImportError as exc:
        raise RuntimeError('导入需要 pywin32，请用项目启动脚本安装依赖') from exc
    try:
        app = dynamic.Dispatch('iTunes.Application')
    except Exception as exc:
        raise RuntimeError('无法连接本机 iTunes，请确认已安装 Windows 版 iTunes 并打开目标资料库。') from exc
    print(f'iTunes {app.Version}，资料库 {app.LibraryPlaylist.Tracks.Count} 项')
    return app


def persistent_id(app, obj):
    return f'{app.ITObjectPersistentIDHigh(obj)}:{app.ITObjectPersistentIDLow(obj)}'


def location_key(path):
    return os.path.normcase(os.path.abspath(path))


def normalize_artist(value):
    return re.sub(r'[\s&＆;/、,，\x00]+', '', value.casefold())


@dataclass(frozen=True)
class Track:
    path: str
    title: str
    artist: str
    duration: float
    added: datetime | None
    size: int = 0
    database_id: int = 0
    genre: str = ""

    @classmethod
    def read(cls, track):
        # COM DATE 是本地墙钟时间，保留 iTunes 显示值，不做时区换算。
        return cls(track.Location or '', track.Name or '', track.Artist or '',
                   track.Duration, track.DateAdded.replace(tzinfo=None),
                   int(getattr(track, 'Size', 0) or 0), int(getattr(track, 'TrackDatabaseID', 0) or 0),
                   track.Genre or '')


class Library:
    def __init__(self, playlist):
        self.by_path = defaultdict(list)
        self.handles = {}
        self.titles = defaultdict(list)
        tracks = playlist.Tracks
        count = tracks.Count
        seen = 0
        for track in tracks:
            seen += 1
            if track.Kind == 1:  # ITTrackKindFile
                item = Track.read(track)
                self.handles[id(item)] = track
                self.record(item)
        if seen != count or playlist.Tracks.Count != count:
            raise RuntimeError('扫描期间 iTunes 曲目数量变化，已停止导入')

    def record(self, track):
        if track.path:
            self.by_path[location_key(track.path)].append(track)
        self.titles[track.title.strip().casefold()].append(track)


def add_one(playlist, path, timeout):
    status = playlist.AddFile(str(path))
    if status is None:
        raise RuntimeError('AddFile 未返回操作状态')
    deadline = time.monotonic() + timeout
    while status.InProgress:
        if time.monotonic() >= deadline:
            raise TimeoutError('等待导入超时，iTunes 可能仍在处理，请核对后再运行')
        time.sleep(0.1)
    result = status.Tracks
    if result is None or result.Count != 1:
        raise RuntimeError('未收到唯一的导入结果，请检查 iTunes')
    return Track.read(result.Item(1))


ADD, REFRESH, REVIEW = '待导入', '待刷新', '待选择'
RELINK, VERSION = '改用新路径', '另加版本'


@dataclass(frozen=True)
class Candidate:
    entry: music_index.Entry
    state: str
    digest: str
    library_id: str
    old: Track | None = None
    reason: str = ''
    file_genre: str | None = None
    genre_only: bool = False

    @property
    def path(self):
        return self.entry.path


@dataclass(frozen=True)
class ImportResult:
    entries: tuple
    statuses: dict
    report: Path | None
    cancelled: bool
    added_ids: tuple[int, ...] = ()

    @property
    def pending(self):
        return tuple(item for item in self.entries if item.state in (ADD, REFRESH))

    @property
    def review(self):
        return tuple(item for item in self.entries if item.state == REVIEW)


def fingerprint(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def remember(db, library_id, track, digest):
    if not track.path:
        return
    db.execute('INSERT OR REPLACE INTO files VALUES (?,?,?,?)',
               (library_id, track.database_id, location_key(track.path), digest))


def describe(path):
    if path.suffix.lower() == '.m4a':
        stream = media.probe(path)
        if media.audio_suffix(stream) != '.m4a':
            raise ValueError('需要先执行格式检测与修复')
        song = MP4(path)
        title, artists = values(song.tags) if song.tags else ('', [])
        seconds = float(stream.get('duration') or song.info.length)
        if not math.isfinite(seconds) or seconds <= 0:
            seconds = media.decoded_duration_ms(path) / 1000
        genre = ', '.join(song.tags.get('©gen', [])) if song.tags else ''
        return Track(str(path), title.strip(), '\0'.join(artists), seconds, None,
                     path.stat().st_size, genre=genre)
    song = MP3(path, translate=False)
    tags = song.tags or {}
    title = str(tags.get('TIT2', '')).strip()
    artists = tags['TPE1'].text if 'TPE1' in tags else []
    genre = ', '.join(tags['TCON'].text) if 'TCON' in tags else ''
    return Track(str(path), title, '\0'.join(artists), song.info.length, None,
                 path.stat().st_size, genre=genre)


def genre_change(old, new):
    if old == new:
        return ''
    before = repr(old) if old else '空'
    after = repr(new) if new else '清空'
    return f'类型 {before} → {after}'


def artist_names(file):
    artists = file.artist.split('\0')
    return {normalize_artist(file.artist), normalize_artist(artists[0])} - {''}


def matches(library, file):
    names = artist_names(file)
    if not file.title or not names:
        return []
    return [t for t in library.titles.get(file.title.casefold(), [])
            if normalize_artist(t.artist) in names]


def duration_change(path, recorded, estimate):
    # iTunes 只返回整秒。缺少可靠帧数时，MP3 头部估算可能把尾部数据算进去。
    tolerance = 1.1
    if abs(recorded - estimate) <= tolerance:
        return ''
    try:
        seconds = media.decoded_duration_ms(path) / 1000
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f'无法复核音频时长，已跳过 {exc}') from exc
    if abs(recorded - seconds) <= tolerance:
        return ''
    return f'时长 {recorded:g} → {seconds:.1f} 秒'


def classify(entry, library, library_id, db):
    path = entry.path
    key = location_key(path)
    existing = library.by_path.get(key, [])
    if len(existing) > 1:
        return Candidate(entry, '同一路径有多条记录，跳过', '', library_id)
    file = describe(path)
    digest = fingerprint(path)
    if stamp(path) != entry.original:
        raise ValueError('文件在扫描时已变化')
    if existing:
        old = existing[0]
        previous = db.execute('SELECT sha FROM files WHERE lib=? AND track=? AND path=?',
                              (library_id, old.database_id, key)).fetchone()
        reasons = []
        if previous and previous[0] != digest:
            reasons.append('内容已变化')
        if old.size and old.size != file.size:
            reasons.append('大小已变化')
        change = duration_change(path, old.duration, file.duration)
        if change:
            reasons.append(change)
        title_differs = file.title and file.title != old.title.strip()
        artist_differs = file.artist and normalize_artist(old.artist) not in artist_names(file)
        if not previous and (title_differs or artist_differs):
            reasons.append('标题或歌手不同')
        # 资料库可能在文件类型被删除后仍保留旧值，不能仅依靠文件指纹。
        genre_reason = genre_change(old.genre, file.genre)
        genre_only = bool(genre_reason) and not reasons
        if genre_reason:
            reasons.append(genre_reason)
        if reasons:
            return Candidate(entry, REFRESH, digest, library_id, old, '，'.join(reasons),
                             file.genre, genre_only)
        if not previous:
            # 首次遇到历史曲目只能对比 iTunes 已有信息。缓存不会改动 iTunes。
            remember(db, library_id, old, digest)
        return Candidate(entry, '路径已存在', digest, library_id, old)

    similar = matches(library, file)
    if any(t.added is None for t in similar):
        return Candidate(entry, '本批疑似重复', digest, library_id)
    real = [t for t in similar if t.added is not None]
    if len(real) > 1:
        return Candidate(entry, '同名同歌手有多个版本，跳过', digest, library_id)
    if real:
        old = real[0]
        reason = '旧文件无法定位'
        if old.path and Path(old.path).is_file():
            if Path(old.path).stat().st_size == file.size and fingerprint(Path(old.path)) == digest:
                return Candidate(entry, '异路径相同文件，跳过', digest, library_id, old)
            change = duration_change(path, old.duration, file.duration)
            reason = f'不同文件，{change}' if change else '文件内容不同，时长相近'
        change = genre_change(old.genre, file.genre)
        if change:
            reason += '，改用新路径时同步' + change
        return Candidate(entry, REVIEW, digest, library_id, old, reason, file.genre)
    library.record(file)
    return Candidate(entry, ADD, digest, library_id)


def verify_file(item):
    p = item.path
    if p.resolve() != p or stamp(p) != item.entry.original or fingerprint(p) != item.digest:
        raise ValueError(f'预览后文件已变动，请重新扫描 {p.name}')


def set_library_genre(handle, item):
    # iTunes 的 Genre 属性可能同时回写文件。只允许共享读取，保护原始标签和时间。
    import win32con
    import win32file
    path = item.path
    try:
        lock = win32file.CreateFile(str(path), win32con.GENERIC_READ, win32con.FILE_SHARE_READ,
                                    None, win32con.OPEN_EXISTING, 0, None)
    except OSError as exc:
        raise RuntimeError('无法保护原文件，请关闭占用文件的程序后重试') from exc
    try:
        verify_file(item)
        handle.Genre = item.file_genre
        if (handle.Genre or '') != item.file_genre:
            raise ValueError('iTunes 类型未同步，请核对后重试')
    finally:
        lock.Close()
    verify_file(item)


def update_existing(library, old, item):
    handle = library.handles[id(old)]
    if Track.read(handle) != old:
        raise ValueError('资料库记录已变化，请重新扫描')
    if item.state == RELINK:
        handle.Location = str(item.path)
    if not handle.Location or location_key(handle.Location) != location_key(item.path):
        raise ValueError('iTunes 路径核对失败')
    try:
        if not item.genre_only:
            # pywin32 晚绑定可能把无参数方法当作属性提前调用。
            if hasattr(handle, '_FlagAsMethod'):
                handle._FlagAsMethod('UpdateInfoFromFile')
            handle.UpdateInfoFromFile()
        if item.file_genre is not None and (handle.Genre or '') != item.file_genre:
            current = Track.read(handle)
            if (current.database_id != old.database_id or current.added != old.added
                    or location_key(current.path) != location_key(item.path)
                    or current.genre != old.genre):
                raise ValueError('刷新期间曲目或类型已变化，请重新扫描')
            set_library_genre(handle, item)
    except Exception as exc:
        if item.state == RELINK:
            raise RuntimeError(f'路径已更新，但刷新失败 {exc}') from exc
        raise
    actual = Track.read(handle)
    if actual.database_id != old.database_id or location_key(actual.path) != location_key(item.path):
        raise ValueError('刷新后曲目或路径不符')
    if actual.added != old.added:
        raise ValueError('iTunes 添加时间发生变化，请核对原记录')
    if item.file_genre is not None and actual.genre != item.file_genre:
        raise ValueError('iTunes 类型回读不一致，请重新扫描')
    if stamp(item.path) != item.entry.original:
        raise ValueError('刷新后文件或时间已变化，请核对原件')
    if actual.size and actual.size != item.entry.original[1]:
        raise ValueError('已请求刷新，但 iTunes 文件大小尚未更新，请核对后再试')
    if duration_change(item.path, actual.duration, describe(item.path).duration):
        raise ValueError('已请求刷新，但 iTunes 时长尚未更新，请核对后再试')
    return actual


def execute(item, library, playlist, timeout, db):
    verify_file(item)
    key = location_key(item.path)
    exact = library.by_path.get(key, [])
    if item.state == REFRESH:
        related = exact
    else:
        if exact:
            return '路径已存在', exact[0]
        related = matches(library, describe(item.path))
    if item.state == ADD:
        if related:
            return '复查发现同名同歌手，跳过', None
    elif item.state in (REFRESH, RELINK, VERSION):
        if len(related) != 1 or related[0] != item.old:
            raise ValueError('预览后资料库记录有变化，请重新扫描')
    else:
        raise ValueError('未确认的操作')
    if item.state in (REFRESH, RELINK):
        actual = update_existing(library, related[0], item)
        status = '已刷新' if item.state == REFRESH else '已更新路径并刷新'
    else:
        actual = add_one(playlist, item.path, timeout)
        library.record(actual)
        status = '已导入'
    if actual.path and location_key(actual.path) == key:
        with db:
            remember(db, item.library_id, actual, item.digest)
    return status, actual


def _apply(items, playlist, library, db, reports, progress, cancel, interval, timeout):
    report = reports / f'itunes_{batch_id()}.csv'
    statuses = {}
    added_ids = []
    completed = last_added = None
    with report.open('x', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['source', 'status', 'action', 'previous_path', 'itunes_path', 'date_added_local',
                         'previous_genre', 'file_genre', 'itunes_genre', 'previous_date_added_local'])
        for i, item in enumerate(items, 1):
            if cancel and cancel.is_set():
                break
            track = None
            try:
                if item.state in (ADD, VERSION) and completed is not None:
                    time.sleep(max(0, interval - (time.monotonic() - completed)))
                    if cancel and cancel.is_set():
                        break
                status, track = execute(item, library, playlist, timeout, db)
                if status == '已导入':
                    added_ids.append(track.database_id)
                    completed = time.monotonic()
                    if last_added is not None and track.added <= last_added:
                        status = '已返回曲目但添加时间未递增，停止'
                    last_added = track.added
            except Exception as exc:
                status = f'停止并核对 iTunes  {exc}'
            statuses[item.path] = status
            writer.writerow([item.path, status, item.state, item.old.path if item.old else '',
                             track.path if track else '', track.added if track else '',
                             item.old.genre if item.old else '', item.file_genre,
                             track.genre if track else '', item.old.added if item.old else ''])
            f.flush()
            if progress:
                progress(i, len(items), item.path, status)
            if '停止' in status:
                break
    return ImportResult(items, statuses, report, bool(cancel and cancel.is_set()), tuple(added_ids))


def _session(entries, preview, reports, progress, cancel, interval, timeout):
    app = connect()
    playlist = app.LibraryPlaylist
    lib_id = persistent_id(app, playlist)
    library = Library(playlist)
    reports.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(reports / 'itunes.sqlite3')) as db:
        db.execute('CREATE TABLE IF NOT EXISTS files (lib TEXT, track INTEGER, path TEXT, '
                   'sha TEXT, PRIMARY KEY (lib, track, path))')
        if not preview:
            if any(item.library_id != lib_id for item in entries):
                raise ValueError('iTunes 资料库已切换，请重新扫描')
            return _apply(entries, playlist, library, db, reports, progress, cancel, interval, timeout)
        items = []
        for i, entry in enumerate(entries, 1):
            if cancel and cancel.is_set():
                break
            try:
                item = classify(entry, library, lib_id, db)
            except (MutagenError, OSError, ValueError) as exc:
                item = Candidate(entry, f'读取失败 {exc}', '', lib_id)
            items.append(item)
            if progress:
                progress(i, len(entries), item.path, item.state)
        db.commit()
        return ImportResult(tuple(items), {x.path: x.state for x in items},
                            None, bool(cancel and cancel.is_set()))


def incremental(folder, *, approved=None, progress=None, cancel=None, reports=REPORTS,
                sort_by='modified_time', index=None, interval=1.1, timeout=120):
    """扫描只读取 iTunes。提交时重新连接，只执行用户确认的清单。"""
    if not folder or not str(folder).strip():
        raise ValueError('请明确指定音乐目录')
    root = Path(folder).resolve(strict=True)
    if not root.is_dir():
        raise ValueError('请选择存放音乐的文件夹')
    if not math.isfinite(interval) or interval < 0 or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('导入间隔必须非负，超时必须为正数')
    preview = approved is None
    if preview:
        entries = music_index.ordered(music_index.scan(root, stamp), root, sort_by, index)
    else:
        entries = tuple(approved)
        if any(e.state not in (ADD, REFRESH, VERSION, RELINK) for e in entries):
            raise ValueError('清单包含未确认的操作')
        targets = [e.old for e in entries if e.state in (RELINK, REFRESH)]
        if len(set(targets)) != len(targets) or len({e.path for e in entries}) != len(entries):
            raise ValueError('同一曲目不能在一批中被修改多次，请重新选择')
    if not entries:
        raise ValueError('目录中没有 MP3 或 M4A' if preview else '没有需要执行的操作')
    if any(not e.path.is_relative_to(root) for e in entries):
        raise ValueError('目录已更改，请重新扫描')
    import pythoncom
    pythoncom.CoInitialize()
    try:
        return _session(entries, preview, reports, progress, cancel, interval, timeout)
    except sqlite3.Error as exc:
        raise RuntimeError(f'无法读写 iTunes 文件记录 {exc}') from exc
    finally:
        pythoncom.CoUninitialize()
