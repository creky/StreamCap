import asyncio
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from ...utils.logger import logger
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


class _RoomTab:
    def __init__(self, socket, url):
        self.socket = socket
        self.url = url
        self.target = None
        self.session = None
        self.sequence = 0
        self.media = {}

    async def call(self, method, **params):
        self.sequence += 1
        command = {"id": self.sequence, "method": method, "params": params}
        if self.session and not method.startswith(("Target.", "Browser.")):
            command["sessionId"] = self.session
        async with asyncio.timeout(6):
            await self.socket.send(json.dumps(command))
            while True:
                event = json.loads(await self.socket.recv())
                if event.get("id") == self.sequence:
                    if "error" in event:
                        raise RuntimeError(method)
                    return event["result"]
                if event.get("sessionId") == self.session and event.get("method") == "Network.responseReceived":
                    self._response(event["params"])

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
        if status in (200, 206) and url.startswith(("http://", "https://")):
            path = urlsplit(url).path.lower()
            if path.endswith(".flv") or response.get("mimeType") == "video/x-flv":
                self.media[url] = "flv_url_list"
            elif path.endswith(".m3u8"):
                self.media[url] = "m3u8_url_list"

    async def open(self):
        self.target = (await self.call("Target.createTarget", url="about:blank", background=True))["targetId"]
        self.session = (await self.call("Target.attachToTarget", targetId=self.target, flatten=True))["sessionId"]
        await self.call("Network.enable")
        await self.call("Network.setCacheDisabled", cacheDisabled=True)
        await self.call("Page.navigate", url=self.url)

    async def snapshot(self):
        result = await self.call("Runtime.evaluate", expression=_ROOM, returnByValue=True)
        return result["result"].get("value")

    async def show(self, visible):
        window = await self.call("Browser.getWindowForTarget", targetId=self.target)
        bounds = {"windowState": "normal" if visible else "minimized"}
        if window["bounds"]["windowState"] != bounds["windowState"]:
            await self.call("Browser.setWindowBounds", windowId=window["windowId"], bounds=bounds)
        if visible:
            await self.call("Page.bringToFront")
            await self.call("Runtime.evaluate", expression=_SHOW_LOGIN)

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

    async def close(self):
        if self.target:
            with suppress(OSError, WebSocketException, RuntimeError, KuaishouRateLimitError):
                await self.call("Target.closeTarget", targetId=self.target)
        await self.socket.close()


class KuaishouBrowser:
    def __init__(self, on_login: Callable[[bool], None]):
        self.on_login = on_login
        self._browser_lock = asyncio.Lock()
        self._active_fetches = 0
        self._process = None
        self._endpoint = None
        self._login_task = None
        self._closing = False

    async def _start(self):
        async with self._browser_lock:
            if self._closing:
                return None
            if self._process and self._process.poll() is None:
                return self._endpoint
            local = Path(os.environ["LOCALAPPDATA"])
            profile = local / "StreamCap" / "KuaishouChrome"
            roots = ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
            paths = (Path(os.environ[k]) / "Google/Chrome/Application/chrome.exe" for k in roots if k in os.environ)
            chrome = next((path for path in paths if path.is_file()), None)
            if not chrome:
                logger.warning("[快手] 未找到 Chrome，沿用电脑网页检测")
                return None
            profile.mkdir(parents=True, exist_ok=True)
            port_file = profile / "DevToolsActivePort"
            previous = port_file.read_text(encoding="utf-8") if port_file.exists() else ""
            self._endpoint = None
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = 7  # SW_SHOWMINNOACTIVE
            self._process = subprocess.Popen(
                [
                    str(chrome), f"--user-data-dir={profile}", "--remote-debugging-address=127.0.0.1",
                    "--remote-debugging-port=0", "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                    "--disable-sync", "--disable-background-mode", "--mute-audio", "--start-minimized", "about:blank",
                ],
                startupinfo=startup, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            for _ in range(100):
                if self._process.poll() is not None:
                    raise RuntimeError("Chrome exited")
                if port_file.exists():
                    content = port_file.read_text(encoding="utf-8")
                    if content != previous and len(content.splitlines()) == 2:
                        port, path = content.splitlines()
                        self._endpoint = f"ws://127.0.0.1:{int(port)}{path}"
                        return self._endpoint
                await asyncio.sleep(0.1)
            raise TimeoutError("Chrome startup")

    async def _login(self, tab):
        signed_in = False
        try:
            await tab.show(True)
            self.on_login(False)
            while True:
                await asyncio.sleep(1)
                state = await tab.snapshot()
                if state and state["signedIn"]:
                    signed_in = True
                    await tab.show(False)
                    return
        except (OSError, RuntimeError, WebSocketException) as exc:
            logger.info("[快手] Chrome 登录窗口已关闭或连接中断 {}", type(exc).__name__)
        finally:
            try:
                await tab.close()
            finally:
                self._login_task = None
                await asyncio.shield(self._close_browser())
            if signed_in and not self._closing:
                self.on_login(True)

    async def fetch(self, key):
        if sys.platform != "win32" or self._closing or not re.fullmatch(r"[\w-]+", key):
            return None
        if self._login_task:
            return {"room_status": "cdp_login"}
        url = f"https://live.kuaishou.com/u/{key}"
        tab = None
        self._active_fetches += 1
        try:
            endpoint = await self._start()
            if not endpoint:
                return None
            socket = await connect(endpoint, proxy=None, open_timeout=4, close_timeout=1)
            tab = _RoomTab(socket, url)
            async with asyncio.timeout(18):
                await tab.open()
                if not self._login_task:
                    await tab.show(False)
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
                    if elapsed < 2:
                        continue
                    if info["error"] and not info["login"]:
                        try:
                            check_access_message(info["error"], room_hint=True)
                        except KuaishouLoginError:
                            info["login"] = True
                        else:
                            account = account_error_status(info["error"])
                            return {"account_status": account} if account else {"room_status": "pending"}
                    if info["login"]:
                        if not self._login_task:
                            self._login_task = asyncio.create_task(self._login(tab))
                            tab = None
                        return {"room_status": "cdp_login"}
        except (KuaishouRateLimitError, KuaishouRoomRetryError):
            raise
        except (OSError, RuntimeError, WebSocketException) as exc:
            logger.warning("[快手] 主播={} Chrome 取流不可用 {}，尝试电脑网页", key, type(exc).__name__)
            return None
        finally:
            try:
                if tab:
                    await tab.close()
            finally:
                self._active_fetches -= 1
                await asyncio.shield(self._close_browser())

    async def _close_browser(self):
        async with self._browser_lock:
            if not self._closing and (self._active_fetches or self._login_task):
                return
            process = self._process
            if not process or process.poll() is not None:
                return
            if self._endpoint:
                with suppress(OSError, WebSocketException):
                    async with connect(self._endpoint, proxy=None, open_timeout=2, close_timeout=1) as ws:
                        await ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
            try:
                await asyncio.to_thread(process.wait, 5)
            except subprocess.TimeoutExpired:
                logger.warning("[快手] 专用 Chrome 退出超时，尝试终止该进程")
                with suppress(OSError, subprocess.TimeoutExpired):
                    process.terminate()
                    await asyncio.to_thread(process.wait, 2)

    async def close(self):
        self._closing = True
        if self._login_task:
            self._login_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._login_task
        await self._close_browser()
