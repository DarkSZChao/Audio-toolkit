"""管理仅用于 AAC 帧增益的便携版 mp3rgain。"""
from hashlib import file_digest, sha256
from http.client import HTTPException
from io import BytesIO
import os
from pathlib import Path
import platform
import subprocess
import tempfile
from zipfile import ZipFile, BadZipFile

from .console import paint, GREEN, CYAN, YELLOW
from .paths import BUILD

VERSION = '3.20.2'
# 与发布版本一起更新。依次为官方 ZIP 和其中 mp3rgain.exe 的 SHA-256。
HASHES = {
    'x86_64': ('f08359f2646dc47a7c863992bf172b37823a792909e1f6a258632a06f6c6aa8c',
               '02df4bb639c3e28bd415b1cf3efed706f4afc865b1fd01b7aa4f2489d6231c03'),
    'arm64': ('861259e150eac403200ada369123b1648722660cb6303f506c45448c4668b631',
              'a5bf6315353fc1dad743f14406bc5db7b43d32ed93f7fdc4cfe8d8332a1cf166'),
}


def architecture():
    name = platform.machine().lower()
    return {'amd64': 'x86_64', 'aarch64': 'arm64'}.get(name, name)


def verified(path):
    arch = architecture()
    if arch not in HASHES or not path.is_file() or path.is_symlink():
        return False
    with path.open('rb') as f:
        return file_digest(f, 'sha256').hexdigest() == HASHES[arch][1]


def download(arch):
    url = (f'https://github.com/M-Igashi/mp3rgain/releases/download/v{VERSION}/'
           f'mp3rgain-v{VERSION}-windows-{arch}.zip')
    # 直接调用系统 curl，使用 Windows 的证书库，不加载用户 curl 配置。
    curl = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'curl.exe'
    if curl.is_file():
        result = subprocess.run([curl, '-q', '-fsSL', '--proto', '=https', '--connect-timeout', '6',
                                 '--max-time', '20', '--max-filesize', '2000000', url],
                                capture_output=True, timeout=25)
        if result.returncode:
            raise OSError(f'GitHub 下载失败，curl 错误码 {result.returncode}')
        data = result.stdout
    else:
        from urllib.request import urlopen
        with urlopen(url, timeout=12) as response:
            data = response.read(2_000_000)
    if sha256(data).hexdigest() != HASHES[arch][0]:
        raise ValueError('压缩包校验失败')
    with ZipFile(BytesIO(data)) as archive:
        member, = [entry for entry in archive.infolist() if Path(entry.filename).name == 'mp3rgain.exe']
        return archive.read(member)


def ensure_installed(build=BUILD):
    target = build / 'bin' / 'mp3rgain.exe'
    try:
        arch = architecture()
        if arch not in HASHES:
            raise ValueError(f'暂不支持此架构 {arch}')
        if target.resolve() != target:
            raise ValueError('安装路径包含链接')
        if verified(target):
            return
        print(paint(f'正在下载并校验 mp3rgain {VERSION}（{arch}）…', CYAN), flush=True)
        binary = download(arch)
        target.parent.mkdir(parents=True, exist_ok=True)
        # 避免下载中断或校验失败时留下半个可执行文件。
        with tempfile.TemporaryDirectory(dir=target.parent) as folder:
            staged = Path(folder) / target.name
            staged.write_bytes(binary)
            if not verified(staged):
                raise ValueError('程序校验失败')
            staged.replace(target)
        print(paint('mp3rgain 安装完成。', GREEN))
    except (OSError, HTTPException, ValueError, BadZipFile, subprocess.TimeoutExpired) as exc:
        print(paint(f'提示  mp3rgain 暂不可用（{exc}）。需要调增益的 AAC 可改存 ALAC，'
                    '其他功能照常使用。下次启动会重试。', YELLOW))
