"""iTunes 本机普通播放列表。只引用已有曲目，不重复导入文件。"""
import csv
from dataclasses import dataclass
from pathlib import Path

from . import itunes
from .console import CYAN, GREEN, RED, YELLOW, ask, paint
from .paths import REPORTS, batch_id


@dataclass(frozen=True)
class Playlist:
    uid: str
    name: str
    count: int


def available(app):
    """限定在本机资料库，过滤设备、智能列表、系统列表和文件夹。"""
    lists = {}
    for source in app.Sources:
        if source.Kind != 1:
            continue
        for pl in source.Playlists:
            if pl.Kind != 2 or pl.Smart or pl.SpecialKind != 0:
                continue
            uid = itunes.persistent_id(app, pl)
            name = pl.Name
            parent = pl.Parent
            while parent is not None:
                name = f'{parent.Name} / {name}'
                parent = parent.Parent
            lists[uid] = (Playlist(uid, name, pl.Tracks.Count), pl)
    return lists


def resolve(app, library_id, selection):
    if itunes.persistent_id(app, app.LibraryPlaylist) != library_id:
        raise ValueError('已切换 iTunes 资料库，请重新扫描')
    current = available(app).get(selection.uid)
    if not current or current[0].name != selection.name:
        raise ValueError('播放列表已改名或不可用，请重新选择')
    return current[1]


def member_ids(playlist):
    tracks = playlist.Tracks
    count = tracks.Count
    ids = [t.TrackDatabaseID for t in tracks]
    if len(ids) != count or playlist.Tracks.Count != count:
        raise ValueError('读取时播放列表发生变化，请重试')
    return set(ids)


def missing(songs, present):
    seen = set(present)
    result = []
    for track in songs:
        if track.database_id > 0 and track.database_id not in seen:
            seen.add(track.database_id)
            result.append(track)
    return result


def add_tracks(app, library_id, selection, plan, reports):
    """确认后重新核对列表和资料库曲目，并按数据库 ID 去重。"""
    playlist = resolve(app, library_id, selection)
    pending = missing(plan, member_ids(playlist))
    if not pending:
        return 0
    wanted = {song.database_id for song in pending}
    handles = {track.TrackDatabaseID: track for track in app.LibraryPlaylist.Tracks
               if track.Kind == 1 and track.TrackDatabaseID in wanted}
    for song in pending:
        handle = handles.get(song.database_id)
        if handle is None or itunes.Track.read(handle) != song:
            raise ValueError(f'资料库曲目已变化，请重新扫描  {song.title}')
    reports.mkdir(parents=True, exist_ok=True)
    report = reports / f'playlist_{batch_id()}.csv'
    print('播放列表报告', report)
    added = 0
    with report.open('x', encoding='utf-8-sig', newline='') as f:
        log = csv.writer(f)
        log.writerow(['播放列表', '资料库曲目ID', '路径', '结果'])
        for song in pending:
            try:
                track = playlist.AddTrack(handles[song.database_id])
                if track is None or track.TrackDatabaseID != song.database_id:
                    raise ValueError('iTunes 未返回匹配的播放列表曲目')
            except Exception as exc:
                log.writerow([selection.name, song.database_id, song.path, f'请核对 {exc}'])
                raise RuntimeError(f'已确认加入 {added} 首，在《{song.title}》处停止，请检查列表。{exc}') from exc
            added += 1
            log.writerow([selection.name, song.database_id, song.path, '已加入'])
            f.flush()
    if not wanted.issubset(member_ids(playlist)):
        raise RuntimeError('同步后播放列表核对失败，请重新扫描')
    return added


def make_plan(app, library_id, selection, only_ids=None):
    present = member_ids(resolve(app, library_id, selection))
    music = next((pl for src in app.Sources if src.Kind == 1 for pl in src.Playlists
                  if pl.Kind == 2 and pl.SpecialKind == 6), None)
    if music is None:
        raise ValueError('找不到本机「音乐」分类，已跳过播放列表同步')
    tracks = music.Tracks
    count = tracks.Count
    scanned = 0
    songs = []
    unavailable = 0
    for handle in tracks:
        scanned += 1
        uid = handle.TrackDatabaseID
        if uid in present or (only_ids is not None and uid not in only_ids) or handle.Kind != 1:
            continue
        song = itunes.Track.read(handle)
        path = Path(song.path)
        if path.suffix.lower() not in ('.mp3', '.m4a'):
            continue
        if uid <= 0 or not path.is_file():
            unavailable += 1
            continue
        songs.append(song)
    if scanned != count or music.Tracks.Count != count:
        raise ValueError('扫描时音乐资料库发生变化，请重试')
    if unavailable:
        print(paint(f'跳过 {unavailable} 首文件或曲目 ID 不可用的歌曲。', YELLOW))
    return sorted(missing(songs, present), key=lambda s: (s.added, s.database_id), reverse=True)


def _choose(prompt, size):
    while True:
        value = ask(prompt)
        if value in ('', '0'):
            return 0
        if value.isdecimal() and len(value) <= len(str(size)) and 1 <= int(value) <= size:
            return int(value)
        print(paint(f'请输入 1 到 {size} 的编号，或回车跳过。', YELLOW))


def _offer(app, library_id, added_ids, reports):
    choices = [item for item, _ in available(app).values()]
    if not choices:
        print('没有可同步的本机普通播放列表。')
        return 0
    print('\n同步到本机播放列表（可选）')
    for n, item in enumerate(choices, 1):
        print(paint(f'  [{n}]  {item.name}  ·  已有 {item.count} 首', CYAN))
    number = _choose('选择播放列表编号，直接回车跳过  ', len(choices))
    if not number:
        return 0
    selected = choices[number - 1]
    only_ids = None
    if added_ids:
        print(paint('  [1]  补齐整个音乐资料库中的本地 MP3 / M4A', CYAN))
        print(paint(f'  [2]  仅本次新导入的 {len(added_ids)} 首', CYAN))
        scope = _choose('选择同步范围，直接回车跳过  ', 2)
        if not scope:
            return 0
        if scope == 2:
            only_ids = set(added_ids)
    print('正在核对本机音乐资料库与播放列表…', flush=True)
    plan = make_plan(app, library_id, selected, only_ids)
    print('新歌在前请用「显示 → 显示为 → 歌曲」，按「添加日期」降序。手动顺序会追加到末尾。')
    if not plan:
        print(paint(f'「{selected.name}」在所选范围内没有待补歌曲。', GREEN))
        return 0
    print(f'\n「{selected.name}」待加入 {len(plan)} 首（按资料库添加日期从新到旧，不移除已有歌曲）')
    for i, song in enumerate(plan, 1):
        print(f'  {i}. {song.path}')
    if ask(f'确认将以上歌曲加入「{selected.name}」？[y/N]  ').lower() not in ('y', 'yes'):
        print('已跳过播放列表同步。')
        return 0
    count = add_tracks(app, library_id, selected, plan, reports)
    print(paint(f'「{selected.name}」同步完成，加入 {count} 首。', GREEN))
    return 0


def offer(library_id, added_ids, reports=None):
    import pythoncom
    pythoncom.CoInitialize()
    try:
        return _offer(itunes.connect(), library_id, added_ids, reports or REPORTS)
    except Exception as exc:
        print(paint(f'资料库步骤已结束，播放列表同步未完成。{exc}', RED))
        return 1
    finally:
        pythoncom.CoUninitialize()
