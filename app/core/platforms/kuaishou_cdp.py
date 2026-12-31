import asyncio
import re
import sys
from collections.abc import Callable
from contextlib import nullcontext, suppress
from time import monotonic
from urllib.parse import urlsplit

from websockets.exceptions import WebSocketException

from ...utils.logger import logger
from .chrome_cdp import ChromeBrowser, ChromeTab
from .errors import account_error_status
from .kuaishou import (
    RATE_LIMIT_PROMPT,
    KuaishouLoginError,
    KuaishouRateLimitError,
    KuaishouStreams,
    check_login_message,
    log_message,
    matches_room_url,
    page_notice,
    requires_verification,
    room_identity,
    valid_media_url,
)

_HOME = "https://live.kuaishou.com/"

# Read only the current room. The embedded state is JavaScript and may contain undefined.
_ROOM = """(() => {
    if (location.href === 'about:blank' || document.readyState === 'loading') return null;
    if (location.origin !== 'https://live.kuaishou.com') return {url: location.href};
    const blocks = Object.values(window.__INITIAL_STATE__ || {});
    const room = blocks.find(b => Array.isArray(b?.playList))?.playList[0];
    const author = room?.author || {};
    const stream = room?.liveStream || {};
    const login = [...document.querySelectorAll('button,a,span,div')].find(e =>
        e.offsetWidth && e.offsetHeight && e.getBoundingClientRect().top >= 0 &&
        e.getBoundingClientRect().top < 140 && e.innerText.trim() === '登录');
    const text = document.body?.innerText || '';
    const visible = selector => [...document.querySelectorAll(selector)].some(e =>
        e.getClientRects().length && getComputedStyle(e).visibility === 'visible');
    const account = visible('.user-info-profile');
    const videos = [...document.querySelectorAll('video')].filter(v =>
        v.videoWidth && v.getClientRects().length && getComputedStyle(v).visibility === 'visible');
    const video = videos.length === 1 ? videos[0] : null;
    const qr = visible('[class*="qrcode" i],[class*="qr-code" i]') &&
        /扫码登[录陆]|扫一扫.{0,12}登录|登录.{0,12}扫码|扫码.{0,12}登录|快手.{0,12}扫(码|一扫)/.test(text);
    return {
        url: location.href,
        loaded: document.readyState === 'complete',
        videos: videos.length,
        video: video && !video.paused && !video.ended && video.readyState >= 2
            ? {time: video.currentTime, src: video.currentSrc} : null,
        qr,
        verification: [...document.querySelectorAll('iframe')].some(e =>
            e.offsetWidth && e.offsetHeight && getComputedStyle(e).visibility === 'visible' &&
            /captcha|verify|challenge/i.test(e.src)),
        login: !!(login || qr) && !account,
        needsLogin: !account && (!!qr || /请先登录|登录后(?:即可|才可)?观看|登录状态已失效/.test(text)),
        signedIn: !!account && !login && !qr,
        author: {id: author.id, originUserId: author.originUserId, kwaiId: author.kwaiId},
        owner: {authorId: stream.authorId, ownerId: stream.ownerId, userEid: stream.userEid},
        name: author.name, living: author.living, streamId: stream.id, playUrls: stream.playUrls,
        hlsPlayUrl: stream.hlsPlayUrl, multiResolutionHlsPlayUrls: stream.multiResolutionHlsPlayUrls,
        offline: text.includes('主播尚未开播'),
        error: [room?.errorType?.title, room?.errorType?.content].filter(Boolean).join(' '),
        notice: !room && text.length < 1000 ? text : ''
    };
})()"""

_SHOW_LOGIN = """(() => {
    if (location.origin !== 'https://live.kuaishou.com') return;
    const buttons = [...document.querySelectorAll('button,a,span,div')].filter(e =>
        e.offsetWidth && e.offsetHeight && e.getBoundingClientRect().top >= 0 &&
        e.getBoundingClientRect().top < 140 && e.innerText.trim() === '登录');
    if (!buttons.length) return false;
    buttons.pop().click();
    return true;
})()"""


class _RoomTab(ChromeTab):
    async def open(self, *, keep_blank, proxy):
        self.last_video = None
        await self.attach(background=keep_blank)
        targets = (await self.call("Target.getTargets"))["targetInfos"]
        for page in targets:
            if page["type"] != "page" or page["targetId"] == self.target or page["attached"]:
                continue
            url = page["url"]
            if url == "about:blank" and keep_blank:
                # Keep our window alive between concurrent checks until Browser.close.
                keep_blank = False
                continue
            if url == "about:blank" or url.startswith("https://live.kuaishou.com/u/"):
                with suppress(RuntimeError):
                    await self.call("Target.closeTarget", targetId=page["targetId"])

    async def snapshot(self):
        result = await self.call("Runtime.evaluate", expression=_ROOM, returnByValue=True)
        state = result["result"].get("value")
        if self.url == _HOME and state and "signedIn" not in state:
            return None
        if self.url == _HOME and state and state["notice"] and not (state["signedIn"] or state["login"]):
            try:
                check_login_message(state["notice"])
            except KuaishouLoginError:
                state["needsLogin"] = True
        if not state or self.url == _HOME or "author" not in state:
            self.last_video = None
            return state
        key = urlsplit(self.url).path.rsplit("/", 1)[-1]
        author, owner = room_identity(key, state["author"], state["owner"])
        state["authorMatch"], state["ownerMatch"] = author, owner
        state["matched"] = matches_room_url(state["url"], key) and author and owner is not False
        video = state["video"]
        previous = self.last_video
        self.last_video = video if state["matched"] else None
        state["progressing"] = None if video and not previous else bool(
            video and previous and video["src"] == previous["src"] and video["time"] > previous["time"]
        )
        streams = KuaishouStreams(state)
        state["streams"] = streams
        state["requested"] = {}
        # A player request can belong to a recommendation even before the page redirects.
        stream_id = state.get("streamId")
        pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(str(stream_id))}(?![A-Za-z0-9])") if stream_id else None
        if state["matched"]:
            for url, field in self.media.items():
                if not valid_media_url(url):
                    continue
                if video and valid_media_url(video["src"]) and video["src"] != url:
                    continue
                if url in streams.urls or (pattern and pattern.search(urlsplit(url).path)):
                    state["requested"][field] = [{"url": url}]
                    streams.add(url, hls=field == "m3u8_url_list")
        return state


def playing_stream(state, url):
    if not (state.get("matched") and state.get("name") and state.get("progressing") and state.get("requested")):
        return None
    # With conflicting page hints, use only media the target player actually received.
    if state["verification"] or state["needsLogin"] or state["error"] or state["offline"]:
        sources = state["requested"]
    else:
        sources = state["streams"].sources()
    return {"type": 2, "is_live": True, "live_url": url, "anchor_name": state["name"], **sources}


def playback_summary(state):
    streams = state.get("streams")
    candidates = streams.summary() if streams else "候选地址数=未知"
    return (
        f"主播匹配={state.get('authorMatch')} 流归属匹配={state.get('ownerMatch')} "
        f"living={state.get('living')} 未开播提示={state.get('offline')} {candidates} "
        f"可见视频数={state.get('videos')} 播放进度递增={state.get('progressing')} "
        f"播放器请求匹配={bool(state.get('requested'))} 验证弹窗={state.get('verification')}"
    )


class KuaishouBrowser:
    def __init__(self, on_login: Callable[[str], None], on_verified, *, use_login: bool):
        self.on_login = on_login
        self.on_verified = on_verified
        self.use_login = use_login
        self._chrome = ChromeBrowser("KuaishouChrome" if use_login else "KuaishouGuestChrome", incognito=not use_login)
        self._interactive = self._chrome if use_login else ChromeBrowser("KuaishouGuestVerification", incognito=True)
        self._login_task = None
        self._verification_key = None
        self._login_checked = False
        self._login_dismissed = False
        self._focus_login = False
        self._closing = False

    def recheck_login(self):
        self._login_checked = False

    def request_login(self, *, manual=False, verify_key=None):
        if self._closing or sys.platform != "win32":
            return
        if not self.use_login and not verify_key:
            return
        if verify_key is not None and (not manual or not re.fullmatch(r"[\w-]+", verify_key)):
            return
        if self._login_task:
            if manual:
                if verify_key != self._verification_key:
                    self.on_login("verification_busy")
                self._focus_login = True
            return
        if self._login_dismissed and not manual:
            return
        self._verification_key = verify_key
        if verify_key:
            logger.info("[快手] 主播={} 手动打开验证窗口", verify_key)
        else:
            logger.info("[快手] 准备打开扫码窗口，手动={}", manual)
        self._focus_login = True
        self._login_task = asyncio.create_task(self._login())

    async def check_login(self) -> None:
        if not self.use_login or sys.platform != "win32" or self._closing:
            return
        if self._login_task or self._login_checked or self._login_dismissed:
            return
        # Mark before yielding so concurrent room checks share the same home page check.
        self._login_checked = True
        try:
            async with self._chrome.page(_RoomTab, _HOME) as tab, asyncio.timeout(12):
                if not tab:
                    logger.debug("[快手] Chrome 首页登录检查跳过，未取得标签页")
                    return
                started = monotonic()
                while True:
                    await asyncio.sleep(0.5)
                    state = await tab.snapshot()
                    if not state:
                        continue
                    if state["verification"] or requires_verification(state["error"] or state["notice"]):
                        logger.debug("[快手] 首页出现验证提示，按各直播间实际播放状态判断")
                        break
                    if re.search(RATE_LIMIT_PROMPT, state["error"] or state["notice"]):
                        raise KuaishouRateLimitError
                    if state["signedIn"]:
                        logger.info("[快手] Chrome 已复用登录状态")
                        break
                    if monotonic() - started >= 5 and (state["login"] or state["needsLogin"]):
                        logger.debug("[快手] Chrome 首页检测到登录提示，二维码={}", state["qr"])
                        self.request_login()
                        break
        except KuaishouRateLimitError:
            self._login_checked = False
            raise
        except (OSError, RuntimeError, WebSocketException) as exc:
            logger.info("[快手] Chrome 登录状态未确认 {}，继续查播", type(exc).__name__)

    async def _login(self):
        key = self._verification_key
        url = f"{_HOME}u/{key}" if key else _HOME
        completed = False
        opened = False
        result = None
        try:
            await self._interactive.idle.wait()
            if self._closing:
                return
            async with self._interactive.page(_RoomTab, url, visible=True, use_cache=bool(key)) as tab:
                if not tab:
                    return
                opened = True
                if not key:
                    self.on_login("opened")
                prompted = clicked = False
                ready_since = None
                saw_verification = False
                login_since = None
                while True:
                    try:
                        # Keep all CDP reads on this task, including requests from repeated UI clicks.
                        if self._focus_login:
                            self._focus_login = False
                            clicked = False
                            with suppress(RuntimeError):
                                window = await tab.call("Browser.getWindowForTarget", targetId=tab.target)
                                if window["bounds"].get("windowState") == "minimized":
                                    await tab.call(
                                        "Browser.setWindowBounds", windowId=window["windowId"],
                                        bounds={"windowState": "normal"},
                                    )
                            await tab.call("Target.activateTarget", targetId=tab.target)
                            await tab.call("Page.bringToFront")
                        await asyncio.sleep(0.5)
                        state = await tab.snapshot()
                        if not state or "signedIn" not in state:
                            ready_since = None
                            continue
                        # A challenged room can still show the signed-in account in its header.
                        ready = state["signedIn"]
                        if key:
                            result = playing_stream(state, url)
                            if result:
                                logger.info("[快手] 主播={} 手动窗口已确认目标播放 {}", key, playback_summary(state))
                                completed = True
                                break
                            if state["verification"]:
                                if not saw_verification:
                                    logger.info(
                                        "[快手] 主播={} 验证页面已显示，等待手动完成 {}", key, playback_summary(state)
                                    )
                                saw_verification = True
                                ready_since = None
                                continue
                            if not self.use_login and state["needsLogin"]:
                                login_since = login_since or monotonic()
                                if monotonic() - login_since < 4:
                                    continue
                                self.on_login("guest_login_required")
                                return
                            login_since = None
                            # The initial page data can remain stale after the verification frame closes.
                            matched = not state["error"] and state["matched"]
                            ready = (
                                matches_room_url(state["url"], key) and not state["needsLogin"]
                                and (saw_verification or matched)
                            )
                        if ready:
                            ready_since = ready_since or monotonic()
                            if monotonic() - ready_since >= (3 if key else 1):
                                completed = True
                                break
                            continue
                        ready_since = None
                        if key:
                            continue
                        if state["qr"] and not prompted:
                            prompted = True
                            self.on_login("prompt")
                        elif not prompted and not clicked and (state["login"] or state["needsLogin"]):
                            result = await tab.call("Runtime.evaluate", expression=_SHOW_LOGIN, returnByValue=True)
                            clicked = result["result"].get("value", False)
                    except TimeoutError:
                        continue
                    except RuntimeError:
                        # A redirect may replace the JS context without closing the user's tab.
                        try:
                            targets = (await tab.call("Target.getTargets"))["targetInfos"]
                        except TimeoutError:
                            continue
                        if not any(item["targetId"] == tab.target for item in targets):
                            return
                if key and completed and not result and not self.use_login and not self._closing:
                    # Recheck before closing the only tab that holds the guest verification session.
                    logger.info("[快手] 主播={} 验证页面已消失，在原无痕标签页复查", key)
                    tab.media.clear()
                    tab.last_video = None
                    await tab.navigate(use_cache=True)
                    result = await self.fetch(key, verification_tab=tab)
            if key and completed and not self._closing:
                if self.use_login and not result:
                    logger.info("[快手] 主播={} 验证页面已消失，仅复查当前直播间", key)
                    result = await self.fetch(key)
                result = result or {}
                status = result.get("room_status")
                if result.get("is_live") or status in ("offline", "waiting_stream"):
                    self.on_verified(key, result)
                else:
                    logger.info("[快手] 主播={} 复查未确认，保持暂停，状态={}", key, status)
        except KuaishouRateLimitError:
            logger.warning("[快手] Chrome 交互页面请求受限，停止本次复查")
        except (OSError, RuntimeError, WebSocketException) as exc:
            logger.info("[快手] Chrome 交互窗口已关闭或连接中断 {}", type(exc).__name__)
        finally:
            self._login_task = None
            self._verification_key = None
            if not self._closing:
                if key:
                    if not opened:
                        self.on_login("verification_failed")
                else:
                    self._login_checked = True
                    self._login_dismissed = not completed
                    self.on_login("signed_in" if completed else "closed" if opened else "failed")

    async def fetch(self, key, *, verification_tab=None):
        begin = monotonic()
        info = None

        def report(result, reason, level="DEBUG"):
            state = info or {}
            error = log_message(state.get("error") or "") or page_notice(state.get("notice") or "")
            logger.opt(depth=1).log(
                level,
                "[快手] 主播={} Chrome 检测结果={} 原因={} 耗时={}ms 快照={} 已登录={} 登录提示={} "
                "需登录={} {} 页面提示={}",
                key,
                result,
                reason,
                round((monotonic() - begin) * 1000),
                bool(state),
                state.get("signedIn"),
                state.get("login"),
                state.get("needsLogin"),
                playback_summary(state),
                error or "无",
            )

        if sys.platform != "win32" or self._closing or not re.fullmatch(r"[\w-]+", key):
            report("跳过", "非 Windows、正在关闭或主播标识无效")
            return None
        verifying = asyncio.current_task() is self._login_task
        if self._login_task and not verifying:
            if self._verification_key == key:
                report("跳过", "本直播间正在手动验证")
                return {"room_status": "verification_required"}
            if not self._verification_key:
                report("cdp_login", "等待扫码登录")
                return {"room_status": "cdp_login"}
            if self.use_login:
                report("跳过", "登录环境正在验证其他房间，继续本房间的网页检测")
                return None
        url = f"https://live.kuaishou.com/u/{key}"
        waiting_stream = None
        try:
            page = nullcontext(verification_tab) if verification_tab else self._chrome.page(_RoomTab, url)
            async with page as tab, asyncio.timeout(18):
                if not tab:
                    report("不可用", "未取得标签页")
                    return None
                started = asyncio.get_running_loop().time()
                prompt_since = None
                while True:
                    await asyncio.sleep(0.4)
                    info = await tab.snapshot()
                    if not info:
                        continue
                    elapsed = asyncio.get_running_loop().time() - started
                    if not matches_room_url(info["url"], key):
                        report("pending", "已跳离目标直播间", "INFO")
                        return {"room_status": "pending"}
                    live = playing_stream(info, url)
                    if live:
                        report("live", "目标直播流请求匹配且视频持续播放", "INFO")
                        return live
                    challenge = info["verification"] or requires_verification(info["error"] or info["notice"])
                    if not challenge and re.search(RATE_LIMIT_PROMPT, info["error"] or info["notice"]):
                        report("rate_limited", "快手请求受限", "WARNING")
                        raise KuaishouRateLimitError
                    if challenge or info["needsLogin"] or (info["requested"] and (info["error"] or info["login"])):
                        # A prompt can precede the first frames. Measure from its first snapshot, not navigation.
                        prompt_since = prompt_since or monotonic()
                        if monotonic() - prompt_since < 4:
                            continue
                    else:
                        prompt_since = None
                    if challenge:
                        report("verification_required", "需要手动验证", "INFO")
                        return {"room_status": "verification_required"}
                    if not self.use_login and info["needsLogin"]:
                        report("login_required", "访客模式下页面要求登录", "INFO")
                        return {"room_status": "login_required"}
                    if not info["matched"] and any(info["author"].values()):
                        report("pending", "主播或流归属不匹配", "INFO")
                        return {"room_status": "pending"}
                    if info["signedIn"]:
                        self._login_checked = True
                        self._login_dismissed = False
                    elif self.use_login and elapsed >= 4 and (info["login"] or info["needsLogin"]):
                        self.request_login()
                    waiting_stream = None
                    if info["matched"] and not info["error"] and not info["needsLogin"]:
                        streams = info["streams"]
                        room = {"live_url": url, "anchor_name": info.get("name") or ""}
                        if info.get("living") is True and not info["offline"]:
                            waiting_stream = {**room, "room_status": "waiting_stream"}
                        elif not streams.urls and not info["video"] and info.get("living") is not True:
                            if info["offline"]:
                                report("offline", "页面明确提示未开播且无候选地址")
                                return {**room, "room_status": "offline"}
                            if info.get("living") is False and info["loaded"] and elapsed >= 4:
                                report("offline", "页面加载完成，living=false 且无候选地址")
                                return {**room, "room_status": "offline"}
                    if elapsed < 4:
                        continue
                    if info["error"] or info["notice"]:
                        try:
                            check_login_message(info["error"] or info["notice"])
                        except KuaishouLoginError:
                            if info["signedIn"]:
                                self.recheck_login()
                                report("login_required", "已登录但页面要求重新登录")
                                return {"room_status": "login_required"}
                            self.request_login()
                            info["needsLogin"] = True
                        else:
                            account = account_error_status(info["error"])
                            if account:
                                report(account, "账号状态异常")
                                return {"account_status": account}
                            if (
                                info["error"] and not info["needsLogin"]
                                and (self._verification_key or not self._login_task)
                            ):
                                report("pending", "直播间返回错误")
                                return {"room_status": "pending"}
                    login_pending = self._login_task and not self._verification_key
                    if login_pending or info["needsLogin"] or (self.use_login and info["login"]):
                        status = "cdp_login" if login_pending else "login_required"
                        report(status, "登录提示或扫码中")
                        return {"room_status": status}
        except TimeoutError:
            if info and (
                info.get("verification") or requires_verification(info.get("error") or info.get("notice", ""))
            ):
                report("verification_required", "验证提示持续至检测超时", "INFO")
                return {"room_status": "verification_required"}
            if waiting_stream:
                report("waiting_stream", "已确认开播，尚未确认可播放的目标直播流")
                return waiting_stream
            if info:
                conflict = bool(info.get("streams") and info["streams"].urls)
                report("pending", "页面信息不足或未确认目标流在播放")
                return {"room_status": "pending", "conflicting": conflict}
            report("timeout", "浏览器检测超时")
            raise
        except (OSError, RuntimeError, WebSocketException) as exc:
            report("不可用", type(exc).__name__)
            logger.warning("[快手] 主播={} Chrome 取流不可用 {}，尝试电脑网页", key, type(exc).__name__)
            return None

    async def close(self):
        self._closing = True
        if self._login_task:
            self._login_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._login_task
        await self._chrome.close()
        if self._interactive is not self._chrome:
            await self._interactive.close()
