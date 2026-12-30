"""Windows 时间索引和可复用的导入顺序。"""
import csv
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .paths import walk_music
from .media import LIBRARY_FORMATS


@dataclass(frozen=True)
class Entry:
    path: Path
    original: tuple
    created_time: int
    modified_time: int


def scan(root, stamp):
    entries = []
    for path in walk_music(root, LIBRARY_FORMATS):
        try:
            state = stamp(path)
        except OSError as exc:
            raise OSError(f'无法记录时间，写入前停止扫描 {path}  {exc}') from exc
        entries.append(Entry(path, state, *state[2]))
    return entries


def utc(ticks):
    seconds, fraction = divmod(ticks, 10_000_000)
    date = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return f'{date:%Y-%m-%dT%H:%M:%S}.{fraction:07d}Z'


def save_index(filename, root, entries):
    with filename.open('x', encoding='utf-8-sig', newline='') as output:
        writer = csv.writer(output)
        writer.writerow(['root', 'relative_path', 'created_filetime', 'modified_filetime',
                         'created_utc', 'modified_utc', 'size_before'])
        for item in entries:
            created, modified = item.original[2]
            writer.writerow([root, item.path.relative_to(root), created, modified,
                             utc(created), utc(modified), item.original[1]])
        output.flush()
        os.fsync(output.fileno())


def ordered(entries, root, sort_by, index=None):
    if sort_by not in ('modified_time', 'created_time'):
        raise ValueError('sort_by 只支持 modified_time 和 created_time')
    if index:
        # 用相对路径匹配，允许整体迁移目录。历史值只用于排序。
        saved = {}
        with Path(index).open(encoding='utf-8-sig', newline='') as source:
            for row in csv.DictReader(source):
                key = Path(row['relative_path'])
                if key in saved:
                    raise ValueError(f'原索引有重复路径 {key}')
                times = int(row['created_filetime']), int(row['modified_filetime'])
                if tuple(map(utc, times)) != (row['created_utc'], row['modified_utc']):
                    raise ValueError(f'索引时间精度可能丢失 {key}')
                saved[key] = times
        current = {item.path.relative_to(root) for item in entries}
        if current != saved.keys():
            raise ValueError('原索引和本次扫描的相对路径集合不同，请核对目录和索引')
        entries = [Entry(item.path, item.original, *saved[item.path.relative_to(root)])
                   for item in entries]
    return sorted(entries, key=lambda item: (getattr(item, sort_by),
                                             item.path.relative_to(root).as_posix().casefold()))


def playlist(filename, entries):
    with filename.open('x', encoding='utf-8', newline='') as output:
        output.write('#EXTM3U\n')
        for item in reversed(entries):
            output.write(f'{item.path}\n')
