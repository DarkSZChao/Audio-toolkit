"""直接修改 MPEG-1/2/2.5 Layer III 的 global_gain，保持压缩数据和帧边界。"""
import math
from pathlib import Path

from ..media import packets

STEP_DB = 20 * math.log10(2) / 4
BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
LOW_BITRATES = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
RATES = (44100, 48000, 32000, 0)


def output_params(bps, sample_rate, *, round_up=False):
    rates = [r // divisor for r in RATES if r for divisor in (1, 2, 4)]
    rate = min(rates, key=lambda r: abs(r - sample_rate))
    if round_up:
        rate = min((r for r in rates if r >= sample_rate), default=max(rates))
    choices = BITRATES if rate >= 32000 else LOW_BITRATES
    # libmp3lame 在 MPEG-2.5 采样率下最高支持 64 kbps。距离相同时取较高档。
    available = [kb for kb in choices if kb and (rate >= 16000 or kb <= 64)]
    if round_up:
        return min((kb for kb in available if kb * 1000 >= bps), default=max(available)), rate
    kbps = min(available, key=lambda kb: (abs(kb * 1000 - bps), -kb))
    return kbps, rate


def crc16(data):
    """Layer III 保护位覆盖帧头后两字节及 side information。"""
    crc = 0xffff
    for value in data:
        crc ^= value << 8
        for _ in range(8):
            crc = ((crc << 1) ^ (0x8005 if crc & 0x8000 else 0)) & 0xffff
    return crc.to_bytes(2)


def adjust_frame(data: bytearray, start: int, size: int, steps: int, *, kept=None) -> bool:
    if start < 0 or size < 4 or start + size > len(data):
        return False
    first, flags, header, mode = data[start:start+4]
    version = (flags >> 3) & 3
    if first != 255 or flags & 0xe6 != 0xe2 or version == 1:
        return False
    mpeg1 = version == 3
    rate = RATES[(header >> 2) & 3] // {3: 1, 2: 2, 0: 4}[version]
    kbps = (BITRATES if mpeg1 else LOW_BITRATES)[header >> 4]
    factor = 144000 if mpeg1 else 72000
    if not rate or not kbps:
        return False
    expected = factor * kbps // rate + ((header >> 1) & 1)
    # 部分文件在最后一帧中途结束。只要 side_info 完整，保留原有尾部，不补帧。
    if size != expected and not (size < expected and start + size == len(data)):
        return False

    channels = 1 if mode >> 6 == 3 else 2
    protected = not flags & 1
    pos = start + (6 if protected else 4)
    length = (17 if channels == 1 else 32) if mpeg1 else (9 if channels == 1 else 17)
    if pos + length > start + size:
        return False
    if protected and data[start+4:pos] != crc16(data[start+2:start+4] + data[pos:pos+length]):
        return False
    side = int.from_bytes(data[pos:pos+length])
    # 每组以 part2_3_length(12)、big_values(9)、global_gain(8) 开始。
    width = 59 if mpeg1 else 63
    groups = channels * (2 if mpeg1 else 1)
    for bits in range(groups * width, 0, -width):
        if not (side >> (bits - 12)) & 4095:
            continue
        shift = bits - 29
        gain = (side >> shift) & 255
        # 前导、尾部的近静音粒组可能已在下界。保留这些字段，不截断也不回绕。
        # 成品还须通过整曲逐样本差值检查。其他越界一律失败。
        if not gain:
            continue
        if gain + steps <= 0 and gain < 16:
            if kept is not None:
                kept.append(start)
            continue
        if not 0 <= gain + steps <= 255:
            return False
        side += steps << shift
    data[pos:pos+length] = side.to_bytes(length)
    if protected:
        data[start+4:pos] = crc16(data[start+2:start+4] + data[pos:pos+length])
    return True


def write_adjusted(source: Path, output: Path, steps: int, *, allow_junk=False, kept=None) -> bool:
    """仅处理 FFprobe 定位的音频包，保留 ID3、Xing 和源文件中无法解码的杂字节。"""
    try:
        frames_info = list(packets(source))
    except (ValueError, RuntimeError):
        return False
    data = bytearray(source.read_bytes())
    end = None
    frames = 0
    for pos, size in frames_info:
        if (end is not None and pos != end) or size <= 0 or pos + size > len(data):
            return False
        end = pos + size
        if allow_junk and (size < 4 or data[pos] != 255 or data[pos+1] & 0xe0 != 0xe0):
            continue
        if not adjust_frame(data, pos, size, steps, kept=kept):
            return False
        frames += 1
    if not frames:
        return False
    output.write_bytes(data)
    return True
