"""pixiv 原图下载器 —— 图形界面版。

按关键词搜索，下载原图到本地，元数据存 SQLite，已下载的自动跳过。
"""
import json
import os
import queue
import sqlite3
import threading
import time
import tkinter as tk
from tkinter import scrolledtext

import requests
from pixivpy3 import AppPixivAPI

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


# ---------- 配置与登录 ----------

def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def login():
    cfg = load_config()
    api = AppPixivAPI()
    api.auth(refresh_token=cfg["refresh_token"])
    return api, cfg["download_dir"]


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
    if illust.meta_pages:
        return [p.image_urls["original"] for p in illust.meta_pages]
    return [illust.meta_single_page["original_image_url"]]


def download_one(api, illust, out_dir, log):
    detail = api.illust_detail(illust.id)
    illust = detail.illust
    count = 0
    for page, url in enumerate(original_urls(illust)):
        ext = url.rsplit(".", 1)[-1]
        path = os.path.join(out_dir, f"{illust.id}_p{page}.{ext}")
        if os.path.exists(path):
            count += 1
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
        time.sleep(IMAGE_INTERVAL)
    return count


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

def worker(word, limit):
    """后台线程：不碰 tkinter 控件，只往队列发消息。"""
    def log(text):
        msg_queue.put(("progress", text))

    try:
        log("正在登录…")
        api, out_dir = login()
        os.makedirs(out_dir, exist_ok=True)
        init_db()

        log(f"正在搜索：{word}")
        downloaded = 0
        skipped = 0
        # 已下载的会跳过，所以多扫描一些作品来凑够数量
        for illust in iter_search(api, word, limit * 5):
            if downloaded >= limit:
                break
            if is_downloaded(illust.id):
                skipped += 1
                log(f"跳过已下载：{illust.id}")
                continue
            log(f"下载 {downloaded + 1}/{limit}：{illust.title}")
            pages = download_one(api, illust, out_dir, log)
            save_illust(illust, pages)
            downloaded += 1

        msg_queue.put(("done", f"完成：新下载 {downloaded} 个，跳过 {skipped} 个"))
    except Exception as exc:
        msg_queue.put(("done", f"出错：{type(exc).__name__}: {exc}"))


# ---------- 界面 ----------

def on_click():
    word = entry_word.get().strip()
    if not word:
        label.config(text="请先输入关键词")
        return
    try:
        limit = int(entry_limit.get().strip())
        if limit <= 0:
            raise ValueError
    except ValueError:
        label.config(text="数量要填正整数")
        return

    while not msg_queue.empty():
        msg_queue.get_nowait()

    log_box.config(state="normal")
    log_box.delete("1.0", "end")
    log_box.config(state="disabled")

    btn.config(state="disabled")
    label.config(text=f"开始：{word}，目标 {limit} 个")
    threading.Thread(target=worker, args=(word, limit), daemon=True).start()


def poll():
    """主线程每 100ms 检查队列，更新界面。"""
    try:
        while True:
            kind, text = msg_queue.get_nowait()
            label.config(text=text)
            log_box.config(state="normal")
            log_box.insert("end", text + "\n")
            log_box.see("end")
            log_box.config(state="disabled")
            if kind == "done":
                btn.config(state="normal")
    except queue.Empty:
        pass
    root.after(100, poll)


root = tk.Tk()
root.title("pixiv 原图下载")
root.geometry("620x460")

top = tk.Frame(root)
top.pack(fill="x", padx=10, pady=8)

tk.Label(top, text="关键词").pack(side="left")
entry_word = tk.Entry(top)
entry_word.pack(side="left", fill="x", expand=True, padx=6)

tk.Label(top, text="数量").pack(side="left")
entry_limit = tk.Entry(top, width=6)
entry_limit.insert(0, "20")
entry_limit.pack(side="left", padx=6)

btn = tk.Button(top, text="开始", command=on_click)
btn.pack(side="left")

label = tk.Label(root, text="输入关键词后点开始", anchor="w")
label.pack(fill="x", padx=10)

log_box = scrolledtext.ScrolledText(root, height=16, state="disabled", wrap="word")
log_box.pack(fill="both", expand=True, padx=10, pady=8)

root.after(100, poll)
root.mainloop()