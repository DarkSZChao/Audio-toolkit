"""整理标签时使用的类型规则和 iTunes 封面兼容处理。"""
import re
from unicodedata import normalize

from mutagen.apev2 import APEv2, APEBadItemError, APENoHeaderError
from mutagen.id3 import Encoding, PictureType, TCON
from mutagen.mp4 import MP4Tags

from .. import media


# 使用原始 TCON.text，不能用 TCON.genres 将来源不明的 0 自动解释成 Blues。
_NAMES = {name.casefold(): name for name in TCON.GENRES if name != 'Other'}
_NAMES.update({name.casefold(): name for name in (
    'Alternative Rock', 'Indie Pop', 'Pop Rock', 'Dance Pop', 'Electropop',
    'Mandopop', 'Cantopop', 'K-Pop', 'J-Pop', 'C-Pop', 'EDM', 'Trap',
    'Contemporary R&B', 'Soul and R&B', 'R&B/Soul', 'Singer-Songwriter',
    'Original Score', 'Deep House', 'Bossa Nova', 'Latin Pop', 'Reggaeton',
    'Emo Rap', 'Afrobeats', 'Smooth Jazz', 'Folk Rock', 'Piano', 'Lofi Hip-Hop',
)})
_NAMES.update({
    '流行': 'Pop', '流行乐': 'Pop', '流行音乐': 'Pop', '华语流行': 'Mandopop',
    '国语流行': 'Mandopop', '粤语流行': 'Cantopop', '摇滚': 'Rock', '摇滚乐': 'Rock',
    '摇滚音乐': 'Rock', '民谣': 'Folk', '乡村': 'Country', '乡村音乐': 'Country',
    '电子': 'Electronic', '电子音乐': 'Electronic', '舞曲': 'Dance', '电子舞曲': 'EDM',
    '古典': 'Classical', '古典音乐': 'Classical', '爵士': 'Jazz', '爵士乐': 'Jazz',
    '蓝调': 'Blues', '蓝调音乐': 'Blues', '布鲁斯': 'Blues', '另类音乐': 'Alternative',
    '另类': 'Alternative', '说唱': 'Rap', '嘻哈': 'Hip-Hop', '节奏蓝调': 'R&B',
    '灵魂乐': 'Soul', '纯音乐': 'Instrumental', '原声带': 'Soundtrack', '原声': 'Soundtrack',
    'hip hop': 'Hip-Hop', 'hiphop': 'Hip-Hop', 'rnb': 'R&B', 'r & b': 'R&B',
    'rhythm and blues': 'R&B', 'kpop': 'K-Pop', 'jpop': 'J-Pop', 'cpop': 'C-Pop',
    'pop/rock': 'Pop Rock', 'rock and roll': 'Rock & Roll', 'ost': 'Soundtrack',
})


def genre(values):
    """只保留可识别的类型。多个类型按输入顺序去重，兼容 ID3v2.3。"""
    result = {}
    for value in values:
        for part in re.split(r'[,;、|\x00]', normalize('NFKC', value)):
            key = ' '.join(part.split()).casefold()
            for item in ([key] if key in _NAMES else key.split('/')):
                name = _NAMES.get(item.strip())
                if name:
                    result[name] = None
    return ', '.join(result)


def clean_fields(tags):
    """在内存中修改，返回预览和报告使用的说明。"""
    notes = []
    if isinstance(tags, MP4Tags):
        old = tags.get('©gen', [])
        new = genre(old)
        if old != ([new] if new else []):
            if new:
                tags['©gen'] = [new]
            else:
                del tags['©gen']
            notes.append('类型 → ' + (new or '留空'))
        return notes
    if 'TCON' in tags:
        old = tags['TCON'].text
        new = genre(old)
        if old != [new] or not new:
            tags.delall('TCON')
            if new:
                tags.add(TCON(encoding=Encoding.LATIN1, text=[new]))
            notes.append('类型 → ' + (new or '留空'))

    pictures = tags.getall('APIC')
    for pic in pictures:
        if (pic.type == PictureType.COVER_FRONT and not pic.desc
                and pic.encoding in (Encoding.UTF16, Encoding.UTF16BE)
                and pic.data and pic.mime.lower() in ('image/jpeg', 'image/png')):
            # APIC 以描述作键，避开已有背面或其他图片的描述。
            tags.delall(pic.HashKey)
            pic.encoding = Encoding.LATIN1
            pic.desc = 'Cover'
            while pic.HashKey in tags:
                pic.desc += ' Front'
            tags.add(pic)
            notes.append('修复 iTunes 封面标签')
    return notes


def legacy_genres(path, tags, had_genre=False):
    """旧播放器会回退读取 ID3v1 或 APEv2，避免清空类型后数字再次出现。"""
    with path.open('rb') as f:
        f.seek(-128, 2)
        tail = f.read()
    main = str(tags.get('TCON', ''))
    clear_v1 = (tail.startswith(b'TAG') and tail[-1] != 255
                and (tail[-1] >= len(TCON.GENRES) or TCON.GENRES[tail[-1]] != main))
    try:
        ape = APEv2(path)
    except (APENoHeaderError, APEBadItemError):
        return clear_v1, None
    if 'Genre' not in ape:
        return clear_v1, None
    old = str(ape['Genre'])
    # 主标签被清空时，旧的副本不能再提供另一种类型。
    new = main if had_genre else genre([old])
    if new == old and new:
        return clear_v1, None
    if new:
        ape['Genre'] = new
    else:
        del ape['Genre']
    return clear_v1, ape


def write_legacy(path, clear_v1, ape):
    if clear_v1:
        with path.open('r+b') as f:
            f.seek(-1, 2)
            f.write(b'\xff')
    if ape is not None:
        media.replace_ape(path, ape)
