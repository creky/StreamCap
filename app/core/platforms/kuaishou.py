import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import monotonic
from urllib.parse import urlsplit

import httpx
from streamget import KwaiLiveStream
from streamget.utils import handle_proxy_addr

from ...utils.logger import logger
from .errors import account_error_status

MOBILE_HEADERS = {"User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Mobile Safari/537.36"}


class KuaishouRateLimitError(ValueError):
    def __init__(self, retry_after: str | None = None):
        super().__init__("快手请求过于频繁，请稍后再试")
        self.anchor = "待解析"
        self.stage = "未知"
        self.reason = "平台提示请求频繁"
        self.delay = None
        if retry_after:
            try:
                if retry_after.strip().isascii() and retry_after.strip().isdigit():
                    self.delay = int(retry_after)
                else:
                    dt = parsedate_to_datetime(retry_after)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    self.delay = max(0, (dt - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass


class KuaishouPageError(ValueError):
    pass


def decode_page_state(state: str, offset: int) -> dict:
    decoder = json.JSONDecoder()
    try:
        return decoder.raw_decode(state, offset)[0]
    except json.JSONDecodeError as exc:
        if not state.startswith("undefined", exc.pos):
            raise
    # Preserve quoted text and escapes. Only replace JavaScript's unquoted undefined values.
    data = re.sub(
        r'"(?:[^"\\]|\\.)*"|\bundefined(?=\s*[,}\]])',
        lambda match: "null" if match[0] == "undefined" else match[0],
        state[offset:],
    )
    return decoder.raw_decode(data)[0]


class KuaishouTimeoutError(KuaishouPageError):
    pass


class KuaishouLoginError(ValueError):
    pass


class KuaishouRoomRetryError(ValueError):
    def __init__(self, message: str, frequent: bool):
        super().__init__(message)
        self.frequent = frequent


def check_access_message(message: str, retry_after: str | None = None, *, room_hint: bool = False):
    pattern = (
        r"(?:访问|请求|操作)(?:次数)?(?:过于|太|过)?频繁|(?:访问|请求)频率过高"
        r"|请求过快|too many requests|rate limit exceeded"
    )
    frequent = bool(re.search(pattern, message, re.IGNORECASE))
    if frequent or "稍后重试" in message:
        error = KuaishouRateLimitError(retry_after)
        if room_hint and error.delay is None:
            raise KuaishouRoomRetryError(message, frequent)
        raise error
    if re.search(r"请先登录|请重新登录|登录(?:状态)?(?:已失效|失效|已过期|过期)", message):
        raise KuaishouLoginError("快手登录状态已失效")


def check_error_page(body: str, retry_after: str | None):
    visible = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", body, flags=re.IGNORECASE | re.DOTALL)
    visible = " ".join(re.sub(r"<[^>]*>", " ", visible).split())
    if len(visible) < 1000:
        check_access_message(visible, retry_after)


@asynccontextmanager
async def request_page(url: str, headers: dict, proxy: str | None, timeout: int, stage: str, next_step: str):
    started = monotonic()
    match = re.fullmatch(r"/(?:u|profile|fw/user)/([\w-]+)/?", urlsplit(url).path)
    anchor = match[1] if match else "待解析"
    response = None

    def report(level, result, action=""):
        logger.opt(depth=1).log(
            level,
            "[快手] 主播={} 阶段={} HTTP={} 耗时={}ms {}{}{}",
            anchor,
            stage,
            response.status_code if response is not None else "无响应",
            round((monotonic() - started) * 1000),
            result,
            f" 下一步={action}" if action else "",
            f" 响应正文={response.text}" if response is not None and level in ("WARNING", "ERROR") else "",
        )

    logger.debug("[快手] 主播={} 阶段={} 请求={} 代理={} 请求头={}", anchor, stage, url, proxy, headers)
    try:
        async with httpx.AsyncClient(proxy=handle_proxy_addr(proxy), timeout=timeout, follow_redirects=True) as client:
            async with asyncio.timeout(timeout):
                response = await client.get(url, headers=headers)
        for hop in (*response.history, response):
            logger.debug(
                "[快手] 主播={} 阶段={} 请求={} HTTP={} 请求头={} 响应头={}",
                anchor,
                stage,
                hop.url,
                hop.status_code,
                hop.request.headers.multi_items(),
                hop.headers.multi_items(),
            )
        retry_after = response.headers.get("Retry-After")
        if response.status_code == 429:
            raise KuaishouRateLimitError(retry_after)
        if retry_after:
            limit = KuaishouRateLimitError(retry_after)
            if limit.delay is not None:
                raise limit
        if response.status_code == 401:
            raise KuaishouLoginError("快手要求重新登录")
        body = response.text.lstrip()
        if body.startswith("{"):
            try:
                data = response.json()
            except ValueError:
                data = {}
            for field in ("error_msg", "errorMessage", "message", "msg"):
                check_access_message(str(data.get(field, "")), retry_after)
        elif "window.__INITIAL_STATE__=" not in body and "window.INIT_STATE" not in body:
            # Only classify an error page. A regular page can contain unrelated titles and UI message templates.
            check_error_page(body, retry_after)
        response.raise_for_status()
        yield response, report
    except KuaishouRateLimitError as exc:
        exc.anchor = anchor
        exc.stage = stage
        exc.reason = "HTTP 429" if response.status_code == 429 else (
            "Retry-After" if exc.delay is not None else "平台提示请求频繁"
        )
        report("WARNING", f"原因={exc.reason} 异常={type(exc).__name__}")
        raise
    except KuaishouRoomRetryError as exc:
        report("DEBUG", f"直播间提示={exc}", "等待下一轮检测")
        raise
    except Exception as exc:
        cause = exc.__cause__ or exc
        reason = str(exc) or type(exc).__name__
        if exc.__cause__:
            reason = f"{reason} ({cause})"
        report("WARNING" if stage == "手机主页" else "ERROR", f"原因={reason} 异常={type(cause).__name__}", next_step)
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            raise KuaishouTimeoutError("快手检测超时") from exc
        if isinstance(exc, (httpx.HTTPError, KuaishouLoginError, KuaishouPageError)):
            raise
        raise KuaishouPageError("快手请求或解析失败") from exc


async def resolve_kuaishou_profile(
    url: str, proxy: str | None = None
) -> tuple[str, str | None, dict | None]:
    parts = urlsplit(url)
    if parts.hostname == "v.kuaishou.com":
        try:
            async with request_page(url, MOBILE_HEADERS, proxy, 12, "分享短链", "检查网络或重新分享主页") as (
                response,
                report,
            ):
                room, profile = _profile_urls(urlsplit(str(response.url)))
                report("DEBUG", f"已定位主播={urlsplit(room).path.rsplit('/', 1)[-1]}")
                data = None
                if profile and profile.startswith("https://"):
                    try:
                        data = parse_profile_stream(response, room, report)
                    except KuaishouLoginError:
                        pass
                return room, profile, data
        except httpx.HTTPError as exc:
            raise KuaishouPageError("无法打开快手分享链接，请检查网络或重新分享主页") from exc
    if parts.hostname != "live.kuaishou.com" or not parts.path.startswith("/profile/"):
        return url, None, None

    return *_profile_urls(parts), None


def _profile_urls(parts):
    if parts.hostname == "live.kuaishou.com":
        match = re.fullmatch(r"/(?:profile|u)/([\w-]+)/?", parts.path)
        mobile_profile = None
        if match and parts.path.startswith("/profile/"):
            mobile_profile = parts._replace(
                scheme="https", netloc="v.m.chenzhongtech.com", path=f"/fw/user/{match[1]}", fragment=""
            ).geturl()
    elif parts.hostname and parts.hostname.endswith((".chenzhongtech.com", ".kuaishou.com")):
        match = re.fullmatch(r"/fw/user/([\w-]+)/?", parts.path)
        mobile_profile = parts._replace(fragment="").geturl()
    else:
        match = None
    if not match:
        raise KuaishouPageError("快手分享链接未指向主播主页或直播间，请重新复制个人主页链接")
    return f"https://live.kuaishou.com/u/{match[1]}", mobile_profile


def _profile_state(response: httpx.Response, report) -> dict | None:
    html = response.text
    state = re.search(r"<script[^>]*>\s*window\.INIT_STATE\s*=\s*", html)
    if not state:
        report("WARNING", "缺少主页状态数据", "尝试电脑直播间")
        return None
    try:
        data = decode_page_state(html, state.end())
    except ValueError as exc:
        report("WARNING", f"主页 JSON 解析失败 异常={type(exc).__name__} 原因={exc}", "尝试电脑直播间")
        return None
    if not isinstance(data, dict):
        report("WARNING", "主页状态数据格式异常", "尝试电脑直播间")
        return None
    return data


def parse_profile_stream(response: httpx.Response, room_url: str, report) -> dict | None:
    user_id = urlsplit(room_url).path.rstrip("/").split("/")[-1]
    data = _profile_state(response, report)
    if not data:
        return {"room_status": "profile_invalid"}
    profile_eid = None
    work_owners = set()
    has_live_hint = False
    incomplete = False
    for section in data.values():
        if not isinstance(section, dict):
            continue
        if section.get("error_msg"):
            check_access_message(str(section["error_msg"]), response.headers.get("Retry-After"))
            incomplete = True
        if section.get("result") == 1:
            profile = (section.get("userProfile") or {}).get("profile") or {}
            if user_id in (profile.get("eid"), profile.get("kwaiId")):
                profile_eid = profile.get("eid")
        elif "feeds" in section:
            incomplete = True
        for feed in section.get("feeds") or []:
            if feed.get("photoId") and feed.get("userEid"):
                work_owners.add(feed["userEid"])
            if (
                feed.get("living")
                or feed.get("liveStreamId")
                or feed.get("playUrls")
                or feed.get("hlsPlayUrl")
                or feed.get("multiResolutionHlsPlayUrls")
                or feed.get("liveAdaptiveManifest")
            ):
                has_live_hint = True
            if feed.get("living") is not True:
                continue
            user = feed.get("user") or {}
            if user_id not in (feed.get("userEid"), user.get("kwaiId")):
                report("DEBUG", f"直播主播不匹配 userEid={feed.get('userEid')} kwaiId={user.get('kwaiId')}")
                continue
            name = user.get("user_name")
            flv_urls = [item for item in feed.get("playUrls") or [] if item.get("url")]
            hls_urls = [
                group["urls"][0]
                for group in sorted(
                    feed.get("multiResolutionHlsPlayUrls") or [], key=lambda g: g.get("level", 0)
                )
                if group.get("urls") and group["urls"][0].get("url")
            ]
            if not hls_urls and feed.get("hlsPlayUrl"):
                hls_urls = [{"url": feed["hlsPlayUrl"]}]
            if name and (flv_urls or hls_urls):
                result = {"type": 2, "is_live": True, "live_url": room_url, "anchor_name": name}
                if flv_urls:
                    result["flv_url_list"] = flv_urls
                if hls_urls:
                    result["m3u8_url_list"] = hls_urls
                report("DEBUG", f"结果=直播中 直播数据={result}")
                return result
            report("WARNING", "缺少主播信息" if not name else "直播中但缺少可用播放地址", "尝试电脑直播间")
    if not profile_eid and not has_live_hint:
        report("DEBUG", "分享页未返回匹配的主播资料")
        return {"room_status": "profile_invalid"}
    if profile_eid in work_owners and not incomplete and not has_live_hint:
        report("DEBUG", "主页有主播作品且无直播标记，疑似未开播", "尝试电脑直播间")
        return {"room_status": "likely_offline"}
    report("DEBUG", "主页未确认可录制直播", "尝试电脑直播间")
    return None


class KuaishouLiveStream(KwaiLiveStream):
    async def fetch_public_profile(self, room_url: str) -> dict | None:
        user_id = urlsplit(room_url).path.rstrip("/").split("/")[-1]
        if not re.fullmatch(r"[\w-]+", user_id):
            return None
        url = f"https://www.kuaishou.com/profile/{user_id}"
        async with request_page(url, self._get_pc_headers(), self.proxy_addr, 12, "公开主页", "尝试电脑直播间") as (
            response,
            report,
        ):
            data = _profile_state(response, report)
            for section in (data or {}).values():
                if not isinstance(section, dict) or section.get("result") != 1:
                    continue
                user = section.get("userProfile") or {}
                profile = user.get("profile") or {}
                if user_id not in (profile.get("user_id"), user.get("userDefineId")):
                    continue
                living = (user.get("livingInfo") or {}).get("living")
                if isinstance(living, bool):
                    report("DEBUG", f"公开主页确认开播状态 living={living}")
                    return {
                        "live_url": room_url,
                        "anchor_name": profile.get("user_name") or "",
                        "room_status": "waiting_stream" if living else "offline",
                    }
            return None

    async def fetch_profile_stream(self, profile_url: str, room_url: str) -> dict | None:
        user_id = urlsplit(room_url).path.rstrip("/").split("/")[-1]
        parts = urlsplit(profile_url)
        if not (
            parts.scheme == "https"
            and parts.hostname
            and parts.hostname.endswith((".chenzhongtech.com", ".kuaishou.com"))
            and parts.path.rstrip("/") == f"/fw/user/{user_id}"
        ):
            logger.warning(
                "[快手] 主播={} 阶段=手机主页 原因=主页地址与直播间不匹配 地址={} 下一步=尝试电脑直播间",
                user_id,
                profile_url,
            )
            return {"room_status": "profile_invalid"}
        async with request_page(profile_url, MOBILE_HEADERS, self.proxy_addr, 12, "手机主页", "尝试电脑直播间") as (
            response,
            report,
        ):
            return parse_profile_stream(response, room_url, report)

    async def fetch_web_stream_data(
        self,
        url: str,
        process_data: bool = True,
        on_cookies: Callable[[dict[str, str]], Awaitable[None]] | None = None,
        profile_likely_offline: bool = False,
    ) -> dict:
        url = url.strip()
        headers = self._get_pc_headers() | {"cookie": self.cookies or "", "referer": url}
        async with request_page(url, headers, self.proxy_addr, 20, "电脑直播间", "等待下一轮检测") as (
            response,
            report,
        ):
            html = response.text
            if response.cookies and on_cookies is not None:
                await on_cookies({cookie.name: cookie.value for cookie in response.cookies.jar})
            state = re.search(r"<script>window\.__INITIAL_STATE__=(.*?);\(function\(\)\{var s;", html, re.DOTALL)
            if not state:
                check_error_page(html, response.headers.get("Retry-After"))
                raise KuaishouPageError("快手直播页未返回直播数据，请检查登录状态或访问限制")

            # The full state contains JavaScript values and generic ban messages; parse only the room data.
            initial_state = state.group(1)
            room = re.search(r'"playList"\s*:\s*\[\s*(?=\{)', initial_state)
            if not room:
                check_error_page(html, response.headers.get("Retry-After"))
                raise KuaishouPageError("快手直播页缺少直播间数据，无法确认开播状态")
            try:
                room_data = decode_page_state(initial_state, room.end())
            except json.JSONDecodeError as exc:
                raise KuaishouPageError("快手直播间数据解析失败") from exc

            error = room_data.get("errorType")
            if error and (error.get("title") or error.get("content")):
                message = " ".join(filter(None, (error.get("title"), error.get("content"))))
                check_access_message(
                    message, response.headers.get("Retry-After"), room_hint=response.status_code == 200
                )
                account_status = account_error_status(message)
                if account_status:
                    report("WARNING", f"账号状态={account_status} 原因={message}")
                    return {"account_status": account_status}
                raise KuaishouPageError(f"快手直播间错误：{message}")

            author = room_data.get("author") or {}
            result = {
                "type": 2,
                "is_live": False,
                "live_url": url,
                "anchor_name": author.get("name", ""),
            }
            live_stream = room_data.get("liveStream") or {}
            play_urls = live_stream.get("playUrls")
            if play_urls:
                if "h264" in play_urls:
                    adaptation_set = play_urls["h264"].get("adaptationSet") or {}
                else:
                    adaptation_set = play_urls[0].get("adaptationSet") or {}
                representations = [item for item in adaptation_set.get("representation") or [] if item.get("url")]
                if representations:
                    if not result["anchor_name"]:
                        raise KuaishouPageError("快手直播页缺少主播信息，请检查登录状态或访问限制")
                    result.update({"flv_url_list": representations, "is_live": True})
                    report("DEBUG", f"结果=直播中 直播数据={result}")
                    return result

            # The page can report living=False even while it supplies a live stream.
            if author.get("living") is False or re.search(r">\s*主播尚未开播，可以观看其他直播\s*<", html):
                report("DEBUG", "结果=未开播")
                result["room_status"] = "offline"
                return result
            if "author" in room_data and not author and not live_stream:
                if profile_likely_offline:
                    report("DEBUG", "结果=未开播 依据=手机主页仅有主播作品且电脑直播间为空")
                    result["room_status"] = "offline"
                    return result
                report("DEBUG", "结果=状态待确认")
                result["room_status"] = "pending"
                return result
            if not result["anchor_name"]:
                raise KuaishouPageError("快手直播页缺少主播信息，请检查登录状态或访问限制")
            raise KuaishouPageError("快手直播间未返回可用直播流，无法确认开播状态")
