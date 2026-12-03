"""下载任务：过滤、去重、下载、进度记录与断点续扫。"""
import os
import threading
import time

from . import config
from .api import (
    RateLimited,
    cooldown_remaining,
    fetch_image,
    iter_source,
    login,
    original_urls,
)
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
    """下载插画对象的全部原图，返回 (成功页数, 已落盘文件列表, 统计)。

    单页作品直接平铺为 {id}_p0.ext；多页作品放进 {id}/ 文件夹，避免几十页散落。
    先写 .part 再原子替换，避免中途退出留下半张图。
    existing 是复用的已有文件，failed 是没下到的页数。
    """
    count = 0
    paths = []
    info = {"existing": 0, "failed": 0}
    urls = original_urls(illust)
    total = len(urls)
    folder = None
    if total > 1:
        folder = os.path.join(out_dir, str(illust.id))
        os.makedirs(folder, exist_ok=True)
    for page, url in enumerate(urls):
        if stop_event.is_set():
            break
        ext = url.rsplit(".", 1)[-1]
        if folder:
            path = os.path.join(folder, f"p{page}.{ext}")
        else:
            path = os.path.join(out_dir, f"{illust.id}_p{page}.{ext}")
        if os.path.exists(path):
            count += 1
            paths.append(path)
            info["existing"] += 1
            continue
        tmp = path + ".part"
        if not fetch_image(url, log, proxies, tmp):
            info["failed"] += 1
            log.write(f"  放弃：作品 {illust.id} 第 {page} 页")
            continue
        try:
            os.replace(tmp, path)
        except OSError as exc:
            log.write(f"  写入失败：{exc}")
            continue
        count += 1
        paths.append(path)
        if total > 1:
            log.write(f"  第 {page + 1}/{total} 页完成")
        time.sleep(config.IMAGE_INTERVAL)
    return count, paths, info


def worker(
    log, source, value, limit, min_view, min_like, out_dir, types, scan_max,
    targets, web_supplement=True,
):
    """后台线程：不碰 tkinter 控件，只通过 log 发消息。"""
    types = set(types)
    key = cursor_key(source, value, types)
    state = {}
    stopped = False
    failed_ids = []
    no_url_ids = []

    try:
        log.write(f"日志文件：{log.path}")
        remain = cooldown_remaining()
        if remain > 0:
            raise RateLimited(
                f"上次请求触发了限流，还需冷却约 {int(remain) + 1} 秒才能开始"
            )
        log.write("正在登录…")
        api, proxies = login(log)
        os.makedirs(out_dir, exist_ok=True)
        init_db()

        cursor = get_cursor(key)
        if cursor:
            state.update(cursor)
            log.write("找到上次未完成的扫描进度，准备续扫")

        existing = set(os.listdir(out_dir))
        type_names = {"illust": "插画", "manga": "漫画"}
        picked = "、".join(type_names.get(t, t) for t in sorted(types))
        if source == config.SOURCE_SEARCH:
            target_names = {"partial_match_for_tags": "标签", "title_and_caption": "标题/说明"}
            picked += "；搜索范围：" + "、".join(target_names.get(t, t) for t in targets)
            picked += "；网页补充：" + ("开" if web_supplement else "关")
        log.write(f"类型：{picked}")
        log.write(f"来源：{source}，下载到 {out_dir}")
        downloaded = 0
        skipped = 0
        type_filtered = 0
        filtered = 0
        failed = 0
        no_url = 0
        scanned = 0
        scan_reached = False

        for illust in iter_source(
            api, source, value, types, targets, log, state, web_supplement
        ):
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

            kind = getattr(illust, "type", None) or config.TYPE_ILLUST
            if kind not in types:
                type_filtered += 1
                log.detail(f"类型不符跳过：{illust.id}（{kind}）")
                continue

            # 数据库有记录、且当前下载目录里确实有文件（平铺或 {id}/ 文件夹），才算真的下载过
            prefix = f"{illust.id}_p"
            if is_downloaded(illust.id) and (
                any(n.startswith(prefix) for n in existing)
                or os.path.isdir(os.path.join(out_dir, str(illust.id)))
            ):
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
            pages, paths, info = download_detail(illust, out_dir, log, proxies)
            if not paths:
                if stop_event.is_set():
                    break   # 被停止时没下完，不算失败
                if info["failed"]:
                    failed += 1
                    failed_ids.append(illust.id)
                    log.write(f"下载失败（{info['failed']} 页没下到）：{illust.id}")
                else:
                    no_url += 1
                    no_url_ids.append(illust.id)
                    log.write(f"没有可用的原图地址：{illust.id}")
                continue
            if info["failed"]:
                log.write(f"  部分页失败：作品 {illust.id} 有 {info['failed']} 页没下到")
            if info["existing"]:
                log.write(f"  复用已有文件：{info['existing']} 张")
            save_illust(illust, pages)
            existing.update(paths)
            downloaded += 1
            log.send("count", downloaded)
            log.send("image", paths[0])

    except RateLimited as exc:
        if state:
            save_cursor(key, state)
        message = f"已暂停：{exc}"
        if state:
            message += "（进度已保存，稍后再点开始）"
        log.write(message)
        log.write(log.summary())
        log.send("done", message)
        return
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
        f"类型不符 {type_filtered} 个，不达标 {filtered} 个，"
        f"下载失败 {failed} 个，无原图 {no_url} 个，共扫描 {scanned} 个"
    )
    if failed_ids:
        shown = "、".join(str(i) for i in failed_ids[:20])
        more = " 等" if len(failed_ids) > 20 else ""
        log.write(f"下载失败的作品 ID：{shown}{more}")
    if no_url_ids:
        shown = "、".join(str(i) for i in no_url_ids[:20])
        more = " 等" if len(no_url_ids) > 20 else ""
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
