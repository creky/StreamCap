import os
import re
import tempfile
from contextlib import contextmanager
from itertools import count
from pathlib import Path

# FFmpeg's %03d is a minimum width: 999 is followed by 1000.
SEGMENT_NUMBER = re.compile(r"_([0-9]{3}|[1-9][0-9]{3,})$")


def usable_recording_name(name: str | None) -> bool:
    # Emoji cleanup can leave a variation selector or a joiner without any visible name.
    if not name or not any(c.isprintable() and c not in " _\ufe0e\ufe0f" for c in name):
        return False
    if re.search(r'[\x00-\x1f/\\]', name) or name.endswith((".", " ")):
        return False
    if os.name == "nt":
        return not (os.path.isreserved(name) if hasattr(os.path, "isreserved") else Path(name).is_reserved())
    return True


def prepare_recording_directory(directory: str, *, create: bool) -> None:
    if create:
        os.makedirs(directory, exist_ok=True)
    # An existing directory can still be on read-only media or deny file creation.
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".streamcap-write-", suffix=".tmp") as probe:
        probe.write(b"\0")
        probe.flush()


@contextmanager
def reserve_output_stem(preferred: Path, formats: set[str], segmented: bool):
    directory = preferred.parent.resolve()
    suffixes = {"." + fmt.lower() for fmt in formats}

    def existing_stems():
        stems = set()
        for folder in (directory, directory / "original"):
            if folder.is_dir():
                stems.update(os.path.normcase(p.stem) for p in folder.iterdir() if p.suffix.lower() in suffixes)
        if segmented:
            stems.update(SEGMENT_NUMBER.sub("", name) for name in tuple(stems))
        return stems

    occupied = existing_stems()
    for number in count(1):
        stem = preferred.name if number == 1 else f"{preferred.name}({number})"
        name = os.path.normcase(stem)
        if name in occupied:
            continue

        # A literal name ending in _001 can also be a segment owned by another capture.
        family = name
        while match := SEGMENT_NUMBER.search(family):
            family = family[:match.start()]
        marker = directory / f".{family}.streamcap-lock"
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_TEMPORARY", 0)
        try:
            fd = os.open(marker, flags, 0o600)
        except FileExistsError:
            continue
        try:
            # A previous owner could have finished between the scan and the claim.
            occupied = existing_stems()
            if name in occupied:
                continue
            yield directory / stem
            return
        finally:
            os.close(fd)
            if os.name != "nt":
                marker.unlink()


def recording_output_files(save_path: str, segmented: bool) -> list[str]:
    path = Path(save_path)
    if not segmented:
        return [path.as_posix()] if path.is_file() else []
    if not path.parent.is_dir():
        return []

    prefix = os.path.normcase(path.stem.removesuffix("_%03d"))
    segments = []
    for entry in path.parent.iterdir():
        stem = os.path.normcase(entry.stem)
        if os.path.normcase(entry.suffix) != os.path.normcase(path.suffix) or not stem.startswith(prefix):
            continue
        match = SEGMENT_NUMBER.fullmatch(stem[len(prefix):])
        if match and entry.is_file():
            segments.append((int(match[1]), entry.as_posix()))
    return [filename for _, filename in sorted(segments)]
