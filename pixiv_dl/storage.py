"""SQLite：作品记录 + 扫描进度。"""
import sqlite3

from . import config


def _connect():
    return sqlite3.connect(config.DB_PATH)


def init_db():
    conn = _connect()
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
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scan_state (
            source_key TEXT PRIMARY KEY,
            year INTEGER,
            month INTEGER,
            page_url TEXT,
            updated_at TEXT
        )
        """
    )
    cols = [row[1] for row in conn.execute("PRAGMA table_info(illusts)")]
    if "downloaded_at" not in cols:
        conn.execute("ALTER TABLE illusts ADD COLUMN downloaded_at TEXT")
    conn.commit()
    conn.close()


def is_downloaded(illust_id):
    conn = _connect()
    row = conn.execute("SELECT 1 FROM illusts WHERE id = ?", (illust_id,)).fetchone()
    conn.close()
    return row is not None


def save_illust(illust, pages):
    conn = _connect()
    conn.execute(
        "INSERT OR REPLACE INTO illusts "
        "(id, title, user_name, page_count, downloaded_at) "
        "VALUES (?, ?, ?, ?, datetime('now', 'localtime'))",
        (illust.id, illust.title, illust.user.name, pages),
    )
    conn.commit()
    conn.close()


# ---------- 断点续扫 ----------

def cursor_key(source, value, types=None):
    """同一来源 + 同一个关键词/画师才算同一条进度。

    画师/收藏的翻页地址里带 type 参数，所以类型选择也计入 key：
    换了类型重新从头扫，避免拿旧 type 的翻页地址继续。
    """
    key = f"{source}|{value or 'me'}"
    if types and source != config.SOURCE_SEARCH:
        key += "|" + ",".join(sorted(types))
    return key


def get_cursor(key):
    conn = _connect()
    row = conn.execute(
        "SELECT year, month, page_url FROM scan_state WHERE source_key = ?", (key,)
    ).fetchone()
    conn.close()
    if row is None:
        return None
    state = {"year": row[0], "month": row[1], "page_url": row[2]}
    return {k: v for k, v in state.items() if v is not None}


def save_cursor(key, state):
    """没有有效进度就不写，避免留下空记录。"""
    if not state.get("year") and not state.get("page_url"):
        return
    conn = _connect()
    conn.execute(
        "INSERT OR REPLACE INTO scan_state "
        "(source_key, year, month, page_url, updated_at) "
        "VALUES (?, ?, ?, ?, datetime('now', 'localtime'))",
        (key, state.get("year"), state.get("month"), state.get("page_url")),
    )
    conn.commit()
    conn.close()


def clear_cursor(key):
    conn = _connect()
    conn.execute("DELETE FROM scan_state WHERE source_key = ?", (key,))
    conn.commit()
    conn.close()
