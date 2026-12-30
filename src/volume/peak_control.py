"""用 192 kHz 重采样测量瞬时峰值。只对峰值妨碍整曲达标的音乐启用局部衰减。"""
from dataclasses import dataclass
import math
import subprocess
import tempfile

import numpy as np

from .. import m4a, media as audio
from . import mp3_gain

SCAN_RATE = 192000
BIN = 96  # 0.5 毫秒。每个窗取所有声道的最大绝对值。


@dataclass
class Profile:
    levels: np.ndarray
    peak_time: float
    over_zero_ms: float
    over_limit_ms: float

    @property
    def peak(self):
        return float(self.levels.max())


def scan(source, channels, threshold):
    """返回峰值包络与两个阈值的累计超限时长，不把整曲高采样率波形载入内存。"""
    args = [*audio.FFMPEG, '-v', 'error', '-max_error_rate', '0.001', '-i', source,
            '-map', '0:a:0', '-af', f'aresample={SCAN_RATE}:osf=flt', '-f', 'f32le', '-']
    limit = 10 ** (threshold / 20)
    peak = peak_at = count = above_zero = above_limit = 0
    bins = []
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=errors) as proc:
        while chunk := proc.stdout.read(SCAN_RATE * channels * 4):
            samples = np.abs(np.frombuffer(chunk, dtype='<f4'))
            if channels == 2:
                samples = np.maximum(samples[::2], samples[1::2])
            idx = int(np.argmax(samples))
            if samples[idx] > peak:
                peak, peak_at = samples[idx], count + idx
            count += len(samples)
            above_zero += np.count_nonzero(samples > 1)
            above_limit += np.count_nonzero(samples > limit)
            if len(samples) % BIN:
                samples = np.pad(samples, (0, -len(samples) % BIN))
            bins.append(samples.reshape(-1, BIN).max(axis=1))
        if proc.wait() or not bins:
            errors.seek(0)
            raise ValueError('峰值扫描失败 ' + errors.read(400).decode('utf-8', 'replace'))
    levels = 20 * np.log10(np.maximum(np.concatenate(bins), 1e-12))
    return Profile(levels, peak_at / SCAN_RATE, above_zero * 1000 / SCAN_RATE,
                   above_limit * 1000 / SCAN_RATE)


@dataclass
class Envelope:
    reduction: np.ndarray  # 每个窗口两个端点的衰减量，单位 dB
    count: int
    duration_ms: float
    longest_ms: float

    @property
    def sparse(self):
        # 不把持续响亮的段落当成瞬时尖峰。
        length_ms = (len(self.reduction) - 1) * BIN * 1000 / SCAN_RATE
        return self.longest_ms <= 250 and self.duration_ms <= length_ms * 0.05


def envelope(profile, threshold, margin):
    """每半毫秒取双声道共同的衰减量，余弦曲线提前 3 ms 渐入、12 ms 释放。"""
    excess = np.maximum(profile.levels - (threshold - margin), 0)
    # 让两个端点都覆盖本窗峰值，线性插值不会在窗内提前释放。
    knots = np.zeros(len(excess) + 1, dtype=np.float32)
    knots[:-1] = excess
    np.maximum(knots[1:], excess, out=knots[1:])
    indices = np.flatnonzero(knots)
    if not len(indices):
        return Envelope(knots, 0, 0, 0)
    # 取多条曲线的最大值，不叠加相邻峰值的衰减。
    initial = knots[indices]
    for direction, width in ((-1, 6), (1, 24)):
        for step in range(1, width):
            positions = indices + direction * step
            valid = (positions >= 0) & (positions < len(knots))
            positions = positions[valid]
            weight = (1 + math.cos(math.pi * step / width)) / 2
            knots[positions] = np.maximum(knots[positions], initial[valid] * weight)
    affected = (knots[:-1] > 0) | (knots[1:] > 0)
    edges = np.flatnonzero(np.diff(affected, prepend=False, append=False))
    lengths = (edges[1::2] - edges[::2]) * (1000 * BIN / SCAN_RATE)
    return Envelope(knots, len(lengths), float(lengths.sum()), float(lengths.max()))


def apply_envelope(samples, start, rate, env, gain):
    """输入为原采样率浮点波形。左右声道使用同一条平滑曲线，曲线外只有整曲增益。"""
    scale = SCAN_RATE / (BIN * rate)
    left = int(start * scale)
    right = min(len(env.reduction), math.ceil((start + len(samples)) * scale) + 1)
    knots = env.reduction[left:right]
    if not np.any(knots):
        return samples * np.float32(10 ** (gain / 20))
    times = (start + np.arange(len(samples))) * scale
    cut = np.interp(times, np.arange(left, right), knots)
    return samples * np.power(10.0, (gain - cut[:, None]) / 20).astype('<f4')


def encode(source, dest, rate, channels, kbps, env, gain, *, copy_tags=True):
    """按秒传递浮点采样，不截断超过 0 dBFS 的解码信号，不生成整曲中间 WAV。"""
    decode = [*audio.FFMPEG, '-v', 'error', '-max_error_rate', '0.001', '-i', source,
              '-map', '0:a:0', '-f', 'f32le', '-']
    alac = dest.suffix.lower() == '.m4a'
    codec = (['-c:a', 'alac', '-sample_fmt', 's32p'] if alac else
             ['-c:a', 'libmp3lame', '-compression_level', '2', '-b:a', f'{kbps}k',
              '-id3v2_version', '0', '-write_xing', '1'])
    encode_args = [*audio.FFMPEG, '-v', 'error', '-y', '-f', 'f32le',
                   '-ar', str(rate), '-ac', str(channels), '-i', 'pipe:0', *codec, dest]
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
            decode, stdout=subprocess.PIPE, stderr=errors) as reader, subprocess.Popen(
            encode_args, stdin=subprocess.PIPE, stderr=errors) as writer:
        start = 0
        try:
            while chunk := reader.stdout.read(rate * channels * 4):
                pcm = np.frombuffer(chunk, dtype='<f4').reshape(-1, channels)
                writer.stdin.write(apply_envelope(pcm, start, rate, env, gain).tobytes())
                start += len(pcm)
            writer.stdin.close()
        except BaseException:
            reader.kill()
            writer.kill()
            raise
        if reader.wait() or writer.wait() or not start:
            errors.seek(0)
            raise ValueError('局部压峰编码失败 ' + errors.read(500).decode('utf-8', 'replace'))
    if copy_tags and not alac:
        audio.copy_mp3_tags(source, dest)


def fields(profile, env=None):
    return {'最高峰_秒': round(profile.peak_time, 6),
            '原曲超0dBTP_ms': round(profile.over_zero_ms, 4),
            '直调后超限_ms': round(profile.over_limit_ms, 4),
            '局部处理段数': env.count if env else 0,
            '局部处理总长_ms': env.duration_ms if env else 0,
            '最长处理段_ms': env.longest_ms if env else 0,
            '最大局部衰减_dB': round(float(env.reduction.max()), 3) if env else 0}


def prepare(source, before, stream, settings):
    gain = settings.target - before.lufs
    threshold = settings.peak - gain
    profile = scan(source, stream['channels'], threshold)
    if abs(profile.peak - before.peak) > 0.15:
        raise ValueError('真峰值与独立测量结果不一致')
    margin = 0.3 if profile.peak > threshold else 0.0
    env = envelope(profile, threshold, margin)
    if not env.count:
        # 精确增益无需压峰时，也要确认挡住最近无损档位的确实是短峰。
        nearest = round(gain / mp3_gain.STEP_DB) * mp3_gain.STEP_DB
        blocked = envelope(profile, settings.peak - nearest, 0)
        if not blocked.count or not blocked.sparse:
            return profile, None, margin
    return profile, env if env.sparse else None, margin


def render(source, dest, stream, before, settings, profile, env, margin, kbps):
    rate = int(stream['sample_rate'])
    gain = settings.target - before.lufs
    # MP3 编码会使峰值变化。若需重试，每次都从原曲解码，不级联有损编码。
    for _ in range(3):
        if not env.sparse:
            return None
        encode(source, dest, rate, stream['channels'], kbps, env, gain)
        if kbps is None:
            m4a.copy_tags(source, dest, stream, changed=True)
            m4a.check_output(dest, stream, 'alac')
        after = audio.measure(dest, strict=True)
        if abs(after.seconds - before.seconds) > 0.002:
            raise ValueError('局部压峰后解码时长偏差超过 2 毫秒')
        if settings.accepts(after.lufs, after.peak):
            if kbps is None:
                return after, env, gain
            output = audio.probe(dest)
            if (output['codec_name'] != 'mp3' or int(output['sample_rate']) != rate
                    or output['channels'] != stream['channels']
                    or round(int(output['bit_rate']) / 1000) != kbps):
                raise ValueError('压峰成品的采样率、声道或码率不符')
            return after, env, gain
        if after.peak > settings.peak:
            margin += after.peak - settings.peak + 0.2
        if abs(after.lufs - settings.target) > settings.tolerance:
            gain += settings.target - after.lufs
        env = envelope(profile, settings.peak - gain, margin)
    return None
