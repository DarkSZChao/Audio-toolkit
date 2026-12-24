# Audio Toolkit

English · [简体中文](README.zh-CN.md)

A Windows toolkit for preparing MP3 and M4A music for playback and iTunes. The menus are in Chinese.

## pre-request

- Install 64-bit Python 3.12 or later with Tcl/Tk.
- Put `ffmpeg.exe`, `ffprobe.exe` and `ffplay.exe` in `.build/bin/` or on your PATH. Use a build with `libmp3lame`.
- Install iTunes for Windows if you use option 6.

## Quick start

Put tracks in `music/`, double-click **Audio Toolkit.cmd** and choose a number. The first launch sets up a local Python environment and downloads mp3rgain for AAC. Start with **1** if you're unsure of a file's format.

| Key | Action |
| --- | --- |
| 1 | Check formats, fix extensions and extract audio from MP4 videos. |
| 2 | Organize filenames and tags, standardize genres and flag missing artwork. |
| 3 | Add artwork from a local image, the clipboard, YouTube or Bilibili. |
| 4 | Match track loudness to −16 LUFS. Tracks within ±0.8 LU are left alone. |
| 5 | Preview and trim audio using the waveform or timestamps. |
| 6 | Choose a folder, review changes and update iTunes. Playlist sync is optional. |
| 0 | Exit. |

**Options 1–5 edit files in place.** Originals go to `.build/backups/`. Move finished tracks to their permanent folder before importing them into iTunes.

## Project layout

```text
Audio-toolkit/
├── Audio Toolkit.cmd   Windows launcher
├── audio_toolkit/      Menu, audio tools and iTunes integration
├── docs/               English and Chinese guides
├── music/              Working folder
├── tests/              Automated tests
└── .build/             Local tools, environment, backups and reports
```
