import asyncio
import os
import time
from typing import Optional

import aiofiles
import httpx

from ...utils.logger import logger


class DirectStreamDownloader:
    """
    Directly download the live stream using HTTP requests, used to handle FLV streams that ffmpeg cannot handle normally
    """

    def __init__(
        self,
        record_url: str,
        save_path: str,
        headers: Optional[dict[str, str]] = None,
        proxy: Optional[str] = None,
        chunk_size: int = 1024 * 16,
    ):  # 16KB chunks
        self.record_url = record_url
        self.save_path = save_path
        self.headers = headers or {}
        self.proxy = proxy or None
        self.chunk_size = chunk_size
        self.stop_event = asyncio.Event()
        self.process = None
        self.download_task = None
        self.total_bytes = 0
        self.created_output = False
        self.start_time = None
        self.last_chunk_time = None
        self.read_timeout = 45.0
        self.failure = None

    async def start_download(self) -> bool:
        self.start_time = time.time()
        self.last_chunk_time = self.start_time
        self.download_task = asyncio.create_task(self._download_stream())
        return True

    async def stop_download(self) -> None:
        if not self.stop_event.is_set():
            self.stop_event.set()
            if self.download_task:
                try:
                    await asyncio.wait_for(self.download_task, timeout=10.0)
                except asyncio.TimeoutError:
                    logger.warning(f"Download Timeout: {self.record_url}")
                except Exception as e:
                    logger.error(f"Download Error: {e}")

    async def _download_stream(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.save_path), exist_ok=True)

            timeout = httpx.Timeout(connect=15.0, read=self.read_timeout, write=30.0, pool=None)

            async with httpx.AsyncClient(
                headers=self.headers, proxy=self.proxy, timeout=timeout, follow_redirects=True, max_redirects=5
            ) as client:
                async with client.stream("GET", self.record_url) as response:
                    # Accept 2xx status codes (200, 201, 206, etc.)
                    if not (200 <= response.status_code < 300):
                        self.failure = f"HTTP {response.status_code}"
                        logger.error(f"Request Stream Failed, Status Code: {response.status_code}")
                        return

                    # Log if redirect occurred
                    if response.history:
                        redirect_count = len(response.history)
                        final_url = str(response.url)
                        logger.info(f"Redirected {redirect_count} time(s) to: {final_url}")

                    async with aiofiles.open(self.save_path, "xb") as f:
                        self.created_output = True
                        async for chunk in response.aiter_bytes(self.chunk_size):
                            if self.stop_event.is_set():
                                break

                            await f.write(chunk)
                            self.total_bytes += len(chunk)
                            self.last_chunk_time = time.time()

                            # Please don't remove this comment code
                            # elapsed = time.time() - self.start_time
                            # if int(elapsed) % 10 == 0:
                            #     mb_downloaded = self.total_bytes / (1024 * 1024)
                            #     mb_per_sec = mb_downloaded / elapsed if elapsed > 0 else 0
                            #     logger.info(f"Downloaded {mb_downloaded:.2f} MB, Speed: {mb_per_sec:.2f} MB/s")

            logger.success(f"Download Completed: {self.save_path}")

        except asyncio.CancelledError:
            logger.info(f"Download Task Canceled: {self.record_url}")
        except httpx.ReadTimeout as exc:
            self.failure = exc
            logger.warning(f"Download stalled or stream ended due to read timeout: {self.record_url}")
        except Exception as e:
            self.failure = e
            logger.error(f"Download Error: {e}")
