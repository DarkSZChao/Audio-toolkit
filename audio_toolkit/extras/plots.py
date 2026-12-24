import re
import subprocess

import numpy as np


def get_audio_volume(audio_file):
    """
    获取音频文件的音量
    Args:
        audio_file (str): 音频文件路径
    Returns:
        bit_rate: 比特率（bps）
        sample_rate: 采样率（Hz）
    """
    cmd = [
        'ffmpeg',
        '-i', audio_file,
        '-af', 'volumedetect',
        '-f', 'null',
        '-'
    ]

    process = subprocess.Popen(
        cmd,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        bufsize=1,
        errors='ignore'
    )
    _, stderr = process.communicate()

    # 提取音量信息
    mean_volume = re.search(r'mean_volume:\s*(-?\d+\.?\d*) dB', stderr)

    return mean_volume


def get_audio_volume_per_frame(audio_file, target_sample_rate=5):
    """
    直接调用FFmpeg获取每帧音频音量数据并进行降采样
    Args:
        audio_file: 音频文件路径
        target_sample_rate: 目标采样率(每秒采样点数)
    Returns:
        volume_info_downsampled: 每帧信息
    """

    # FFmpeg命令
    cmd = [
        'ffmpeg',
        '-i', audio_file,
        '-filter_complex', 'astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level',
        '-f', 'null',
        '-'
    ]

    proc = subprocess.Popen(
        cmd,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        bufsize=1,
        errors='ignore'
    )

    time_pattern = re.compile(r'pts_time:(\d+\.\d+)')
    volume_pattern = re.compile(r'lavfi\.astats\.Overall\.RMS_level=([-\d\.inf]+)')

    timestamp = 0
    volume_info_list = []
    while True:
        line = proc.stderr.readline()
        if not line and proc.poll() is not None:
            break

        time_match = time_pattern.search(line)
        if time_match:
            timestamp = float(time_match.group(1))
            continue

        volume_match = volume_pattern.search(line)
        if volume_match:
            volume_str = volume_match.group(1)
            volume = -200.0 if volume_str == '-inf' else float(volume_str)
            volume_info_list.append([timestamp, volume])

    # 降采样
    volume_info_downsampled = []
    seen_seconds = set()
    for volume_info in volume_info_list:
        sec_bin = int(volume_info[0] * target_sample_rate) / target_sample_rate
        if sec_bin not in seen_seconds:
            volume_info_downsampled.append(volume_info)
            seen_seconds.add(sec_bin)

    return ['timestamp', 'volume'], np.array(volume_info_downsampled)


def get_audio_ebur128_per_frame(audio_file, target_sample_rate=5):
    """
    直接调用FFmpeg获取每帧音频ebur128数据并进行降采样
    Args:
        audio_file: 音频文件路径
        target_sample_rate: 目标采样率(每秒采样点数)
    Returns:
        ebur128_info_downsampled: 每帧信息
    """

    # FFmpeg命令
    cmd = [
        'ffmpeg',
        '-i', audio_file,
        '-filter_complex', 'ebur128=peak=true',
        '-f', 'null',
        '-'
    ]

    proc = subprocess.Popen(
        cmd,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        bufsize=1,
        errors='ignore'
    )

    pattern = re.compile(
        r't:\s*(\d+\.\d+)\s+TARGET:[-+]?\d+\s+LUFS\s+M:\s*(-?\d+\.\d+)\s+S:\s*(-?\d+\.\d+)\s+I:\s*(-?\d+\.\d+)\s+LUFS\s+LRA:\s*(-?\d+\.\d+)\s+LU\s+FTPK:\s*(-?\d+\.\d+)\s+(-?\d+\.\d+)\s+dBFS\s+TPK:\s*(-?\d+\.\d+)\s+(-?\d+\.\d+)\s+dBFS'
    )

    ebur128_info_list = []
    while True:
        line = proc.stderr.readline()
        if not line and proc.poll() is not None:
            break

        match = pattern.search(line)
        if match:
            timestamp = float(match.group(1))
            momentary = float(match.group(2))
            short_term = float(match.group(3))
            integrated = float(match.group(4)) if match.group(4) else None
            lra = float(match.group(5)) if match.group(5) else None
            tp = float(match.group(6)) if match.group(6) else None
            ebur128_info_list.append([timestamp, momentary, short_term, integrated, lra, tp])

    # 降采样
    ebur128_info_downsampled = []
    seen_seconds = set()
    for ebur128_info in ebur128_info_list:
        sec_bin = int(ebur128_info[0] * target_sample_rate) / target_sample_rate
        if sec_bin not in seen_seconds:
            ebur128_info_downsampled.append(ebur128_info)
            seen_seconds.add(sec_bin)
    return ['timestamp', 'momentary', 'short_term', 'integrated', 'lra', 'tp'], np.array(ebur128_info_downsampled)


def plot_volume(timestamps, volumes, title="Audio Volume Histogram"):
    import matplotlib.pyplot as plt
    plt.figure(figsize=(14, 6))

    # 计算有效数据的统计信息（忽略-200的替代值）
    valid_volumes = volumes[volumes > -200]
    avg_volume = np.mean(valid_volumes) if len(valid_volumes) > 0 else -60
    max_volume = np.max(valid_volumes) if len(valid_volumes) > 0 else -60

    # 绘制柱状图
    plt.bar(timestamps, volumes, width=0.1, align='center', alpha=0.7, label='Volume Level')

    # 添加参考线
    plt.axhline(avg_volume, color='r', linestyle='--', label=f'Avg: {avg_volume:.1f} dB')
    plt.axhline(max_volume, color='g', linestyle=':', label=f'Peak: {max_volume:.1f} dB')

    plt.title(title)
    plt.xlabel('Time (seconds)')
    plt.ylabel('Volume (dB)')
    plt.grid(True, alpha=0.3)
    plt.legend()

    # 设置xy轴显示范围
    plt.xlim(0, max(timestamps) + 0.5)
    y_min = min(-80, np.min(valid_volumes) - 10) if len(valid_volumes) > 0 else -80
    plt.ylim(y_min, max_volume + 5)

    plt.tight_layout()
    plt.show()


def plot_volume_comparison(soundtracks, title="Audio Comparison"):
    import matplotlib.pyplot as plt
    plt.figure(figsize=(14, 6))

    for soundtrack in soundtracks:
        keys = soundtrack['keys']
        info_np = soundtrack['info']
        filename = soundtrack['filename']

        timestamps = info_np[:, 0]
        side_info = info_np[:, 1:]

        # 绘制音频音量
        for key, info in zip(keys[1:], side_info.T):
            line, = plt.plot(timestamps, info, '-', alpha=0.7, label=f'{filename}{key}')
            # 计算并显示平均值
            avg = np.mean(info[info > -200]) if len(info[info > -200]) > 0 else -60
            plt.axhline(avg, color=line.get_color(), linestyle='--', alpha=0.5, label=f'{filename}{key} Avg: {avg:.1f} dB')

    plt.title(title)
    plt.xlabel('Time (seconds)')
    plt.ylabel('Info (dB)')
    plt.grid(True, alpha=0.3)
    plt.legend()

    plt.tight_layout()
    plt.show()
