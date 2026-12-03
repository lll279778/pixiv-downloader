"""路径、运行参数和配置读写。"""
import json
import os
import sys

# 打包成 exe 后 __file__ 指向临时解压目录，配置和数据库要放在 exe 旁边
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DB_PATH = os.path.join(BASE_DIR, "pixiv.db")
LOG_DIR = os.path.join(BASE_DIR, "logs")

HEADERS = {
    "Referer": "https://www.pixiv.net/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
}

# 超时和重试
CONNECT_TIMEOUT = 20       # 建立连接最长秒数（代理节点慢时需要放宽）
READ_TIMEOUT = 30          # 读取响应最长秒数
API_RETRIES = 3            # API 请求最多尝试次数
REQUEST_RETRIES = 3        # 单张图片最多尝试次数
RETRY_BASE_DELAY = 1.0     # 重试基础等待秒数，之后指数增长
RETRY_MAX_DELAY = 30.0     # 单次等待上限

# 限速
IMAGE_INTERVAL = 0.5       # 每张图之间的间隔
PAGE_INTERVAL = 0.5        # 翻页之间的间隔
API_INTERVAL = 1.5         # 任意两次 API 请求之间的最小间隔，避免连发触发 429

# 限流保护
RATE_LIMIT_COOLDOWN = 300  # 碰到 429 后全局冷却多少秒（pixiv 配额恢复通常要更久）
MAX_CONSECUTIVE_IMAGE_FAILURES = 5  # 图片连续失败多少次就停任务

# 搜索范围：默认标签 + 标题/说明，按作品 ID 去重后取并集。
# 只搜标签会漏掉标题或说明里带关键词的作品，只留一项可以省请求。
# 界面上可以关掉其中一种，worker 按用户的选择传入。
SEARCH_TARGETS = ("partial_match_for_tags", "title_and_caption")

# 作品类型：界面上对应「插画」「漫画」两个勾选，至少选一种。
TYPE_ILLUST = "illust"
TYPE_MANGA = "manga"
TYPES = (TYPE_ILLUST, TYPE_MANGA)

# 搜索接口单次查询最多能翻到约 5000 个作品（offset 再大就返回空）。
# 所以按月切时间窗，每个窗单独享受这个额度；某个窗超过额度就再二分。
SEGMENT_LIMIT = 5000       # 单个时间窗可扫描的作品数上限
MAX_EMPTY_MONTHS = 24      # 连续多少个空月份后认为更早的作品不存在
FIRST_YEAR = 2005          # 再早就没有作品了，兜底停止

SOURCE_SEARCH = "关键词搜索"
SOURCE_USER = "画师 ID"
SOURCE_BOOKMARKS = "我的收藏"
SOURCES = [SOURCE_SEARCH, SOURCE_USER, SOURCE_BOOKMARKS]


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_settings(**updates):
    """把界面上的选择写回 config.json，下次启动沿用；未知字段原样保留。"""
    cfg = load_config()
    cfg.update(updates)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def save_download_dir(out_dir):
    """兼容旧调用：只改下载目录。"""
    save_settings(download_dir=out_dir)


def proxy_dict(cfg):
    """config.json 里的 proxy 字段，例如 http://127.0.0.1:7890；没填返回 None。"""
    proxy = (cfg.get("proxy") or "").strip()
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}
