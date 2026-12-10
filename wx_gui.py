import tkinter as tk
from tkinter import filedialog, messagebox
import ttkbootstrap as ttk
from ttkbootstrap.constants import *
import threading
import os
import sys
import time
import concurrent.futures
from collections import defaultdict
from send2trash import send2trash
from scanner import find_duplicates, ScanCancelled
from platform_utils import (
    get_platform_font,
    open_in_file_manager,
    get_default_wechat_path,
    detect_wechat_roots,
    should_load_ico,
    normalize_file_path,
)

SIZE_UNITS = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}

# ---- 设计 token -----------------------------------------------------------
C = {
    "bg":       "#F4F6F8",  # 窗口底
    "card":     "#FFFFFF",  # 卡片面
    "border":   "#E3E8EF",  # 分隔线/描边
    "text":     "#1F2937",  # 主文字
    "muted":    "#7A8699",  # 次要文字
    "green":    "#07C160",  # 微信绿 accent (扫描/进度/保留)
    "green_dk": "#0AA855",  # accent 按下态
    "red":      "#E5484D",  # 仅危险操作
    "row_alt":  "#F8FAFC",  # 列表条纹
    "sel":      "#DDF3E7",  # 选中行 (绿染)
}

def get_mono_font(size=10, bold=False):
    """等宽字体: 数字/大小的仪表感签名。"""
    if sys.platform == "darwin":
        fam = "Menlo"
    elif sys.platform == "win32":
        fam = "Consolas"
    else:
        fam = "DejaVu Sans Mono"
    return (fam, size, "bold") if bold else (fam, size)

# 保留策略定义: 显示名 -> 排序 key (保留排序后的第一个)
KEEP_POLICIES = {
    "保留路径最短": lambda row: (len(row["path"]), row["path"]),
    "保留最新修改": lambda row: -row["mtime"],
    "保留最早修改": lambda row: row["mtime"],
}

def parse_size_input(value_str, unit):
    """把 '100' + 'KB' 解析为字节数，非法输入返回 None。"""
    try:
        val = float(value_str.strip())
        if val < 0:
            return None
        return int(val * SIZE_UNITS.get(unit, 1))
    except (ValueError, AttributeError):
        return None

def format_size(size):
    s = float(size)
    for unit in ['B', 'KB', 'MB', 'GB']:
        if s < 1024:
            return f"{s:.2f} {unit}"
        s /= 1024
    return f"{s:.2f} TB"

def resource_path(relative_path):
    """ 获取资源绝对路径，适配 PyInstaller 打包后的路径与开发路径 """
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.abspath("."), relative_path)

class WxCleanerApp:
    def __init__(self, root):
        self.root = root
        self.root.title("WxCleaner - 微信重复文件清理工具")
        self.root.geometry("1150x840")
        self.root.minsize(960, 620)
        self.root.configure(bg=C["bg"])

        # 跨平台字体配置
        self.ui_font_normal = get_platform_font(is_bold=False, size=10)
        self.ui_font_bold = get_platform_font(is_bold=True, size=10)
        self.ui_font_title = get_platform_font(is_bold=True, size=15)
        self.ui_font_stat = get_mono_font(22, bold=True)
        self.ui_font_mono = get_mono_font(10)

        # 设置窗口图标 (仅在 Windows 原生支持时加载)
        if should_load_ico():
            try:
                icon_file = resource_path("icon.ico")
                if os.path.exists(icon_file):
                    self.root.iconbitmap(icon_file)
            except Exception as e:
                print(f"图标加载失败: {e}")

        # 设置全局字体大小
        self.root.option_add("*Font", self.ui_font_normal)

        # ---- 样式系统 ----
        style = ttk.Style()
        style.configure(".", background=C["bg"], foreground=C["text"],
                        font=self.ui_font_normal)
        style.configure("Card.TFrame", background=C["card"])
        style.configure("Bg.TFrame", background=C["bg"])
        style.configure("Card.TLabel", background=C["card"], foreground=C["text"])
        style.configure("CardMuted.TLabel", background=C["card"], foreground=C["muted"],
                        font=self.ui_font_normal)
        style.configure("BgMuted.TLabel", background=C["bg"], foreground=C["muted"])
        style.configure("AppTitle.TLabel", background=C["bg"], foreground=C["text"],
                        font=self.ui_font_title)
        style.configure("Stat.TLabel", background=C["card"], foreground=C["text"],
                        font=self.ui_font_stat)
        style.configure("StatCap.TLabel", background=C["card"], foreground=C["muted"])
        # 表格: 白底、32 行高、选中绿染、表头小写间距感
        style.configure("Treeview", font=self.ui_font_normal, rowheight=32,
                        background=C["card"], fieldbackground=C["card"],
                        foreground=C["text"], borderwidth=0, relief="flat")
        style.configure("Treeview.Heading",
                        font=get_platform_font(is_bold=True, size=10),
                        background="#EEF1F5", foreground=C["muted"],
                        relief="flat", borderwidth=0, padding=(8, 7))
        style.map("Treeview.Heading", background=[("active", "#E5E9F0")])
        style.map("Treeview",
                  background=[("selected", C["sel"])],
                  foreground=[("selected", C["text"])])
        # 进度条统一 accent 绿
        style.configure("Success.Horizontal.TProgressbar", troughcolor=C["border"],
                        background=C["green"], borderwidth=0, thickness=8)

        self.scan_path = tk.StringVar()
        # 自动探测本机所有微信数据目录，默认预填最精确的一个
        self.wechat_roots = detect_wechat_roots()
        self._root_labels = {}  # label -> path
        if self.wechat_roots:
            self.scan_path.set(self.wechat_roots[0][1])
        else:
            default_path = get_default_wechat_path()
            if default_path and os.path.exists(default_path):
                self.scan_path.set(default_path)

        self.duplicates = {} # {(size, hash): [paths]}
        # 扫描结果数据模型: [{hash, path, size, mtime, keep}, ...]
        # keep=True 表示该组内建议保留的源文件
        self.all_rows = []
        self.is_scanning = False
        self.cancel_event = threading.Event()
        self.scan_time_widgets = []  # 扫描期间需要禁用的控件

        self.setup_ui()

    def setup_ui(self):
        # 主容器
        main_frame = ttk.Frame(self.root, padding="20 15 20 15", style="Bg.TFrame")
        main_frame.pack(fill=BOTH, expand=YES)

        # --- 页头: 应用名 + 路径 + 主操作 ---
        header = ttk.Frame(main_frame, style="Bg.TFrame")
        header.pack(fill=X, pady=(0, 12))

        title_box = ttk.Frame(header, style="Bg.TFrame")
        title_box.pack(side=LEFT)
        ttk.Label(title_box, text="WxCleaner", style="AppTitle.TLabel").pack(anchor=W)
        ttk.Label(title_box, text="微信重复文件清理 · 红色为建议清理项，绿色为每组保留源文件",
                  background=C["bg"], foreground=C["muted"]).pack(anchor=W)

        # 微信目录一键切换（探测到多个数据目录时）
        if self.wechat_roots:
            for label, path in self.wechat_roots:
                self._root_labels[label] = path
            self.root_selector = tk.StringVar(value=self.wechat_roots[0][0])
            def switch_root():
                path = self._root_labels.get(self.root_selector.get())
                if path:
                    self.scan_path.set(path)
            dd = self._make_dropdown(header, self.root_selector,
                                     [l for l, _ in self.wechat_roots],
                                     on_change=switch_root)
            dd.pack(side=LEFT, padx=(24, 0), pady=(6, 0))

        self.entry = ttk.Entry(header, textvariable=self.scan_path, font=self.ui_font_normal)
        self.entry.pack(side=LEFT, fill=X, expand=YES, padx=(24, 8), pady=(6, 0))
        ttk.Button(header, text="浏览", command=self.browse_folder,
                   bootstyle="secondary-outline").pack(side=LEFT, padx=(0, 6), pady=(6, 0))
        self.scan_btn = ttk.Button(header, text="开始扫描", command=self.on_scan_button,
                                   bootstyle="success", padding=(16, 6))
        self.scan_btn.pack(side=LEFT, pady=(6, 0))

        # --- 统计 hero: 工具最有价值的输出放在最显眼处 ---
        hero = tk.Frame(main_frame, bg=C["card"], highlightbackground=C["border"],
                        highlightthickness=1)
        hero.pack(fill=X, pady=(0, 10), ipady=14)

        def stat_block(parent, caption):
            block = tk.Frame(parent, bg=C["card"])
            block.pack(side=LEFT, expand=YES)
            value = tk.Label(block, text="—", font=self.ui_font_stat,
                             bg=C["card"], fg=C["text"])
            value.pack()
            tk.Label(block, text=caption, font=self.ui_font_normal,
                     bg=C["card"], fg=C["muted"]).pack(pady=(2, 0))
            return value

        self.stat_groups = stat_block(hero, "重复组")
        self.stat_files = stat_block(hero, "涉及文件")
        self.stat_space = stat_block(hero, "预计可释放")
        # 绿色强调“可释放”——这是用户来此的目的
        self.stat_space.configure(fg=C["green"])

        # --- 扫描选项行 (轻量, 无分组框) ---
        opt_row = ttk.Frame(main_frame, style="Bg.TFrame")
        opt_row.pack(fill=X, pady=(0, 6))
        ttk.Label(opt_row, text="仅扫描 ≥", background=C["bg"],
                  foreground=C["muted"]).pack(side=LEFT)
        self.min_size_var = tk.StringVar(value="100")
        self.min_size_entry = ttk.Entry(opt_row, textvariable=self.min_size_var, width=7)
        self.min_size_entry.pack(side=LEFT, padx=(5, 2))
        self.min_size_unit = tk.StringVar(value="KB")
        unit_dd = self._make_dropdown(opt_row, self.min_size_unit, ["B", "KB", "MB", "GB"])
        unit_dd.pack(side=LEFT, padx=(0, 16))
        self.scan_time_widgets = [self.min_size_entry, unit_dd]
        self.fast_mode_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opt_row, text="快速模式（跳过全量校验，结果为疑似重复）",
                        variable=self.fast_mode_var, bootstyle="round-toggle").pack(side=LEFT)

        # --- 筛选工具条 ---
        filter_row = ttk.Frame(main_frame, style="Bg.TFrame")
        filter_row.pack(fill=X, pady=(0, 10))
        ttk.Label(filter_row, text="路径包含", background=C["bg"],
                  foreground=C["muted"]).pack(side=LEFT)
        self.filter_keyword = tk.StringVar()
        ttk.Entry(filter_row, textvariable=self.filter_keyword, width=24).pack(side=LEFT, padx=(5, 14))

        ttk.Label(filter_row, text="扩展名", background=C["bg"],
                  foreground=C["muted"]).pack(side=LEFT)
        self.filter_ext = tk.StringVar()
        ttk.Entry(filter_row, textvariable=self.filter_ext, width=14).pack(side=LEFT, padx=(5, 4))
        ttk.Label(filter_row, text="如 pdf, zip", background=C["bg"],
                  foreground=C["muted"], font=self.ui_font_normal).pack(side=LEFT, padx=(0, 14))

        self.filter_stats_label = ttk.Label(filter_row, text="", style="BgMuted.TLabel")
        self.filter_stats_label.pack(side=RIGHT)

        ttk.Button(filter_row, text="清除筛选", command=self.clear_filter,
                   bootstyle="secondary-outline").pack(side=RIGHT, padx=5)
        ttk.Button(filter_row, text="应用筛选", command=self.rebuild_tree,
                   bootstyle="primary-outline").pack(side=RIGHT, padx=5)

        # --- 大小筛选 + 保留策略行 ---
        policy_row = ttk.Frame(main_frame, style="Bg.TFrame")
        policy_row.pack(fill=X, pady=(0, 10))
        ttk.Label(policy_row, text="仅显示 ≥", background=C["bg"],
                  foreground=C["muted"]).pack(side=LEFT)
        self.filter_size = tk.StringVar()
        ttk.Entry(policy_row, textvariable=self.filter_size, width=7).pack(side=LEFT, padx=(5, 2))
        self.filter_size_unit = tk.StringVar(value="KB")
        self._make_dropdown(policy_row, self.filter_size_unit, ["B", "KB", "MB", "GB"]).pack(side=LEFT, padx=(0, 16))
        ttk.Label(policy_row, text="保留策略", background=C["bg"],
                  foreground=C["muted"]).pack(side=LEFT)
        self.keep_policy_var = tk.StringVar(value="保留路径最短")
        self._make_dropdown(policy_row, self.keep_policy_var, list(KEEP_POLICIES.keys()),
                             on_change=self.apply_keep_policy).pack(side=LEFT, padx=5)

        # --- 列表卡片 ---
        list_card = tk.Frame(main_frame, bg=C["card"], highlightbackground=C["border"],
                             highlightthickness=1)
        list_card.pack(fill=BOTH, expand=YES)

        tree_scroll = ttk.Scrollbar(list_card, bootstyle="round")
        tree_scroll.pack(side=RIGHT, fill=Y)

        # 列定义
        columns = ("num", "name", "path", "size", "mtime", "status")
        self.tree = ttk.Treeview(
            list_card,
            columns=columns,
            show="headings",
            selectmode="extended",
            yscrollcommand=tree_scroll.set
        )
        tree_scroll.config(command=self.tree.yview)

        # 列标题设置
        self.tree.heading("num", text="序号", anchor=CENTER, command=lambda: self.sort_column("num", False))
        self.tree.heading("name", text="文件名", command=lambda: self.sort_column("name", False))
        self.tree.heading("path", text="文件路径", command=lambda: self.sort_column("path", False))
        self.tree.heading("size", text="大小", command=lambda: self.sort_column("size", False))
        self.tree.heading("mtime", text="修改时间", command=lambda: self.sort_column("mtime", False))
        self.tree.heading("status", text="状态", command=lambda: self.sort_column("status", False))

        # 列宽设置
        self.tree.column("num", width=60, anchor=CENTER, stretch=False)
        self.tree.column("name", width=200, anchor=W)
        self.tree.column("path", width=400, anchor=W)
        self.tree.column("size", width=100, anchor=E)
        self.tree.column("mtime", width=165, anchor=CENTER)
        self.tree.column("status", width=80, anchor=CENTER)

        self.tree.pack(fill=BOTH, expand=YES)

        # 绑定选择事件
        self.tree.bind("<<TreeviewSelect>>", self.on_tree_select)

        # 右键菜单
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="打开文件位置", command=self.open_file_location)
        self.menu.add_separator()
        self.menu.add_command(label="保留此文件 (设为绿色)", command=self.unmark_item)
        self.menu.add_command(label="标记为删除 (设为红色)", command=self.mark_item)
        self.tree.bind("<Button-3>", self.show_menu)

        # --- 底部状态栏 ---
        bottom_frame = ttk.Frame(main_frame, style="Bg.TFrame", padding="0 10 0 0")
        bottom_frame.pack(fill=X)

        # 进度条
        self.progress = ttk.Progressbar(bottom_frame, orient=HORIZONTAL, mode='determinate',
                                        bootstyle="success-striped")
        self.progress.pack(fill=X, pady=(0, 8))

        # 状态与统计信息栏
        info_frame = ttk.Frame(bottom_frame, style="Bg.TFrame")
        info_frame.pack(fill=X)

        self.status_label = ttk.Label(info_frame, text="准备就绪", style="BgMuted.TLabel")
        self.status_label.pack(side=LEFT)

        self.selection_label = ttk.Label(info_frame, text="", style="BgMuted.TLabel",
                                         font=self.ui_font_mono)
        self.selection_label.pack(side=LEFT, padx=20)

        # 按钮
        btn_frame = ttk.Frame(info_frame, style="Bg.TFrame")
        btn_frame.pack(side=RIGHT)

        self.link_replace_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(btn_frame, text="删除后用链接替换", variable=self.link_replace_var,
                        bootstyle="round-toggle").pack(side=LEFT, padx=(0, 12))
        ttk.Button(btn_frame, text="全选重复项", command=self.select_all_duplicates,
                   bootstyle="warning-outline").pack(side=LEFT, padx=5)
        self.delete_btn = ttk.Button(btn_frame, text="移至回收站", command=self.delete_selected,
                                     bootstyle="danger", padding=(12, 4))
        self.delete_btn.pack(side=LEFT, padx=5)

    def browse_folder(self):
        path = filedialog.askdirectory()
        if path:
            self.scan_path.set(path)

    # ---- 自绘下拉: Label + Canvas 三角箭头，规避 ttk/字体箭头的丑渲染 ----
    def _make_dropdown(self, parent, variable, values, on_change=None):
        menu = tk.Menu(self.root, tearoff=0, font=self.ui_font_normal)
        def choose(v):
            variable.set(v)
            if on_change:
                on_change()
        for v in values:
            menu.add_command(label=v, command=lambda vv=v: choose(vv))

        frame = tk.Frame(parent, bg=C["card"], highlightbackground=C["border"],
                         highlightthickness=1)
        # 不设 width: 按内容自适应，避免策略名被截断
        label = tk.Label(frame, textvariable=variable, bg=C["card"], fg=C["text"],
                         font=self.ui_font_normal, padx=8, pady=3, anchor=W)
        label.pack(side=LEFT)
        # 光滑的下滑三角, 手绘多边形
        cv = tk.Canvas(frame, width=10, height=12, bg=C["card"],
                       highlightthickness=0, bd=0)
        tri = cv.create_polygon(1, 4, 9, 4, 5, 9, fill=C["muted"], width=0,
                                smooth=True)
        cv.pack(side=RIGHT, padx=(2, 7))

        enabled = {"on": True}
        def popup(event):
            if not enabled["on"]:
                return
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()

        def set_enabled(on):
            enabled["on"] = on
            bg = C["card"] if on else "#EDF0F4"
            fg = C["text"] if on else C["muted"]
            frame.configure(highlightbackground=C["border"] if on else "#EDF0F4", bg=bg)
            label.configure(bg=bg, fg=fg)
            cv.configure(bg=bg)
            cv.itemconfigure(tri, fill=C["muted"] if on else "#C3CBD6")

        frame.set_enabled = set_enabled

        def hover(on):
            if not enabled["on"]:
                return
            bg = "#F0F3F7" if on else C["card"]
            for w in (frame, label, cv):
                w.configure(bg=bg)

        for w in (frame, label, cv):
            w.bind("<Button-1>", popup)
            w.bind("<Enter>", lambda e: hover(True))
            w.bind("<Leave>", lambda e: hover(False))
        return frame

    # ---- 扫描控制：按钮兼作 开始/取消，扫描期间禁用重复触发 ----
    def on_scan_button(self):
        if self.is_scanning:
            self.cancel_event.set()
            self.scan_btn.configure(state="disabled", text="正在取消...")
            self.status_label.config(text="正在取消扫描...", bootstyle="warning")
            return
        self.start_scan_thread()

    def _set_scanning_state(self, scanning):
        self.is_scanning = scanning
        if scanning:
            self.cancel_event.clear()
            self.scan_btn.configure(text="取消扫描", bootstyle="danger-outline")
            for w in self.scan_time_widgets:
                if hasattr(w, "set_enabled"):
                    w.set_enabled(False)
                else:
                    w.configure(state="disabled")
        else:
            self.scan_btn.configure(text="开始扫描", bootstyle="success", state="normal")
            for w in self.scan_time_widgets:
                if hasattr(w, "set_enabled"):
                    w.set_enabled(True)
                else:
                    w.configure(state="normal")

    def start_scan_thread(self):
        path = self.scan_path.get()
        if not path or not os.path.exists(path):
            messagebox.showwarning("警告", "请选择有效的文件夹")
            return

        min_size = parse_size_input(self.min_size_var.get(), self.min_size_unit.get())
        if min_size is None:
            messagebox.showwarning("警告", "最小文件大小输入无效")
            return

        self._set_scanning_state(True)
        self.status_label.config(text="正在初始化...", bootstyle="info")
        self.progress['value'] = 0
        self.stat_groups.config(text="…")
        self.stat_files.config(text="…")
        self.stat_space.config(text="…")
        # 清空列表
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.selection_label.config(text="")

        threading.Thread(
            target=self.run_scan,
            args=(path, min_size, self.fast_mode_var.get(), self.cancel_event),
            daemon=True
        ).start()

    def run_scan(self, path, min_size, fast_mode, cancel_event):
        def progress_callback(current, total, status_text):
            def _update():
                self.status_label.config(text=status_text)
                if total > 0:
                    if "统计" in status_text:
                        self.progress['mode'] = 'indeterminate'
                        self.progress.start(10)
                    else:
                        self.progress.stop()
                        self.progress['mode'] = 'determinate'
                        if "筛选" in status_text:
                            pct = (current / total) * 50
                        else:
                            pct = min((current / total) * 100, 100)
                        self.progress['value'] = pct
            self.root.after(0, _update)

        try:
            self.duplicates = find_duplicates(
                path, progress_callback=progress_callback,
                min_size=min_size, fast_mode=fast_mode, cancel_event=cancel_event
            )
            self.root.after(0, self.update_results)
        except ScanCancelled:
            def _cancelled():
                self.progress.stop()
                self.progress['mode'] = 'determinate'
                self.progress['value'] = 0
                self.status_label.config(text="扫描已取消", bootstyle="warning")
            self.root.after(0, _cancelled)
        except Exception as e:
            def _error():
                messagebox.showerror("错误", f"扫描出错: {e}")
                self.status_label.config(text="扫描失败", bootstyle="danger")
            self.root.after(0, _error)
        finally:
            self.root.after(0, lambda: self._set_scanning_state(False))

    def update_results(self):
        self.progress['value'] = 100
        # 配置 Tag 样式: 状态色 + 隔行条纹
        self.tree.tag_configure("duplicate", foreground=C["red"])
        self.tree.tag_configure("original", foreground=C["green_dk"])
        self.tree.tag_configure("even", background=C["card"])
        self.tree.tag_configure("odd", background=C["row_alt"])

        # 构建数据模型 (mtime 先取好，供保留策略与表格显示复用)
        self.all_rows = []
        for h, paths in self.duplicates.items():
            for p in paths:
                try:
                    stat = os.stat(p)
                    size, mtime = stat.st_size, stat.st_mtime
                except OSError:
                    size, mtime = 0, 0
                self.all_rows.append({"hash": h, "path": p, "size": size, "mtime": mtime, "keep": False})

        self.apply_keep_policy()
        self.rebuild_tree()

        total_groups = len(self.duplicates)
        total_files = len(self.all_rows)
        # 预计可释放 = 全部"重复"标记文件的大小总和 (保留项不计)
        reclaimable = sum(r["size"] for r in self.all_rows if not r["keep"])
        # hero 统计 (千位分隔, 仪表感)
        self.stat_groups.config(text=f"{total_groups:,}")
        self.stat_files.config(text=f"{total_files:,}")
        self.stat_space.config(text=format_size(reclaimable))
        self.status_label.config(text=f"完成！找到 {total_groups} 组重复，共 {total_files} 个文件", bootstyle="success")

    def apply_keep_policy(self):
        """按当前保留策略，为每组重复标记一个 keep=True 的源文件。"""
        keyfunc = KEEP_POLICIES.get(self.keep_policy_var.get(),
                                    KEEP_POLICIES["保留路径最短"])
        groups = defaultdict(list)
        for row in self.all_rows:
            groups[row["hash"]].append(row)
        for rows in groups.values():
            keeper = min(rows, key=keyfunc)
            for row in rows:
                row["keep"] = (row is keeper)

    def _row_matches_filter(self, row):
        keyword = self.filter_keyword.get().strip().lower()
        if keyword and keyword not in row["path"].lower():
            return False
        if self.filter_size.get().strip():
            threshold = parse_size_input(self.filter_size.get(), self.filter_size_unit.get())
            if threshold is not None and row["size"] < threshold:
                return False
        exts_raw = self.filter_ext.get().strip()
        if exts_raw:
            wanted = {e.strip().lstrip(".").lower() for e in exts_raw.split(",") if e.strip()}
            if wanted and os.path.splitext(row["path"])[1].lstrip(".").lower() not in wanted:
                return False
        return True

    def rebuild_tree(self):
        """按当前筛选条件从 self.all_rows 重建表格。"""
        # 清空现有内容与选中
        self.tree.selection_remove(self.tree.selection())
        for item in self.tree.get_children():
            self.tree.delete(item)

        shown = 0
        count = 1
        for row in self.all_rows:
            if not self._row_matches_filter(row):
                continue
            # 隔行条纹底色，提升长列表可读性
            stripe = "even" if shown % 2 == 0 else "odd"
            status = "保留" if row["keep"] else "重复"
            tags = (("original", stripe) if row["keep"] else ("duplicate", stripe))
            mtime_str = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(row["mtime"])) if row["mtime"] else "未知"
            self.tree.insert("", tk.END,
                             values=(count, os.path.basename(row["path"]), row["path"],
                                     format_size(row["size"]), mtime_str, status),
                             tags=tags)
            count += 1
            shown += 1

        if self.all_rows:
            hidden_groups = len({r["hash"] for r in self.all_rows} - {r["hash"] for r in self.all_rows if self._row_matches_filter(r)})
            self.filter_stats_label.config(
                text=f"显示 {shown} / {len(self.all_rows)} 个文件" + (f"（隐藏 {hidden_groups} 组）" if shown < len(self.all_rows) else ""))
        else:
            self.filter_stats_label.config(text="")
        self.selection_label.config(text="")

    def clear_filter(self):
        self.filter_keyword.set("")
        self.filter_size.set("")
        self.filter_ext.set("")
        self.rebuild_tree()

    def on_tree_select(self, event):
        selected_items = self.tree.selection()
        count = len(selected_items)
        total_size = 0.0

        for item in selected_items:
            try:
                size_str = self.tree.item(item)['values'][3]
                parts = str(size_str).split()
                if len(parts) == 2:
                    val = float(parts[0])
                    unit = parts[1]
                    total_size += val * SIZE_UNITS.get(unit, 0)
            except (ValueError, IndexError):
                pass

        self.selection_label.config(text=f"已选中: {count} 个文件 ({format_size(total_size)})")

    def show_menu(self, event):
        item = self.tree.identify_row(event.y)
        if item:
            if item not in self.tree.selection():
                self.tree.selection_set(item)
            self.menu.post(event.x_root, event.y_root)

    def open_file_location(self):
        selected = self.tree.selection()
        if not selected: return
        path = self.tree.item(selected[0])['values'][2]
        try:
            folder = os.path.dirname(path)
            open_in_file_manager(folder)
        except Exception as e:
            messagebox.showerror("错误", f"无法打开文件夹: {e}")

    def _set_keep_by_path(self, path, keep):
        """右键手动标记时同步数据模型，避免与保留策略状态脱节。"""
        for row in self.all_rows:
            if row["path"] == str(path):
                row["keep"] = keep

    def unmark_item(self):
        for item in self.tree.selection():
            vals = list(self.tree.item(item)['values'])
            vals[5] = "保留"
            self.tree.item(item, values=vals, tags=("original",))
            self._set_keep_by_path(vals[2], True)
        self.on_tree_select(None)

    def mark_item(self):
        for item in self.tree.selection():
            vals = list(self.tree.item(item)['values'])
            vals[5] = "重复"
            self.tree.item(item, values=vals, tags=("duplicate",))
            self._set_keep_by_path(vals[2], False)
        self.on_tree_select(None)

    def select_all_duplicates(self):
        self.tree.selection_remove(self.tree.selection())
        items_to_select = []
        for item in self.tree.get_children():
            if self.tree.item(item)['values'][5] == "重复":
                items_to_select.append(item)
        if items_to_select:
            self.tree.selection_add(items_to_select)
        self.on_tree_select(None)

    def _resolve_link_sources(self, deleting_paths):
        """为每个待删除文件确定链接替换的源文件（同组中不被删除者，优先保留项）。
        返回 {deleting_path: source_path or None}。整组都被删除时无源，纯删除。"""
        deleting = set(deleting_paths)
        groups = defaultdict(list)
        for row in self.all_rows:
            groups[row["hash"]].append(row)

        sources = {}
        for rows in groups.values():
            survivors = [r["path"] for r in rows if r["path"] not in deleting]
            if not survivors:
                continue
            # 优先保留策略标记的 keep 项
            keepers = [r["path"] for r in rows if r["keep"] and r["path"] not in deleting]
            src = (keepers or survivors)[0]
            for r in rows:
                if r["path"] in deleting:
                    sources[r["path"]] = src
        return sources

    @staticmethod
    def _create_link(source, dest):
        """在 dest 位置创建指向 source 的链接: 同卷优先硬链接，失败退化为符号链接。"""
        try:
            os.link(source, dest)
            return "hardlink"
        except OSError:
            os.symlink(source, dest)
            return "symlink"

    def delete_selected(self):
        selected_items = self.tree.selection()
        if not selected_items:
            messagebox.showinfo("提示", "请先选择要清理的文件")
            return

        link_replace = self.link_replace_var.get()
        items_to_process = []
        for item in selected_items:
            raw_path = self.tree.item(item)['values'][2]
            path = normalize_file_path(raw_path)
            items_to_process.append((item, path))

        link_sources = self._resolve_link_sources(p for _, p in items_to_process) if link_replace else {}

        confirm_msg = f"确定要将选中的 {len(selected_items)} 个文件移至回收站吗？\n\n注意：这不会永久删除文件，您可以在回收站中找回。"
        if link_replace:
            n_linked = len(link_sources)
            confirm_msg = (f"确定要将选中的 {len(selected_items)} 个文件移至回收站吗？\n\n"
                           f"其中 {n_linked} 个将在原位置创建指向同组保留文件的链接"
                           f"（优先硬链接），{'其余' if n_linked < len(selected_items) else ''}"
                           "以维持原路径可访问。\n\n"
                           "注意：硬链接不额外占用磁盘空间；删除源文件前链接副本仍保留数据。")
        if not messagebox.askyesno("清理确认", confirm_msg):
            return

        # 创建删除进度窗口
        progress_win = tk.Toplevel(self.root)
        progress_win.title("正在清理...")
        progress_win.geometry("400x150")
        progress_win.transient(self.root)
        progress_win.grab_set()

        # 设置弹窗图标
        if should_load_ico():
            try:
                icon_file = resource_path("icon.ico")
                if os.path.exists(icon_file):
                    progress_win.iconbitmap(icon_file)
            except Exception: pass

        x = self.root.winfo_x() + (self.root.winfo_width() // 2) - 200
        y = self.root.winfo_y() + (self.root.winfo_height() // 2) - 75
        progress_win.geometry(f"+{x}+{y}")

        action_text = "正在删除并创建替换链接..." if link_replace else "正在移动文件到回收站..."
        ttk.Label(progress_win, text=action_text, font=self.ui_font_normal).pack(pady=10)

        p_bar = ttk.Progressbar(progress_win, orient=HORIZONTAL, length=300, mode='determinate', bootstyle="danger-striped")
        p_bar.pack(pady=10)
        p_bar['maximum'] = len(selected_items)

        status_var = tk.StringVar(value="准备中...")
        ttk.Label(progress_win, textvariable=status_var, font=self.ui_font_normal).pack(pady=5)

        stop_flag = False
        def stop_deletion():
            nonlocal stop_flag
            stop_flag = True
            status_var.set("正在停止...")
            btn_stop.configure(state="disabled")

        btn_stop = ttk.Button(progress_win, text="停止清理", command=stop_deletion, bootstyle="secondary")
        btn_stop.pack(pady=5)

        success_count = 0
        errors = []
        processed_count = 0
        deleted_paths = set()

        ui_lock = threading.Lock()

        def delete_task(item_data):
            if stop_flag: return None

            item_id, file_path = item_data
            source = link_sources.get(file_path)

            try:
                send2trash(file_path)
                if source:
                    try:
                        self._create_link(source, file_path)
                    except OSError as le:
                        return (False, item_id, file_path,
                                f"已删除但创建链接失败: {le}")
                return (True, item_id, file_path, None)
            except Exception as e:
                return (False, item_id, file_path, str(e))

        def run_batch_delete():
            nonlocal success_count, processed_count

            # 多线程并发 send2trash
            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
                futures = {executor.submit(delete_task, item): item for item in items_to_process}

                for future in concurrent.futures.as_completed(futures):
                    if stop_flag: break

                    try:
                        result = future.result()
                    except Exception:
                        continue

                    if result is None: continue

                    success, item_id, fpath, err = result

                    with ui_lock:
                        processed_count += 1

                        def update_ui(p=processed_count, t=len(items_to_process)):
                            if not progress_win.winfo_exists(): return
                            p_bar['value'] = p
                            status_var.set(f"已处理: {p} / {t}")

                        self.root.after(0, update_ui)

                        if success:
                            success_count += 1
                            deleted_paths.add(fpath)
                            self.root.after(0, lambda i=item_id: self.tree.delete(i))
                        else:
                            errors.append(f"{os.path.basename(fpath)}: {err}")

            # 从数据模型中移除已删除的行，保持 all_rows 与表格一致
            if deleted_paths:
                self.all_rows = [r for r in self.all_rows if r["path"] not in deleted_paths]

            self.root.after(0, lambda: progress_win.destroy() if progress_win.winfo_exists() else None)
            self.root.after(0, lambda: self.show_delete_report(success_count, errors, stop_flag))

        threading.Thread(target=run_batch_delete, daemon=True).start()

    def show_delete_report(self, success_count, errors, stopped):
        if stopped:
            messagebox.showwarning("已停止", f"清理已停止。\n成功移至回收站: {success_count} 个文件")
        elif success_count > 0 and not errors:
            messagebox.showinfo("清理完成", f"已成功将 {success_count} 个文件移动至系统回收站。")

        if errors:
            error_msg = "\n".join(errors[:5])
            if len(errors) > 5:
                error_msg += f"\n... 以及其他 {len(errors)-5} 个错误"
            messagebox.showerror("部分失败", f"成功: {success_count} 个\n失败: {len(errors)} 个\n\n失败详情:\n{error_msg}")

        # 删除后刷新 hero 统计
        self.stat_space.config(text=format_size(sum(r["size"] for r in self.all_rows if not r["keep"])))
        self.stat_files.config(text=f"{len(self.all_rows):,}")
        self.selection_label.config(text="")

    def sort_column(self, col, reverse):
        l = [(self.tree.set(k, col), k) for k in self.tree.get_children('')]
        if col == "size":
            def get_bytes(s):
                try:
                    parts = s.split()
                    if len(parts) != 2: return 0
                    return float(parts[0]) * SIZE_UNITS.get(parts[1], 1)
                except (ValueError, IndexError): return 0
            l.sort(key=lambda x: get_bytes(x[0]), reverse=reverse)
        elif col == "num":
             l.sort(key=lambda x: int(x[0]), reverse=reverse)
        else:
            l.sort(reverse=reverse)

        for index, (val, k) in enumerate(l):
            self.tree.move(k, '', index)
        self.tree.heading(col, command=lambda: self.sort_column(col, not reverse))
