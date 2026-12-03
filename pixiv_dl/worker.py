"""下载任务：过滤、去重、下载、进度记录与断点续扫。"""
import os
import threading
import time

from . import config
from .api import fetch_image, iter_source, login, original_urls
from .storage import (
    clear_cursor,
    cursor_key,
    get_cursor,
    init_db,
    is_downloaded,
    save_cursor,
    save_illust,
)

stop_event = threading.Event()


def download_detail(illust, out_dir, log, proxies=None):
    """下载插画对象的全部原图，返回 (成功页数, 已落盘的文件列表)。

    先写 .part 再原子替换，避免中途退出留下半张图。
    """
    count = 0
    paths = []
    urls = original_urls(illust)
    total = len(urls)
    for page, url in enumerate(urls):
        if stop_event.is_set():
            break
        ext = url.rsplit(".", 1)[-1]
        path = os.path.join(out_dir, f"{illust.id}_p{page}.{ext}")
        if os.path.exists(path):
            count += 1
            paths.append(path)
            continue
        response = fetch_image(url, log, proxies)
        if response is None:
            log.write(f"  放弃：作品 {illust.id} 第 {page} 页")
            continue
        tmp = path + ".part"
        try:
            with open(tmp, "wb") as f:
                f.write(response.content)
            os.replace(tmp, path)
        except OSError as exc:
            log.write(f"  写入失败：{exc}")
            try:
                os.remove(tmp)
            except OSError:
                pass
            continue
        count += 1
        paths.append(path)
        if total > 1:
            log.write(f"  第 {page + 1}/{total} 页完成")
        time.sleep(config.IMAGE_INTERVAL)
    return count, paths


def worker(log, source, value, limit, min_view, min_like, out_dir, only_illust, scan_max):
    """后台线程：不碰 tkinter 控件，只通过 log 发消息。"""
    key = cursor_key(source, value)
    state = {}
    stopped = False
    failed_ids = []

    try:
        log.write(f"日志文件：{log.path}")
        log.write("正在登录…")
        api, proxies = login(log)
        os.makedirs(out_dir, exist_ok=True)
        init_db()

        cursor = get_cursor(key)
        if cursor:
            state.update(cursor)
            log.write("找到上次未完成的扫描进度，准备续扫")

        existing = set(os.listdir(out_dir))
        log.write(f"来源：{source}，下载到 {out_dir}")
        downloaded = 0
        skipped = 0
        filtered = 0
        failed = 0
        scanned = 0
        scan_reached = False

        for illust in iter_source(api, source, value, only_illust, log, state):
            if stop_event.is_set():
                stopped = True
                break
            if downloaded >= limit:
                break
            if scan_max > 0 and scanned >= scan_max:
                scan_reached = True
                break
            scanned += 1
            if scanned % 100 == 0:
                log.write(f"已扫描 {scanned} 个，已下载 {downloaded} 个…")

            if only_illust and getattr(illust, "type", None) == "manga":
                filtered += 1
                continue

            # 数据库有记录、且当前下载目录里确实有文件，才算真的下载过
            prefix = f"{illust.id}_p"
            if is_downloaded(illust.id) and any(n.startswith(prefix) for n in existing):
                skipped += 1
                log.detail(f"跳过已下载：{illust.id}")
                continue

            # 搜索结果本身就是完整插画对象，自带浏览/点赞和原图地址，无需再请求详情
            view = getattr(illust, "total_view", None) or 0
            like = getattr(illust, "total_bookmarks", None) or 0
            if view < min_view or like < min_like:
                filtered += 1
                log.detail(f"不达标跳过：{illust.title}（浏览 {view} / 赞 {like}）")
                continue

            log.write(f"下载 {downloaded + 1}/{limit}：{illust.title}（浏览 {view} / 赞 {like}）")
            pages, paths = download_detail(illust, out_dir, log, proxies)
            if not paths:
                if stop_event.is_set():
                    break   # 被停止时没下完，不算失败
                failed += 1
                failed_ids.append(illust.id)
                log.write(f"没有可用的原图地址：{illust.id}")
                continue
            save_illust(illust, pages)
            existing.update(paths)
            downloaded += 1
            log.send("count", downloaded)
            log.send("image", paths[0])

    except Exception as exc:
        if state:
            save_cursor(key, state)
        message = f"出错：{type(exc).__name__}: {exc}"
        if state:
            message += "（进度已保存，下次点开始会继续）"
        log.write(message)
        log.write(log.summary())
        log.send("done", message)
        return

    stats = (
        f"下载 {downloaded} 个，跳过已下载 {skipped} 个，"
        f"不达标 {filtered} 个，无原图 {failed} 个，共扫描 {scanned} 个"
    )
    if failed_ids:
        shown = "、".join(str(i) for i in failed_ids[:20])
        more = " 等" if len(failed_ids) > 20 else ""
        log.write(f"无原图的作品 ID：{shown}{more}")

    if stopped:
        save_cursor(key, state)
        where = ""
        if state.get("year") and state.get("month"):
            where = f" {state['year']}-{state['month']:02d} 继续扫描"
        elif state.get("page_url"):
            where = "上次的翻页位置继续扫描"
        message = f"已停止：{stats}"
        if where:
            message += f"。进度已保存，下次点开始会从{where}"
    else:
        clear_cursor(key)
        message = f"完成：{stats}"
        if downloaded < limit and scan_reached:
            message += f"。扫描达到上限 {scan_max}，可调大或设为 0 不限"

    log.write(message)
    log.write(log.summary())
    log.send("done", message)
