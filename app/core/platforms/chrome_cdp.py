import asyncio
import json
import os
import re
import subprocess
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from ...utils.logger import logger


class ChromeTab:
    def __init__(self, socket, url, *, incognito=False):
        self.socket = socket
        self.url = url
        self.incognito = incognito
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
        if status in (200, 206) and url.startswith(("http://", "https://")):
            path = urlsplit(url).path.lower()
            if path.endswith(".flv") or response.get("mimeType") == "video/x-flv":
                self.media[url] = "flv_url_list"
            elif path.endswith(".m3u8") or response.get("mimeType", "").lower() in (
                "application/x-mpegurl",
                "application/vnd.apple.mpegurl",
                "audio/mpegurl",
            ):
                self.media[url] = "m3u8_url_list"

    async def attach(self, **options):
        if self.incognito:
            # Chrome's startup window and a CDP-created target can use different contexts.
            context = await self.call("Target.createBrowserContext", disposeOnDetach=True)
            options["browserContextId"] = context["browserContextId"]
        self.target = (await self.call("Target.createTarget", url="about:blank", **options))["targetId"]
        self.session = (await self.call("Target.attachToTarget", targetId=self.target, flatten=True))["sessionId"]

    async def navigate(self, *, use_cache=False):
        await self.call("Network.enable")
        if not use_cache:
            await self.call("Network.setCacheDisabled", cacheDisabled=True)
        await self.call("Page.navigate", url=self.url)

    async def close(self):
        self.session = None
        if self.target:
            with suppress(OSError, WebSocketException, RuntimeError):
                await self.call("Target.closeTarget", targetId=self.target)
        await self.socket.close()


def _browser_endpoint(port_file):
    try:
        content = port_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    if match := re.fullmatch(r"(\d+)\n(/devtools/browser/[\w-]+)\n?", content):
        return f"ws://127.0.0.1:{match[1]}{match[2]}"
    return None


class ChromeBrowser:
    def __init__(self, profile_name: str, *, incognito=False):
        self.profile_name = profile_name
        self.incognito = incognito
        self.idle = asyncio.Event()
        self.idle.set()
        self._browser_lock = asyncio.Lock()
        self._active_fetches = 0
        self._process = None
        self._endpoint = None
        self._visible = False
        self._closing = False

    async def _connect(self, visible, url):
        async with self._browser_lock:
            if self._closing:
                return None
            if self._process and self._process.poll() is None:
                if not self._endpoint:
                    return None
                if self._visible == visible:
                    return await connect(self._endpoint, proxy=None, open_timeout=4, close_timeout=1)
                if self._active_fetches > 1:
                    raise RuntimeError("Chrome profile busy")
                await self._stop_process()
                if self._process.poll() is None:
                    raise RuntimeError("Chrome mode switch failed")
            self._process = None
            local = Path(os.environ["LOCALAPPDATA"])
            profile = local / "StreamCap" / self.profile_name
            port_file = profile / "DevToolsActivePort"
            previous = _browser_endpoint(port_file)
            # Launching Chrome again with a running profile opens another blank tab.
            if previous and previous != self._endpoint:
                try:
                    socket = await connect(previous, proxy=None, open_timeout=1, close_timeout=1)
                except (OSError, WebSocketException):
                    pass
                else:
                    try:
                        browser = ChromeTab(socket, "")
                        version = await browser.call("Browser.getVersion")
                        headless = "HeadlessChrome" in version["userAgent"]
                        if visible != headless:
                            return socket
                        # Never close a visible browser or interrupt an attached tab to switch modes.
                        if not headless:
                            raise RuntimeError("Chrome profile busy")
                        targets = (await browser.call("Target.getTargets"))["targetInfos"]
                        if any(
                            page["attached"] or (page["url"] != "about:blank" and not page["url"].startswith(url))
                            for page in targets if page["type"] == "page"
                        ):
                            raise RuntimeError("Chrome profile busy")
                        await socket.send(json.dumps({"id": 3, "method": "Browser.close"}))
                        await asyncio.wait_for(socket.wait_closed(), timeout=5)
                    except (Exception, asyncio.CancelledError):
                        await socket.close()
                        raise
            roots = ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
            paths = (Path(os.environ[k]) / "Google/Chrome/Application/chrome.exe" for k in roots if k in os.environ)
            chrome = next((path for path in paths if path.is_file()), None)
            if not chrome and os.name == "nt":
                import winreg

                key = r"Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
                for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                        with suppress(OSError), winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as entry:
                            value, kind = winreg.QueryValueEx(entry, "")
                            if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                                continue
                            path = Path(os.path.expandvars(value).strip('"'))
                            if path.is_absolute() and path.name.lower() == "chrome.exe" and path.is_file():
                                chrome = path
                                break
                    if chrome:
                        break
            if not chrome:
                logger.warning("[CDP] 未找到 Chrome，跳过浏览器解析")
                return None
            profile.mkdir(parents=True, exist_ok=True)
            self._endpoint = None
            self._visible = visible
            flags = [] if visible else ["--headless=new", "--autoplay-policy=no-user-gesture-required"]
            if self.incognito:
                flags.append("--incognito")
            self._process = subprocess.Popen(
                [
                    str(chrome),
                    f"--user-data-dir={profile}",
                    "--remote-debugging-address=127.0.0.1",
                    "--remote-debugging-port=0",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                    "--disable-sync",
                    "--disable-background-mode",
                    "--mute-audio",
                    *flags,
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(100):
                if self._process.poll() is not None:
                    raise RuntimeError("Chrome exited")
                endpoint = _browser_endpoint(port_file)
                if endpoint and endpoint != previous:
                    self._endpoint = endpoint
                    return await connect(endpoint, proxy=None, open_timeout=4, close_timeout=1)
                await asyncio.sleep(0.1)
            raise TimeoutError("Chrome startup")

    @asynccontextmanager
    async def page(self, tab_type, url, *, visible=False, proxy=None, use_cache=False):
        tab = None
        self._active_fetches += 1
        self.idle.clear()
        try:
            socket = await self._connect(visible, url)
            if not socket:
                yield None
                return
            tab = tab_type(socket, url, incognito=self.incognito)
            async with self._browser_lock:
                await tab.open(keep_blank=self._process is not None and not visible, proxy=proxy)
            try:
                await tab.navigate(use_cache=use_cache)
            except TimeoutError:
                # An interactive login tab can finish navigating after the CDP reply deadline.
                if not visible:
                    raise
            yield tab
        finally:
            try:
                if tab:
                    await tab.close()
            finally:
                self._active_fetches -= 1
                await asyncio.shield(self._close_browser())

    async def _close_browser(self):
        async with self._browser_lock:
            if not self._closing and self._active_fetches:
                return
            try:
                await self._stop_process()
            finally:
                if not self._active_fetches:
                    self.idle.set()

    async def _stop_process(self):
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
            logger.warning("[CDP] 专用 Chrome 退出超时，尝试终止该进程")
            with suppress(OSError, subprocess.TimeoutExpired):
                process.terminate()
                await asyncio.to_thread(process.wait, 2)

    async def close(self):
        self._closing = True
        await self._close_browser()
