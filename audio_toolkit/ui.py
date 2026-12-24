"""桌面窗口共享的颜色、字体和控件。"""
import tkinter as tk

ACCENT = "#0f766e"
MUTED = "#64748b"
INK, PAPER, BG = '#17263d', '#ffffff', '#eef2f7'
FONT = 'Microsoft YaHei UI'


def label(parent, text='', size=14, color=INK, bold=False, **kw):
    return tk.Label(parent, text=text, bg=parent.cget('bg'), fg=color,
                    font=(FONT, -size, 'bold' if bold else 'normal'), anchor='w', **kw)


def button(parent, text, command, primary=False):
    return tk.Button(parent, text=text, command=command, font=(FONT, -14, 'bold'),
                     bg=ACCENT if primary else '#e8eef4', fg=PAPER if primary else INK,
                     activebackground='#115e59' if primary else '#d5e2ed',
                     activeforeground=PAPER if primary else INK, bd=0, padx=14, pady=7,
                     relief='flat', cursor='hand2', highlightthickness=0)


def panel(parent, color=PAPER, **kw):
    return tk.Frame(parent, bg=color, **kw)
