"""Build the Windows executable with compressed icon resources and a smaller PYZ."""

import sys
from pathlib import Path

from PIL import Image
from PyInstaller.__main__ import run
from PyInstaller.archive.writers import ZlibArchiveWriter

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    icon = root / "build" / "StreamCap.ico"
    icon.parent.mkdir(exist_ok=True)
    with Image.open(root / "assets" / "icon.ico") as source:
        source.save(icon, format="ICO", bitmap_format="png", sizes=[(n, n) for n in (16, 24, 32, 48, 64, 128, 256)])

    # PyInstaller exposes no CLI setting for PYZ compression. Limit the change to this build process.
    ZlibArchiveWriter._COMPRESSION_LEVEL = 9
    run(["--icon", str(icon), *sys.argv[1:]])
