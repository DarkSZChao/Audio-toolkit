"""双端波形滑块。所有输入、绘制和回调都使用整数毫秒。"""
import tkinter as tk

import numpy as np

from ..ui import ACCENT, MUTED
from .segment import Segment, timestamp


class Timeline(tk.Canvas):
    def __init__(self, master, changed):
        super().__init__(master, height=184, width=480, bg='#f3f6fa',
                         highlightthickness=0, cursor='hand2')
        self.changed = changed
        self.active = None
        self.duration = 0
        self.segment = None
        self.peaks = None
        self.playhead = None
        self.message = '请选择一首音乐'
        self.bind('<Configure>', self.draw)
        self.bind('<Button-1>', self.press)
        self.bind('<B1-Motion>', self.drag)
        self.bind('<ButtonRelease-1>', self.release)

    def clear(self, message):
        self.message = message
        self.duration = 0
        self.peaks = self.segment = self.active = None
        self.draw()

    def load(self, duration, peaks, segment):
        self.duration = duration
        self.peaks = peaks
        self.segment = segment
        self.draw()

    @property
    def span(self):
        return max(1, self.winfo_width() - 38)

    def x_at(self, ms):
        return 19 + ms * self.span / self.duration

    def press(self, event):
        if not self.duration:
            return
        a, b = self.segment.start, self.segment.end
        self.active = 'start' if event.x < self.x_at((a + b) / 2) else 'end'
        if abs(event.x - self.x_at(a if self.active == 'start' else b)) > 9:
            self.drag(event)

    def release(self, event):
        self.active = None

    def drag(self, event):
        if not self.active or not self.duration:
            return
        value = round((event.x - 19) / self.span * self.duration)
        value = min(self.duration, max(0, value))
        a, b = self.segment.start, self.segment.end
        if self.active == 'start':
            a = min(b - 1, value)
        else:
            b = max(a + 1, value)
        self.changed(Segment(a, b))

    def cursor_at(self, ms):
        self.playhead = ms
        self.delete('cursor')
        if self.duration and ms is not None:
            x = self.x_at(ms)
            self.create_line(x, 12, x, self.winfo_height() - 35,
                             width=2, fill='#ea580c', tags='cursor')

    def draw(self, event=None):
        self.delete('all')
        w, h = self.winfo_width(), self.winfo_height()
        if not self.duration:
            self.create_text(w/2, h/2, text=self.message, width=max(20, w-40),
                             fill=MUTED, font=('Microsoft YaHei UI', -14))
            return
        a, b = self.x_at(self.segment.start), self.x_at(self.segment.end)
        bottom = h - 35
        mid = (bottom + 12) / 2
        self.create_rectangle(a, 12, b, bottom, fill='#d8f5ef', outline='')
        count = max(1, min(len(self.peaks), self.span // 3))
        starts = np.arange(count) * len(self.peaks) // count
        for i, val in enumerate(np.maximum.reduceat(self.peaks, starts)):
            x = 19 + (i + 0.5) * self.span / count
            height = max(1, val * (mid-17))
            self.create_line(x, mid-height, x, mid+height, width=2,
                             fill=ACCENT if a <= x <= b else '#b8c5d4')
        for x in (a, b):
            self.create_line(x, 8, x, bottom + 4, fill=ACCENT, width=2)
            self.create_rectangle(x-6, mid-15, x+6, mid+15, fill=ACCENT, outline='')
            self.create_line(x, mid-7, x, mid+7, fill='white', width=2)
        divisions = max(2, self.span // 110)
        for i in range(divisions + 1):
            ms = round(i*self.duration/divisions)
            self.create_text(self.x_at(ms), h-16, text=timestamp(ms).split('.')[0],
                             anchor='w' if not i else 'e' if i == divisions else 'center',
                             fill=MUTED, font=('Consolas', -13))
        self.cursor_at(self.playhead)


class SeekBar(tk.Canvas):
    """独立播放进度条。拖动时仅更新光标，松开后再重启试听。"""

    def __init__(self, parent, seek):
        super().__init__(parent, height=34, width=200, bg='white',
                         highlightthickness=0, cursor='hand2', takefocus=True)
        self.seek = seek
        self.duration = self.position = 0
        self.dragging = False
        self.bind('<Configure>', self.draw)
        self.bind('<Button-1>', self.press)
        self.bind('<B1-Motion>', self.move)
        self.bind('<ButtonRelease-1>', self.release)
        self.bind('<Left>', lambda e: self.step(-1000))
        self.bind('<Right>', lambda e: self.step(1000))

    def set(self, position, duration):
        self.duration = duration
        self.position = min(duration, max(0, position))
        self.draw()

    def draw(self, event=None):
        self.delete('all')
        end = max(11, self.winfo_width()-10)
        pos = 10 + (end-10) * self.position / max(1, self.duration)
        self.create_line(10, 17, end, 17, width=5, fill='#dbe4ee', capstyle='round')
        if self.duration:
            self.create_line(10, 17, pos, 17, width=5, fill='#ea580c', capstyle='round')
            self.create_oval(pos-7, 10, pos+7, 24, fill='#ea580c', outline='')

    def time_at(self, event):
        fraction = (event.x-10) / max(1, self.winfo_width()-20)
        return max(0, min(self.duration, round(fraction*self.duration)))

    def press(self, event):
        if self.duration:
            self.focus_set()
            self.dragging = True
            self.seek('begin', self.time_at(event))

    def move(self, event):
        if self.dragging:
            self.seek('move', self.time_at(event))

    def release(self, event):
        if self.dragging:
            self.dragging = False
            self.seek('end', self.time_at(event))

    def step(self, delta):
        if self.duration:
            pos = min(self.duration, max(0, self.position+delta))
            self.seek('begin', pos)
            self.seek('end', pos)
        return 'break'
