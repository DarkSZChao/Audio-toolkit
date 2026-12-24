"""CMD 和 Windows Terminal 的彩色提示。非交互输出保留纯文本。"""
import os
import sys
from functools import lru_cache

RED, GREEN, YELLOW, CYAN = 91, 92, 93, 96


@lru_cache(maxsize=2)
def enable_ansi(fd):
    if os.name != 'nt':
        return True
    import ctypes
    import msvcrt
    from ctypes import wintypes

    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    api = ctypes.windll.kernel32
    mode = wintypes.DWORD()
    if not api.GetConsoleMode(handle, ctypes.byref(mode)):
        return False
    # ENABLE_PROCESSED_OUTPUT | ENABLE_VIRTUAL_TERMINAL_PROCESSING
    return bool(api.SetConsoleMode(handle, mode.value | 0x0005))


def paint(value, color, *, stream=None):
    stream = stream or sys.stdout
    text = '' if value is None else str(value)
    if not text or os.environ.get('NO_COLOR') or os.environ.get('TERM') == 'dumb':
        return text
    try:
        if stream.isatty() and enable_ansi(stream.fileno()):
            return f'\033[{color}m{text}\033[0m'
    except (AttributeError, OSError, ValueError):
        pass
    return text


def ask(message):
    return input(paint(message, GREEN)).strip()


def status(label):
    if any(word in label for word in ('失败', '停止', '错误')):
        return paint(label, RED)
    if label in ('待刷新', '待选择', '改用新路径', '另加版本', '保留动态') or '疑似重复' in label:
        return paint(label, YELLOW)
    if label in ('成功', '已一致', '仅标签', '已导入', '已刷新', '已更新路径并刷新', '已完成'):
        return paint(label, GREEN)
    return label


def progress(index, total, state, name, note=''):
    detail = note or ''
    if '失败' in state:
        detail = paint(detail, RED)
    elif any(word in detail for word in ('警告', '请试听', '请核对', '异常')):
        detail = paint(detail, YELLOW)
    print(f'[{index}/{total}]  {status(state)}  {name}  {detail}'.rstrip(), flush=True)
