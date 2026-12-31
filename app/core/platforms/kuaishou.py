import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from time import monotonic
from urllib.parse import urlsplit

import httpx
from streamget import KwaiLiveStream
from streamget.utils import handle_proxy_addr

from ...utils.logger import logger
from .errors import account_error_status

MOBILE_HEADERS = {"User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Mobile Safari/537.36"}
RATE_LIMIT_PROMPT = r"请求过快|(?:请求|操作|访问)(?:过于|太)?频繁"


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


class KuaishouRateLimitError(ValueError):
    def __init__(self):
        super().__init__("快手请求受限，请稍后重试")


def log_message(message: str) -> str:
    text = " ".join(message.split())
    text = re.sub(
        r"(?i)https?://\S+|(?:cookie|token|authorization|password|session|signature|bearer|密钥|密码).*",
        "[隐藏]",
        text,
    )
    return re.sub(r"[A-Za-z0-9_+/=.-]{16,}|\d{6,}", "[隐藏]", text)[:160]


def page_notice(text: str) -> str:
    # Free-form page text may contain account details. Only log known prompts.
    prompts = re.findall(
        rf"{RATE_LIMIT_PROMPT}|稍后重试|滑块验证|(?:请(?:先)?完成)?(?:安全|人机)验证|验证码|"
        r"请先登录|请重新登录|登录后观看|访问受限|网络异常|系统繁忙|主播尚未开播",
        text,
    )
    return " ".join(dict.fromkeys(prompts))


def requires_verification(message: str) -> bool:
    return bool(re.search(r"滑块验证|请(?:先)?完成(?:安全|人机)验证", message))


def check_login_message(message: str):
    if re.search(r"请先登录|请重新登录|登录(?:状态)?(?:已失效|失效|已过期|过期)", message):
        raise KuaishouLoginError("快手登录状态已失效")


def check_access_message(message: str):
    if re.search(RATE_LIMIT_PROMPT, message):
        raise KuaishouRateLimitError
    check_login_message(message)


def check_error_page(body: str):
    visible = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", body, flags=re.IGNORECASE | re.DOTALL)
    visible = " ".join(re.sub(r"<[^>]*>", " ", visible).split())
    if len(visible) < 1000 and not requires_verification(visible):
        check_access_message(visible)
    return page_notice(visible)


@asynccontextmanager
async def request_page(url: str, headers: dict, proxy: str | None, timeout: int, stage: str, next_step: str):
    started = monotonic()
    match = re.fullmatch(r"/(?:u|profile|fw/user)/([\w-]+)/?", urlsplit(url).path)
    anchor = match[1] if match else "待解析"
    response = None
    detail = ""

    def report(level, result, action=""):
        logger.opt(depth=1).log(
            level,
            "[快手] 主播={} 阶段={} HTTP={} 耗时={}ms {}{}{}",
            anchor,
            stage,
            response.status_code if response is not None else "无响应",
            round((monotonic() - started) * 1000),
            result,
            detail,
            f" 下一步={action}" if action else "",
        )

    logger.debug("[快手] 主播={} 阶段={} 使用代理={}", anchor, stage, bool(proxy))
    try:
        async with httpx.AsyncClient(proxy=handle_proxy_addr(proxy), timeout=timeout, follow_redirects=True) as client:
            async with asyncio.timeout(timeout):
                response = await client.get(url, headers=headers)
        if response.status_code == 429:
            raise KuaishouRateLimitError
        if response.status_code == 401:
            raise KuaishouLoginError("快手要求重新登录")
        content_type = response.headers.get("content-type", "").partition(";")[0]
        detail = f" 类型={content_type} 字节={len(response.content)} 跳转次数={len(response.history)}"
        response.raise_for_status()
        body = response.text.lstrip()
        if body.startswith("{"):
            try:
                data = response.json()
            except ValueError:
                data = {}
            if isinstance(data.get("result"), int):
                detail += f" result={data['result']}"
            for field in ("error_msg", "errorMessage", "message", "msg"):
                message = data.get(field)
                if isinstance(message, str) and message:
                    detail += f" {field}={log_message(message)}"
                check_access_message(str(data.get(field, "")))
        elif "window.__INITIAL_STATE__=" not in body and "window.INIT_STATE" not in body:
            # Only classify an error page. A regular page can contain unrelated titles and UI message templates.
            if notice := check_error_page(body):
                detail += f" 页面提示={notice}"
        yield response, report
    except KuaishouRateLimitError:
        report("WARNING", "请求受限", "结束本轮检测")
        raise
    except Exception as exc:
        cause = exc.__cause__ or exc
        reason = f"异常={type(cause).__name__}"
        if isinstance(exc, (KuaishouPageError, KuaishouLoginError)):
            reason += f" 原因={log_message(str(exc))}"
        if isinstance(cause, json.JSONDecodeError):
            reason += f" JSON错误={cause.msg} 位置={cause.pos}"
        report("WARNING" if stage == "手机主页" else "ERROR", reason, next_step)
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            raise KuaishouTimeoutError("快手检测超时") from exc
        if isinstance(exc, (httpx.HTTPError, KuaishouLoginError, KuaishouPageError)):
            raise
        raise KuaishouPageError("快手请求或解析失败") from exc


def guest_url(url: str) -> str:
    return urlsplit(url)._replace(query="", fragment="").geturl()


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
                target = None
                for hop in response.history:
                    try:
                        target = _profile_urls(urlsplit(str(hop.url)))
                        break
                    except KuaishouPageError:
                        continue
                try:
                    room, profile = _profile_urls(urlsplit(str(response.url)))
                except KuaishouPageError:
                    if target:
                        return *target, None
                    raise
                if target and target[0] != room:
                    report("DEBUG", "分享链接跳转到其他主播，保留原主播")
                    return *target, None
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


def matches_room_url(url, key):
    parts = urlsplit(url)
    return (
        parts.scheme in ("https", "http") and parts.hostname == "live.kuaishou.com"
        and parts.path.rstrip("/") == f"/u/{key}"
    )


def room_identity(key, author, stream):
    ids = {str(author[field]) for field in ("id", "originUserId", "kwaiId") if author.get(field)}
    owners = {str(stream[field]) for field in ("authorId", "ownerId", "userEid") if stream.get(field)}
    return key in ids, not owners.isdisjoint(ids) if owners else None


def valid_media_url(url):
    if not isinstance(url, str) or not url or re.search(r"[\s\\\x00-\x1f]", url):
        return False
    try:
        parts = urlsplit(url)
        return (
            parts.scheme in ("https", "http") and bool(parts.hostname) and parts.username is None
            and parts.port != 0 and not parts.netloc.endswith(":") and parts.path not in ("", "/")
        )
    except ValueError:
        return False


class KuaishouStreams:
    """Collect page candidates without treating a codec container as a stream."""

    def __init__(self, stream):
        self.urls = set()
        self.groups = {}
        self.counts = {"h264": 0, "hevc": 0, "flv": 0, "hls": 0}
        play = stream.get("playUrls")
        self.empty_layout = ""
        if not play or (isinstance(play, dict) and not any(play.values())):
            self.empty_layout = " playUrls=" + json.dumps(play, ensure_ascii=False, separators=(",", ":"))
        if isinstance(play, dict) and ("h264" in play or "hevc" in play):
            groups = [(codec, play.get(codec)) for codec in ("h264", "hevc")]
        else:
            groups = [("", play)]
        for codec, group in groups:
            for variant in group if isinstance(group, list) else [group]:
                if not isinstance(variant, dict):
                    continue
                codec_name = codec or str(variant.get("codec") or "").lower()
                self.add(variant, codec_name)
                sets = variant.get("adaptationSet") or variant
                for adaptation in sets if isinstance(sets, list) else [sets]:
                    if isinstance(adaptation, dict):
                        for item in adaptation.get("representation") or []:
                            self.add(item, codec_name)
        levels = [g for g in stream.get("multiResolutionHlsPlayUrls") or [] if isinstance(g, dict)]
        for level in sorted(levels, key=lambda g: int(g["level"]) if str(g.get("level")).isdigit() else 0):
            for item in level.get("urls") or []:
                if self.add(item, hls=True):
                    break
        if not self.counts["hls"]:
            self.add(stream.get("hlsPlayUrl"), hls=True)

    def add(self, item, codec="", *, hls=False):
        url = item.get("url") if isinstance(item, dict) else item
        if not valid_media_url(url) or url in self.urls:
            return False
        self.urls.add(url)
        kind = "hls" if hls or urlsplit(url).path.lower().endswith(".m3u8") else "flv"
        self.counts[kind] += 1
        if codec in ("h264", "hevc"):
            self.counts[codec] += 1
        entry = {"url": url}
        bitrate = item.get("bitrate") if isinstance(item, dict) else None
        if isinstance(bitrate, (int, float)) and bitrate > 0:
            entry["bitrate"] = bitrate
        self.groups.setdefault((kind, codec == "hevc"), []).append(entry)
        return True

    def sources(self):
        result = {}
        for kind, field in (("flv", "flv_url_list"), ("hls", "m3u8_url_list")):
            items = self.groups.get((kind, False)) or self.groups.get((kind, True))
            if items:
                # Streamget selects by bitrate only when every quality provides one.
                result[field] = items if all("bitrate" in i for i in items) else [{"url": i["url"]} for i in items]
        return result

    def summary(self):
        return (
            f"候选地址数={len(self.urls)} H264={self.counts['h264']} HEVC={self.counts['hevc']} "
            f"FLV={self.counts['flv']} HLS={self.counts['hls']}{self.empty_layout}"
        )


def _profile_state(response: httpx.Response, report) -> dict | None:
    html = response.text
    state = re.search(r"<script[^>]*>\s*window\.INIT_STATE\s*=\s*", html)
    if not state:
        report("WARNING", "缺少主页状态数据", "尝试电脑直播间")
        return None
    try:
        data = decode_page_state(html, state.end())
    except ValueError as exc:
        report("WARNING", f"主页 JSON 解析失败 异常={type(exc).__name__}", "尝试电脑直播间")
        return None
    if not isinstance(data, dict):
        report("WARNING", "主页状态数据格式异常", "尝试电脑直播间")
        return None
    for section in data.values():
        if isinstance(section, dict) and (section.get("error_msg") or section.get("result") not in (None, 1)):
            code = section.get("result")
            message = log_message(str(section.get("error_msg") or "无"))
            report("DEBUG", f"主页返回 result={code if isinstance(code, int) else '未知'} 错误提示={message}")
    return data


def parse_profile_stream(response: httpx.Response, room_url: str, report) -> dict | None:
    user_id = urlsplit(room_url).path.rstrip("/").split("/")[-1]
    data = _profile_state(response, report)
    if not data:
        return {"room_status": "profile_invalid"}
    profile_eid = None
    has_live_hint = False
    live_profile = None
    for section in data.values():
        if not isinstance(section, dict):
            continue
        if section.get("error_msg"):
            check_access_message(str(section["error_msg"]))
        if section.get("result") == 1:
            profile = (section.get("userProfile") or {}).get("profile") or {}
            if user_id in (profile.get("eid"), profile.get("kwaiId")):
                profile_eid = profile.get("eid")
        for feed in section.get("feeds") or []:
            if feed.get("living") or feed.get("liveStreamId"):
                has_live_hint = True
            if feed.get("living") is not True:
                continue
            user = feed.get("user") or {}
            ids = {str(user[k]) for k in ("eid", "kwaiId") if user.get(k)}
            owner = feed.get("userEid")
            if (user_id not in ids and user_id != owner) or (
                owner and user.get("eid") and owner != user["eid"]
            ):
                report("DEBUG", "直播主播不匹配")
                continue
            streams = KuaishouStreams(feed)
            name = user.get("user_name")
            if name and streams.urls:
                report("DEBUG", f"结果=直播中 主播匹配=True living=True {streams.summary()}")
                return {"type": 2, "is_live": True, "live_url": room_url, "anchor_name": name, **streams.sources()}
            report("WARNING", f"直播中但缺少主播信息或播放地址 {streams.summary()}", "尝试电脑直播间")
            live_profile = {"room_status": "waiting_stream", "live_url": room_url, "anchor_name": name or ""}
    if not profile_eid and not has_live_hint:
        report("DEBUG", "分享页未返回匹配的主播资料")
        return {"room_status": "profile_invalid"}
    if live_profile:
        return live_profile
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
            final = urlsplit(str(response.url))
            if final.hostname != "www.kuaishou.com" or final.path.rstrip("/") != f"/profile/{user_id}":
                report("DEBUG", "公开主页跳转后地址与目标主播不匹配")
                return None
            data = _profile_state(response, report)
            for section in (data or {}).values():
                if not isinstance(section, dict):
                    continue
                if section.get("error_msg"):
                    check_access_message(str(section["error_msg"]))
                if section.get("result") != 1:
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
            if data:
                report("DEBUG", "公开主页未找到匹配主播的有效开播状态")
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
                "[快手] 主播={} 阶段=手机主页 原因=主页地址与直播间不匹配 下一步=尝试电脑直播间",
                user_id,
            )
            return {"room_status": "profile_invalid"}
        async with request_page(profile_url, MOBILE_HEADERS, self.proxy_addr, 12, "手机主页", "尝试电脑直播间") as (
            response,
            report,
        ):
            final = urlsplit(str(response.url))
            if final.path.rstrip("/") != f"/fw/user/{user_id}" or not (final.hostname or "").endswith(
                (".chenzhongtech.com", ".kuaishou.com")
            ):
                report("DEBUG", "手机主页跳转后地址与目标主播不匹配")
                return {"room_status": "profile_invalid"}
            return parse_profile_stream(response, room_url, report)

    async def fetch_web_stream_data(
        self,
        url: str,
        process_data: bool = True,
        on_cookies: Callable[[dict[str, str]], Awaitable[None]] | None = None,
    ) -> dict:
        url = url.strip()
        key = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
        headers = self._get_pc_headers() | {"referer": url}
        if self.cookies:
            headers["cookie"] = self.cookies
        async with request_page(url, headers, self.proxy_addr, 20, "电脑直播间", "等待下一轮检测") as (
            response,
            report,
        ):
            if not matches_room_url(str(response.url), key):
                report("DEBUG", "已跳离目标直播间，忽略跳转页面")
                return {"room_status": "pending"}
            html = response.text
            if response.cookies and on_cookies is not None:
                await on_cookies({cookie.name: cookie.value for cookie in response.cookies.jar})
            state = re.search(r"<script>window\.__INITIAL_STATE__=(.*?);\(function\(\)\{var s;", html, re.DOTALL)
            # The full state contains JavaScript values and generic ban messages; parse only the room data.
            initial_state = state.group(1) if state else ""
            room = re.search(r'"playList"\s*:\s*\[\s*(?=\{)', initial_state)
            if not room:
                if requires_verification(check_error_page(html)):
                    report("INFO", "需要手动验证")
                    return {"room_status": "verification_required"}
                if not state:
                    raise KuaishouPageError("快手直播页未返回直播数据，请检查登录状态或访问限制")
                raise KuaishouPageError("快手直播页缺少直播间数据，无法确认开播状态")
            try:
                room_data = decode_page_state(initial_state, room.end())
            except json.JSONDecodeError as exc:
                raise KuaishouPageError("快手直播间数据解析失败") from exc

            author = room_data.get("author") or {}
            live_stream = room_data.get("liveStream") or {}
            error = room_data.get("errorType") or {}
            message = " ".join(filter(None, (error.get("title"), error.get("content"))))
            author_match, owner_match = room_identity(key, author, live_stream)
            streams = KuaishouStreams(live_stream)
            living = author.get("living")
            offline = bool(re.search(r">\s*主播尚未开播，可以观看其他直播\s*<", html))
            evidence = (
                f"主播匹配={author_match} 流归属匹配={owner_match} living={living} "
                f"未开播提示={offline} {streams.summary()}"
            )
            if requires_verification(message):
                report("INFO", f"需要手动验证 {evidence}")
                return {"room_status": "verification_required"}
            if re.search(RATE_LIMIT_PROMPT, message):
                raise KuaishouRateLimitError
            if author and (not author_match or owner_match is False):
                report("DEBUG", f"主播或流归属不匹配，忽略推荐直播 {evidence}")
                return {"room_status": "pending"}
            if message:
                check_login_message(message)
                account_status = account_error_status(message)
                if account_status:
                    report("WARNING", f"账号状态={account_status}")
                    return {"account_status": account_status}
                raise KuaishouPageError(f"快手直播间错误：{message}")

            if not author_match:
                report("DEBUG", f"待确认，缺少匹配的主播信息 {evidence}")
                return {"room_status": "pending"}
            result = {"live_url": url, "anchor_name": author.get("name") or ""}
            if living is True and not offline:
                if result["anchor_name"] and streams.urls:
                    report("DEBUG", f"结果=直播中，匹配主播明确开播 {evidence}")
                    return {**result, "type": 2, "is_live": True, **streams.sources()}
                report("DEBUG", f"结果=等待取流，缺少主播名称或地址 {evidence}")
                return {**result, "room_status": "waiting_stream"}
            if not streams.urls and living is not True and (offline or living is False):
                report("DEBUG", f"结果=未开播，无候选地址 {evidence}")
                return {**result, "room_status": "offline"}
            report("DEBUG", f"结果=待确认，页面状态冲突或证据不足 {evidence}")
            pending = {**result, "room_status": "pending", "conflicting": bool(streams.urls) or offline}
            if not offline and result["anchor_name"] and streams.urls:
                pending["candidates"] = streams.sources()
            return pending
