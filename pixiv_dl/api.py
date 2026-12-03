"""pixiv API 访问：登录、来源遍历、图片请求，带超时和退避重试。"""
import os
import random
import time
from datetime import date, timedelta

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
        log.count("api_requests")
        try:
            return fn(*args, **kwargs)
        except ApiError as exc:
            log.count("api_errors")
            if exc.status in (401, 403):
                raise RuntimeError(
                    f"登录凭据失效（HTTP {exc.status}），请按 README 重新获取 refresh_token"
                ) from exc
            if not (exc.status == 429 or exc.status >= 500):
                raise
            if attempt == config.API_RETRIES:
                raise
            wait = exc.retry_after or delay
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


def fetch_image(url, log, proxies=None):
    """下载一张图：429/5xx/网络错误退避重试，4xx 直接放弃。成功返回 Response。"""
    delay = config.RETRY_BASE_DELAY
    last = ""
    for attempt in range(1, config.REQUEST_RETRIES + 1):
        try:
            response = requests.get(
                url,
                headers=config.HEADERS,
                timeout=(config.CONNECT_TIMEOUT, config.READ_TIMEOUT),
                proxies=proxies,
            )
        except requests.RequestException as exc:
            log.count("image_errors")
            last = f"{type(exc).__name__}: {exc}"
            wait = delay
        else:
            if response.status_code == 200:
                log.count("images")
                return response
            log.count("image_errors")
            last = f"HTTP {response.status_code}"
            if response.status_code == 429:
                wait = _retry_after(response) or delay
            elif 500 <= response.status_code < 600:
                wait = delay
            else:
                log.write(f"  图片返回 HTTP {response.status_code}，不再重试")
                return None
        if attempt == config.REQUEST_RETRIES:
            break
        log.write(
            f"  图片下载失败（{last}），{wait:.0f} 秒后自动重试"
            f"（{attempt}/{config.REQUEST_RETRIES - 1}）"
        )
        _sleep(wait)
        delay = min(delay * 2, config.RETRY_MAX_DELAY)
    log.write(f"  重试用尽，放弃这张图（{last}）")
    return None


def original_urls(illust):
    pages = getattr(illust, "meta_pages", None) or []
    if pages:
        return [p.image_urls["original"] for p in pages]
    single = getattr(illust, "meta_single_page", None) or {}
    url = single.get("original_image_url")
    return [url] if url else []


# ---------- 来源遍历 ----------

def iter_source(api, source, value, only_illust, log, state):
    """按来源产出作品。state 会被更新，用来断点续扫。"""
    if source == config.SOURCE_SEARCH:
        yield from iter_search(api, value, log, state)
    elif source == config.SOURCE_USER:
        illust_type = "illust" if only_illust else None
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


def window_oversized(api, word, start, end, log):
    """offset 到 SEGMENT_LIMIT 还有结果，说明这个时间窗被服务端截断了。"""
    result = call_api(
        log,
        api.search_illust,
        word=word,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        offset=config.SEGMENT_LIMIT,
    )
    return bool(result.illusts)


def iter_window(api, word, start, end, log):
    """扫描一个日期窗口；超过 SEGMENT_LIMIT 就二分后重扫两半。"""
    too_many = window_oversized(api, word, start, end, log)
    if too_many and start < end:
        mid = start + timedelta(days=(end - start).days // 2)
        log.write(f"时间窗 {start} ~ {end} 超过 {config.SEGMENT_LIMIT} 个，拆成两段再扫")
        yield from iter_window(api, word, start, mid, log)
        yield from iter_window(api, word, mid + timedelta(days=1), end, log)
        return
    if too_many:
        log.write(
            f"{start} 单日作品超过 {config.SEGMENT_LIMIT} 个，服务端只放行前 {config.SEGMENT_LIMIT} 个"
        )
    result = call_api(
        log,
        api.search_illust,
        word=word,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
    )
    while result is not None and result.illusts:
        yield from result.illusts
        if result.next_url is None:
            return
        time.sleep(config.PAGE_INTERVAL)
        result = call_api(log, api.search_illust, **api.parse_qs(result.next_url))


def iter_search(api, word, log, state):
    """从当前月份（或上次进度）往更早扫，逐月产出作品。"""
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
        for illust in iter_window(api, word, start, end, log):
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
