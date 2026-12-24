"""Windows 文件时间、原子替换与失败回滚。"""
import os


class RecoveryError(Exception):
    """需要用户检查保留的原件。"""


def file_times(path, new=None):
    """直接读取或写入两个 Windows FILETIME 原始整数，单位为 100 ns。"""
    import ctypes as c
    from ctypes import wintypes as w
    k = c.WinDLL('kernel32', use_last_error=True)
    create = k.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    close = k.CloseHandle
    close.argtypes = [w.HANDLE]
    close.restype = w.BOOL
    action = k.GetFileTime if new is None else k.SetFileTime
    ptr = c.POINTER(w.FILETIME)
    action.argtypes = [w.HANDLE, ptr, ptr, ptr]
    action.restype = w.BOOL
    # FILE_READ_ATTRIBUTES / FILE_WRITE_ATTRIBUTES，允许共享读、写、删除。
    handle = create(str(path), 0x80 if new is None else 0x100, 7, None, 3, 0, None)
    if handle == w.HANDLE(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        fields = [w.FILETIME(v & 0xffffffff, v >> 32) for v in
                  ((0, 0) if new is None else new)]
        if not action(handle, c.byref(fields[0]), None, c.byref(fields[1])):
            raise c.WinError(c.get_last_error())
        return tuple((f.dwHighDateTime << 32) | f.dwLowDateTime for f in fields)
    finally:
        close(handle)


def restore_and_check(path, expected):
    # 写入句柄已关闭，重新打开文件核验，避免使用目录列表中的缓存时间。
    before = file_times(path)
    if before == expected:
        return
    try:
        file_times(path, expected)
        actual = file_times(path)
    except OSError as exc:
        raise OSError(f'恢复时间失败 {exc}，原值 {expected}，恢复前 {before}（创建、修改 FILETIME）') from exc
    errors = [f'{key}相差 {(b-a)*100:+d} ns（原值 {a}，读回 {b}）'
              for key, a, b in zip(('创建时间', '修改时间'), expected, actual) if a != b]
    if errors:
        raise OSError('，'.join(errors))


def replace_windows(path, tmp, backup):
    import ctypes
    from ctypes import wintypes as w
    replace = ctypes.WinDLL('kernel32', use_last_error=True).ReplaceFileW
    replace.argtypes = [w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, w.DWORD, w.LPVOID, w.LPVOID]
    replace.restype = w.BOOL
    if not replace(str(path), str(tmp), str(backup), 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def commit(path, tmp, expected, preserve_file_time=True):
    backup = tmp.with_suffix('.original.bak')
    if backup.exists():
        raise FileExistsError(backup)
    if preserve_file_time:
        restore_and_check(tmp, expected)
    try:
        replace_windows(path, tmp, backup)
    except OSError as exc:
        if backup.exists():
            if not path.exists():
                try:
                    backup.rename(path)
                    restore_and_check(path, expected)
                except OSError as err:
                    raise RecoveryError(f'替换异常，恢复原件失败 {err}，请检查 {path} 和 {backup}') from err
            if backup.exists():
                raise RecoveryError(f'替换异常，请检查原件 {backup}，错误 {exc}') from exc
        raise
    try:
        if preserve_file_time:
            restore_and_check(path, expected)
    except Exception as exc:
        try:
            os.replace(backup, path)
            restore_and_check(path, expected)
        except OSError as err:
            raise RecoveryError(f'回滚异常 {err}，请检查 {path} 和 {backup}，原 FILETIME {expected}') from err
        raise OSError(f'{exc}，已回滚并核验原文件时间') from exc
    try:
        backup.unlink()
    except OSError as exc:
        print(f'已更新并核验，未能清理备份 {backup}  {exc}')


def stamp(path):
    info = path.stat()
    return info.st_ino, info.st_size, file_times(path)


def install(source, staged, dest, backup, original):
    """同卷安装已核验副本，保留原文件。改名不允许覆盖另一首歌曲。"""
    if os.name != 'nt':
        raise OSError('原地替换需要 Windows 的无覆盖重命名支持')
    if dest != source and os.path.lexists(dest):
        raise FileExistsError(f'目标已存在，保留原文件 {dest.name}')
    if backup.resolve() != backup or dest.resolve() != dest or source.resolve() != source:
        raise ValueError('路径含链接，停止替换')
    if source.is_symlink() or source.stat().st_nlink != 1 or stamp(source) != original:
        raise ValueError('处理期间原文件发生变化')
    times = original[2]
    restore_and_check(staged, times)
    backup.parent.mkdir(parents=True, exist_ok=True)
    source.rename(backup)
    installed = False
    try:
        restore_and_check(backup, times)
        staged.rename(dest)  # Windows 不覆盖同名文件
        installed = True
        restore_and_check(dest, times)
    except BaseException:
        try:
            if installed:
                dest.rename(staged)
            backup.rename(source)
            restore_and_check(source, times)
        except OSError as exc:
            raise RecoveryError(f'请检查原件 {backup} 和目标 {dest}，已停止处理') from exc
        raise


