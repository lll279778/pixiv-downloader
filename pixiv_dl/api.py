"""pixiv API 访问：登录、来源遍历、图片请求，带超时和退避重试。"""
import os
import random
import time
from datetime import date, timedelta
from types import SimpleNamespace
from urllib.parse import quote

import requests
from pixivpy3 import AppPixivAPI, PixivError

from . import config
from .applog import SessionLog


class ApiError(Exception):
    """HTTP 层错误，保留状态码方便区分 429/5xx/401。"""

    def __init__(self, status, body="", retry_after=None):
        super().__init__(f"HTTP {status}: {body[:120]}")
        self.status = status
        self.retry_after = retry_after


class RateLimited(RuntimeError):
    """接口或图床限流，需要冷却一段时间再试。"""


# 全局冷却：429 后一段时间内不再发任何请求
_cooldown_until = 0.0
_consecutive_image_failures = 0
# 登录时记下代理，网页搜索（不走 pixivpy3）也要用同一个
_session_proxies = None


def cooldown_remaining():
    """还要冷却多少秒，0 表示可以请求。"""
    return max(0.0, _cooldown_until - time.monotonic())


def _start_cooldown(seconds, log=None, reason=""):
    """进入冷却，多次触发时取更晚的截止时间。"""
    global _cooldown_until
    _cooldown_until = max(_cooldown_until, time.monotonic() + seconds)
    if log:
        log.write(
            f"{reason}，所有请求暂停 {seconds:.0f} 秒。"
            "冷却期内请勿重新开始任务。"
        )


class RobustPixivAPI(AppPixivAPI):
    """pixivpy3 默认不检查状态码，429 会被当成空结果。这里显式抛出。"""

    def requests_call(self, method, url, headers=None, params=None, data=None, stream=False):
        resp = super().requests_call(method, url, headers, params, data, stream)
        if resp.status_code >= 400:
            try:
                retry_after = float(resp.headers.get("Retry-After") or 0) or None
            except (TypeError, ValueError):
                retry_after = None
            raise ApiError(resp.status_code, resp.text, retry_after)
        return resp


def _sleep(delay):
    time.sleep(delay + random.uniform(0, 0.5))


_last_api_time = 0.0


def _throttle():
    """所有 API 请求之间至少隔 API_INTERVAL 秒，连发是 429 的主因。"""
    global _last_api_time
    wait = config.API_INTERVAL - (time.monotonic() - _last_api_time)
    if wait > 0:
        time.sleep(wait)
    _last_api_time = time.monotonic()


def _network_retryable(message):
    text = message.lower()
    return any(
        key in text
        for key in ("timeout", "timed out", "connection", "reset", "max retries", "eof", "temporarily")
    )


def call_api(log, fn, *args, **kwargs):
    """调用一个 pixiv API 方法：记录次数，429/5xx/网络错误指数退避重试。"""
    delay = config.RETRY_BASE_DELAY
    for attempt in range(1, config.API_RETRIES + 1):
        _throttle()
        log.count("api_requests")
        try:
            return fn(*args, **kwargs)
        except ApiError as exc:
            log.count("api_errors")
            if exc.status in (401, 403):
                raise RuntimeError(
                    f"登录凭据失效（HTTP {exc.status}），请按 README 重新获取 refresh_token"
                ) from exc
            if exc.status == 429:
                # 429 重试只会让限流更久，直接进入全局冷却；冷却不短于本地配置
                wait = max(exc.retry_after or 0, config.RATE_LIMIT_COOLDOWN)
                _start_cooldown(wait, log, "接口返回 429（Rate Limit）")
                raise RateLimited(
                    f"接口限流，已暂停约 {int(wait)} 秒，请稍后再开始"
                ) from exc
            if exc.status < 500:
                raise
            if attempt == config.API_RETRIES:
                raise
            wait = delay
        except PixivError as exc:
            log.count("api_errors")
            message = str(exc)
            if "Authentication required" in message or "no password or refresh_token" in message:
                raise
            if not _network_retryable(message):
                raise
            if attempt == config.API_RETRIES:
                raise
            wait = delay
        log.write(
            f"网络波动，{wait:.0f} 秒后自动重试（{attempt}/{config.API_RETRIES - 1}）"
        )
        _sleep(wait)
        delay = min(delay * 2, config.RETRY_MAX_DELAY)
    raise RuntimeError("请求重试次数用尽")


def login(log):
    global _session_proxies
    if not os.path.exists(config.CONFIG_PATH):
        raise RuntimeError(
            "找不到 config.json，请把 config.example.json 复制为 config.json 并填入 refresh_token"
        )
    cfg = config.load_config()
    token = cfg.get("refresh_token", "")
    if not token or token.startswith("在这里"):
        raise RuntimeError("config.json 里的 refresh_token 还是示例值，请填入自己的 token")

    api = RobustPixivAPI()
    proxies = config.proxy_dict(cfg)
    _session_proxies = proxies
    requests_kwargs = {"timeout": (config.CONNECT_TIMEOUT, config.READ_TIMEOUT)}
    if proxies:
        requests_kwargs["proxies"] = proxies
        log.write(f"使用代理：{proxies['https']}")
    else:
        log.write("未配置代理，使用系统/环境代理")
    api.requests_kwargs = requests_kwargs
    try:
        call_api(log, api.auth, refresh_token=token)
    except ApiError as exc:
        if exc.status in (400, 401, 403):
            raise RuntimeError("refresh_token 可能已失效，请按 README 重新获取") from exc
        raise
    except PixivError as exc:
        raise RuntimeError(
            "连接 pixiv 失败。请确认代理软件已开启，并在 config.json 里加上 "
            '"proxy": "http://127.0.0.1:7890"'
        ) from exc
    return api, proxies


# ---------- 图片 ----------

def _retry_after(response):
    try:
        return float(response.headers.get("Retry-After") or 0) or None
    except (TypeError, ValueError):
        return None


def _note_image_failure(log, last):
    """一张图最终失败后调用；连续太多次说明被限流或网络断了。"""
    global _consecutive_image_failures
    _consecutive_image_failures += 1
    if _consecutive_image_failures >= config.MAX_CONSECUTIVE_IMAGE_FAILURES:
        _consecutive_image_failures = 0
        _start_cooldown(
            config.RATE_LIMIT_COOLDOWN,
            log,
            f"图片连续失败 {config.MAX_CONSECUTIVE_IMAGE_FAILURES} 次"
            f"（{last[:80] or '网络错误'}）",
        )
        raise RateLimited("图床连续失败，任务已停止，请稍后再开始")


def _total_from_content_range(value):
    """从 Content-Range: bytes 0-1023/3488331 里取总字节数。"""
    try:
        return int(value.rsplit("/", 1)[1])
    except (AttributeError, ValueError):
        return None


def _remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _download_once(url, tmp_path, log, proxies):
    """发一次请求，把数据续写进 tmp_path。

    返回 (ok, retryable, status)。已有 .part 时带 Range 从断点继续。
    """
    size = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
    headers = dict(config.HEADERS)
    if size:
        headers["Range"] = f"bytes={size}-"
    with requests.get(
        url,
        headers=headers,
        timeout=(config.CONNECT_TIMEOUT, config.READ_TIMEOUT),
        proxies=proxies,
        stream=True,
    ) as response:
        status = response.status_code
        if status == 429:
            wait = max(_retry_after(response) or 0, config.RATE_LIMIT_COOLDOWN)
            _start_cooldown(wait, log, "图床返回 429（Rate Limit）")
            raise RateLimited(f"图床限流，已暂停约 {int(wait)} 秒，请稍后再开始")
        if status == 416:
            # 416 的 Content-Range 是 "bytes */总大小"，相等说明 .part 已完整
            total = _total_from_content_range(
                response.headers.get("Content-Range")
            )
            if total is not None and total == size:
                return True, False, status
            _remove_quietly(tmp_path)
            return False, True, status
        if 500 <= status < 600:
            return False, True, status
        if status == 200:
            mode = "wb"
            if size:
                log.write("  服务器不支持断点续传，从头下载")
            expected = response.headers.get("Content-Length")
        elif status == 206:
            if not size:
                return False, True, status
            mode = "ab"
            log.write(f"  从第 {size} 字节继续下载")
            expected = _total_from_content_range(
                response.headers.get("Content-Range")
            )
        else:
            log.write(f"  图片返回 HTTP {status}，不再重试")
            return False, False, status
        with open(tmp_path, mode) as f:
            for chunk in response.iter_content(64 * 1024):
                if chunk:
                    f.write(chunk)
    got = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
    try:
        expected = int(expected) if expected is not None else None
    except (TypeError, ValueError):
        expected = None
    if expected is not None and got != expected:
        log.write(f"  下载不完整：{got}/{expected} 字节")
        return False, True, status
    if got == 0:
        return False, True, status
    return True, False, status


def fetch_image(url, log, proxies=None, tmp_path=None):
    """流式下载一张图到 tmp_path，断线后用 Range 续传。

    5xx/网络错误退避重试，429 冷却，4xx 直接放弃。成功返回 True。
    """
    global _consecutive_image_failures
    if tmp_path is None:
        raise ValueError("fetch_image 需要 tmp_path")
    delay = config.RETRY_BASE_DELAY
    last = ""
    for attempt in range(1, config.REQUEST_RETRIES + 1):
        try:
            ok, retryable, status = _download_once(url, tmp_path, log, proxies)
        except RateLimited:
            raise
        except requests.RequestException as exc:
            log.count("image_errors")
            last = f"{type(exc).__name__}: {exc}"
            retryable = True
        except OSError as exc:
            log.count("image_errors")
            log.write(f"  写入失败：{exc}")
            return False
        else:
            if ok:
                log.count("images")
                _consecutive_image_failures = 0
                return True
            log.count("image_errors")
            last = f"HTTP {status}"
            if not retryable:
                _remove_quietly(tmp_path)
                return False
        if attempt == config.REQUEST_RETRIES:
            break
        left = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
        suffix = f"，已有 {left} 字节，将续传" if left else ""
        log.write(
            f"  图片下载失败（{last}）{suffix}，{delay:.0f} 秒后自动重试"
            f"（{attempt}/{config.REQUEST_RETRIES - 1}）"
        )
        _sleep(delay)
        delay = min(delay * 2, config.RETRY_MAX_DELAY)
    log.write(f"  重试用尽，放弃这张图（{last}）")
    _note_image_failure(log, last)
    return False


def original_urls(illust):
    if getattr(illust, "web_source", False):
        return illust.get_original_urls()
    pages = getattr(illust, "meta_pages", None) or []
    if pages:
        return [p.image_urls["original"] for p in pages]
    single = getattr(illust, "meta_single_page", None) or {}
    url = single.get("original_image_url")
    return [url] if url else []


# ---------- 网页搜索补充 ----------
# App 接口会把一部分作品（常见于带 loli / コイカツ / BBC 等标签的）标成
# visible=False 直接不返回，但网页搜索仍能看到。这里用公开的网页 AJAX 接口
# 按同样的日期窗口补一遍，补出来的作品在用到时才查详情。

WEB_SEARCH_URL = "https://www.pixiv.net/ajax/search/artworks/"
WEB_ILLUST_URL = "https://www.pixiv.net/ajax/illust/"
WEB_MAX_PAGES = 17        # 网页搜索单个月份最多翻多少页（每页 60 个）
_WEB_MODES = {
    "partial_match_for_tags": "s_tag",
    "title_and_caption": "s_tc",
}
_WEB_TYPES = {0: config.TYPE_ILLUST, 1: config.TYPE_MANGA, 2: "ugoira"}


def _web_get(url, log, params=None):
    """请求网页 AJAX 接口；429 进入全局冷却，其他错误返回 None 不阻塞扫描。"""
    delay = config.RETRY_BASE_DELAY
    for attempt in range(1, 3):
        _throttle()
        log.count("web_requests")
        try:
            response = requests.get(
                url,
                params=params,
                headers=dict(config.HEADERS, Accept="application/json"),
                timeout=(config.CONNECT_TIMEOUT, config.READ_TIMEOUT),
                proxies=_session_proxies,
            )
        except requests.RequestException as exc:
            log.count("web_errors")
            if attempt == 2:
                log.detail(f"网页接口请求失败：{type(exc).__name__}: {exc}")
                return None
            _sleep(delay)
            continue
        if response.status_code == 429:
            wait = max(_retry_after(response) or 0, config.RATE_LIMIT_COOLDOWN)
            _start_cooldown(wait, log, "网页接口返回 429（Rate Limit）")
            raise RateLimited(f"网页接口限流，已暂停约 {int(wait)} 秒，请稍后再开始")
        if response.status_code != 200:
            log.count("web_errors")
            log.detail(f"网页接口 HTTP {response.status_code}：{url}")
            return None
        try:
            data = response.json()
        except ValueError:
            log.count("web_errors")
            log.detail("网页接口返回的不是 JSON")
            return None
        if data.get("error"):
            log.detail(f"网页接口返回错误：{data.get('message')}")
            return None
        return data


def web_search_items(word, target, start, end, log):
    """按时间窗口搜索网页，产出作品条目（没有浏览/点赞数）。"""
    mode = _WEB_MODES.get(target)
    if not mode:
        return
    page = 1
    last_page = 1
    while page <= last_page and page <= WEB_MAX_PAGES:
        params = {
            "word": word,
            "order": "date_d",
            "mode": "all",
            "p": page,
            "s_mode": mode,
            "type": "all",
            "lang": "zh",
            "scd": start.isoformat(),
            "ecd": end.isoformat(),
        }
        data = _web_get(WEB_SEARCH_URL + quote(word, safe=""), log, params)
        if data is None:
            return
        body = data.get("body") or {}
        block = body.get("illustManga") or body.get("illust") or {}
        items = block.get("data") or []
        if page == 1:
            last_page = int(block.get("lastPage") or 1)
            if last_page > WEB_MAX_PAGES:
                log.detail(
                    f"网页搜索 {start} ~ {end} 共 {last_page} 页，只取前 {WEB_MAX_PAGES} 页"
                )
        yield from items
        if not items:
            return
        page += 1


class WebIllust:
    """网页搜索补出来的作品，属性尽量模仿 pixivpy3 的插画对象。

    浏览量和点赞数在 worker 第一次筛选时才请求详情；原图地址在下载时才取。
    这样被阈值过滤掉的作品不会多花详情请求。
    """

    web_source = True

    def __init__(self, item, log):
        self.id = int(item.get("id"))
        self.title = item.get("title") or f"作品 {self.id}"
        self.type = _WEB_TYPES.get(item.get("illustType"), config.TYPE_ILLUST)
        self.user = SimpleNamespace(
            id=int(item.get("userId") or 0),
            name=item.get("userName") or "",
        )
        self._log = log
        self._loaded = False
        self._view = 0
        self._like = 0
        self._original = None
        self._page_count = int(item.get("pageCount") or 1)

    def _load(self):
        if self._loaded:
            return
        self._loaded = True
        data = _web_get(f"{WEB_ILLUST_URL}{self.id}", self._log)
        body = (data or {}).get("body") or {}
        if not body:
            self._log.detail(f"网页详情获取失败：{self.id}，浏览/点赞按 0 处理")
        self._view = int(body.get("viewCount") or 0)
        self._like = int(body.get("bookmarkCount") or 0)
        self._page_count = int(body.get("pageCount") or self._page_count or 1)
        self._original = (body.get("urls") or {}).get("original")

    @property
    def total_view(self):
        self._load()
        return self._view

    @property
    def total_bookmarks(self):
        self._load()
        return self._like

    def get_original_urls(self):
        self._load()
        if self._page_count <= 1:
            return [self._original] if self._original else []
        data = _web_get(f"{WEB_ILLUST_URL}{self.id}/pages", self._log)
        body = (data or {}).get("body") or []
        urls = [
            (p.get("urls") or {}).get("original")
            for p in body
            if isinstance(p, dict)
        ]
        urls = [u for u in urls if u]
        if urls:
            return urls
        # 取多页地址失败时至少把第一页下下来
        return [self._original] if self._original else []


# ---------- 来源遍历 ----------

def iter_source(api, source, value, types, targets, log, state, web_supplement=True):
    """按来源产出作品。state 会被更新，用来断点续扫。

    types/targets 是用户在界面上勾选的作品类型和搜索范围。
    web_supplement 只对关键词搜索有效，用网页搜索补 App 接口漏掉的作品。
    """
    if source == config.SOURCE_SEARCH:
        yield from iter_search(api, value, log, state, targets, web_supplement)
    elif source == config.SOURCE_USER:
        # 只选插画时可以交给服务端过滤，漫画不走服务端（混在一起也没关系，worker 还会再筛）
        illust_type = config.TYPE_ILLUST if set(types) == {config.TYPE_ILLUST} else None
        yield from iter_paged(api, api.user_illusts, log, state, user_id=value, type=illust_type)
    else:
        yield from iter_paged(api, api.user_bookmarks_illust, log, state, user_id=api.user_id)


def iter_paged(api, method, log, state, **kwargs):
    """把 next_url 翻到底；记录当前页地址，停止后可从这个地址续上。"""
    page_url = state.get("page_url")
    if page_url:
        log.write("从上次的翻页位置继续扫描")
        kwargs = api.parse_qs(page_url)
    result = call_api(log, method, **kwargs)
    while result is not None and result.illusts:
        state["page_url"] = page_url
        next_url = result.next_url
        yield from result.illusts
        if next_url is None:
            state.pop("page_url", None)
            return
        time.sleep(config.PAGE_INTERVAL)
        page_url = next_url
        state["page_url"] = page_url
        result = call_api(log, method, **api.parse_qs(page_url))


def month_range(year, month):
    """返回某个月的起止日期（含首尾）。"""
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return start, end - timedelta(days=1)


def window_oversized(api, word, target, start, end, log):
    """offset 到 SEGMENT_LIMIT 还有结果，说明这个时间窗被服务端截断了。"""
    result = call_api(
        log,
        api.search_illust,
        word=word,
        search_target=target,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        offset=config.SEGMENT_LIMIT,
    )
    return bool(result.illusts)


def _search_first_page(api, word, target, start, end, log):
    return call_api(
        log,
        api.search_illust,
        word=word,
        search_target=target,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
    )


def _iter_from_result(api, result, log):
    """从已经拿到的第一页开始，沿 next_url 翻到底。"""
    while result is not None and result.illusts:
        yield from result.illusts
        if result.next_url is None:
            return
        time.sleep(config.PAGE_INTERVAL)
        result = call_api(log, api.search_illust, **api.parse_qs(result.next_url))


def iter_window(api, word, start, end, log, targets, web_supplement=True):
    """扫描一个日期窗口；超过 SEGMENT_LIMIT 就二分后重扫两半。

    每个窗口按 targets 搜多遍，再按作品 ID 去重。
    先取第一页：没有下一页说明这个窗口最多一页，肯定不到 5000，
    就不用再发 offset=5000 的探测请求（稀有词能省一半请求）。
    web_supplement 开着时，App 接口扫完后还会用网页搜索补一遍。
    """
    first = {
        target: _search_first_page(api, word, target, start, end, log)
        for target in targets
    }
    risky = [
        t for t in targets if getattr(first[t], "next_url", None) is not None
    ]
    too_many = any(
        window_oversized(api, word, target, start, end, log)
        for target in risky
    ) if risky else False
    if too_many and start < end:
        mid = start + timedelta(days=(end - start).days // 2)
        log.write(f"时间窗 {start} ~ {end} 超过 {config.SEGMENT_LIMIT} 个，拆成两段再扫")
        yield from iter_window(api, word, start, mid, log, targets, web_supplement)
        yield from iter_window(
            api, word, mid + timedelta(days=1), end, log, targets, web_supplement
        )
        return
    if too_many:
        log.write(
            f"{start} 单日作品超过 {config.SEGMENT_LIMIT} 个，服务端只放行前 {config.SEGMENT_LIMIT} 个"
        )
    seen = set()
    for target in targets:
        for illust in _iter_from_result(api, first[target], log):
            if illust.id in seen:
                continue
            seen.add(illust.id)
            yield illust

    if not web_supplement:
        return
    web_items = []
    for target in targets:
        for item in web_search_items(word, target, start, end, log):
            try:
                illust_id = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            if illust_id in seen:
                continue
            seen.add(illust_id)
            web_items.append(item)
    if web_items:
        log.write(
            f"网页补充 {len(web_items)} 个 App 搜索没返回的作品"
            f"（{start} ~ {end}）"
        )
        for item in web_items:
            yield WebIllust(item, log)


def iter_search(api, word, log, state, targets, web_supplement=True):
    """从当前月份（或上次进度）往更早扫，逐月产出作品。"""
    names = {
        "partial_match_for_tags": "标签",
        "title_and_caption": "标题/说明",
    }
    scope = " + ".join(names.get(t, t) for t in targets)
    log.write(f"搜索词：{word}（范围：{scope}）")
    year, month = state.get("year"), state.get("month")
    if year and month:
        log.write(f"从上次进度 {year}-{month:02d} 继续扫描（这个月会重新检查一遍）")
    else:
        today = date.today()
        year, month = today.year, today.month

    empty_months = 0
    while year >= config.FIRST_YEAR:
        state["year"], state["month"] = year, month
        start, end = month_range(year, month)
        got_any = False
        for illust in iter_window(
            api, word, start, end, log, targets, web_supplement
        ):
            got_any = True
            yield illust
        if got_any:
            empty_months = 0
        else:
            empty_months += 1
            if empty_months >= config.MAX_EMPTY_MONTHS:
                log.write(f"连续 {config.MAX_EMPTY_MONTHS} 个月没有结果，停止向更早的月份搜索")
                return
        month -= 1
        if month == 0:
            year, month = year - 1, 12
