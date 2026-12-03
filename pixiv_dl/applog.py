"""会话日志：界面消息 + 落盘日志 + 计数统计。"""
import os
import queue
import threading
from datetime import date, datetime

from . import config


class SessionLog:
    """一次下载任务的日志。界面拿 queue，磁盘拿 logs/日期.log。"""

    def __init__(self, panel_queue=None):
        self.queue = panel_queue if panel_queue is not None else queue.Queue()
        self.lock = threading.Lock()
        os.makedirs(config.LOG_DIR, exist_ok=True)
        self.path = os.path.join(config.LOG_DIR, f"{date.today():%Y-%m-%d}.log")
        self.stats = {"api_requests": 0, "api_errors": 0, "images": 0, "image_errors": 0}
        with self.lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} 新任务 =====\n")

    def write(self, text):
        """写一行日志：带时间戳落盘，同时推给界面。"""
        stamp = datetime.now().strftime("%H:%M:%S")
        self.queue.put(("progress", text))
        with self.lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(f"[{stamp}] {text}\n")

    def detail(self, text):
        """只落盘、不推界面，用于逐条跳过这类刷屏信息。"""
        stamp = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(f"[{stamp}] {text}\n")

    def send(self, kind, payload):
        """给界面的非日志消息：count / image / done。"""
        self.queue.put((kind, payload))

    def count(self, key, n=1):
        with self.lock:
            self.stats[key] = self.stats.get(key, 0) + n

    def summary(self):
        s = self.stats
        text = (
            f"本次请求 {s['api_requests']} 次（失败 {s['api_errors']}），"
            f"获取图片 {s['images']} 张（失败 {s['image_errors']}）"
        )
        if s.get("web_requests"):
            text += (
                f"，网页接口 {s['web_requests']} 次"
                f"（失败 {s.get('web_errors', 0)}）"
            )
        return text
