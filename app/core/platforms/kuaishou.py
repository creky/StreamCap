import json
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx
from streamget import KwaiLiveStream
from streamget.utils import handle_proxy_addr

MOBILE_HEADERS = {"User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Mobile Safari/537.36"}


class KuaishouRateLimitError(ValueError):
    def __init__(self, retry_after: str | None = None):
        super().__init__("快手请求过于频繁，请稍后再试")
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


class KuaishouLoginError(ValueError):
    pass


def check_access_message(message: str, retry_after: str | None = None):
    pattern = (
        r"(?:访问|请求|操作)(?:次数)?(?:过于|太|过)?频繁|(?:访问|请求)频率过高"
        r"|too many requests|rate limit exceeded"
    )
    if re.search(pattern, message, re.IGNORECASE):
        raise KuaishouRateLimitError(retry_after)
    if re.search(r"请先登录|请重新登录|登录(?:状态)?(?:已失效|失效|已过期|过期)", message):
        raise KuaishouLoginError("快手登录状态已失效")


def check_error_page(body: str, retry_after: str | None):
    visible = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", body, flags=re.IGNORECASE | re.DOTALL)
    visible = " ".join(re.sub(r"<[^>]*>", " ", visible).split())
    if len(visible) < 1000:
        check_access_message(visible, retry_after)


async def request_page(url: str, headers: dict, proxy: str | None, timeout: int) -> httpx.Response:
    async with httpx.AsyncClient(proxy=handle_proxy_addr(proxy), timeout=timeout, follow_redirects=True) as client:
        response = await client.get(url, headers=headers)
    retry_after = response.headers.get("Retry-After")
    if response.status_code == 429:
        raise KuaishouRateLimitError(retry_after)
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
    return response


async def resolve_kuaishou_profile(url: str, proxy: str | None = None) -> tuple[str, str | None]:
    parts = urlsplit(url)
    if parts.hostname == "v.kuaishou.com":
        try:
            response = await request_page(url, MOBILE_HEADERS, proxy, 12)
            parts = urlsplit(str(response.url))
        except httpx.HTTPError as exc:
            raise ValueError("无法打开快手分享链接，请检查网络或重新分享主页") from exc
    elif parts.hostname != "live.kuaishou.com" or not parts.path.startswith("/profile/"):
        return url, None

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
        raise ValueError("快手分享链接未指向主播主页或直播间，请重新复制个人主页链接")
    return f"https://live.kuaishou.com/u/{match[1]}", mobile_profile


class KuaishouLiveStream(KwaiLiveStream):
    async def fetch_profile_stream(self, profile_url: str, room_url: str) -> dict | None:
        user_id = urlsplit(room_url).path.rstrip("/").split("/")[-1]
        parts = urlsplit(profile_url)
        if not (
            parts.scheme == "https"
            and parts.hostname
            and parts.hostname.endswith((".chenzhongtech.com", ".kuaishou.com"))
            and parts.path.rstrip("/") == f"/fw/user/{user_id}"
        ):
            return None
        response = await request_page(profile_url, MOBILE_HEADERS, self.proxy_addr, 12)
        html = response.text
        state = re.search(r"<script[^>]*>\s*window\.INIT_STATE\s*=\s*", html)
        if not state:
            return None
        try:
            data, _ = json.JSONDecoder().raw_decode(html, state.end())
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        for section in data.values():
            if not isinstance(section, dict):
                continue
            if section.get("error_msg"):
                check_access_message(str(section["error_msg"]), response.headers.get("Retry-After"))
            for feed in section.get("feeds") or []:
                if feed.get("userEid") != user_id or feed.get("living") is not True:
                    continue
                name = (feed.get("user") or {}).get("user_name")
                flv_urls = [item for item in feed.get("playUrls") or [] if item.get("url")]
                hls_urls = [
                    group["urls"][0]
                    for group in sorted(feed.get("multiResolutionHlsPlayUrls") or [], key=lambda g: g.get("level", 0))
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
                    return result
        return None

    async def fetch_web_stream_data(
        self,
        url: str,
        process_data: bool = True,
        on_cookies: Callable[[dict[str, str]], Awaitable[None]] | None = None,
    ) -> dict:
        url = url.strip()
        headers = self._get_pc_headers() | {"cookie": self.cookies or "", "referer": url}
        response = await request_page(url, headers, self.proxy_addr, 20)
        html = response.text
        if response.cookies and on_cookies is not None:
            await on_cookies({cookie.name: cookie.value for cookie in response.cookies.jar})
        state = re.search(r"<script>window\.__INITIAL_STATE__=(.*?);\(function\(\)\{var s;", html, re.DOTALL)
        if not state:
            check_error_page(html, response.headers.get("Retry-After"))
            raise RuntimeError("快手直播页未返回直播数据，请检查登录状态或访问限制")

        # The full state contains JavaScript values and generic ban messages; parse only the room data.
        room = re.search(r'(\{"liveStream".*?),"gameInfo', state.group(1), re.DOTALL)
        if not room:
            check_error_page(html, response.headers.get("Retry-After"))
            raise RuntimeError("快手直播页缺少直播间数据，无法确认开播状态")
        try:
            room_data = json.loads(room.group(1) + "}")
        except json.JSONDecodeError as exc:
            raise RuntimeError("快手直播间数据解析失败") from exc

        error = room_data.get("errorType")
        if error:
            message = f"{error.get('title', '')}{error.get('content', '')}"
            check_access_message(message, response.headers.get("Retry-After"))
            raise RuntimeError(f"快手直播间错误：{message}")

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
                    raise RuntimeError("快手直播页缺少主播信息，请检查登录状态或访问限制")
                result.update({"flv_url_list": representations, "is_live": True})
                return result

        # The page can report living=False even while it supplies a live stream.
        if author.get("living") is False or re.search(r">\s*主播尚未开播，可以观看其他直播\s*<", html):
            result["room_status"] = "offline"
            return result
        if "author" in room_data and not author and not live_stream:
            result["room_status"] = "pending"
            return result
        if not result["anchor_name"]:
            raise RuntimeError("快手直播页缺少主播信息，请检查登录状态或访问限制")
        raise RuntimeError("快手直播间未返回可用直播流，无法确认开播状态")
