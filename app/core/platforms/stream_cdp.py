import asyncio
import base64
import sys
from urllib.parse import urlsplit

from streamget import StreamData
from websockets.exceptions import WebSocketException

from ...utils.logger import logger
from .chrome_cdp import ChromeBrowser, ChromeTab
from .detection_slots import DetectionSlots
from .platform_handlers import get_platform_info

_PLAYER = """(() => {
    const players = [...document.querySelectorAll('video,audio')].filter(p =>
        !p.paused && !p.ended && p.readyState >= 2 && p.currentTime > 0 &&
        (p.tagName === 'AUDIO' || (p.videoWidth && p.getClientRects().length)));
    if (players.length !== 1) return null;
    const player = players[0];
    return {url: location.href, title: document.title, time: player.currentTime,
        live: player.duration === Infinity, source: player.currentSrc,
        author: document.querySelector('meta[name="author"]')?.content};
})()"""


class _StreamTab(ChromeTab):
    async def open(self, *, keep_blank, proxy):
        self.requests = {}
        self.frame = None
        options = {"proxyServer": proxy} if proxy else {}
        context = await self.call("Target.createBrowserContext", disposeOnDetach=True, **options)
        await self.attach(browserContextId=context["browserContextId"])

    def _response(self, event):
        if event["type"] == "Document" and not self.frame:
            self.frame = event.get("frameId")
            if event["response"]["status"] >= 400:
                raise RuntimeError("Room unavailable")
        if not self.frame or event.get("frameId") != self.frame:
            return
        super()._response(event)
        url = event["response"]["url"]
        if url in self.media:
            self.requests[url] = event["requestId"]

    async def source(self, player, known_live):
        if player["source"] in self.media:
            candidates = [player["source"]]
        else:
            candidates = list(self.media)
        if not candidates or len(candidates) > 6:
            return None
        live = []
        for url in candidates:
            if self.media[url] == "flv_url_list":
                if player["live"] or known_live:
                    live.append(url)
                continue
            try:
                result = await self.call("Network.getResponseBody", requestId=self.requests[url])
            except RuntimeError:
                continue
            body = result["body"]
            if result.get("base64Encoded"):
                body = base64.b64decode(body).decode("utf-8", "replace")
            # Use the active media playlist, excluding master playlists and finished replays.
            if "#EXTM3U" in body and "#EXTINF:" in body and "#EXT-X-ENDLIST" not in body:
                live.append(url)
        return live[0] if len(live) == 1 else None


class StreamBrowser:
    def __init__(self, max_concurrent):
        self._chrome = ChromeBrowser("StreamChrome")
        self.slots = DetectionSlots(max_concurrent)

    async def fetch(self, url, platform, name, previous, proxy) -> tuple[StreamData | None, str]:
        if sys.platform != "win32" or not url.startswith(("https://", "http://")):
            return None, ""
        if proxy and "@" in proxy:
            logger.info("[{}] Chrome 不支持当前代理认证方式，保留原解析结果", platform)
            return None, ""
        room = urlsplit(url)
        site = get_platform_info(room._replace(query="", fragment="").geturl())[0]
        if not site or room.path.lower().endswith((".m3u8", ".flv")):
            return None, ""
        try:
            async with asyncio.timeout(22), self.slots, self._chrome.page(_StreamTab, url, proxy=proxy) as tab:
                if not tab:
                    return None, "chrome_unavailable"
                last_player = None
                for _ in range(24):
                    await asyncio.sleep(0.5)
                    result = await tab.call("Runtime.evaluate", expression=_PLAYER, returnByValue=True)
                    player = result["result"].get("value")
                    if not player or not tab.media:
                        continue
                    if (
                        not last_player
                        or player["source"] != last_player["source"]
                        or player["time"] <= last_player["time"]
                    ):
                        last_player = player
                        continue
                    current = urlsplit(player["url"])
                    if get_platform_info(current._replace(query="", fragment="").geturl())[0] != site:
                        return None, "chrome_mismatch"
                    if current.hostname == room.hostname and current.path.rstrip("/") != room.path.rstrip("/"):
                        return None, "chrome_mismatch"
                    source = await tab.source(player, previous and previous.is_live)
                    if not source:
                        last_player = player
                        continue
                    flv = tab.media[source] == "flv_url_list"
                    anchor = (previous and previous.anchor_name) or name or player.get("author")
                    logger.info("[{}] Chrome 兜底取流成功，格式={}", platform, "FLV" if flv else "HLS")
                    return StreamData(
                        platform=platform,
                        is_live=True,
                        live_url=url,
                        record_url=source,
                        anchor_name=anchor or current.path.rstrip("/").rsplit("/", 1)[-1] or platform,
                        title=(previous and previous.title) or player["title"],
                        flv_url=source if flv else None,
                        m3u8_url=None if flv else source,
                        extra=previous.extra if previous else None,
                    ), ""
        except (OSError, RuntimeError, ValueError, WebSocketException) as exc:
            logger.info("[{}] Chrome 兜底未取到直播流，{}", platform, type(exc).__name__)
            return None, "chrome_timeout" if isinstance(exc, TimeoutError) else "chrome_failed"
        return None, "chrome_no_stream"

    async def close(self):
        await self._chrome.close()
