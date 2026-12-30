"""合唱排序、特殊读音和旧歌名修正。"""
from collections import Counter
import os
import re
import unicodedata

from pypinyin import lazy_pinyin

READINGS = {'单依纯': 'shanyichun', '吉克隽逸': 'jikejunyi', '张靓颖': 'zhangliangying'}
# 只修正精确匹配的旧文件名，避免把普通歌手名中的标点当成分隔符。
FIXES = {
    'For You (Fifty Shades Freed) - Liam Payne, Rita Ora.mp3':
        'For You (Fifty Shades Freed) - Liam Payne & Rita Ora.mp3',
    'Lovers On The Sun - David Guetta Feat. Sam Martin.mp3':
        'Lovers On The Sun - David Guetta & Sam Martin.mp3',
    "AS IF IT'S YOUR LAST - BLACKPINK (Japan Ver).mp3":
        "AS IF IT'S YOUR LAST (Japan Ver) - BLACKPINK.mp3",
    "AS IF IT'S YOUR LAST - BLACKPINK (마지막처럼) (Korean Ver).mp3":
        "AS IF IT'S YOUR LAST (마지막처럼) (Korean Ver) - BLACKPINK.mp3",
}


class InvalidName(ValueError):
    """无法根据文件名可靠确定歌手。"""


def artist_key(name, readings):
    # 以拉丁字母开头的混合艺名（如 GAI周延）也放在英文组。
    text = unicodedata.normalize('NFKC', name).casefold()
    first = next((c for c in text if c.isalpha()), '')
    latin = unicodedata.name(first, '').startswith('LATIN') if first else False
    romanized = (readings or {}).get(name) or ''.join(lazy_pinyin(text))
    letters = ''.join(c for c in romanized.casefold() if c.isalnum())
    return not latin, letters, text, name


def parse_name(path, readings=None):
    parts = re.split(r'\s+-\s+', path.stem)
    if len(parts) != 2:
        raise InvalidName("缺少或含多个两侧带空格的分隔符 - ")
    title = parts[0].strip()
    names = [s.strip() for s in re.split('[&＆]', parts[1])]
    if not title or not all(names):
        raise InvalidName("歌名或歌手为空")
    if len(names) > 1:
        names.sort(key=lambda name: artist_key(name, readings))
    return title, names


def normalized_path(path, target):
    title, names = target
    return path.with_name(f"{title} - {' & '.join(names)}{path.suffix.lower()}")


def plan_names(entries, normalize_filenames, readings, name_fixes=None):
    targets, conflicts = {}, {}
    for item in entries:
        try:
            corrected = (name_fixes or {}).get(item.path.name, item.path.name)
            target = parse_name(item.path.with_name(corrected), readings)
        except InvalidName as exc:
            conflicts[item.path] = str(exc)
            continue
        dest = normalized_path(item.path, target) if normalize_filenames else item.path
        targets[item.path] = (target, dest)
    # Windows 的 Path 比较不区分大小写。冲突组整组跳过，避免先写入一首。
    counts = Counter(dest for _, dest in targets.values())
    for path, (_, dest) in targets.items():
        if counts[dest] > 1 or (dest != path and os.path.lexists(dest)):
            conflicts[path] = f'同名冲突，保留原件 {dest.name}'
    return targets, conflicts



def from_filename(path):
    return parse_name(path.with_name(FIXES.get(path.name, path.name)), READINGS)
