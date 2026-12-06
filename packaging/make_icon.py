"""Write wanted.ico (for the Windows app) from the same drawing the web app uses.

Usage: python packaging/make_icon.py packaging/wanted.ico
Standard library only: the .ico holds PNG images, which Windows Vista and later read.
"""
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from wanted.appicon import png  # noqa: E402

SIZES = (256, 64, 48, 32, 16)


def build_ico() -> bytes:
    images = [png(s) for s in SIZES]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = b""
    for size, data in zip(SIZES, images):
        dim = 0 if size >= 256 else size  # 0 means 256 in the .ico format
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    return header + entries + b"".join(images)


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "wanted.ico")
    out.write_bytes(build_ico())
    print(f"Wrote {out} ({out.stat().st_size} bytes)")
