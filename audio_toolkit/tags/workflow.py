"""整理已有 MP3 / M4A 或仅建立索引。"""
from collections import Counter
import csv
from dataclasses import replace
import os
from pathlib import Path

from .. import music_index
from ..filetimes import stamp, RecoveryError
from ..paths import batch_id
from .metadata import sync_tags, warn_missing_covers
from .names import InvalidName, plan_names, READINGS, FIXES


def run(file_path, *, update_metadata, preserve_file_time,
        sort_by, dry_run, history_dir, original_index,
        normalize_filenames=False, artist_readings=READINGS, name_fixes=FIXES):
    if os.name != 'nt':
        raise OSError('此功能需要 Windows')
    root = Path(file_path).expanduser().resolve()
    if not str(file_path).strip() or not root.is_dir():
        raise FileNotFoundError(f'请检查音乐目录 {file_path!r}')
    entries = music_index.scan(root, stamp)
    entries = music_index.ordered(entries, root, sort_by,
                                  original_index)
    print(f'{"仅预览" if dry_run else "执行"} | {root} | 共 {len(entries)} 首 | {sort_by} 升序')
    if not entries:
        raise ValueError("没有找到 MP3 或 M4A")
    process = update_metadata or normalize_filenames
    if process:
        targets, conflicts = plan_names(entries, normalize_filenames, artist_readings, name_fixes)
    output = Path(history_dir) / batch_id()
    if not dry_run:
        output.mkdir(parents=True)
        music_index.save_index(output / 'times.csv', root, entries)
        print(f'原始时间索引已保存到 {output}')
    counts = Counter()
    results = []
    changes = []
    for i, entry in enumerate(entries, 1):
        path = entry.path
        final_path = path
        detail = ''
        try:
            if path.is_symlink() or stamp(path) != entry.original:
                raise ValueError('建立索引后文件发生变化')
            if process:
                if path in conflicts:
                    raise InvalidName(conflicts[path])
                target, dest = targets[path]
                if path.suffix.lower() == '.mp3':
                    with path.open('rb') as source:
                        if source.read(8)[4:] == b'ftyp':
                            raise InvalidName('实际为 MP4 系列容器，请先执行格式检测与修复')
                notes = []
                status = sync_tags(path, dry_run, preserve_file_time, entry.original,
                                  target=target, dest=dest, update_metadata=update_metadata, notes=notes)
                if dest.name != path.name:
                    detail = f' → {dest.name}'
                    if not dry_run:
                        final_path = dest
                elif status == '待更新':
                    detail = f' → {target}'
                detail = '，'.join(filter(None, [detail, *notes]))
            else:
                status = '已索引' if not dry_run else '仅预览'
        except InvalidName as exc:
            status, detail = '跳过', str(exc)
        except RecoveryError:
            print('回滚异常，停止后续处理。已处理', dict(counts))
            raise
        except Exception as exc:
            status = '失败'
            detail = f'  {exc}'
        counts[status] += 1
        results.append(replace(entry, path=final_path))
        changes.append((path.relative_to(root), final_path.relative_to(root), status, detail))
        print(f'[{i}/{len(entries)}] {status}  {path.relative_to(root)}  {detail}')
    print('  '.join(f'{key} {value} 首' for key, value in counts.items()))
    entries = results
    if not dry_run:
        if normalize_filenames:
            # 两份索引保留相同的原始时间，后一份以实际落盘的新路径为键。
            music_index.save_index(output / 'times_renamed.csv', root, entries)
        with (output / 'changes.csv').open('x', encoding='utf-8-sig', newline='') as report:
            writer = csv.writer(report)
            writer.writerow(['原相对路径', '最终相对路径', '状态', '详情'])
            writer.writerows(changes)
        music_index.playlist(output / 'newest_first.m3u8', entries)

    if update_metadata:
        warn_missing_covers(root, (entry.path for entry, change in zip(entries, changes)
                                   if change[2] != '失败'))
    if counts['失败'] or counts['跳过']:
        raise ValueError('有未处理的文件，请核对文件名和标签')
    return output if not dry_run else None
