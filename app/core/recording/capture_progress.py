import re
from collections import deque


class CaptureProgress:
    def __init__(self):
        self.seconds = None
        self.gap_seconds = 0

    async def read(self, stream):
        # FFmpeg writes progress and optional framecrc packet timestamps to the same pipe.
        tick = previous = None
        normal_frames = 0
        gaps = deque(maxlen=3)
        async for line in stream:
            if line.startswith(b"out_time_us="):
                value = line.removeprefix(b"out_time_us=").strip()
                if value.isdigit():
                    self.seconds = int(value) / 1_000_000
            elif line.startswith(b"#tb 0:"):
                if match := re.match(rb"#tb 0: (\d+)/(\d+)", line):
                    tick = int(match[1]) / int(match[2])
            elif line.startswith(b"#media_type 0: audio"):
                tick = None
            elif tick and not self.gap_seconds and line.startswith(b"0,"):
                dts = line.split(b",", 2)[1].strip()
                if not dts.lstrip(b"-").isdigit():
                    continue
                current = int(dts) * tick
                delta = current - previous if previous is not None else 0
                previous = current
                if 0 < delta < 0.25:
                    normal_frames += 1
                    continue
                # Require bursts of moving video between gaps. Low-rate video alone is healthy.
                if delta >= 2 and normal_frames >= 8:
                    gaps.append((current, delta))
                    if len(gaps) == 3 and current - gaps[0][0] + gaps[0][1] <= 30:
                        missing = sum(duration for _, duration in gaps)
                        if missing >= 9:
                            self.gap_seconds = missing
                elif delta < 0:
                    gaps.clear()
                normal_frames = 0
