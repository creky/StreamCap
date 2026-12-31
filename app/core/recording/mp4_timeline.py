import re
from dataclasses import dataclass


@dataclass(frozen=True)
class PartTiming:
    seconds: float
    frames: int
    video_clock: int
    audio_seconds: float | None

    @classmethod
    def from_packets(cls, data: bytes):
        # The container duration can end at the last audio packet. Use the video decode timeline,
        # including the duration of the final frame, even when presentation timestamps jump.
        clocks = {int(i): int(rate) for i, rate in re.findall(rb"(?m)^#tb ([01]): 1/(\d+)", data)}
        first = last = None
        frames = samples = 0
        for packet in re.finditer(rb"(?m)^([01]), *(-?\d+), *-?\d+, *(\d+),", data):
            duration = int(packet[3])
            if packet[1] == b"1":
                samples += duration
                continue
            dts = int(packet[2])
            if first is None:
                first = dts
            last = dts + duration
            frames += 1
        if not clocks.get(0) or first is None or last <= first:
            raise OSError("无法确定视频轨时长")
        audio = samples / clocks[1] if clocks.get(1) and samples else None
        return cls((last - first) / clocks[0], frames, clocks[0], audio)


def aligned_audio(paths, timings):
    # Trim before joining: excess audio in one clip must not displace the next clip.
    inputs, filters, labels = [], [], []
    index = 0
    for number, (path, timing) in enumerate(zip(paths, timings, strict=True)):
        samples = round(timing.seconds * 48000)
        if timing.audio_seconds is None:
            source = "anullsrc=r=48000:cl=stereo,"
        else:
            index += 1
            inputs.extend(["-protocol_whitelist", "file", "-i", str(path)])
            source = (
                f"[{index}:a:0]aresample=48000:async=1:first_pts=0,"
                f"aformat=channel_layouts=stereo,apad=whole_len={samples},"
            )
        label = f"[audio{number}]"
        filters.append(f"{source}atrim=end_sample={samples},asetpts=N/SR/TB{label}")
        labels.append(label)
    filters.append(f"{''.join(labels)}concat=n={len(labels)}:v=0:a=1[aligned]")
    return [*inputs, "-filter_complex", ";".join(filters), "-map", "0:v:0", "-map", "[aligned]", "-c:a", "aac"]
