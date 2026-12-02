"""pixiv 原图下载器 —— 图形界面版。

按关键词搜索，按浏览量/点赞数筛选，下载原图到本地，
元数据存 SQLite，已下载的自动跳过，下载后右侧预览。
"""
import json
import os
import queue
import sqlite3
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, scrolledtext

import requests
from pixivpy3 import AppPixivAPI

try:
    from PIL import Image, ImageTk
    PIL_OK = True
except ImportError:
    PIL_OK = False

# 打包成 exe 后 __file__ 指向临时解压目录，配置和数据库要放在 exe 旁边
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DB_PATH = os.path.join(BASE_DIR, "pixiv.db")

HEADERS = {
    "Referer": "https://www.pixiv.net/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
}

REQUEST_TIMEOUT = 30   # 单次请求最长等待秒数
IMAGE_INTERVAL = 0.5   # 每张图之间的间隔，防止请求过快
PAGE_INTERVAL = 0.5    # 翻页之间的间隔

msg_queue = queue.Queue()
preview_photo = None   # 必须保留引用，否则图片会被 Python 回收


# ---------- 配置与登录 ----------

def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def login():
    if not os.path.exists(CONFIG_PATH):
        raise RuntimeError(
            "找不到 config.json，请把 config.example.json 复制为 config.json 并填入 refresh_token"
        )
    cfg = load_config()
    api = AppPixivAPI()
    api.auth(refresh_token=cfg["refresh_token"])
    return api, cfg["download_dir"]


def save_download_dir(out_dir):
    """把新的下载目录写回 config.json，下次启动还是它。"""
    cfg = load_config()
    cfg["download_dir"] = out_dir
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


# ---------- 搜索 ----------

def iter_search(api, word, limit):
    """按关键词逐页产出作品，最多 limit 个。"""
    result = api.search_illust(word=word)
    count = 0
    while result is not None and result.illusts and count < limit:
        for illust in result.illusts:
            if count >= limit:
                return
            count += 1
            yield illust
        if result.next_url is None:
            return
        time.sleep(PAGE_INTERVAL)
        result = api.search_illust(**api.parse_qs(result.next_url))


# ---------- 下载 ----------

def original_urls(illust):
    pages = getattr(illust, "meta_pages", None) or []
    if pages:
        return [p.image_urls["original"] for p in pages]
    single = getattr(illust, "meta_single_page", None) or {}
    url = single.get("original_image_url")
    return [url] if url else []


def download_detail(api, illust, out_dir, log):
    """下载插画对象的全部原图，返回 (成功页数, 已落盘的文件列表)。"""
    count = 0
    paths = []
    for page, url in enumerate(original_urls(illust)):
        ext = url.rsplit(".", 1)[-1]
        path = os.path.join(out_dir, f"{illust.id}_p{page}.{ext}")
        if os.path.exists(path):
            count += 1
            paths.append(path)
            continue
        try:
            r = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            log(f"  请求失败：作品 {illust.id} 第 {page} 页（{exc}）")
            continue
        if r.status_code != 200:
            log(f"  下载失败：作品 {illust.id} 第 {page} 页，HTTP {r.status_code}")
            continue
        with open(path, "wb") as f:
            f.write(r.content)
        count += 1
        paths.append(path)
        time.sleep(IMAGE_INTERVAL)
    return count, paths


# ---------- 数据库 ----------

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS illusts (
            id INTEGER PRIMARY KEY,
            title TEXT,
            user_name TEXT,
            page_count INTEGER,
            downloaded_at TEXT
        )
        """
    )
    cols = [row[1] for row in conn.execute("PRAGMA table_info(illusts)")]
    if "downloaded_at" not in cols:
        conn.execute("ALTER TABLE illusts ADD COLUMN downloaded_at TEXT")
    conn.commit()
    conn.close()


def is_downloaded(illust_id):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT 1 FROM illusts WHERE id = ?", (illust_id,)).fetchone()
    conn.close()
    return row is not None


def save_illust(illust, pages):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT OR REPLACE INTO illusts "
        "(id, title, user_name, page_count, downloaded_at) "
        "VALUES (?, ?, ?, ?, datetime('now', 'localtime'))",
        (illust.id, illust.title, illust.user.name, pages),
    )
    conn.commit()
    conn.close()


# ---------- 后台任务 ----------

def worker(word, limit, min_view, min_like, out_dir, only_illust, scan_max):
    """后台线程：不碰 tkinter 控件，只往队列发消息。"""
    def log(text):
        msg_queue.put(("progress", text))

    try:
        log("正在登录…")
        api, _ = login()
        os.makedirs(out_dir, exist_ok=True)
        init_db()

        existing = set(os.listdir(out_dir))
        log(f"正在搜索：{word}，下载到 {out_dir}")
        downloaded = 0
        skipped = 0
        filtered = 0
        failed = 0
        scanned = 0
        # 有筛选和去重，实际要扫描的作品数可能远多于下载数
        scan_limit = max(scan_max, limit)

        for illust in iter_search(api, word, scan_limit):
            if downloaded >= limit:
                break
            scanned += 1
            if scanned % 100 == 0:
                log(f"已扫描 {scanned} 个，已下载 {downloaded} 个…")

            if only_illust and getattr(illust, "type", None) == "manga":
                filtered += 1
                continue

            # 数据库有记录、且当前下载目录里确实有文件，才算真的下载过
            prefix = f"{illust.id}_p"
            if is_downloaded(illust.id) and any(n.startswith(prefix) for n in existing):
                skipped += 1
                log(f"跳过已下载：{illust.id}")
                continue

            # 搜索结果本身就是完整插画对象，自带浏览/点赞和原图地址，无需再请求详情
            view = getattr(illust, "total_view", None) or 0
            like = getattr(illust, "total_bookmarks", None) or 0
            if view < min_view or like < min_like:
                filtered += 1
                log(f"不达标跳过：{illust.title}（浏览 {view} / 赞 {like}）")
                continue

            log(f"下载 {downloaded + 1}/{limit}：{illust.title}（浏览 {view} / 赞 {like}）")
            pages, paths = download_detail(api, illust, out_dir, log)
            if not paths:
                failed += 1
                log(f"没有可用的原图地址：{illust.id}")
                continue
            save_illust(illust, pages)
            existing.update(paths)
            downloaded += 1
            msg_queue.put(("image", paths[0]))

        hint = ""
        if downloaded < limit and scanned >= scan_limit:
            hint = f"。扫描达到上限 {scan_limit}，可降低阈值或调大「最多扫描」"
        msg_queue.put((
            "done",
            f"完成：下载 {downloaded} 个，跳过已下载 {skipped} 个，"
            f"不达标 {filtered} 个，无原图 {failed} 个，共扫描 {scanned} 个" + hint,
        ))
    except Exception as exc:
        msg_queue.put(("done", f"出错：{type(exc).__name__}: {exc}"))


# ---------- 界面 ----------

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
    path = filedialog.askdirectory(initialdir=entry_dir.get() or BASE_DIR)
    if path:
        entry_dir.delete(0, "end")
        entry_dir.insert(0, path)


def on_click():
    word = entry_word.get().strip()
    if not word:
        label.config(text="请先输入关键词")
        return
    out_dir = entry_dir.get().strip()
    if not out_dir:
        label.config(text="请填写下载目录")
        return
    try:
        limit = int(entry_limit.get().strip() or "20")
        min_view = int(entry_view.get().strip() or "0")
        min_like = int(entry_like.get().strip() or "0")
        scan_max = int(entry_scan.get().strip() or "1000")
        if limit <= 0 or min_view < 0 or min_like < 0 or scan_max <= 0:
            raise ValueError
    except ValueError:
        label.config(text="数量/最多扫描填正整数，浏览/点赞阈值填非负整数或留空")
        return
    only_illust = var_only_illust.get()

    try:
        save_download_dir(out_dir)
    except OSError as exc:
        label.config(text=f"保存下载目录失败：{exc}")
        return

    while not msg_queue.empty():
        msg_queue.get_nowait()

    log_box.config(state="normal")
    log_box.delete("1.0", "end")
    log_box.config(state="disabled")
    preview_label.config(image="", text="预览")

    btn.config(state="disabled")
    label.config(text=f"开始：{word}，目标 {limit} 个")
    threading.Thread(
        target=worker,
        args=(word, limit, min_view, min_like, out_dir, only_illust, scan_max),
        daemon=True,
    ).start()


def poll():
    """主线程每 100ms 检查队列，更新界面。"""
    try:
        while True:
            kind, payload = msg_queue.get_nowait()
            if kind == "image":
                show_preview(payload)
                continue
            label.config(text=payload)
            log_box.config(state="normal")
            log_box.insert("end", payload + "\n")
            log_box.see("end")
            log_box.config(state="disabled")
            if kind == "done":
                btn.config(state="normal")
    except queue.Empty:
        pass
    root.after(100, poll)


root = tk.Tk()
root.title("pixiv 原图下载")
root.geometry("980x640")

top = tk.Frame(root)
top.pack(fill="x", padx=10, pady=8)

tk.Label(top, text="关键词").pack(side="left")
entry_word = tk.Entry(top)
entry_word.pack(side="left", fill="x", expand=True, padx=6)

tk.Label(top, text="数量").pack(side="left")
entry_limit = tk.Entry(top, width=5)
entry_limit.insert(0, "20")
entry_limit.pack(side="left", padx=6)

tk.Label(top, text="最低浏览").pack(side="left")
entry_view = tk.Entry(top, width=7)
entry_view.pack(side="left", padx=6)

tk.Label(top, text="最低赞").pack(side="left")
entry_like = tk.Entry(top, width=7)
entry_like.pack(side="left", padx=6)

btn = tk.Button(top, text="开始", command=on_click)
btn.pack(side="left")

dir_row = tk.Frame(root)
dir_row.pack(fill="x", padx=10)

tk.Label(dir_row, text="下载目录").pack(side="left")
entry_dir = tk.Entry(dir_row)
entry_dir.pack(side="left", fill="x", expand=True, padx=6)
tk.Button(dir_row, text="浏览…", command=choose_dir).pack(side="left")

try:
    entry_dir.insert(0, load_config().get("download_dir", ""))
except Exception:
    pass

opt_row = tk.Frame(root)
opt_row.pack(fill="x", padx=10)

var_only_illust = tk.BooleanVar(value=True)
tk.Checkbutton(opt_row, text="只要插画（排除漫画）", variable=var_only_illust).pack(side="left")

tk.Label(opt_row, text="最多扫描").pack(side="left", padx=(20, 0))
entry_scan = tk.Entry(opt_row, width=8)
entry_scan.insert(0, "1000")
entry_scan.pack(side="left", padx=6)

label = tk.Label(root, text="输入关键词后点开始", anchor="w")
label.pack(fill="x", padx=10)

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
