"""批量任务。对同一工作目录的修改先在临时目录核验，再备份和替换。"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import filecmp
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import tempfile

from . import media
from .clip import export
from .clip.segment import timestamp
from .filetimes import file_times, restore_and_check, install, stamp
from .paths import REPORTS, BACKUPS, batch_id
from .tags.metadata import sync_tags
from .volume.batch import COLUMNS, Settings, plan_destinations, process_track


@dataclass(frozen=True)
class Options:
    tags: bool = True
    volume: bool = True
    clip: bool = False
    overwrite: bool = False


def process_one(source, relative, output, plan, options, selected, settings=None):
    settings = settings or Settings(organize=options.tags, overwrite=options.overwrite)
    if options.volume and not options.clip:
        return process_track(source, relative, output, settings, destination=plan)
    row = {'文件': str(relative), '备注': '', '状态': '成功'}
    try:
        stream = media.probe(source)
        codec = stream['codec_name']
        target, metadata, note = plan or (relative, None, '')
        if target is None:
            raise ValueError(note)
        row['输出文件'] = str(target)
        dest = output / target
        if dest.parent.resolve() != dest.parent or dest.is_symlink():
            raise ValueError('成品目录包含链接')
        if dest.exists() and not options.overwrite:
            return dict(row, 状态='跳过', 备注='同名成品已存在')
        if options.clip:
            if selected is None:
                return dict(row, 状态='跳过', 备注='未设置裁剪范围')
            selected.validate(export.duration(source))
            if options.volume and selected.length < 400:
                raise ValueError('选区不足 0.4 秒，无法测量综合响度。请取消勾选统一响度。')
            row.update(起点=timestamp(selected.start), 终点=timestamp(selected.end),
                       输出时长_s=selected.length / 1000)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix='.normalize-') as tmp:
            staging = Path(tmp)
            temp = staging / ('final' + target.suffix)
            if not options.clip:
                shutil.copyfile(source, temp)
                row.update(处理方式='整理标签')
            else:
                segment = staging / ('segment' + source.suffix)
                exact = codec == 'mp3'
                if codec == 'mp3' and selected.start == 0:
                    try:
                        export.lossless_tail(source, segment, selected)
                        exact = False
                    except (ValueError, RuntimeError) as exc:
                        note = f'{note} 无损截尾不可用，改为精确裁剪（{exc}）'
                if exact:
                    row.update(export.encode_clip(source, temp, stream, selected, settings, options.volume))
                else:
                    if codec in ('aac', 'alac'):
                        method = export.clip_m4a(source, segment, stream, selected)
                    elif codec == 'mp3':
                        method = '无损截尾'
                    else:
                        export.extract(source, segment, stream, selected)
                        method = '无损格式裁剪'
                    if options.volume:
                        # 裁剪后按选区重新测量响度。
                        result = process_track(segment, Path(temp.name), staging, settings)
                        if result['状态'] not in ('成功', '保留动态', '仅标签'):
                            raise ValueError(result['备注'])
                        row.update({k: v for k, v in result.items() if k not in ('文件', '输出文件')})
                        row['处理方式'] = method + ' + ' + result['处理方式']
                    else:
                        segment.rename(temp)
                        row['处理方式'] = method
            if metadata:
                changes = []
                status = sync_tags(temp, target=metadata, preserve_file_time=False, notes=changes)
                note = '，'.join(filter(None, [note, '标签' + status, *changes]))
            if options.clip:
                export.check_duration(temp, selected)
                if codec == 'aac':
                    for key, info in [('原码率_kbps', stream), ('输出码率_kbps', media.probe(temp))]:
                        if str(info.get('bit_rate')).isdigit():
                            row[key] = round(int(info['bit_rate']) / 1000, 3)
            row['备注'] = '，'.join(filter(None, [row['备注'], note.strip()]))
            shutil.copystat(source, temp)
            if os.name == 'nt':
                restore_and_check(temp, file_times(source))
            if options.overwrite:
                os.replace(temp, dest)
            else:
                temp.rename(dest)  # Windows 下不覆盖并发写入的同名成品
    except Exception as exc:
        row.update(状态='失败', 备注=str(exc))
    return row


def replace_one(source, relative, backup_dir, plan, options, selected, settings, expected):
    row = {'文件': str(relative), '备注': ''}
    try:
        original = stamp(source)
        if source.stat().st_nlink != 1 or (expected is not None and original != expected):
            raise ValueError('文件是硬链接或已被修改，请刷新后重试')
        if options.tags and not options.volume and not options.clip and plan and plan[0] and plan[1] is None:
            return dict(row, 状态='跳过', 备注=plan[2])
        with tempfile.TemporaryDirectory(dir=source.parent, prefix='.normalize-') as tmp:
            staging = Path(tmp)
            if options.volume and not options.clip and not options.tags:
                row = process_track(source, relative, staging, settings or Settings(), skip_unchanged=True)
                if row['状态'] == '已一致':
                    return row
            else:
                row = process_one(source, relative, staging, plan, options, selected, settings)
            if row['状态'] not in ('成功', '仅标签', '保留动态'):
                return row
            target = Path(row['输出文件'])
            if target.parent != relative.parent:
                raise ValueError('输出子目录与来源不一致')
            staged = staging / target
            dest = source.with_name(target.name)
            if dest.name == source.name and filecmp.cmp(source, staged, shallow=False):
                row.update(状态='已一致', 备注='文件未变化，跳过替换')
                return row
            backup = backup_dir / relative
            install(source, staged, dest, backup, original)
            row['备份'] = str(backup)
    except (ValueError, OSError) as exc:
        row.update(状态='失败', 备注=str(exc))
    return row


def run(folder, files, output, options, ranges, progress=None, reports=REPORTS, *,
        backups=BACKUPS, settings=None, snapshots=None, workers=3):
    folder = Path(folder).resolve()
    in_place = output is None
    if not in_place:
        output = Path(output).absolute()
    if not files or not (options.tags or options.volume or options.clip):
        raise ValueError('请选择音乐和至少一个功能')
    if not in_place and (output.resolve() != output or folder.is_relative_to(output)):
        raise ValueError('请选择 output 以外的原曲目录')
    paths = []
    for source in files:
        if (source.resolve() != source or not source.is_relative_to(folder)
                or (not in_place and source.is_relative_to(output)) or not source.is_file()):
            raise ValueError(f'输入文件不可用或位于成品目录 {source}')
        paths.append(source.relative_to(folder))
    if len(set(paths)) != len(paths):
        raise ValueError('重复选择了同一文件')
    plans = plan_destinations(paths, options.tags)
    reports.mkdir(parents=True, exist_ok=True)
    batch = batch_id()
    report = reports / f'toolkit_{batch}.csv'
    if in_place:
        if backups.drive != folder.drive:
            backups = folder / '.build' / 'backups'
        backup_dir = backups / batch
        if backup_dir.resolve() != backup_dir or backup_dir.exists():
            raise ValueError('备份目录异常，已停止处理')
    if workers < 1:
        raise ValueError('并发数须为正整数')
    results = []
    with report.open('x', encoding='utf-8-sig', newline='') as f, ThreadPoolExecutor(min(len(files), workers)) as pool:
        writer = csv.DictWriter(f, fieldnames=[*COLUMNS, '起点', '终点', '备份'])
        writer.writeheader()
        tasks = []
        for p in paths:
            source = folder / p
            if in_place:
                task = pool.submit(replace_one, source, p, backup_dir, plans.get(p), options,
                                   ranges.get(source), settings, (snapshots or {}).get(source))
            else:
                task = pool.submit(process_one, source, p, output, plans.get(p), options,
                                   ranges.get(source), settings)
            tasks.append(task)
        for task in as_completed(tasks):
            row = task.result()
            writer.writerow(row)
            f.flush()
            results.append(row)
            if progress:
                progress(len(results), row)
    return results, report
