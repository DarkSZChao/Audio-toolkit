"""裁剪窗口。波形端点修改保留范围，播放条只修改试听位置。"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from queue import Empty, Queue
import time
from subprocess import TimeoutExpired
import tkinter as tk
from tkinter import messagebox, ttk

from . import jobs, media, m4a
from .clip.segment import Segment, parse_time, preview, timestamp, waveform
from .clip.timeline import Timeline, SeekBar
from .ui import ACCENT, MUTED, INK, PAPER, BG, FONT, label, button, panel
from .paths import MUSIC, walk_music
from .filetimes import stamp


class Studio:
    def __init__(self, root, source):
        self.root = root
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.events = Queue()
        self.files, self.ranges, self.results = [], {}, {}
        self.folder = MUSIC
        self.source = Path(source).resolve()
        self.snapshots = {}
        self.selection_only = self.resume = False
        self.active = self.player = self.report = None
        self.loading = None
        self.serial = 0
        self.busy = False
        self.closed = False
        self.status = tk.StringVar(root, '请选择音乐')
        self.root.title('Audio Toolkit  ·  音频裁剪')
        self.root.configure(bg=BG)
        self.root.geometry('1120x710')
        self.root.minsize(950, 650)
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.layout()
        self.poll_id = self.root.after(60, self.poll)
        self.open_source(source)

    def layout(self):
        style = ttk.Style(self.root)
        style.theme_use('clam')
        style.configure('Treeview', font=(FONT, -14), rowheight=34, borderwidth=0,
                        background=PAPER, foreground=INK, fieldbackground=PAPER)
        style.map('Treeview', background=[('selected', '#d8f5ef')],
                  foreground=[('selected', '#115e59')])
        style.configure('TProgressbar', background=ACCENT, troughcolor='#dce5ee',
                        borderwidth=0, thickness=6, lightcolor=ACCENT, darkcolor=ACCENT)
        top = panel(self.root, INK, padx=24, pady=15)
        top.pack(fill='x')
        label(top, 'Audio Toolkit', 23, PAPER, True).pack(side='left')
        label(top, '  /  音频裁剪', 15, '#bbcadb').pack(side='left')
        button(top, '返回菜单', self.close).pack(side='right')
        label(top, '保存时替换源文件，自动备份原件    ', 13, '#bbcadb').pack(side='right')

        foot = panel(self.root, padx=22, pady=13)
        foot.pack(fill='x', side='bottom')
        self.all_btn = button(foot, '保存全部选区', lambda: self.start(True))
        self.all_btn.pack(side='right')
        self.one_btn = button(foot, '保存当前裁剪', lambda: self.start(False), True)
        self.one_btn.pack(side='right', padx=10)
        self.report_btn = button(foot, '查看报告', self.show_report)
        self.report_btn.pack(side='right')
        self.report_btn.configure(state='disabled')
        label(foot, textvariable=self.status, size=13, wraplength=520).pack(fill='x')
        self.bar = ttk.Progressbar(foot)
        self.bar.pack(fill='x', pady=(5, 0), padx=(0, 22))

        body = panel(self.root, BG)
        body.pack(fill='both', expand=True, padx=18, pady=16)
        left = panel(body, width=315, padx=14, pady=14)
        left.pack(side='left', fill='y')
        left.pack_propagate(False)
        self.count = label(left, '待处理', 17, INK, True)
        self.count.pack(fill='x')
        self.location = label(left, size=12, color=MUTED, wraplength=285, justify='left')
        self.location.pack(fill='x', pady=(2, 12))
        button(left, '刷新文件列表', self.refresh).pack(side='bottom', fill='x', pady=(10, 0))
        scroll = ttk.Scrollbar(left)
        scroll.pack(side='right', fill='y')
        self.tree = ttk.Treeview(left, columns=('file', 'state'), show='', selectmode='browse',
                                 yscrollcommand=scroll.set)
        self.tree.column('file', width=194, stretch=True)
        self.tree.column('state', width=70, stretch=False, anchor='center')
        self.tree.pack(fill='both', expand=True)
        scroll.configure(command=self.tree.yview)
        self.tree.bind('<<TreeviewSelect>>', self.choose)
        self.tree.tag_configure('失败', foreground='#be123c')
        self.tree.tag_configure('成功', foreground=ACCENT)

        right = panel(body, BG)
        right.pack(side='left', fill='both', expand=True, padx=(15, 0))
        editor = panel(right, padx=19, pady=14)
        editor.pack(fill='both', expand=True)
        self.title = label(editor, '等待选择歌曲', 16, INK, True)
        self.title.pack(fill='x')
        self.info = label(editor, '拖动波形两端选择要保留的部分，也可以直接输入时间。', 13, MUTED)
        self.info.pack(fill='x', pady=(2, 9))
        self.wave = Timeline(editor, self.dragged)
        self.wave.pack(fill='both', expand=True)
        seekrow = panel(editor)
        seekrow.pack(fill='x', pady=(9, 0))
        self.current = label(seekrow, '00:00.000', 14, '#c2410c', True)
        self.current.pack(side='left')
        self.total = label(seekrow, '00:00.000', 14, MUTED)
        self.total.pack(side='right')
        self.seekbar = SeekBar(seekrow, self.seek)
        self.seekbar.pack(fill='x', expand=True, padx=10)
        controls = panel(editor)
        controls.pack(fill='x', pady=(5, 10))
        self.play_btn = button(controls, '播放', self.toggle, True)
        self.play_btn.pack(side='left')
        button(controls, '试听选区', lambda: self.play(True)).pack(side='left', padx=8)
        label(controls, '空格 播放 / 暂停', 12, MUTED).pack(side='left', padx=5)
        button(controls, '恢复全曲', self.reset).pack(side='right')
        self.root.bind('<space>', self.shortcut)
        fields = panel(editor)
        fields.pack(fill='x', pady=(12, 10))
        self.entries = []
        for text in ('起点', '终点'):
            label(fields, text, 14, INK, True).pack(side='left')
            ent = tk.Entry(fields, width=12, font=('Consolas', -17), fg=INK,
                           highlightthickness=1, highlightbackground='#cbd5e1',
                           highlightcolor=ACCENT, relief='flat', justify='center')
            ent.pack(side='left', padx=(6, 14), ipady=5)
            ent.bind('<Return>', self.enter_time)
            ent.bind('<KP_Enter>', self.enter_time)
            ent.bind('<FocusOut>', self.blur_time)
            ent.bind('<Up>', lambda ev: self.nudge(ev, 100))
            ent.bind('<Down>', lambda ev: self.nudge(ev, -100))
            self.entries.append(ent)
        self.length = label(fields, '', 14, ACCENT, True)
        self.length.pack(side='right')
        self.note = label(editor, '时间格式  01:23.500 或 83.5 秒。↑ ↓ 微调 0.1 秒。', 12, MUTED)
        self.note.pack(fill='x', pady=(12, 0))

    def show_report(self):
        if self.report and self.report.is_file():
            os.startfile(self.report)

    def refresh(self):
        if not self.busy:
            self.open_source(self.source, refresh=True)

    def open_source(self, source, refresh=False):
        if self.busy:
            return
        if self.source == MUSIC:
            MUSIC.mkdir(exist_ok=True)
        source = Path(source).resolve()
        folder = source.parent if source.is_file() else source
        try:
            files = ([source] if source.is_file() and source.suffix.lower() in media.LIBRARY_FORMATS else
                     list(walk_music(folder, media.LIBRARY_FORMATS)) if source.is_dir() else [])
        except (OSError, ValueError) as exc:
            messagebox.showerror('无法读取目录', str(exc))
            return
        self.stop()
        self.serial += 1
        self.active = None
        self.folder, self.files = folder, files
        self.ranges = {p: self.ranges[p] for p in files if refresh and p in self.ranges}
        self.results = {}
        self.snapshots = {p: v for p, v in self.snapshots.items() if p in self.ranges}
        self.count.configure(text=f'音乐列表   {len(files)}')
        self.location.configure(text=str(folder) if len(str(folder)) < 75 else '…'+str(folder)[-70:])
        self.tree.delete(*self.tree.get_children())
        for i, path in enumerate(files):
            self.tree.insert('', 'end', iid=str(i), values=(path.name, '已选区' if path in self.ranges else ''))
        self.wave.clear('放入 MP3 或 M4A 后点击“刷新文件列表”')
        self.title.configure(text='等待选择歌曲')
        self.set_fields(None)
        self.status.set('请把 MP3 或 M4A 放入 music，其他格式请先执行菜单第 1 项。')
        self.reset_player()
        if files:
            self.tree.selection_set('0')

    def submit(self, kind, fn, *args, **kwargs):
        future = self.pool.submit(fn, *args, **kwargs)
        future.add_done_callback(lambda f: self.events.put((kind, f)))

    def choose(self, event=None):
        items = self.tree.selection()
        if not items:
            return
        path = self.files[int(items[0])]
        if path == self.active:
            return
        self.stop()
        self.active = path
        self.active_codec = None
        self.serial += 1
        if self.loading:
            self.loading.cancel()
        self.title.configure(text=path.name)
        self.info.configure(text='拖动两端保留中间部分，输入时间后按 Enter。')
        self.wave.clear('读取波形中…')
        self.reset_player()
        self.set_fields(None)
        if not self.busy:
            self.status.set(self.results.get(path, str(path.relative_to(self.folder))))
        token = self.serial
        def load():
            original = stamp(path)
            stream = media.probe(path)
            codec = stream['codec_name']
            duration, peaks = waveform(path, stream)
            kbps = m4a.aac_kbps(stream) if codec == 'aac' else None
            if stamp(path) != original:
                raise ValueError('文件在读取时已变动，请刷新列表')
            return original, duration, peaks, codec, kbps
        self.loading = self.pool.submit(load)
        self.loading.add_done_callback(lambda f: self.events.put((token, f)))

    def set_fields(self, segment):
        for i, ent in enumerate(self.entries):
            ent.configure(state='normal')
            ent.delete(0, 'end')
            if segment:
                ent.insert(0, timestamp(segment.start if i == 0 else segment.end))
            else:
                ent.configure(state='disabled')
        self.length.configure(text='时长  ' + timestamp(segment.length) if segment else '')
        self.describe(segment)

    def describe(self, segment):
        text = '时间格式  01:23.500 或 83.5 秒。↑ ↓ 微调 0.1 秒。'
        if segment and self.active in self.ranges:
            if self.active_codec == 'mp3' and not segment.start:
                text = '优先尝试无损截尾。无法精确验证时会从原曲转码。'
            elif self.active_codec == 'mp3':
                text = '精确裁剪将重新编码 MP3，优先使用 320 kbps。'
            elif self.active_codec == 'aac':
                text = f'优先无损复制。无法精确切帧时，使用 {self.active_kbps} kbps AAC 重新编码。'
            else:
                text = '保留原无损格式。'
        self.note.configure(text=text, fg=MUTED)

    def read_fields(self):
        a, b = (parse_time(ent.get()) for ent in self.entries)
        return Segment(a, b).validate(self.wave.duration)

    def edit(self, segment, format_time=True):
        self.stop()
        self.selection_only = False
        self.wave.segment = segment
        self.wave.draw()
        if segment == Segment(0, self.wave.duration):
            self.ranges.pop(self.active, None)
            state = ''
        else:
            self.ranges[self.active] = segment
            state = '已选区'
        self.tree.set(str(self.files.index(self.active)), 'state', state)
        self.results.pop(self.active, None)
        if format_time:
            self.set_fields(segment)
        else:
            self.length.configure(text='时长  ' + timestamp(segment.length))
            self.describe(segment)

    def dragged(self, segment):
        if not self.busy:
            self.edit(segment)

    def enter_time(self, event=None):
        if self.wave.duration and not self.busy:
            try:
                self.edit(self.read_fields())
            except ValueError as exc:
                self.note.configure(text=str(exc), fg='#be123c')

    def blur_time(self, event):
        if self.wave.duration and not self.busy:
            try:
                segment = self.read_fields()
                if segment != self.wave.segment:
                    self.edit(segment, False)
            except ValueError as exc:
                self.note.configure(text=str(exc), fg='#be123c')

    def nudge(self, event, delta):
        if not self.wave.duration or self.busy:
            return
        try:
            a, b = (parse_time(ent.get()) for ent in self.entries)
            if event.widget == self.entries[0]:
                a = max(0, min(b-1, a+delta))
            else:
                b = max(a+1, min(self.wave.duration, b+delta))
            self.edit(Segment(a, b).validate(self.wave.duration))
        except ValueError as exc:
            self.note.configure(text=str(exc), fg='#be123c')
        return 'break'

    def reset(self):
        if self.wave.duration and not self.busy:
            self.edit(Segment(0, self.wave.duration))

    def commit_fields(self):
        if self.wave.duration:
            segment = self.read_fields()
            if segment != self.wave.segment:
                self.edit(segment)

    def reset_player(self):
        self.resume = self.selection_only = self.seekbar.dragging = False
        self.total.configure(text=timestamp(self.wave.duration))
        self.locate(0)

    def locate(self, position):
        self.seekbar.set(position, self.wave.duration)
        self.current.configure(text=timestamp(self.seekbar.position))
        self.wave.cursor_at(self.seekbar.position if self.wave.duration else None)

    def seek(self, phase, ms):
        if self.busy or not self.wave.duration:
            return
        if phase == 'begin':
            self.resume = self.player is not None
            self.stop()
        self.locate(ms)
        seg = self.wave.segment
        if not seg.start <= ms < seg.end:
            self.selection_only = False
        if phase == 'end' and self.resume:
            self.resume = False
            if ms < self.wave.duration:
                self.play()

    def shortcut(self, event):
        if not isinstance(event.widget, (tk.Entry, tk.Button)):
            self.toggle()
            return 'break'

    def toggle(self):
        if self.player:
            self.stop()
        else:
            self.play()

    def play(self, selection=False):
        if not self.wave.duration or self.busy:
            return
        try:
            self.commit_fields()
            self.stop()
            if selection:
                self.selection_only = True
                self.locate(self.wave.segment.start)
            self.limit = self.wave.segment.end if self.selection_only else self.wave.duration
            if self.seekbar.position >= self.limit:
                self.locate(self.wave.segment.start if self.selection_only else 0)
            self.offset = self.seekbar.position
            self.player = preview(self.active, Segment(self.offset, self.limit))
            self.started = time.monotonic()
            self.play_btn.configure(text='暂停')
        except (OSError, ValueError) as exc:
            messagebox.showerror('无法试听', str(exc))

    def stop(self):
        if self.player and self.player.poll() is None:
            self.player.terminate()
            try:
                self.player.wait(timeout=1)
            except TimeoutExpired:
                self.player.kill()
                self.player.wait()
        self.player = None
        self.play_btn.configure(text='播放')

    def playback_tick(self):
        if not self.player:
            return
        rc = self.player.poll()
        if rc is None:
            ms = self.offset + int((time.monotonic()-self.started)*1000)
            self.locate(min(ms, self.limit))
        else:
            self.stop()
            if rc:
                self.status.set('试听失败，请检查 FFplay 和音频设备')
            else:
                self.locate(self.limit)
                self.selection_only = False

    def start(self, all_files):
        if not self.active or self.busy:
            self.status.set('请先选择音乐')
            return
        try:
            self.commit_fields()
        except ValueError as exc:
            messagebox.showerror('时间无效', str(exc))
            return
        files = self.files if all_files else [self.active]
        files = [f for f in files if f in self.ranges]
        if not files:
            self.status.set('请先拖动波形两端或输入要保留的时间。')
            return
        if not self.folder.is_relative_to(MUSIC) and not messagebox.askyesno(
                '裁剪外部音乐', f'将备份并替换 {self.folder} 下的 {len(files)} 首歌曲，是否继续？'):
            return
        self.stop()
        self.busy = True
        self.one_btn.configure(state='disabled')
        self.all_btn.configure(state='disabled')
        self.report_btn.configure(state='disabled')
        self.bar.configure(value=0, maximum=len(files))
        self.status.set(f'开始处理 {len(files)} 首…')
        self.submit('done', jobs.run, self.folder, files, None, jobs.Options(False, False, True),
                    self.ranges.copy(), lambda n, row: self.events.put(('progress', (n, row))),
                    snapshots=self.snapshots.copy())

    def finish(self, future):
        self.busy = False
        self.one_btn.configure(state='normal')
        self.all_btn.configure(state='normal')
        if future.exception():
            self.status.set('任务未完成')
            messagebox.showerror('任务未完成', str(future.exception()))
            return
        rows, self.report = future.result()
        self.report_btn.configure(state='normal')
        # 裁剪已经替换文件。清空旧选区，重新读取波形，避免重复截取。
        selected = self.active
        active_changed = False
        for row in rows:
            if row['状态'] not in ('成功', '已一致'):
                continue
            old = self.folder / row['文件']
            new = self.folder / row['输出文件']
            self.ranges.pop(old, None)
            self.snapshots.pop(old, None)
            index = self.files.index(old)
            self.files[index] = new
            self.tree.set(str(index), 'file', new.stem)
            if old == self.source:
                self.source = new
            if old == selected:
                active_changed = True
        if active_changed:
            self.active = None
            self.choose()
        counts = Counter(r['状态'] for r in rows)
        text = '   '.join(f'{k} {n} 首' for k, n in counts.items())
        if len(rows) == 1:
            text += '   ' + rows[0].get('处理方式', '') + '   ' + rows[0].get('备注', '')[:55]
        elif counts['跳过']:
            text += '   点击歌曲查看跳过原因'
        self.status.set(text)
        if counts['失败']:
            first = next(r for r in rows if r['状态'] == '失败')
            messagebox.showwarning('部分文件未处理', first['文件'] + '\n' + first['备注'][:400])

    def poll(self):
        if self.closed:
            return
        self.playback_tick()
        while True:
            try:
                kind, value = self.events.get_nowait()
            except Empty:
                break
            if kind == 'progress':
                n, row = value
                path = self.folder / row['文件']
                self.results[path] = f"{row['状态']}  {row.get('处理方式', '')}  {row.get('备注', '')}"
                self.tree.item(str(self.files.index(path)), values=(path.stem, row['状态']), tags=(row['状态'],))
                self.status.set(f"{n}/{int(self.bar['maximum'])}   {row['状态']}   {path.name}")
                self.bar['value'] = n
            elif kind == 'done':
                self.finish(value)
            elif kind == self.serial and not value.cancelled():
                if value.exception():
                    self.wave.clear(str(value.exception())[:180])
                else:
                    original, duration, peaks, self.active_codec, self.active_kbps = value.result()
                    if self.snapshots.get(self.active, original) != original:
                        self.ranges.pop(self.active, None)
                        self.tree.set(str(self.files.index(self.active)), 'state', '')
                        self.status.set('文件已变化，旧选区已清除。')
                    self.snapshots[self.active] = original
                    seg = self.ranges.get(self.active, Segment(0, duration))
                    if seg.end > duration:
                        self.ranges.pop(self.active, None)
                        seg = Segment(0, duration)
                    self.wave.load(duration, peaks, seg)
                    self.reset_player()
                    self.set_fields(seg)
                    self.info.configure(text=f'全长 {timestamp(duration)}    拖动两端保留中间部分，输入时间后按 Enter。')
        self.poll_id = self.root.after(60, self.poll)

    def close(self):
        if self.busy:
            self.status.set('请等当前处理完成再关闭。')
            return
        if self.ranges and not messagebox.askyesno('返回菜单', '还有未保存的选区，放弃并返回菜单吗？'):
            return
        self.closed = True
        self.root.after_cancel(self.poll_id)
        self.stop()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


def launch(source):
    root = tk.Tk()
    Studio(root, source)
    root.mainloop()
    return 0
