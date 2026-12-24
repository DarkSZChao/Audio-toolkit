"""双击启动后的常驻菜单。第 1–5 项读取 music，iTunes 每次单独指定目录。"""
from collections import Counter

from .console import CYAN, GREEN, RED, YELLOW, ask, paint, progress, status
from .paths import MUSIC, walk_music


def check_folder(folder):
    if folder.resolve() != folder or folder.is_symlink() or folder.is_junction():
        raise ValueError('音乐目录包含链接，未处理')
    folder.mkdir(exist_ok=True)


def run_files(folder, options, *, settings=None, recursive=True, workers=3):
    from . import jobs, media

    check_folder(folder)
    from .formats import SCAN_EXTENSIONS
    sources = list(walk_music(folder, SCAN_EXTENSIONS, recursive=recursive))
    files = [path for path in sources if path.suffix.lower() in media.LIBRARY_FORMATS]
    if files and len(files) != len(sources):
        print(paint(f'另有 {len(sources) - len(files)} 个其他格式文件，请先执行第 1 项。', YELLOW))
    if not files:
        message = '未找到 MP3 或 M4A。其他格式请先执行第 1 项。'
        print(paint(message, YELLOW))
        return 0

    def show_file(index, row):
        name = row['文件']
        if row.get('输出文件', name) != name:
            name += ' → ' + row['输出文件']
        if '输出响度_LUFS' in row:
            name += f"  {row['原响度_LUFS']} → {row['输出响度_LUFS']} LUFS"
        if row.get('局部处理段数'):
            name += f"  压峰 {row['局部处理段数']} 段，共 {row['局部处理总长_ms']:g} ms"
        progress(index, len(files), row['状态'], name, row.get('备注', ''))

    rows, report = jobs.run(folder, files, None, options, {}, show_file, settings=settings, workers=workers)
    counts = Counter(row['状态'] for row in rows)
    summary = '    '.join(f'{status(state)} {number} 首' for state, number in counts.items())
    print(paint('部分文件失败', RED) if counts['失败'] else paint('处理完成', GREEN), summary)
    print('报告', report)
    if options.tags:
        from .tags.metadata import warn_missing_covers
        warn_missing_covers(folder, (folder / row.get('输出文件', row['文件'])
                                     for row in rows if row['状态'] != '失败'))
    return int(bool(counts['失败']))


def check_formats(folder):
    from . import formats

    check_folder(folder)
    print('正在检查音乐格式、MP4 音轨和扩展名…', flush=True)
    items = formats.scan(folder)
    if not items:
        print(paint('未找到可检测的音乐文件。', YELLOW))
        return
    pending = [item for item in items if item.state == formats.PENDING]
    counts = Counter(item.state for item in items)
    print(f'共 {len(items)} 个文件  匹配 {counts[formats.OK]}  待修复 {len(pending)}  '
          f'跳过 {counts[formats.SKIP]}  检测失败 {counts[formats.FAILED]}')
    for item in items:
        if item.state == formats.OK:
            continue
        old = item.source.relative_to(folder)
        label = paint(item.state, RED if item.state == formats.FAILED else YELLOW)
        target = f' → {item.target.name}' if item.target and item.target != item.source else ''
        print(f'  [{label}] {old}{target}  {item.codec}  {item.reason}'.rstrip())

    confirmed = False
    if pending:
        print('按清单校正后缀、提取音轨或转换格式。原件（含视频）移至 .build/backups，保留文件时间。已入库的文件改名后可能需要重新关联。')
        confirmed = ask(f'确认修复以上 {len(pending)} 个文件？[y/N]  ').lower() in ('y', 'yes')
    report = formats.finish(folder, items, confirmed=confirmed)
    if confirmed:
        failures = [item for item in pending if item.state != formats.FIXED]
        for item in failures:
            print(paint('修复失败', RED), item.source.relative_to(folder), item.reason)
        print(paint(f'已修复 {len(pending)-len(failures)} 个文件。', RED if failures else GREEN))
    elif pending:
        print('仅检测，未修改音乐文件。')
    else:
        print(paint('检测完成，没有可自动修复的文件。',
                    GREEN if counts[formats.OK] == len(items) else YELLOW))
    print('报告', report)


def choose_versions(items):
    from .itunes import RELINK, VERSION

    print(paint(f'\n待选择清单 · 共 {len(items)} 首，歌名和歌手相同，文件路径不同', YELLOW))
    for n, item in enumerate(items, 1):
        print(f'  {n}. {item.path.name}  {item.reason}')
        print('    ', '原', item.old.path or '无法定位')
        print('    ', '新', item.path)
    print(paint('''
  L  全部改用新路径，保留原记录
  A  全部另加版本，保留新旧两条记录

  逐首选择时，在字母后加上方清单的编号
  L1  第 1 首改用新路径      A1  第 1 首另加版本
  多首用空格分隔，未选的跳过。L 或 A 单独使用。''', CYAN))
    print('  回车  跳过全部待选择歌曲      0  取消整批导入')
    print(paint('  以上选择仅适用于待选择清单。待导入、待刷新歌曲仍会列入最终确认清单。', YELLOW))
    actions = {'L': RELINK, 'A': VERSION}
    while True:
        raw = ask('请选择操作  ').upper()
        if raw == '0':
            return None
        if raw in actions:
            return {item.path: actions[raw] for item in items}
        chosen = {}
        for token in raw.split():
            if token[0] not in actions or not token[1:].isdecimal() or len(token) > 9:
                break
            n = int(token[1:])
            if not 1 <= n <= len(items) or items[n-1].path in chosen:
                break
            chosen[items[n-1].path] = actions[token[0]]
        else:
            return chosen
        print(paint('输入无效。批量操作请单独输入 L 或 A，逐首操作请使用有效编号，每首只选一次。', RED))


def choose_itunes_folder():
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        root.withdraw()
        root.attributes('-topmost', True)
        return filedialog.askdirectory(parent=root, mustexist=True,
                                       title='选择要导入本机 iTunes 的音乐文件夹')
    finally:
        root.destroy()


def import_music(folder=None, *, apply=True, **options):
    from dataclasses import replace
    from pathlib import Path
    from . import itunes, playlists

    if folder is None:
        folder = choose_itunes_folder() or ''
    raw = str(folder).strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
        raw = raw[1:-1].strip()
    if not raw or raw == '0':
        print('已取消，未扫描。')
        return 0
    folder = Path(raw).expanduser().resolve()
    if not folder.is_dir():
        raise ValueError(f'请选择存在的音乐文件夹  {folder}')
    print('扫描目录及子目录', folder)
    print('正在检查本机 iTunes 资料库…', flush=True)
    preview = itunes.incremental(folder, **options)
    if preview.cancelled:
        print('已取消扫描。')
        return 0
    count = Counter(e.state for e in preview.entries)
    skipped = len(preview.entries) - len(preview.pending) - len(preview.review)
    print(f'共 {len(preview.entries)} 首音乐  新增 {count[itunes.ADD]}  刷新 {count[itunes.REFRESH]}  '
          f'待选择 {len(preview.review)}  跳过 {skipped}')
    for item in preview.entries:
        if item.state not in (itunes.ADD, itunes.REFRESH, itunes.REVIEW, '路径已存在'):
            print(status('跳过'), item.path.relative_to(folder), status(item.state))
    choices = {}
    if preview.review:
        if apply:
            choices = choose_versions(preview.review)
            if choices is None:
                print('已取消，未写入 iTunes。')
                return 0
        else:
            for item in preview.review:
                print(status(itunes.REVIEW), item.old.path or '无法定位', '→', item.path, item.reason)
    plan = tuple(replace(e, state=choices[e.path]) if e.path in choices else e
                 for e in preview.entries if e.path in choices or e.state in (itunes.ADD, itunes.REFRESH))
    if not plan:
        issues = any(e.state.startswith('读取失败') for e in preview.entries)
        message = '资料库没有待执行的操作。'
        print(paint(message, YELLOW if issues else GREEN))
        if apply and not issues and preview.entries:
            return playlists.offer(preview.entries[0].library_id, (), options.get('reports'))
        return 0
    print(f'\n执行清单 · 共 {len(plan)} 首')
    for n, item in enumerate(plan, 1):
        print(f'  {n}. [{status(item.state)}] {item.path}  {item.reason}'.rstrip())
        if item.state in (itunes.RELINK, itunes.VERSION):
            print('      原记录', item.old.path or '无法定位')
    if not apply:
        print('仅预览。加 --apply 可选择版本并确认执行。')
        return 0
    if ask('确认将以上清单写入本机 iTunes？[y/N]  ').lower() not in ('y', 'yes'):
        print('已取消，未写入 iTunes。')
        return 0

    def show(n, total, path, state):
        progress(n, total, state, path.name)

    result = itunes.incremental(folder, approved=plan, progress=show, **options)
    print('报告', result.report)
    if result.cancelled or len(result.statuses) < len(plan) or any('停止' in s for s in result.statuses.values()):
        print(paint('导入中断，请核对报告。再次选择本功能可重新查重并继续。', RED))
        return 1
    print(paint('资料库处理完成。', GREEN))
    return playlists.offer(plan[0].library_id, result.added_ids, options.get('reports'))


MENU_OPTIONS = """  [1]  格式检测与修复  ·  含 MP4 音轨提取
  [2]  整理文件名与标签  ·  MP3 / M4A
  [3]  管理音乐封面  ·  视频链接、本地图片或粘贴
  [4]  统一响度  ·  MP3 / AAC / ALAC
  [5]  裁剪音频  ·  打开波形窗口
  [6]  导入本机 iTunes  ·  预览导入，可选同步播放列表
  [0]  退出"""


def run(folder=MUSIC):
    check_folder(folder)
    while True:
        print(f"""
  Audio Toolkit  ────────────────────────────
  第 1–5 项目录  {folder}

{paint(MENU_OPTIONS, CYAN)}

  提示  第 1–5 项原地保存，原件备份到 .build/backups。
        确定最终文件名和存放位置后，再导入 iTunes。
""")
        try:
            action = input('  请选择 [0-6]  ').strip().lower()
            if action in ('0', 'q', 'exit'):
                return 0
            if action == '1':
                check_formats(folder)
            elif action in ('2', '4'):
                from .jobs import Options
                run_files(folder, Options(tags=action == '2', volume=action == '4'))
            elif action == '3':
                from .covers.window import launch
                launch(folder)
            elif action == '5':
                from .gui import launch
                launch(folder)
            elif action == '6':
                import_music()
            else:
                print(paint('请输入 0 至 6。', RED))
        except EOFError:
            return 0
        except KeyboardInterrupt:
            print(paint('\n操作已中断，请核对已完成的文件。', YELLOW))
        except Exception as exc:
            print(paint(f'本次操作未完成，{exc}', RED))
        # 菜单标题自带一行空白，返回时共留三行。
        print('\n')
