"""只依赖标准库，在项目虚拟环境里按需安装。"""
from hashlib import sha256
from pathlib import Path
import subprocess
import sys

REQUIREMENTS = Path(__file__).with_name('requirements.txt')


def ensure_packages():
    if sys.prefix == sys.base_prefix:
        raise SystemExit('请用 Audio Toolkit.cmd 启动，避免改动系统 Python。')
    marker = Path(sys.prefix) / '.toolkit-requirements'
    version = sha256(REQUIREMENTS.read_bytes() + sys.version.encode()).hexdigest()
    if marker.exists() and marker.read_text() == version:
        try:
            import mutagen, numpy, pypinyin, win32com.client
            return
        except ImportError:
            pass
    print('正在准备 Audio Toolkit 的独立环境…', flush=True)
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
                    '-r', str(REQUIREMENTS)], check=True)
    marker.write_text(version)


def main():
    from .mp3rgain import ensure_installed
    ensure_packages()
    ensure_installed()


if __name__ == '__main__':
    main()
