import array
import csv
import json
import math
import os
import shutil
import subprocess
import sys
from multiprocessing import Pool
from pathlib import Path

from ..paths import find_program, walk_music
from ..volume.mp3_gain import output_params


def get_audio_info(input_file, ffprobe_path):
    cmd = [
        ffprobe_path,
        '-v', 'error',
        '-select_streams', 'a:0',
        '-show_entries', 'stream=sample_rate,bit_rate:format=bit_rate',
        '-of', 'json',
        input_file
    ]
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    result = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        errors='ignore',
        creationflags=creation_flags,
        check=True
    )
    data = json.loads(result.stdout)
    stream = data['streams'][0]
    sample_rate = int(stream.get('sample_rate') or 44100)
    bit_rate = int(stream.get('bit_rate') or data.get('format', {}).get('bit_rate') or 320000)
    return sample_rate, bit_rate


def get_output_audio_info(sample_rate, bit_rate):
    kbps, rate = output_params(bit_rate, sample_rate, round_up=True)
    return rate, kbps * 1000


def analyze_noise_floor(task):
    """使用低音量帧估算聊天录音中的持续背景噪声。"""
    input_file, ffmpeg_path, ffprobe_path, analysis_seconds = task
    analysis_sample_rate = 8000
    block_seconds = 0.05
    cmd = [
        ffmpeg_path,
        '-v', 'error',
        '-i', input_file,
        '-t', str(analysis_seconds),
        '-vn',
        '-ac', '1',
        '-ar', str(analysis_sample_rate),
        '-c:a', 'pcm_s16le',
        '-f', 's16le',
        '-'
    ]
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creation_flags,
            check=True
        )
        sample_rate, bit_rate = get_audio_info(input_file, ffprobe_path)
    except (subprocess.CalledProcessError, OSError, ValueError, KeyError, IndexError) as error:
        return input_file, None, str(error)

    samples = array.array('h')
    samples.frombytes(result.stdout)
    if sys.byteorder != 'little':
        samples.byteswap()

    block_samples = max(1, round(analysis_sample_rate * block_seconds))
    frame_levels = []
    for start in range(0, len(samples) - block_samples + 1, block_samples):
        block = samples[start:start + block_samples]
        rms = math.sqrt(sum(value * value for value in block) / len(block))
        level_db = 20 * math.log10(max(rms / 32768.0, 1e-10))
        if level_db > -85.0:
            frame_levels.append(level_db)

    if not frame_levels:
        noise_floor_db = -100.0
    else:
        frame_levels.sort()
        percentile_index = min(len(frame_levels) - 1, max(0, round((len(frame_levels) - 1) * 0.10)))
        noise_floor_db = frame_levels[percentile_index]

    return input_file, {
        'noise_floor_db': noise_floor_db,
        'sample_rate': sample_rate,
        'bit_rate': bit_rate
    }, ''


def denoise_audio(task):
    (
        input_file, output_file, stats, analysis_error,
        ffmpeg_path, noise_threshold_db, noise_reduction_db,
        copy_unprocessed
    ) = task
    os.makedirs(os.path.dirname(output_file), exist_ok=True)

    if stats is None:
        if copy_unprocessed:
            shutil.copy2(input_file, output_file)
            return input_file, None, '', '', '分析失败，已复制原文件', analysis_error
        return input_file, None, '', '', '分析失败，已跳过', analysis_error

    noise_floor_db = stats['noise_floor_db']
    if noise_floor_db < noise_threshold_db:
        if copy_unprocessed:
            shutil.copy2(input_file, output_file)
            return input_file, noise_floor_db, stats['sample_rate'], stats['bit_rate'], '底噪较低，已复制原文件', ''
        return input_file, noise_floor_db, stats['sample_rate'], stats['bit_rate'], '底噪较低，已跳过', ''

    output_sample_rate, output_bit_rate = get_output_audio_info(stats['sample_rate'], stats['bit_rate'])
    afftdn_noise_floor = min(-20.0, max(-80.0, noise_floor_db))
    audio_filter = f'afftdn=nr={noise_reduction_db:.1f}:nf={afftdn_noise_floor:.1f}:tn=1:tr=1'
    temp_file = f'{output_file}.tmp.mp3'
    cmd = [
        ffmpeg_path,
        '-y',
        '-v', 'error',
        '-i', input_file,
        '-map', '0:a:0',
        '-map', '0:v?',
        '-af', audio_filter,
        '-c:a', 'libmp3lame',
        '-b:a', str(output_bit_rate),
        '-ar', str(output_sample_rate),
        '-c:v', 'copy',
        '-id3v2_version', '3',
        '-map_metadata', '0',
        temp_file
    ]
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    try:
        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=creation_flags,
            check=True
        )
        os.replace(temp_file, output_file)
        shutil.copystat(input_file, output_file)
        return input_file, noise_floor_db, output_sample_rate, output_bit_rate, '已降噪', ''
    except (subprocess.CalledProcessError, OSError) as error:
        return input_file, noise_floor_db, output_sample_rate, output_bit_rate, '处理失败', str(error)
    finally:
        if os.path.exists(temp_file):
            os.remove(temp_file)


def remove_background_noise(
        input_folder, output_folder, noise_threshold_db=-45.0,
        noise_reduction_db=12.0, analysis_seconds=180.0,
        skip_subfolders=True, copy_unprocessed=True,
        processes=10, ffmpeg_bin_dir='', mode='analyze',
        analysis_report_file='background_noise_analysis.csv'
):
    if mode not in ('analyze', 'process'):
        raise ValueError("mode 只能是 'analyze' 或 'process'")
    ffmpeg_path = find_program('ffmpeg', ffmpeg_bin_dir)
    ffprobe_path = find_program('ffprobe', ffmpeg_bin_dir)
    if ffmpeg_path is None or ffprobe_path is None:
        raise ValueError('未找到 FFmpeg 或 FFprobe，请填写 ffmpeg_bin_dir，或将 FFmpeg 加入 PATH。')
    if not 0.01 <= noise_reduction_db <= 97:
        raise ValueError('noise_reduction_db 必须在0.01到97之间')

    input_folder = os.path.abspath(input_folder)
    output_folder = os.path.abspath(output_folder)
    if not os.path.isdir(input_folder):
        raise ValueError(f'输入文件夹不存在: {input_folder}')
    if os.path.normcase(input_folder) == os.path.normcase(output_folder):
        raise ValueError('输入和输出文件夹不能相同')

    mp3_files = [str(p) for p in walk_music(Path(input_folder), {'.mp3'}, recursive=not skip_subfolders)]
    if not mp3_files:
        raise ValueError(f'未找到 MP3 文件: {input_folder}')

    worker_count = min(processes, len(mp3_files))
    analyze_tasks = [
        (input_file, ffmpeg_path, ffprobe_path, analysis_seconds)
        for input_file in mp3_files
    ]
    print(f'开始分析 {len(mp3_files)} 个文件的底噪，使用 {worker_count} 个进程...')
    with Pool(processes=worker_count) as pool:
        analyze_results = list(pool.imap(analyze_noise_floor, analyze_tasks, chunksize=1))

    if mode == 'analyze':
        analysis_report_file = os.path.abspath(analysis_report_file)
        with open(analysis_report_file, 'w', newline='', encoding='utf-8-sig') as file:
            writer = csv.writer(file)
            writer.writerow([
                'File', 'Estimated_Noise_Floor_dBFS', 'Threshold_dBFS',
                'Planned_Noise_Reduction_dB', 'Original_Sample_Rate',
                'Planned_Sample_Rate', 'Original_Bit_Rate', 'Planned_Bit_Rate',
                'Planned_Action', 'Error'
            ])
            for input_file, stats, analysis_error in analyze_results:
                if stats is None:
                    writer.writerow([
                        os.path.relpath(input_file, input_folder), '', f'{noise_threshold_db:.2f}',
                        '', '', '', '', '', '分析失败', analysis_error
                    ])
                    continue
                needs_denoise = stats['noise_floor_db'] >= noise_threshold_db
                if needs_denoise:
                    output_sample_rate, output_bit_rate = get_output_audio_info(
                        stats['sample_rate'], stats['bit_rate']
                    )
                    action = '计划降噪'
                    planned_reduction = f'{noise_reduction_db:.2f}'
                else:
                    output_sample_rate = stats['sample_rate']
                    output_bit_rate = stats['bit_rate']
                    action = '计划保持原样'
                    planned_reduction = '0.00'
                writer.writerow([
                    os.path.relpath(input_file, input_folder),
                    f"{stats['noise_floor_db']:.2f}", f'{noise_threshold_db:.2f}',
                    planned_reduction, stats['sample_rate'], output_sample_rate,
                    stats['bit_rate'], output_bit_rate, action, ''
                ])
        denoise_count = sum(
            stats is not None and stats['noise_floor_db'] >= noise_threshold_db
            for _, stats, _ in analyze_results
        )
        print(f'分析完成，未修改音频。预计降噪 {denoise_count} 个文件')
        print(f'分析报告在 {analysis_report_file}')
        return

    process_tasks = []
    for input_file, stats, analysis_error in analyze_results:
        relative_path = os.path.relpath(input_file, input_folder)
        output_file = os.path.join(output_folder, relative_path)
        process_tasks.append((
            input_file, output_file, stats, analysis_error,
            ffmpeg_path, noise_threshold_db, noise_reduction_db,
            copy_unprocessed
        ))

    print('分析完成，开始处理底噪明显的文件...')
    with Pool(processes=worker_count) as pool:
        processed_results = list(pool.imap(denoise_audio, process_tasks, chunksize=1))

    os.makedirs(output_folder, exist_ok=True)
    report_file = os.path.join(output_folder, 'background_noise_report.csv')
    with open(report_file, 'w', newline='', encoding='utf-8-sig') as file:
        writer = csv.writer(file)
        writer.writerow([
            'File', 'Estimated_Noise_Floor_dBFS', 'Threshold_dBFS',
            'Noise_Reduction_dB', 'Output_Sample_Rate', 'Output_Bit_Rate',
            'Status', 'Error'
        ])
        for input_file, noise_floor_db, sample_rate, bit_rate, status, error in processed_results:
            writer.writerow([
                os.path.relpath(input_file, input_folder),
                '' if noise_floor_db is None else f'{noise_floor_db:.2f}',
                f'{noise_threshold_db:.2f}',
                f'{noise_reduction_db:.2f}',
                sample_rate,
                bit_rate,
                status,
                error
            ])

    denoised_count = sum(status == '已降噪' for _, _, _, _, status, _ in processed_results)
    failed_count = sum('失败' in status for _, _, _, _, status, _ in processed_results)
    print(f'处理完成：降噪 {denoised_count} 个，失败 {failed_count} 个')
    print(f'输出文件夹: {output_folder}')
    print(f'处理报告: {report_file}')
    if failed_count:
        raise RuntimeError(f'有 {failed_count} 首处理失败，详见报告')
