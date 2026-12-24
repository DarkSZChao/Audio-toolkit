"""在独立临时目录内测试真实的 Windows 文件替换，不连接 iTunes。"""
import hashlib
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from mutagen.id3 import ID3, TALB, USLT, TIT2, TPE1

from audio_toolkit import music_index as index, filetimes
from audio_toolkit.tags import metadata as sync
from audio_toolkit.tags.names import normalized_path
from audio_toolkit.paths import ROOT, REPORTS


def audio_hash(path):
    tags = ID3(path, translate=False)
    with path.open('rb') as f:
        f.seek(tags.size)
        return hashlib.file_digest(f, 'sha256').hexdigest()


def other_tags(path):
    tags = ID3(path)
    return {key: frame.pprint() for key, frame in tags.items() if key not in ('TIT2', 'TPE1')}, [
        hashlib.sha256(frame.data).digest() for frame in tags.getall('APIC')]


def verify_windows_artists(entries):
    from win32com.client import dynamic
    shell = dynamic.Dispatch('Shell.Application')
    checked = 0
    for entry in entries:
        path = entry.path
        names = sync.parse_name(path)[1]
        folder = shell.NameSpace(str(path.parent))
        item = folder.ParseName(path.name)
        actual = list(item.ExtendedProperty('System.Music.Artist'))
        assert actual == names, (path, names, actual)
        if len(names) > 1:
            checked += 1
    print(f'Windows 艺术家列表逐项核验通过 {len(entries)} 首，含合唱 {checked} 首')


def exercise(source, folder, output):
    for number, item in enumerate(source):
        dest = folder / ('nested' if number % 2 else '') / item.path.name
        dest.parent.mkdir(exist_ok=True)
        shutil.copyfile(item.path, dest)
        tags = sync.read_tags(dest)
        tags.update_to_v24()
        if number < 15:
            tags.add(TIT2(encoding=1, text=['旧标题']))
            tags.add(TPE1(encoding=1, text=['旧歌手']))
            tags.add(USLT(encoding=1, lang='zho', text='测试歌词\n第二行'))
            tags.add(TALB(encoding=1, text=['测试专辑']))
            tags.save(dest, v2_version=3 if number % 2 else 4)
        else:
            title, names = sync.parse_name(dest)
            tags.add(TIT2(encoding=3, text=[title]))
            tags.add(TPE1(encoding=3, text=names))
            tags.save(dest, v2_version=4)
        filetimes.file_times(dest, item.original[2])
    batch = index.scan(folder, sync.stamp)
    index.save_index(output / 'before.csv', folder, batch)
    before = {e.path: (audio_hash(e.path), other_tags(e.path)) for e in batch}
    statuses = []
    for e in batch:
        status = sync.sync_tags(e.path)
        statuses.append(status)
        print(status, e.path.name)
    after = index.scan(folder, sync.stamp)
    index.save_index(output / 'after.csv', folder, after)
    assert [(e.path, e.original[2]) for e in batch] == [(e.path, e.original[2]) for e in after]
    assert before == {e.path: (audio_hash(e.path), other_tags(e.path)) for e in after}
    assert all(sync.sync_tags(e.path) == '已一致' for e in after)
    assert statuses.count('已更新') == min(15, len(batch))
    verify_windows_artists(after)
    print(f'更新 {statuses.count("已更新")}，已一致 {statuses.count("已一致")}，'
          f'时间、音频、其他标签、重复运行通过 {len(batch)}')

    path = batch[0].path
    original = sync.stamp(path)
    target = ('故障注入', ['A-Lin', '姚晓棠'])
    replace = filetimes.replace_windows

    def simulate_change(*args):
        replace(*args)
        filetimes.file_times(path, (original[2][0] - 123, original[2][1] + 987))

    with patch.object(filetimes, 'replace_windows', simulate_change):
        sync.update(path, target, original)
    assert filetimes.file_times(path) == original[2]
    print('替换后两项时间偏移，主动恢复通过')

    original = sync.stamp(path)
    content = path.read_bytes()
    restore = filetimes.restore_and_check
    failed = False

    def fail_once(current, expected):
        nonlocal failed
        if current == path and not failed:
            failed = True
            raise OSError('模拟 SetFileTime 失败')
        return restore(current, expected)

    with patch.object(filetimes, 'restore_and_check', fail_once):
        try:
            sync.update(path, ('再次注入', ['测试']), original)
        except OSError as error:
            assert '已回滚' in str(error), error
        else:
            raise AssertionError('未触发回滚')
    assert path.read_bytes() == content and filetimes.file_times(path) == original[2]
    assert not list(folder.rglob('*.bak'))
    print('恢复失败后回滚，字节和时间核验通过')

    rename = folder / '合唱 - 张杰&A-Lin&陈冰.MP3'
    path.rename(rename)
    target = sync.parse_name(rename)
    dest = normalized_path(rename, target)
    original = sync.stamp(rename)
    with patch.object(sync, 'update', side_effect=OSError('模拟标签失败')):
        try:
            sync.sync_tags(rename, dest=dest)
        except OSError as error:
            assert '模拟标签失败' in str(error)
        else:
            raise AssertionError('未触发改名回滚')
    assert sync.stamp(rename) == original and not dest.exists()
    assert sync.sync_tags(rename, dest=dest, dry_run=True) == '待改名并更新'
    assert sync.stamp(rename) == original
    assert sync.sync_tags(rename, dest=dest) == '已改名并更新'
    assert sync.values(sync.read_tags(dest)) == ('合唱', ['A-Lin', '陈冰', '张杰'])
    assert filetimes.file_times(dest) == original[2] and not rename.exists()
    print('改名失败回滚、预览和英中混排通过')


if __name__ == '__main__':
    import sys
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / 'music'
    all_files = index.scan(root, sync.stamp)
    source = []
    for entry in all_files:
        # 这里只有 ID3 版本和 Windows 资源管理器多歌手字段的专项测试。
        if entry.path.suffix.lower() != '.mp3':
            continue
        try:
            sync.parse_name(entry.path)
            tags = sync.read_tags(entry.path)
        except Exception:
            continue
        if tags.version[0] == 2 and entry.path.name not in {e.path.name for e in source}:
            source.append(entry)
        if len(source) == 19:
            break
    if not source:
        print('未找到可测试的 ID3v2 MP3，跳过专项测试')
        raise SystemExit(0)
    output = REPORTS / datetime.now().strftime('verify_%Y%m%d_%H%M%S_%f')
    output.mkdir(parents=True)
    print(output)
    index.save_index(output / 'source.csv', root, source)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        exercise(source, Path(temp), output)
    assert all_files == index.scan(root, sync.stamp)
