"""只从 B 站或 YouTube 的公开页面和缩略图服务器读取图片。"""
import gzip
from html import unescape
from html.parser import HTMLParser
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import parse_qs, urlsplit

MAX_BYTES = 20 * 1024 * 1024


def _get(url, *, redirect=False):
    curl = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'curl.exe'
    args = [curl, '-q', '-fsS', '--proto', '=https', '--globoff', '--connect-timeout', '5',
            '--max-time', '12', '--max-filesize', str(MAX_BYTES), '--compressed',
            '-A', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36']
    if 'ytimg.com' not in url:
        args += ['-e', 'https://www.bilibili.com/']
    if redirect:
        args += ['-o', os.devnull, '-w', '%{redirect_url}']
    try:
        result = subprocess.run([*args, url], capture_output=True, timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise OSError('封面请求超时') from exc
    if result.returncode or not result.stdout:
        raise OSError(f'无法获取封面，请检查网络或改用本地图片（curl {result.returncode}）')
    data = result.stdout
    if data.startswith(b'\x1f\x8b'):
        with gzip.GzipFile(fileobj=BytesIO(data)) as stream:
            data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError('响应超过 20 MB')
    return data


def identify(text):
    """识别普通网址、移动端分享文字及短链接，不把任意用户网址直接传给下载器。"""
    match = re.search(r'https?://[^\s<>【】]+', text, re.I)
    link = match.group() if match else 'https://' + text.strip()
    parsed = urlsplit(link)
    if parsed.hostname in ('b23.tv', 'www.b23.tv'):
        key = re.fullmatch(r'/([A-Za-z0-9_-]+)/?[，。！,]*', parsed.path)
        if not key:
            raise ValueError('B 站短链接格式错误')
        dest = _get('https://b23.tv/' + key[1], redirect=True).decode()
        parsed = urlsplit(dest)
    host = parsed.hostname or ''
    if host in ('bilibili.com', 'www.bilibili.com', 'm.bilibili.com'):
        video = re.match(r'/video/(BV[A-Za-z0-9]{10}|av[0-9]+)(?![A-Za-z0-9])', parsed.path)
        if video:
            return 'bili', video[1]
    segment = parsed.path.strip('/').split('/')
    key = ''
    if host in ('youtu.be', 'www.youtu.be'):
        key = segment[0]
    elif host in ('youtube.com', 'www.youtube.com', 'music.youtube.com', 'm.youtube.com',
                  'www.youtube-nocookie.com'):
        if segment[0] == 'watch':
            key = parse_qs(parsed.query).get('v', [''])[0]
        elif len(segment) > 1 and segment[0] in ('shorts', 'live', 'embed'):
            key = segment[1]
    key = key.rstrip('，。！,')
    if re.fullmatch(r'[A-Za-z0-9_-]{11}', key):
        return 'youtube', key
    raise ValueError('请粘贴包含视频编号的 B 站或 YouTube 链接')


class _Page(HTMLParser):
    image = ''

    def handle_starttag(self, tag, attrs):
        meta = dict(attrs)
        if tag == 'meta' and meta.get('property') == 'og:image':
            self.image = meta.get('content') or ''


def _bili(key):
    page = _Page()
    try:
        page.feed(_get(f'https://www.bilibili.com/video/{key}/').decode('utf-8', 'replace'))
    except OSError:
        pass
    if not page.image:
        query = 'bvid=' + key if key.startswith('BV') else 'aid=' + key[2:]
        data = json.loads(_get('https://api.bilibili.com/x/web-interface/view?' + query))
        page.image = (data.get('data') or {}).get('pic') or ''
    image = urlsplit(unescape(page.image))
    if not re.fullmatch(r'i\d+\.hdslb\.com', image.hostname or '') or not image.path.startswith('/bfs/'):
        raise ValueError('未找到 B 站公开封面，请选择本地图片或粘贴图片')
    # 分享页通常带 @1200w_630h 裁切参数，取原图再等比缩小。
    return _get(f'https://{image.hostname}{image.path.split("@")[0]}')


def fetch(text):
    site, key = identify(text)
    if site == 'bili':
        return _bili(key)
    for size in ('maxresdefault', 'sddefault', 'hqdefault'):
        try:
            return _get(f'https://i.ytimg.com/vi/{key}/{size}.jpg')
        except OSError:
            if size == 'hqdefault':
                raise
