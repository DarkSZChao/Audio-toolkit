"""以毫秒为单位的选区、波形和试听，时间从解码后的第一个样本算起。"""
from dataclasses import dataclass
import re
import shutil
import subprocess

import numpy as np

from .. import media, m4a


def timestamp(ms):
    minutes, rest = divmod(ms, 60000)
    return f'{minutes:02d}:{rest // 1000:02d}.{rest % 1000:03d}'


def parse_time(text):
    parts = text.strip().replace('：', ':').split(':')
    if not 1 <= len(parts) <= 3 or not re.fullmatch(r'[0-9]+(?:\.[0-9]{1,3})?', parts[-1]):
        raise ValueError('时间可填 1:23.500 或 83.5，最多三位小数')
    seconds, _, ms = parts[-1].partition('.')
    fields = parts[:-1] + [seconds]
    total = 0
    for i, value in enumerate(fields):
        if not re.fullmatch(r'[0-9]+', value) or (i and int(value) >= 60):
            raise ValueError('请检查时间，冒号后的分、秒应小于 60')
        total = total * 60 + int(value)
    return total * 1000 + int(ms.ljust(3, '0'))


@dataclass(frozen=True)
class Segment:
    start: int
    end: int

    def validate(self, duration):
        if not 0 <= self.start < self.end <= duration:
            raise ValueError(f'起点必须早于终点，范围为 0 至 {timestamp(duration)}')
        return self

    @property
    def length(self):
        return self.end - self.start

    def filter(self, rate):
        first, last = (round(t * rate / 1000) for t in (self.start, self.end))
        return f'atrim=start_sample={first}:end_sample={last},asetpts=N/SR/TB'


def waveform(path, stream=None):
    """解码至 8 kHz 单声道，每 10 ms 取峰值，内存用量与波形点数成正比。"""
    args = [*media.FFMPEG, '-v', 'error', '-max_error_rate', '0.001', '-i', path,
            '-map', '0:a:0', '-ac', '1', '-ar', '8000', '-f', 'f32le', '-']
    peaks = []
    samples = 0
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        while data := proc.stdout.read(320000):
            y = np.abs(np.frombuffer(data, dtype='<f4'))
            samples += len(y)
            if len(y) % 80:
                y = np.pad(y, (0, -len(y) % 80))
            peaks.append(y.reshape(-1, 80).max(axis=1))
        if proc.wait() or samples < 8:
            raise ValueError('无法读取音频，请检查文件格式或 FFmpeg')
    peaks = np.concatenate(peaks)
    length = round(samples / 8)
    if path.suffix.lower() == '.m4a':
        length = m4a.playback_ms(stream or media.probe(path), length)
        peaks = peaks[:(length + 9) // 10]
    return length, np.sqrt(peaks / max(float(peaks.max()), 1e-6))


def preview(path, selection):
    player = shutil.which('ffplay')
    if not player:
        raise ValueError('试听需要 ffplay.exe，请放入 .build/bin 或加入 PATH')
    start = selection.start
    args = [player, '-v', 'error', '-nodisp', '-autoexit', '-ss', f'{start/1000:.3f}',
            '-t', f'{(selection.end-start)/1000:.3f}', str(path)]
    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
