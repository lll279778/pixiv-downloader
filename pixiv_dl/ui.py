"""tkinter 界面。"""
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, scrolledtext, ttk

from . import config
from .applog import SessionLog
from .worker import stop_event, worker

try:
    from PIL import Image, ImageTk
    PIL_OK = True
except ImportError:
    PIL_OK = False

panel_queue = queue.Queue()
preview_photo = None   # 必须保留引用，否则图片会被 Python 回收
task_thread = None
close_deadline = 0


def show_preview(path):
    """主线程里把刚下载的图缩略后显示在右侧。"""
    global preview_photo
    if not PIL_OK:
        preview_label.config(image="", text="未安装 Pillow，无法预览\npip install pillow")
        return
    try:
        img = Image.open(path)
        img.thumbnail((400, 400))
        preview_photo = ImageTk.PhotoImage(img)
        preview_label.config(image=preview_photo, text="")
    except Exception as exc:
        preview_label.config(image="", text=f"预览失败：{exc}")


def choose_dir():
    path = filedialog.askdirectory(initialdir=entry_dir.get() or config.BASE_DIR)
    if path:
        entry_dir.delete(0, "end")
        entry_dir.insert(0, path)


def open_folder():
    out_dir = entry_dir.get().strip()
    if not out_dir:
        label.config(text="请先填写下载目录")
        return
    try:
        os.makedirs(out_dir, exist_ok=True)
        os.startfile(out_dir)
    except Exception as exc:
        label.config(text=f"打开文件夹失败：{exc}")


def on_source_change(event=None):
    source = var_source.get()
    entry_word.delete(0, "end")
    if source == config.SOURCE_BOOKMARKS:
        entry_label.config(text="我的收藏")
        entry_word.config(state="disabled")
    elif source == config.SOURCE_USER:
        entry_label.config(text="画师 ID")
        entry_word.config(state="normal")
    else:
        entry_label.config(text="关键词")
        entry_word.config(state="normal")


def on_click():
    global task_thread
    source = var_source.get()
    value = entry_word.get().strip()
    if source == config.SOURCE_SEARCH and not value:
        label.config(text="请先输入关键词")
        return
    if source == config.SOURCE_USER and not value.isdigit():
        label.config(text="画师 ID 要填数字")
        return
    out_dir = entry_dir.get().strip()
    if not out_dir:
        label.config(text="请填写下载目录")
        return
    try:
        limit = int(entry_limit.get().strip() or "20")
        min_view = int(entry_view.get().strip() or "0")
        min_like = int(entry_like.get().strip() or "0")
        scan_max = int(entry_scan.get().strip() or "0")
        if limit <= 0 or min_view < 0 or min_like < 0 or scan_max < 0:
            raise ValueError
    except ValueError:
        label.config(text="数量填正整数，浏览/点赞阈值填非负整数或留空，扫描上限填 0 或正整数")
        return
    only_illust = var_only_illust.get()

    try:
        config.save_download_dir(out_dir)
    except OSError as exc:
        label.config(text=f"保存下载目录失败：{exc}")
        return

    while not panel_queue.empty():
        panel_queue.get_nowait()
    stop_event.clear()

    log_box.config(state="normal")
    log_box.delete("1.0", "end")
    log_box.config(state="disabled")
    preview_label.config(image="", text="预览")
    progress["value"] = 0
    progress["maximum"] = limit

    btn_start.config(state="disabled")
    btn_stop.config(state="normal")
    label.config(text=f"开始：{source}，目标 {limit} 个")

    log = SessionLog(panel_queue)
    task_thread = threading.Thread(
        target=worker,
        args=(log, source, value, limit, min_view, min_like, out_dir, only_illust, scan_max),
        daemon=True,
    )
    task_thread.start()


def on_stop():
    stop_event.set()
    btn_stop.config(state="disabled")
    label.config(text="正在停止，等当前请求结束…")


def poll():
    """主线程每 100ms 检查队列，更新界面。"""
    try:
        while True:
            kind, payload = panel_queue.get_nowait()
            if kind == "image":
                show_preview(payload)
                continue
            if kind == "count":
                progress["value"] = payload
                continue
            label.config(text=payload)
            log_box.config(state="normal")
            log_box.insert("end", payload + "\n")
            log_box.see("end")
            log_box.config(state="disabled")
            if kind == "done":
                btn_start.config(state="normal")
                btn_stop.config(state="disabled")
    except queue.Empty:
        pass
    root.after(100, poll)


def wait_for_task():
    """关闭窗口前等后台线程把进度保存完，最多等 20 秒。"""
    if task_thread is not None and task_thread.is_alive() and time.monotonic() < close_deadline:
        root.after(200, wait_for_task)
        return
    root.destroy()


def on_close():
    global close_deadline
    if task_thread is not None and task_thread.is_alive():
        close_deadline = time.monotonic() + 20
        stop_event.set()
        btn_start.config(state="disabled")
        btn_stop.config(state="disabled")
        label.config(text="正在停止并保存进度…")
        root.after(200, wait_for_task)
    else:
        root.destroy()


def main():
    global root, var_source, entry_label, entry_word, entry_limit, entry_view
    global entry_like, entry_scan, var_only_illust, entry_dir, label, progress
    global log_box, preview_label, btn_start, btn_stop

    root = tk.Tk()
    root.title("pixiv 原图下载")
    root.geometry("1000x720")
    root.protocol("WM_DELETE_WINDOW", on_close)

    # 来源 + 输入 + 开始/停止
    source_row = tk.Frame(root)
    source_row.pack(fill="x", padx=10, pady=(8, 0))

    tk.Label(source_row, text="来源").pack(side="left")
    var_source = tk.StringVar(value=config.SOURCE_SEARCH)
    combo_source = ttk.Combobox(
        source_row, textvariable=var_source, state="readonly", values=config.SOURCES, width=10
    )
    combo_source.pack(side="left", padx=6)
    combo_source.bind("<<ComboboxSelected>>", on_source_change)

    entry_label = tk.Label(source_row, text="关键词")
    entry_label.pack(side="left")
    entry_word = tk.Entry(source_row)
    entry_word.pack(side="left", fill="x", expand=True, padx=6)

    tk.Label(source_row, text="数量").pack(side="left")
    entry_limit = tk.Entry(source_row, width=5)
    entry_limit.insert(0, "20")
    entry_limit.pack(side="left", padx=6)

    btn_start = tk.Button(source_row, text="开始", command=on_click)
    btn_start.pack(side="left")
    btn_stop = tk.Button(source_row, text="停止", command=on_stop, state="disabled")
    btn_stop.pack(side="left", padx=(4, 0))

    # 筛选条件
    filter_row = tk.Frame(root)
    filter_row.pack(fill="x", padx=10, pady=(6, 0))

    tk.Label(filter_row, text="最低浏览").pack(side="left")
    entry_view = tk.Entry(filter_row, width=7)
    entry_view.pack(side="left", padx=6)

    tk.Label(filter_row, text="最低赞").pack(side="left")
    entry_like = tk.Entry(filter_row, width=7)
    entry_like.pack(side="left", padx=6)

    tk.Label(filter_row, text="扫描上限").pack(side="left")
    entry_scan = tk.Entry(filter_row, width=8)
    entry_scan.insert(0, "0")
    entry_scan.pack(side="left", padx=6)
    tk.Label(filter_row, text="（0 = 不限）").pack(side="left")

    var_only_illust = tk.BooleanVar(value=True)
    tk.Checkbutton(filter_row, text="只要插画（排除漫画）", variable=var_only_illust).pack(
        side="left", padx=(10, 0)
    )

    # 下载目录
    dir_row = tk.Frame(root)
    dir_row.pack(fill="x", padx=10, pady=(6, 0))

    tk.Label(dir_row, text="下载目录").pack(side="left")
    entry_dir = tk.Entry(dir_row)
    entry_dir.pack(side="left", fill="x", expand=True, padx=6)
    tk.Button(dir_row, text="浏览…", command=choose_dir).pack(side="left")
    tk.Button(dir_row, text="打开文件夹", command=open_folder).pack(side="left", padx=(4, 0))

    try:
        entry_dir.insert(0, config.load_config().get("download_dir", ""))
    except Exception:
        pass

    label = tk.Label(root, text="选择来源后点开始", anchor="w")
    label.pack(fill="x", padx=10, pady=(6, 0))

    progress = ttk.Progressbar(root, mode="determinate", maximum=100)
    progress.pack(fill="x", padx=10, pady=(4, 0))

    # 日志 + 预览
    body = tk.Frame(root)
    body.pack(fill="both", expand=True, padx=10, pady=8)

    log_box = scrolledtext.ScrolledText(body, height=18, state="disabled", wrap="word")
    log_box.pack(side="left", fill="both", expand=True)

    right = tk.Frame(body, width=410)
    right.pack(side="left", fill="y", padx=(10, 0))
    right.pack_propagate(False)

    preview_label = tk.Label(right, text="预览", relief="sunken", anchor="center")
    preview_label.pack(fill="both", expand=True)

    root.after(100, poll)
    root.mainloop()
