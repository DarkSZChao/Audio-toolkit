import csv
import math
import os
import shutil
import statistics
import subprocess
from multiprocessing import Pool
from pathlib import Path

from ..paths import find_program, walk_music


def normalize_feature(values):
    mean_value = sum(values) / len(values)
    centered = [value - mean_value for value in values]
    length = math.sqrt(sum(value * value for value in centered))
    if length < 1e-9:
        return [0.0] * len(values)
    return [value / length for value in centered]


def extract_intro_feature(task):
    """将开头音频转换为音量包络特征，减小音量和编码差异的影响。"""
    input_file, ffmpeg_path, max_scan_seconds, sample_rate, envelope_bin_seconds, feature_seconds = task
    cmd = [
        ffmpeg_path,
        '-v', 'error',
        '-i', input_file,
        '-t', str(max_scan_seconds),
        '-vn',
        '-ac', '1',
        '-ar', str(sample_rate),
        '-c:a', 'pcm_u8',
        '-f', 'u8',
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
    except (subprocess.CalledProcessError, OSError) as error:
        return input_file, None, str(error)

    samples = result.stdout
    samples_per_bin = max(1, round(sample_rate * envelope_bin_seconds))
    envelope = []
    for start in range(0, len(samples) - samples_per_bin + 1, samples_per_bin):
        block = samples[start:start + samples_per_bin]
        rms = math.sqrt(sum((value - 128) ** 2 for value in block) / len(block))
        envelope.append(rms)

    if not envelope:
        return input_file, None, '音频长度不足，无法生成开头特征'

    # 最多忽略开头3秒静音，然后从第一段持续的有效声音开始比较。
    max_silence_bins = min(len(envelope), round(3.0 / envelope_bin_seconds))
    silence_threshold = max(1.0, max(envelope) * 0.01)
    start_bin = 0
    for index in range(max(0, max_silence_bins - 2)):
        if all(value >= silence_threshold for value in envelope[index:index + 3]):
            start_bin = index
            break

    bins_per_feature = max(2, round(feature_seconds / envelope_bin_seconds))
    features = []
    trimmed_envelope = envelope[start_bin:]
    for start in range(0, len(trimmed_envelope) - bins_per_feature + 1, bins_per_feature):
        frame = [math.log1p(value) for value in trimmed_envelope[start:start + bins_per_feature]]
        features.append(normalize_feature(frame))

    if not features:
        return input_file, None, '有效音频长度不足，无法生成开头特征'

    return input_file, {
        'features': features,
        'start_offset': start_bin * envelope_bin_seconds,
        'feature_seconds': feature_seconds
    }, ''


def get_common_intro_seconds(first, second, similarity_threshold, bad_frame_tolerance):
    feature_count = min(len(first['features']), len(second['features']))
    consecutive_bad = 0
    common_frames = 0

    for index in range(feature_count):
        similarity = sum(
            first_value * second_value
            for first_value, second_value in zip(first['features'][index], second['features'][index])
        )
        if similarity >= similarity_threshold:
            consecutive_bad = 0
            common_frames = index + 1
        else:
            consecutive_bad += 1
            if consecutive_bad > bad_frame_tolerance:
                break

    return common_frames * first['feature_seconds']


def detect_repeated_intros(
        analyzed, repeat_ratio_threshold, similarity_threshold,
        min_ad_seconds, max_scan_seconds, bad_frame_tolerance, safety_margin_seconds
):
    """找出每个文件与其他文件重复的开头长度。"""
    file_count = len(analyzed)
    matches = [[] for _ in analyzed]

    for first_index in range(file_count):
        for second_index in range(first_index + 1, file_count):
            duration = get_common_intro_seconds(
                analyzed[first_index][1], analyzed[second_index][1],
                similarity_threshold, bad_frame_tolerance
            )
            if min_ad_seconds <= duration < max_scan_seconds - 1.0:
                matches[first_index].append(duration)
                matches[second_index].append(duration)

    required_group_size = max(2, math.ceil(file_count * repeat_ratio_threshold))
    detections = {}
    for index, (input_file, feature) in enumerate(analyzed):
        group_size = len(matches[index]) + 1
        repeat_ratio = group_size / file_count
        if group_size < required_group_size:
            detections[input_file] = (0.0, repeat_ratio)
            continue

        # 使用偏保守的下四分位长度，降低误删正文开头的风险。
        durations = sorted(matches[index])
        duration_index = max(0, math.ceil(len(durations) * 0.25) - 1)
        repeated_seconds = durations[duration_index]
        cut_seconds = max(0.0, feature['start_offset'] + repeated_seconds - safety_margin_seconds)
        detections[input_file] = (cut_seconds, repeat_ratio)

    return detections


def process_audio(task):
    input_file, output_file, ffmpeg_path, cut_seconds, repeat_ratio, copy_unmatched = task
    os.makedirs(os.path.dirname(output_file), exist_ok=True)

    if cut_seconds <= 0:
        if copy_unmatched:
            shutil.copy2(input_file, output_file)
            return input_file, repeat_ratio, 0.0, '未识别到重复广告，已复制', ''
        return input_file, repeat_ratio, 0.0, '未识别到重复广告，已跳过', ''

    cmd = [
        ffmpeg_path,
        '-y',
        '-v', 'error',
        '-ss', f'{cut_seconds:.3f}',
        '-i', input_file,
        '-map', '0',
        '-c', 'copy',
        '-map_metadata', '0',
        '-avoid_negative_ts', 'make_zero',
        output_file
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
        shutil.copystat(input_file, output_file)
        return input_file, repeat_ratio, cut_seconds, '已截掉重复开头', ''
    except (subprocess.CalledProcessError, OSError) as error:
        return input_file, repeat_ratio, cut_seconds, '处理失败', str(error)


def remove_repeated_intros(
        input_folder, output_folder, repeat_ratio_threshold=0.3,
        skip_subfolders=True, copy_unmatched=True, processes=10,
        max_scan_seconds=90.0, min_ad_seconds=2.0,
        similarity_threshold=0.90, safety_margin_seconds=0.2,
        ffmpeg_bin_dir='', mode='analyze',
        analysis_report_file='repeated_intro_analysis.csv'
):
    if mode not in ('analyze', 'process'):
        raise ValueError("mode 只能是 'analyze' 或 'process'")
    ffmpeg_path = find_program('ffmpeg', ffmpeg_bin_dir)
    if ffmpeg_path is None:
        raise ValueError('未找到 FFmpeg，请填写 ffmpeg_bin_dir，或将 FFmpeg 加入 PATH。')
    if not 0 < repeat_ratio_threshold <= 1:
        raise ValueError('repeat_ratio_threshold 必须大于0且不超过1')

    input_folder = os.path.abspath(input_folder)
    output_folder = os.path.abspath(output_folder)
    if not os.path.isdir(input_folder):
        raise ValueError(f'输入文件夹不存在: {input_folder}')
    if os.path.normcase(input_folder) == os.path.normcase(output_folder):
        raise ValueError('输入和输出文件夹不能相同')

    mp3_files = [str(p) for p in walk_music(Path(input_folder), {'.mp3'}, recursive=not skip_subfolders)]
    if not mp3_files:
        raise ValueError(f'未找到 MP3 文件: {input_folder}')

    sample_rate = 2000
    envelope_bin_seconds = 0.02
    feature_seconds = 0.5
    bad_frame_tolerance = 1
    worker_count = min(processes, len(mp3_files))
    analyze_tasks = [
        (
            input_file, ffmpeg_path, max_scan_seconds,
            sample_rate, envelope_bin_seconds, feature_seconds
        )
        for input_file in mp3_files
    ]

    print(f'开始分析 {len(mp3_files)} 个文件的开头，使用 {worker_count} 个进程...')
    with Pool(processes=worker_count) as pool:
        analyze_results = list(pool.imap(extract_intro_feature, analyze_tasks, chunksize=1))

    valid_results = [(file_path, feature) for file_path, feature, error in analyze_results if feature is not None]
    failed_results = [(file_path, error) for file_path, feature, error in analyze_results if feature is None]
    if len(valid_results) < 2:
        raise ValueError('成功分析的文件不足2个，无法判断重复广告')

    detections = detect_repeated_intros(
        valid_results, repeat_ratio_threshold, similarity_threshold,
        min_ad_seconds, max_scan_seconds, bad_frame_tolerance, safety_margin_seconds
    )

    if mode == 'analyze':
        analysis_report_file = os.path.abspath(analysis_report_file)
        with open(analysis_report_file, 'w', newline='', encoding='utf-8-sig') as file:
            writer = csv.writer(file)
            writer.writerow(['File', 'Repeat_Ratio', 'Planned_Cut_Seconds', 'Planned_Action', 'Error'])
            for input_file, _ in valid_results:
                cut_seconds, repeat_ratio = detections[input_file]
                action = '计划截掉重复开头' if cut_seconds > 0 else '计划保持原样'
                writer.writerow([
                    os.path.relpath(input_file, input_folder),
                    f'{repeat_ratio:.3f}', f'{cut_seconds:.3f}', action, ''
                ])
            for input_file, error in failed_results:
                writer.writerow([
                    os.path.relpath(input_file, input_folder),
                    '', '', '分析失败', error
                ])
        detected_count = sum(detections[input_file][0] > 0 for input_file, _ in valid_results)
        print(f'分析完成，未修改音频。预计截取 {detected_count} 个文件')
        print(f'分析报告在 {analysis_report_file}')
        return

    os.makedirs(output_folder, exist_ok=True)
    process_tasks = []
    for input_file, _ in valid_results:
        relative_path = os.path.relpath(input_file, input_folder)
        output_file = os.path.join(output_folder, relative_path)
        cut_seconds, repeat_ratio = detections[input_file]
        process_tasks.append((
            input_file, output_file, ffmpeg_path,
            cut_seconds, repeat_ratio, copy_unmatched
        ))

    print('分析完成，开始截取文件...')
    with Pool(processes=worker_count) as pool:
        processed_results = list(pool.imap(process_audio, process_tasks, chunksize=1))

    report_file = os.path.join(output_folder, 'repeated_intro_report.csv')
    with open(report_file, 'w', newline='', encoding='utf-8-sig') as file:
        writer = csv.writer(file)
        writer.writerow(['File', 'Repeat_Ratio', 'Cut_Seconds', 'Status', 'Error'])
        for input_file, repeat_ratio, cut_seconds, status, error in processed_results:
            writer.writerow([
                os.path.relpath(input_file, input_folder),
                f'{repeat_ratio:.3f}',
                f'{cut_seconds:.3f}',
                status,
                error
            ])
        for input_file, error in failed_results:
            writer.writerow([
                os.path.relpath(input_file, input_folder),
                '', '', '分析失败', error
            ])

    processed_count = sum(status == '已截掉重复开头' for _, _, _, status, _ in processed_results)
    failed_count = len(failed_results) + sum(status == '处理失败' for _, _, _, status, _ in processed_results)
    print(f'处理完成：截取 {processed_count} 个，失败 {failed_count} 个')
    print(f'输出文件夹: {output_folder}')
    print(f'处理报告: {report_file}')
    if failed_count:
        raise RuntimeError(f'有 {failed_count} 首处理失败，详见报告')
