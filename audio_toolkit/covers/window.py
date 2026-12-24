"""菜单第 3 项。链接、图片读取和保存都在工作线程完成。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .. import filetimes, media, paths
from ..tags.metadata import embedded_cover, has_cover
from ..ui import ACCENT, BG, FONT, INK, MUTED, PAPER, button, label, panel
from . import art, links

MISSING, PRESENT, ERROR = '缺封面', '已有封面', '读取失败'


def scan(folder):
    states = {}
    for path in paths.walk_music(folder, media.LIBRARY_FORMATS):
        try:
            states[path] = PRESENT if has_cover(path) else MISSING
        except Exception:
            states[path] = ERROR
    return states


def current_picture(path):
    data = embedded_cover(path)
    if not data:
        return None
    size = art.dimensions(data)
    return art.prepare(data), size


class Covers:
    def __init__(self, root, folder):
        self.root = root
        self.folder = Path(folder).resolve()
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.pending = None
        self.saving = False
        self.states = {}
        self.active = self.original = self.candidate = self.photo = None
        self.missing = tk.BooleanVar(root, False)
        root.title('Audio Toolkit  ·  管理音乐封面')
        root.geometry('1050x700')
        root.minsize(920, 655)
        root.configure(bg=BG)
        root.protocol('WM_DELETE_WINDOW', self.close)
        self.layout()
        # 在 Entry 的默认粘贴动作前区分文本和图片，防止一次按键处理两次。
        for widget in (self.link, root):
            widget.bind('<Control-v>', self.paste)
            widget.bind('<Control-V>', self.paste)
        self.poll_id = root.after(55, self.poll)
        self.refresh()

    def layout(self):
        style = ttk.Style(self.root)
        style.theme_use('clam')
        style.configure('Treeview', font=(FONT, -14), rowheight=36, borderwidth=0,
                        background=PAPER, foreground=INK, fieldbackground=PAPER)
        style.map('Treeview', background=[('selected', '#d8f5ef')],
                  foreground=[('selected', '#115e59')])
        top = panel(self.root, INK, padx=24, pady=15)
        top.pack(fill='x')
        label(top, 'Audio Toolkit', 23, PAPER, True).pack(side='left')
        label(top, '  /  管理音乐封面', 15, '#bbcadb').pack(side='left')
        button(top, '返回菜单', self.close).pack(side='right')
        label(top, '仅修改所选歌曲，自动备份原件    ', 13, '#bbcadb').pack(side='right')

        foot = panel(self.root, padx=22, pady=13)
        foot.pack(side='bottom', fill='x')
        self.save_btn = button(foot, '保存封面', self.save, True)
        self.save_btn.pack(side='right')
        self.reset_btn = button(foot, '撤销预览', self.reset)
        self.reset_btn.pack(side='right', padx=10)
        self.status = label(foot, size=13, wraplength=610, justify='left')
        self.status.pack(side='left')
        body = panel(self.root, BG)
        body.pack(fill='both', expand=True, padx=18, pady=16)
        left = panel(body, width=340, padx=14, pady=14)
        left.pack(side='left', fill='y')
        left.pack_propagate(False)
        self.count = label(left, '音乐列表', 17, INK, True)
        self.count.pack(fill='x')
        self.filter = tk.Checkbutton(left, text='仅看缺封面', variable=self.missing,
                                     command=self.populate, font=(FONT, -13), fg=INK, bg=PAPER,
                                     activebackground=PAPER, anchor='w', bd=0, highlightthickness=0)
        self.filter.pack(fill='x', pady=(8, 10))
        self.refresh_btn = button(left, '刷新文件列表', self.refresh)
        self.refresh_btn.pack(side='bottom', fill='x', pady=(10, 0))
        scroll = ttk.Scrollbar(left)
        scroll.pack(side='right', fill='y')
        self.tree = ttk.Treeview(left, columns=('name', 'state'), show='', selectmode='browse',
                                 yscrollcommand=scroll.set)
        self.tree.column('name', width=195)
        self.tree.column('state', width=76, anchor='center', stretch=False)
        self.tree.pack(fill='both', expand=True)
        scroll.configure(command=self.tree.yview)
        self.tree.bind('<<TreeviewSelect>>', self.pick)
        self.tree.tag_configure(MISSING, foreground='#a85411')
        self.tree.tag_configure(ERROR, foreground='#be123c')

        right = panel(body, padx=20, pady=16)
        right.pack(side='left', fill='both', expand=True, padx=(15, 0))
        self.title = label(right, '请选择歌曲', 16, INK, True)
        self.title.pack(fill='x')
        self.detail = label(right, '最长边 1280 像素，保持原比例', 13, MUTED)
        self.detail.pack(fill='x', pady=(4, 10))
        actions = panel(right)
        actions.pack(side='bottom', fill='x')
        self.local = button(actions, '选择本地图片', self.choose_file)
        self.local.pack(side='left')
        self.paste_btn = button(actions, '粘贴图片   Ctrl+V', self.paste)
        self.paste_btn.pack(side='left', padx=10)
        row = panel(right)
        row.pack(side='bottom', fill='x', pady=(6, 12))
        self.get_btn = button(row, '获取封面', self.fetch, True)
        self.get_btn.pack(side='right', padx=(10, 0))
        self.link = tk.Entry(row, font=(FONT, -14), relief='flat', bd=6, fg=INK,
                             highlightbackground='#cbd5e1', highlightcolor=ACCENT,
                             highlightthickness=1)
        self.link.pack(side='left', fill='x', expand=True)
        self.link.bind('<Return>', self.fetch)
        label(right, 'B 站或 YouTube 视频链接', 13, MUTED, True).pack(side='bottom', fill='x')
        self.picture = tk.Label(right, bg='#f1f5f9', fg=MUTED, font=(FONT, -15))
        self.picture.pack(fill='both', expand=True, pady=(0, 13))

    def notify(self, text, color=INK):
        self.status.configure(text=text, fg=color)

    def controls(self):
        scanning = self.pending and self.pending[0] == 'scan'
        available = self.active and self.original and not self.saving and not scanning
        for widget in (self.get_btn, self.local, self.paste_btn, self.link):
            widget.configure(state='normal' if available else 'disabled')
        for widget in (self.save_btn, self.reset_btn):
            widget.configure(state='normal' if available and self.candidate and not self.pending else 'disabled')
        for widget in (self.filter, self.refresh_btn):
            widget.configure(state='disabled' if self.saving or scanning else 'normal')
        self.tree.configure(selectmode='none' if self.saving or scanning else 'browse')

    def cancel_pending(self):
        if self.pending:
            self.pending[1].cancel()
            self.pending = None

    def submit(self, kind, message, fn, *args):
        self.cancel_pending()
        self.pending = kind, self.pool.submit(fn, *args)
        self.notify(message)
        self.controls()

    def refresh(self):
        if not self.saving:
            self.submit('scan', '正在检查内嵌封面…', scan, self.folder)

    def populate(self, preferred=None):
        self.cancel_pending()
        self.tree.delete(*self.tree.get_children())
        self.files = [p for p, state in self.states.items() if not self.missing.get() or state == MISSING]
        self.count.configure(text=f'音乐列表   {len(self.states)} 首    ·    缺封面 {list(self.states.values()).count(MISSING)}')
        self.active = self.original = self.candidate = None
        self.link.configure(state='normal')
        self.link.delete(0, 'end')
        for i, path in enumerate(self.files):
            state = self.states[path]
            self.tree.insert('', 'end', iid=str(i), values=(path.name, state), tags=(state,))
        if self.files:
            item = str(self.files.index(preferred) if preferred in self.files else 0)
            self.tree.selection_set(item)
            self.tree.see(item)
            self.pick()
        else:
            self.title.configure(text='未选择歌曲')
            self.detail.configure(text='最长边 1280 像素，保持原比例')
            self.picture.configure(image='', text='没有缺封面的歌曲' if self.states else '请将 MP3 或 M4A 放入 music')
            self.notify('取消筛选可查看已有封面。' if self.states else '放入歌曲后请刷新列表。')
            self.controls()

    def pick(self, event=None):
        selected = self.tree.selection()
        if not selected or self.saving or (self.pending and self.pending[0] == 'scan'):
            return
        path = self.files[int(selected[0])]
        if path == self.active:
            return
        self.active = path
        self.title.configure(text=str(path.relative_to(self.folder)))
        self.link.configure(state='normal')
        self.link.delete(0, 'end')
        self.reset()

    def reset(self):
        if self.saving or not self.active:
            return
        self.cancel_pending()
        self.original = self.candidate = self.photo = None
        self.picture.configure(image='', text='当前歌曲没有封面')
        self.detail.configure(text='最长边 1280 像素，保持原比例')
        try:
            self.original = filetimes.stamp(self.active)
        except OSError:
            self.notify('文件已发生变化，请刷新列表。', '#be123c')
            self.controls()
            return
        if self.states[self.active] == MISSING:
            self.notify('输入视频链接，或直接粘贴、选择图片。')
            self.controls()
        else:
            self.submit('current', '正在读取当前封面…', current_picture, self.active)

    def fetch(self, event=None):
        text = self.link.get().strip()
        if text and self.original and not self.saving:
            self.submit('new', '正在获取视频封面…', lambda: art.prepare(links.fetch(text)))
        elif not text:
            self.notify('请先粘贴视频链接。', '#a85411')

    def load_file(self, path):
        self.submit('new', '正在读取图片…', lambda: art.prepare(art.read_file(path)))

    def choose_file(self):
        path = filedialog.askopenfilename(parent=self.root, title='选择封面图片',
                                          filetypes=[('图片', '*.jpg *.jpeg *.png *.webp *.bmp')])
        if path:
            self.load_file(path)

    def paste(self, event=None):
        if not self.original or self.saving or (self.pending and self.pending[0] == 'scan'):
            return 'break'
        try:
            data = art.clipboard()
            if isinstance(data, Path):
                self.load_file(data)
            elif isinstance(data, str):
                self.link.delete(0, 'end')
                self.link.insert(0, data)
                self.link.focus_set()
                self.notify('按回车或点击「获取封面」预览。')
            else:
                self.submit('new', '正在处理剪贴板图片…', art.prepare, data)
        except Exception as exc:
            self.notify(f'粘贴失败，请重新复制图片或链接。{exc}', '#be123c')
        return 'break'

    def show(self, pic, size=None):
        self.photo = tk.PhotoImage(master=self.root, data=pic.preview, format='png')
        self.picture.configure(image=self.photo, text='')
        width, height = size or (pic.width, pic.height)
        kind = '当前封面' if size else '新封面预览  ·  尚未保存'
        self.detail.configure(text=f'{kind}     {width} × {height} px')

    def save(self):
        if not self.candidate or self.pending or self.saving:
            return
        action = '替换已有封面' if self.states[self.active] != MISSING else '添加封面'
        if not messagebox.askyesno('确认保存', f'{self.active.relative_to(self.folder)}\n\n'
                                   f'确认{action}？原文件将自动备份。', parent=self.root):
            return
        self.saving = True
        self.submit('save', '正在核验并保存封面…', art.save, self.active, self.folder,
                    self.original, self.candidate.jpeg)

    def saved(self, backup):
        path = self.active
        self.states[path] = PRESENT
        self.saving = False
        self.candidate = None
        if self.missing.get():
            self.populate()
        else:
            self.tree.item(str(self.files.index(path)), values=(path.name, PRESENT), tags=(PRESENT,))
            self.detail.configure(text=self.detail.cget('text').replace('新封面预览  ·  尚未保存', '当前封面'))
            self.original = filetimes.stamp(path)
        if backup:
            print(f'封面已保存  {path.name}  备份 {backup}', flush=True)
        self.notify(('已保存封面  ' if backup else '封面已一致，未重复写入  ') + path.name, ACCENT)

    def poll(self):
        if self.pending and self.pending[1].done():
            kind, job = self.pending
            self.pending = None
            try:
                value = job.result()
                if kind == 'scan':
                    self.states = value
                    self.populate(self.active)
                elif kind == 'current':
                    if value:
                        self.show(*value)
                    self.notify('粘贴链接或图片，选择新封面后可预览。')
                elif kind == 'new':
                    self.show(value)
                    self.candidate = value
                    self.notify('请核对预览和歌曲，点击「保存封面」写入。', ACCENT)
                elif kind == 'save':
                    self.saved(value)
            except Exception as exc:
                self.saving = False
                if kind == 'current':
                    self.picture.configure(image='', text='无法预览当前封面')
                self.notify(str(exc) or '操作失败，请重新尝试。', '#be123c')
            self.controls()
        self.poll_id = self.root.after(55, self.poll)

    def close(self):
        if self.saving:
            self.notify('请等待当前歌曲保存完成。')
            return
        self.root.after_cancel(self.poll_id)
        self.cancel_pending()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


def launch(folder):
    root = tk.Tk()
    Covers(root, folder)
    root.mainloop()
