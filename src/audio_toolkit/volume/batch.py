"""批量响度测量、帧增益、重编码和成品验证。"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from dataclasses import dataclass
import math
import os
from pathlib import Path
import shutil
import tempfile

from .. import media as audio
from .. import m4a, mp3rgain
from ..paths import BUILD, batch_id, walk_music
from ..filetimes import file_times, restore_and_check
from ..tags.names import from_filename, InvalidName, normalized_path
from ..tags.metadata import sync_tags, warn_missing_covers
from . import mp3_gain, peak_control

COLUMNS = ['文件', '输出文件', '状态', '处理方式', '原码率_kbps', '输出码率_kbps',
           '原响度_LUFS', '目标_LUFS', '输出响度_LUFS',
           '增益_dB', '原真峰值_dBTP', '输出真峰值_dBTP', '原动态范围_LU', '输出动态范围_LU',
           '原时长_s', '输出时长_s', '波形差值峰值_dBFS', '偏差_LU', '最高峰_秒',
           '原曲超0dBTP_ms', '直调后超限_ms', '局部处理段数', '局部处理总长_ms',
           '最长处理段_ms', '最大局部衰减_dB', '备注']


@dataclass(frozen=True)
class Settings:
    target: float = -16.0
    peak: float = -1.5
    tolerance: float = 0.8
    analyze: bool = False
    overwrite: bool = False
    peak_repair: bool = True
    scan_peaks: bool = False
    organize: bool = False

    def __post_init__(self):
        if not -36 <= self.target <= -6 or not -6 <= self.peak <= 0:
            raise ValueError('目标响度范围为 -36 到 -6 LUFS，真峰值范围为 -6 到 0 dBTP')
        if not 0.1 <= self.tolerance <= 2:
            raise ValueError('响度容差范围为 0.1 到 2 LU')

    def in_range(self, lufs):
        return abs(lufs - self.target) <= self.tolerance + 1e-6

    def accepts(self, lufs, peak):
        return self.in_range(lufs) and peak <= self.peak


def plan(source, before, settings, stream):
    if settings.in_range(before.lufs):
        return '已在响度范围内', 0.0
    ideal = settings.target - before.lufs
    headroom = settings.peak - before.peak
    codec = stream['codec_name']
    if codec == 'alac':
        return 'ALAC 增益', min(ideal, headroom)
    if codec not in ('mp3', 'aac'):
        return '仅回放标签', min(ideal, headroom)
    steps = min(round(ideal / mp3_gain.STEP_DB), math.floor(headroom / mp3_gain.STEP_DB))
    return (f'{codec.upper()} 帧增益' if steps else '复制'), steps * mp3_gain.STEP_DB


def peak_candidate(stream, before, settings, safe_gain):
    if (not settings.peak_repair or settings.in_range(before.lufs)
            or stream['codec_name'] not in ('mp3', 'aac', 'alac')):
        return False
    ideal = settings.target - before.lufs
    nearest = ideal if stream['codec_name'] == 'alac' else round(ideal / mp3_gain.STEP_DB) * mp3_gain.STEP_DB
    return (before.peak + nearest > settings.peak and
            before.lufs + safe_gain < settings.target - settings.tolerance - 1e-6)


def repair_method(env, mp3=True):
    return ('局部压峰' if env.count else '精确增益') + (' + MP3 转码' if mp3 else ' + ALAC')


def verify(source, temp, before, gain):
    after = audio.measure(temp, strict=not before.warning, reference=source, gain_db=gain)
    if abs(after.seconds - before.seconds) > 0.000002:
        raise ValueError(f'解码时长改变，原曲 {before.seconds:.6f} 秒，成品 {after.seconds:.6f} 秒')
    return after


def render(source, temp, before, settings, method, gain, notes):
    # 每次都从源文件开始。若真峰值受测量舍入影响超限，整曲再降一档。
    for _ in range(2):
        steps = round(gain / mp3_gain.STEP_DB)
        if method == 'MP3 帧增益':
            kept = []
            if not mp3_gain.write_adjusted(source, temp, steps, allow_junk=bool(before.warning), kept=kept):
                raise ValueError('无法安全修改全部 MP3 帧，保留原曲')
            if kept:
                notes.append(f'{len(kept)} 个近静音增益字段已在下界附近，保留原值')
        else:
            shutil.copyfile(source, temp)
        if method == '仅回放标签':
            audio.playback_tags(temp, gain, before.peak)
            return method, gain, verify(source, temp, before, 0.0)
        audio.clear_mp3_gain(temp, notes)
        after = verify(source, temp, before, gain)
        if after.peak <= settings.peak:
            return method, gain, after
        gain -= mp3_gain.STEP_DB
        method = '复制' if steps == 1 else 'MP3 帧增益'
    raise ValueError('真峰值超限，原曲未改动')


def render_m4a(source, temp, stream, before, settings, method, gain, notes):
    if not gain:
        shutil.copyfile(source, temp)
        audio.playback_tags(temp)
        after = verify(source, temp, before, 0.0)
        if after.peak > settings.peak:
            raise ValueError('真峰值超限，保留原曲')
        return '复制', 0.0, after
    if stream['codec_name'] == 'aac':
        # 只修改临时副本。部分 AAC 帧可能被工具跳过，不能仅凭返回码判断。
        try:
            helper = BUILD / 'bin' / 'mp3rgain.exe'
            if stream.get('profile') != 'LC' or m4a.fragmented(source):
                raise ValueError('仅常规 AAC-LC 可直接修改帧增益')
            if not mp3rgain.verified(helper):
                raise ValueError('mp3rgain 未安装或未通过校验')
            shutil.copyfile(source, temp)
            audio.run([helper, '-g', str(round(gain / mp3_gain.STEP_DB)), '-s', 's', temp])
            audio.playback_tags(temp)
            m4a.check_output(temp, stream, 'aac')
            after = verify(source, temp, before, gain)
            if after.peak <= settings.peak:
                return method, gain, after
            raise ValueError('调整后峰值超限')
        except (RuntimeError, OSError, ValueError) as exc:
            notes.append(f'AAC 帧增益不可用（{exc}），改存 ALAC')
        gain = min(settings.target - before.lufs, settings.peak - before.peak)
    for _ in range(2):
        m4a.write(source, temp, stream, filters=f'volume={gain:.10f}dB:precision=double', exact=False)
        after = verify(source, temp, before, gain)
        if after.peak <= settings.peak:
            return 'ALAC 增益', gain, after
        gain -= after.peak - settings.peak + 0.05
    raise ValueError('真峰值超限，保留原曲')


def process_track(source, relative, output, settings, *, destination=None, skip_unchanged=False):
    row = {'文件': str(relative), '目标_LUFS': settings.target}
    try:
        target, metadata, tag_note = relative, None, ''
        if destination:
            target, metadata, tag_note = destination
            if target is None:
                raise ValueError(tag_note)
        row['输出文件'] = str(target)
        dest = output / target
        if not settings.analyze:
            if dest.parent.resolve() != dest.parent or dest.is_symlink():
                raise ValueError('输出路径包含链接或目录联接')
            if dest.exists() and not settings.overwrite:
                return dict(row, 状态='跳过', 备注='成品已存在，本次未复测')
        stream = audio.probe(source)
        before = audio.measure(source)
        method, gain = plan(source, before, settings, stream)
        mp3 = stream['codec_name'] == 'mp3'
        unchanged = settings.in_range(before.lufs)
        if str(stream.get('bit_rate')).isdigit():
            original = round(int(stream['bit_rate']) / 1000, 3)
            row.update(原码率_kbps=original, 输出码率_kbps=original)
        row.update(原响度_LUFS=before.lufs, 原真峰值_dBTP=before.peak, 原动态范围_LU=before.lra,
                   原时长_s=round(before.seconds, 6), 备注=before.warning,
                   处理方式=method, 增益_dB=round(gain, 3))
        notes = [before.warning] if before.warning else []
        if unchanged:
            notes.append('响度在允许范围内，不调整')
            if before.peak > settings.peak:
                notes.append('真峰值高于调整上限，按原样保留')
        if tag_note:
            notes.append(tag_note)
        repair = None
        if peak_candidate(stream, before, settings, gain):
            profile, env, margin = peak_control.prepare(source, before, stream, settings)
            row.update(peak_control.fields(profile, env))
            if env is not None:
                kbps = mp3_gain.output_params(320000, int(stream['sample_rate']))[0] if mp3 else None
                repair = (profile, env, margin, kbps)
            else:
                notes.append('未确认是短峰，保留整曲增益方案')
        elif settings.scan_peaks:
            profile = peak_control.scan(source, stream['channels'],
                                        settings.peak - (0 if unchanged else settings.target - before.lufs))
            row.update(peak_control.fields(profile))
        if settings.analyze:
            if repair:
                gain = settings.target - before.lufs
                row.update(处理方式=repair_method(env, mp3), 增益_dB=round(gain, 3), 输出码率_kbps=kbps)
            return dict(row, 状态='预估', 偏差_LU=round(before.lufs + gain - settings.target, 2),
                        备注='，'.join(notes))

        if unchanged and skip_unchanged:
            return dict(row, 状态='已一致', 输出响度_LUFS=before.lufs, 输出真峰值_dBTP=before.peak,
                        输出动态范围_LU=before.lra, 输出时长_s=round(before.seconds, 6),
                        偏差_LU=round(before.lufs - settings.target, 2), 备注='，'.join(notes))
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix='.normalize-') as folder:
            temp = Path(folder) / ('track' + dest.suffix.lower())
            repaired = None
            if repair:
                try:
                    repaired = peak_control.render(source, temp, stream, before, settings, *repair)
                except (ValueError, RuntimeError, OSError) as exc:
                    notes.append(f'压峰转码失败 {exc}')
                if repaired is None:
                    notes.append('局部压峰无法安全达标，回退至整曲增益方案')
            if unchanged:
                shutil.copyfile(source, temp)
                after = before
            elif repaired:
                after, env, gain = repaired
                method = repair_method(env, mp3)
                row.update(peak_control.fields(profile, env), 输出码率_kbps=kbps)
                notes.append(f'从原曲生成 {kbps} kbps 有损副本' if mp3 else '以 ALAC 保存')
            else:
                if '局部处理段数' in row:
                    row.update(peak_control.fields(profile))
                if stream['codec_name'] in ('aac', 'alac'):
                    method, gain, after = render_m4a(source, temp, stream, before, settings, method, gain, notes)
                else:
                    method, gain, after = render(source, temp, before, settings, method, gain, notes)
            if temp.suffix == '.m4a' and not unchanged:
                rate = audio.probe(temp).get('bit_rate')
                row['输出码率_kbps'] = round(int(rate) / 1000, 3) if rate else ''
            if metadata:
                tag_status = sync_tags(temp, target=metadata, preserve_file_time=False)
                notes.append('标签' + tag_status)
                if tag_status != '已一致':
                    # 标签操作后再验证最终成品，未转码时仍逐样本比较。
                    if repaired:
                        confirmed = audio.measure(temp, strict=True)
                    else:
                        confirmed = verify(source, temp, before, gain)
                    if (confirmed.lufs, confirmed.peak, confirmed.seconds) != (after.lufs, after.peak, after.seconds):
                        raise ValueError('标签更新后音频测量结果发生变化')
            shutil.copystat(source, temp)
            if os.name == 'nt':
                restore_and_check(temp, file_times(source))
            if dest.exists() and not settings.overwrite:
                raise FileExistsError('处理期间出现同名成品')
            os.replace(temp, dest)
        if method == '仅回放标签':
            status = '仅标签'
            notes.append('音频未改动，需播放器支持 ReplayGain，响度列为文件实测值')
        elif unchanged or settings.accepts(after.lufs, after.peak):
            status = '成功'
        else:
            status = '保留动态'
            notes.append('受真峰值、码率或增益档位限制，未强行达到目标')
        row.update(状态=status, 处理方式=method, 增益_dB=round(gain, 3),
                   输出响度_LUFS=after.lufs, 输出真峰值_dBTP=after.peak, 备注='，'.join(notes),
                   输出动态范围_LU=after.lra, 输出时长_s=round(after.seconds, 6),
                   波形差值峰值_dBFS='' if after.residual_db is None else round(after.residual_db, 2),
                   偏差_LU=round(after.lufs-settings.target, 2))
    except Exception as exc:
        row.update(状态='失败', 备注=f'{type(exc).__name__} {exc}')
    return row


def plan_destinations(files, organize):
    """先确定整批文件名，避免并发改名互相覆盖。"""
    plans = {}
    for path in files:
        if path.suffix.lower() not in audio.LIBRARY_FORMATS:
            continue
        if not organize:
            plans[path] = path, None, ''
            continue
        try:
            metadata = from_filename(path)
            plans[path] = normalized_path(path, metadata), metadata, ''
        except InvalidName:
            plans[path] = path, None, '文件名无法解析，保留原有标签'
    used = Counter(dest for dest, _, _ in plans.values())
    for path, (dest, _, _) in plans.items():
        if used[dest] > 1:
            plans[path] = None, None, f'整理后文件名冲突 {dest}'
    return plans


def batch_normalize_music(input_folder, output_folder, threshold_lu=0.8, peak_limit_db=-1.5,
                          processes=4, skip_subfolders=False, mode='process',
                          analysis_report_file=None, *, target_lufs=-16.0, overwrite=False,
                          peak_repair=True, scan_peaks=False, organize=False, report_dir=None):
    if mode not in ('analyze', 'process') or processes < 1:
        raise ValueError('mode 必须是 analyze 或 process，且并发数为正整数')
    settings = Settings(target_lufs, peak_limit_db, threshold_lu, mode == 'analyze',
                        overwrite, peak_repair, scan_peaks, organize)
    for program in ('ffmpeg', 'ffprobe'):
        if not shutil.which(program):
            raise ValueError(f'找不到 {program}，请将 FFmpeg 和 FFprobe 放到 .build/bin 或加入 PATH')
    folder = Path(input_folder).resolve()
    output = Path(os.path.abspath(output_folder))
    if not folder.is_dir():
        raise ValueError(f'输入目录不存在 {folder}')
    if output.resolve() != output or folder.is_relative_to(output):
        raise ValueError('输出目录不能是链接、输入目录本身或它的上级目录')
    files = list(walk_music(folder, audio.FORMATS, recursive=not skip_subfolders, exclude=output))
    if not files:
        raise ValueError(f'请将音乐放入 {folder}，支持 MP3、FLAC、WAV、AAC 和 M4A')
    relative_paths = [p.relative_to(folder) for p in files]
    destinations = plan_destinations(relative_paths, settings.organize)

    if settings.analyze and analysis_report_file:
        report = Path(analysis_report_file).absolute()
        if report.suffix.lower() != '.csv':
            raise ValueError('分析报告须使用 .csv 扩展名')
    else:
        report = Path(report_dir or output) / f'{mode}_{batch_id()}.csv'
    report.parent.mkdir(parents=True, exist_ok=True)
    label = '预览' if settings.analyze else '处理'
    print(f'{label} {len(files)} 首，目标 {settings.target:g} LUFS，峰值上限 {settings.peak:g} dBTP')
    rows = []
    with report.open('x', newline='', encoding='utf-8-sig') as log:
        writer = csv.DictWriter(log, fieldnames=COLUMNS)
        writer.writeheader()
        with ThreadPoolExecutor(max_workers=min(len(files), processes)) as pool:
            jobs = [pool.submit(process_track, folder / rel, rel, output, settings,
                                destination=destinations.get(rel)) for rel in relative_paths]
            for job in as_completed(jobs):
                row = job.result()
                rows.append(row)
                writer.writerow(row)
                log.flush()
                details = row.get('处理方式', '')
                if '输出响度_LUFS' in row:
                    details += f" {row['原响度_LUFS']} → {row['输出响度_LUFS']} LUFS"
                print(f"[{len(rows)}/{len(files)}] {row['状态']} {row['文件']}  {details}  {row['备注']}", flush=True)
    counts = Counter(row['状态'] for row in rows)
    print('，'.join(f'{k} {v} 首' for k, v in counts.items()))
    if not settings.analyze:
        print(f'成品目录 {output}')
    print(f'报告 {report}')
    if settings.organize and not settings.analyze:
        warn_missing_covers(output, (output / row['输出文件'] for row in rows
                                    if row['状态'] in ('成功', '保留动态')))
    return rows
