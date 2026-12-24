# Audio Toolkit

[English](README.md) · 简体中文

一款 Windows 音乐整理工具，支持 MP3 和 M4A，可用于整理本地曲库并导入 iTunes。

## pre-request

- 安装 64 位 Python 3.12 或更高版本，保留 Tcl/Tk。
- 将 `ffmpeg.exe`、`ffprobe.exe` 和 `ffplay.exe` 放入 `.build/bin/` 或加入 PATH。FFmpeg 需包含 `libmp3lame`。
- 使用第 6 项时需安装 Windows 版 iTunes。

## 快速开始

把歌曲放进 `music/`，双击 **Audio Toolkit.cmd**，输入菜单编号并回车。首次启动会自动创建项目虚拟环境、安装依赖并下载用于 AAC 的 mp3rgain。不确定文件格式时，先选 **1**。

| 编号 | 功能 |
| --- | --- |
| 1 | 检测格式、修复扩展名，从 MP4 视频提取音频。 |
| 2 | 整理文件名和标签，规范音乐类型，提示缺少封面的歌曲。 |
| 3 | 从本地图片、剪贴板、YouTube 或 B 站链接添加封面。 |
| 4 | 将整曲响度调整到 −16 LUFS，误差在 ±0.8 LU 以内时跳过。 |
| 5 | 试听音频，拖动波形或输入时间戳裁剪。 |
| 6 | 选择文件夹，预览并确认增量导入或刷新 iTunes，可选同步播放列表。 |
| 0 | 退出。 |

**第 1–5 项会原地保存。** 原件备份到 `.build/backups/`。导入 iTunes 前，请先把歌曲放到长期保存的目录。

## 项目结构

```text
Audio-toolkit/
├── Audio Toolkit.cmd   双击启动
├── audio_toolkit/      菜单、音频工具和 iTunes 功能
├── docs/               中英文说明
├── music/              音乐工作目录
├── tests/              自动化测试
└── .build/             本地工具、虚拟环境、备份和报告
```
