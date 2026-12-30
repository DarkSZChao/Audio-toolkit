"""各入口共享的目录约定与文件遍历。"""
from datetime import datetime
import os
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parents[2]
MUSIC = ROOT / 'music'
BUILD = ROOT / '.build'
EXPORTS = BUILD / 'exports'
BACKUPS = BUILD / 'backups'
REPORTS = BUILD / 'reports'


def batch_id():
    return datetime.now().strftime('%Y%m%d_%H%M%S_%f')


def walk_music(folder, extensions, *, recursive=True, exclude=None):
    for entry in sorted(folder.iterdir()):
        if (entry == exclude or entry.is_symlink() or entry.is_junction()
                or entry.name == '.build' or entry.name.startswith('.normalize-')):
            continue
        if entry.is_dir():
            if recursive:
                yield from walk_music(entry, extensions, recursive=True, exclude=exclude)
        elif entry.is_file() and entry.suffix.lower() in extensions:
            yield entry


def find_program(name, folder=''):
    if folder:
        exe = Path(folder).absolute() / (name + '.exe')
        return str(exe) if exe.is_file() else None
    return shutil.which(name)


def configure_ffmpeg():
    portable = BUILD / 'bin'
    if portable.is_dir():
        os.environ['PATH'] = str(portable) + os.pathsep + os.environ.get('PATH', '')
