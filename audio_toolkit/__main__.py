"""命令行和双击入口。"""
import argparse
import csv
from pathlib import Path
import sys

from .console import RED, YELLOW, paint
from .paths import MUSIC, EXPORTS, REPORTS, batch_id, configure_ffmpeg, walk_music


def parser():
    cli = argparse.ArgumentParser(prog='Audio Toolkit.cmd', description='默认打开循环菜单，在 music 目录原地处理音乐。')
    commands = cli.add_subparsers(dest='command', required=True)
    commands.add_parser('menu', help='循环功能菜单')
    gui = commands.add_parser('gui', help='打开裁剪窗口')
    gui.add_argument('source', nargs='?', type=Path, default=MUSIC)
    for name, hint in [('process', '响度、文件名和标签'), ('volume', '只处理响度'),
                       ('analyze', '预览处理计划并扫描峰值')]:
        p = commands.add_parser(name, help=hint)
        p.add_argument('folder', type=Path, nargs='?', default=MUSIC)
        p.add_argument('-o', '--output', type=Path, help='另存到指定文件夹，默认原地处理项目 music')
        p.add_argument('--target', type=float, default=-16, help='目标 LUFS，默认 -16')
        p.add_argument('--peak', type=float, default=-1.5, help='真峰值上限 dBTP')
        p.add_argument('--tolerance', type=float, default=0.8, help='响度容差 LU')
        p.add_argument('--no-peak-repair', action='store_true', help='禁用局部压峰和 MP3 重编码')
        p.add_argument('--scan-peaks', action='store_true', help='记录所有歌曲的峰值位置')
        p.add_argument('--analyze', action='store_true', help='仅预览和写报告')
        p.add_argument('--overwrite', action='store_true', help='从原曲重新生成同名成品')
        p.add_argument('--top-only', action='store_true', help='只扫描顶层')
        p.add_argument('-j', '--jobs', type=int, default=4, help='并发数')

    for name, hint in [('tags', '原地整理 MP3 / M4A，默认预览'), ('index', '导出文件时间和新歌在前的 M3U8'),
                       ('itunes', '按时间导入本机 iTunes，默认仅查重')]:
        p = commands.add_parser(name, help=hint)
        if name == 'itunes':
            p.add_argument('folder', help='明确指定最终存放音乐的目录，无默认路径')
        else:
            p.add_argument('folder', type=Path, nargs='?', default=MUSIC)
        p.add_argument('--sort-by', choices=['modified_time', 'created_time'], default='modified_time')
        p.add_argument('--index', type=Path, help='按已有 times.csv 排序')
        if name != 'index':
            p.add_argument('--apply', action='store_true', help='列出清单并询问确认' if name == 'itunes' else '确认执行')
        if name == 'tags':
            options = p.add_mutually_exclusive_group()
            options.add_argument('--no-rename', action='store_true', help='仅更新标签')
            options.add_argument('--rename-only', action='store_true', help='仅改文件名')
        if name == 'itunes':
            p.add_argument('--interval', type=float, default=1.1, help='每次导入的间隔秒数')
            p.add_argument('--timeout', type=float, default=120)
    p = commands.add_parser('clip', help='MP3 / M4A 截尾或修改 Live 标记，默认预览')
    p.add_argument('file', type=Path, help='单首 MP3 / M4A 或批量任务 CSV')
    p.add_argument('--end', help='保留到 分:秒，例如 4:06')
    opts = p.add_mutually_exclusive_group()
    opts.add_argument('--live', dest='live', action='store_true', default=None)
    opts.add_argument('--studio', dest='live', action='store_false')
    p.add_argument('--apply', action='store_true', help='备份后原地修改')
    for name, hint in [('denoise', '分析底噪'), ('intro', '检测重复片头')]:
        p = commands.add_parser(name, help=hint)
        p.add_argument('folder', type=Path)
        p.add_argument('--apply', action='store_true', help='另存处理后的副本')
    return cli


def run_batch(args):
    from .media import FORMATS
    from .volume.batch import Settings, batch_normalize_music
    from .menu import check_folder, run_files
    from .jobs import Options
    preview = args.command == 'analyze' or args.analyze
    if args.folder.absolute() == MUSIC:
        check_folder(MUSIC)
        if not args.output and not preview:
            organize = args.command == 'process'
            settings = Settings(args.target, args.peak, args.tolerance, organize=organize,
                                peak_repair=not args.no_peak_repair, scan_peaks=args.scan_peaks)
            return run_files(MUSIC, Options(tags=organize), settings=settings,
                             recursive=not args.top_only, workers=args.jobs)
        if not any(walk_music(MUSIC, FORMATS)):
            print(paint(f'请将音乐放入 {MUSIC}', YELLOW))
            return 0
    rows = batch_normalize_music(
        args.folder, args.output or EXPORTS, args.tolerance, args.peak, args.jobs, args.top_only,
        'analyze' if preview else 'process', target_lufs=args.target, overwrite=args.overwrite,
        peak_repair=not args.no_peak_repair, scan_peaks=args.scan_peaks or args.command == 'analyze',
        organize=args.command != 'volume', report_dir=REPORTS)
    return int(any(r['状态'] == '失败' for r in rows))


def run_library(args):
    from .tags.workflow import run
    tags = args.command == 'tags'
    run(args.folder, update_metadata=tags and not args.rename_only,
        normalize_filenames=tags and not args.no_rename, preserve_file_time=True,
        sort_by=args.sort_by, original_index=args.index,
        dry_run=args.command != 'index' and not args.apply, history_dir=REPORTS)


def run_clip(args):
    from .clip.trim import run
    path = args.file.absolute()
    if path.suffix.lower() == '.csv':
        if args.end or args.live is not None:
            raise ValueError('批量任务请在 CSV 内指定 end、live')
        with path.open(encoding='utf-8-sig', newline='') as f:
            jobs = [(row['file'], row['end'] or None, {'': None, '1': True, '0': False}[row['live']])
                    for row in csv.DictReader(f)]
    else:
        if args.end is None and args.live is None:
            raise ValueError('请指定 --end、--live 或 --studio')
        jobs = [(path.name, args.end, args.live)]
    run(path.parent, jobs, dry_run=not args.apply)


def run_extra(args):
    from .extras.denoise import remove_background_noise
    from .extras.intro import remove_repeated_intros
    fn = remove_background_noise if args.command == 'denoise' else remove_repeated_intros
    if not args.folder.is_dir():
        raise ValueError(f'目录不存在 {args.folder}')
    report = REPORTS / f'{args.command}_{batch_id()}'
    report.mkdir(parents=True)
    fn(str(args.folder), str(EXPORTS / report.name), processes=4,
       mode='process' if args.apply else 'analyze', analysis_report_file=str(report / 'report.csv'))
    print('本次处理目录', report)


def main(argv=None):
    configure_ffmpeg()
    argv = list(sys.argv[1:] if argv is None else argv)
    # 资源管理器拖入的文件夹会给出绝对路径。
    if not argv:
        argv = ['menu']
    elif Path(argv[0]).is_absolute() and Path(argv[0]).exists():
        argv.insert(0, 'gui')
    args = parser().parse_args(argv)
    try:
        if args.command == 'menu':
            from .menu import run
            return run(MUSIC)
        if args.command == 'gui':
            from .gui import launch
            return launch(args.source)
        if args.command in ('process', 'volume', 'analyze'):
            return run_batch(args)
        if args.command == 'itunes':
            from .menu import import_music
            return import_music(args.folder, apply=args.apply, sort_by=args.sort_by, index=args.index,
                                interval=args.interval, timeout=args.timeout)
        if args.command in ('tags', 'index'):
            run_library(args)
        elif args.command == 'clip':
            run_clip(args)
        else:
            run_extra(args)
    except EOFError:
        print(paint('未收到确认，已取消。', YELLOW))
        return 1
    except (OSError, ValueError, RuntimeError, KeyError, csv.Error) as exc:
        print(paint(f'处理未完成，{exc}', RED, stream=sys.stderr), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
