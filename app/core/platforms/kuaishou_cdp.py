import asyncio
import re
import sys
from collections.abc import Callable
from contextlib import suppress
from urllib.parse import urlsplit

from websockets.exceptions import WebSocketException

from ...utils.logger import logger
from .chrome_cdp import ChromeBrowser, ChromeTab
from .errors import account_error_status
from .kuaishou import KuaishouLoginError, KuaishouRateLimitError, KuaishouRoomRetryError, check_access_message

# Read only the current room. The embedded state is JavaScript and may contain undefined.
_ROOM = """(() => {
    if (location.origin !== 'https://live.kuaishou.com' || document.readyState === 'loading') return null;
    const blocks = Object.values(window.__INITIAL_STATE__ || {});
    const room = blocks.find(b => Array.isArray(b?.playList))?.playList[0];
    const author = room?.author || {};
    const stream = room?.liveStream || {};
    const login = [...document.querySelectorAll('button,a,span,div')].find(e =>
        e.offsetWidth && e.offsetHeight && e.getBoundingClientRect().top >= 0 &&
        e.getBoundingClientRect().top < 140 && e.innerText.trim() === '登录');
    const text = document.body?.innerText || '';
    const account = document.querySelector('.user-info-profile')?.getClientRects().length;
    const qr = document.querySelector('[class*="qrcode" i],[class*="qr-code" i]')?.getClientRects().length;
    return {
        path: location.pathname,
        login: !!(login || qr) && !account,
        needsLogin: !account && (!!qr || /请先登录|登录后(?:即可|才可)?观看|登录状态已失效/.test(text)),
        signedIn: !!account && !login && !qr,
        ids: [author.id, author.originUserId, author.kwaiId].filter(Boolean).map(String),
        name: author.name, living: author.living, streamId: stream.id, playUrls: stream.playUrls,
        playing: [...document.querySelectorAll('video')].some(v => v.videoWidth && v.readyState >= 2),
        offline: text.includes('主播尚未开播'),
        error: [room?.errorType?.title, room?.errorType?.content].filter(Boolean).join(' ')
    };
})()"""

_SHOW_LOGIN = """(() => {
    if (location.origin !== 'https://live.kuaishou.com') return;
    if (document.querySelector('[class*="qrcode" i],[class*="qr-code" i]')?.getClientRects().length) return;
    const buttons = [...document.querySelectorAll('button,a,span,div')].filter(e =>
        e.offsetWidth && e.offsetHeight && e.getBoundingClientRect().top >= 0 &&
        e.getBoundingClientRect().top < 140 && e.innerText.trim() === '登录');
    buttons.pop()?.click();
})()"""


class _RoomTab(ChromeTab):
    def _response(self, event):
        response = event["response"]
        url = response["url"]
        status = response["status"]
        if event["type"] == "Document" and url == self.url:
            retry = next((v for k, v in response["headers"].items() if k.lower() == "retry-after"), None)
            limit = KuaishouRateLimitError(retry)
            if status == 429 or limit.delay is not None:
                limit.stage = "Chrome 直播间"
                limit.anchor = urlsplit(url).path.split("/")[-1]
                limit.reason = "HTTP 429" if status == 429 else "Retry-After"
                raise limit
        super()._response(event)

    async def open(self, *, keep_blank, proxy):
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
        return result["result"].get("value")

    def stream(self, state):
        streams = state.get("playUrls") or {}
        group = streams[0] if isinstance(streams, list) else streams.get("h264") or {}
        items = (group.get("adaptationSet") or {}).get("representation") or []
        variants = [item for item in items if (item.get("url") or "").startswith(("https://", "http://"))]
        stream_id = state.get("streamId")
        # Ignore recommendations, ads and unrelated media fetched in the same tab.
        for url, field in self.media.items():
            if (stream_id and str(stream_id) in urlsplit(url).path) or (
                not stream_id and not variants and len(self.media) == 1 and state["playing"] and not state["offline"]
            ):
                if field == "flv_url_list" and variants:
                    if any(item["url"] == url for item in variants):
                        break
                return {field: [{"url": url}]}
        return {"flv_url_list": variants} if variants else None


class KuaishouBrowser:
    def __init__(self, on_login: Callable[[bool], None]):
        self.on_login = on_login
        self._chrome = ChromeBrowser("KuaishouChrome")
        self._login_task = None
        self._closing = False

    async def _login(self, url):
        signed_in = False
        try:
            # Both modes need exclusive access to the same persistent profile.
            await self._chrome.idle.wait()
            if self._closing:
                return
            async with self._chrome.page(_RoomTab, url, visible=True) as tab:
                if not tab:
                    return
                await tab.call("Page.bringToFront")
                self.on_login(False)
                prompted = False
                while True:
                    await asyncio.sleep(0.5)
                    state = await tab.snapshot()
                    if state and state["signedIn"]:
                        signed_in = True
                        return
                    if state and state["login"] and not prompted:
                        await tab.call("Runtime.evaluate", expression=_SHOW_LOGIN)
                        prompted = True
        except (OSError, RuntimeError, WebSocketException, KuaishouRateLimitError) as exc:
            logger.info("[快手] Chrome 登录窗口已关闭或连接中断 {}", type(exc).__name__)
        finally:
            self._login_task = None
            if signed_in and not self._closing:
                self.on_login(True)

    async def fetch(self, key):
        if sys.platform != "win32" or self._closing or not re.fullmatch(r"[\w-]+", key):
            return None
        if self._login_task:
            return {"room_status": "cdp_login"}
        url = f"https://live.kuaishou.com/u/{key}"
        try:
            async with self._chrome.page(_RoomTab, url) as tab, asyncio.timeout(18):
                if not tab:
                    return None
                started = asyncio.get_running_loop().time()
                while True:
                    await asyncio.sleep(0.4)
                    info = await tab.snapshot()
                    if not info or info["path"].rstrip("/") != f"/u/{key}":
                        continue
                    elapsed = asyncio.get_running_loop().time() - started
                    if key in info["ids"] and info.get("name"):
                        media = tab.stream(info)
                        if media and (tab.media or elapsed >= 4):
                            logger.info("[快手] 主播={} Chrome 取流成功 播放器请求数={}", key, len(tab.media))
                            return {"type": 2, "is_live": True, "live_url": url, "anchor_name": info["name"], **media}
                        if not media and (info["offline"] or info.get("living") is False) and elapsed >= 4:
                            return {"room_status": "offline", "live_url": url, "anchor_name": info["name"]}
                    if elapsed < 4:
                        continue
                    if info["error"]:
                        try:
                            check_access_message(info["error"], room_hint=True)
                        except KuaishouLoginError:
                            info["needsLogin"] = True
                        else:
                            account = account_error_status(info["error"])
                            if account:
                                return {"account_status": account}
                            if not info["needsLogin"]:
                                return {"room_status": "pending"}
                    if info["needsLogin"] or (
                        info["login"] and info["living"] and key in info["ids"] and not info["playing"]
                    ):
                        if not self._login_task:
                            self._login_task = asyncio.create_task(self._login(url))
                        return {"room_status": "cdp_login"}
        except (KuaishouRateLimitError, KuaishouRoomRetryError, TimeoutError):
            raise
        except (OSError, RuntimeError, WebSocketException) as exc:
            logger.warning("[快手] 主播={} Chrome 取流不可用 {}，尝试电脑网页", key, type(exc).__name__)
            return None

    async def close(self):
        self._closing = True
        if self._login_task:
            self._login_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._login_task
        await self._chrome.close()
