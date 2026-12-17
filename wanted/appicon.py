"""Home-screen icon for "Add to Home Screen", drawn with the stdlib only (no image files)."""
from __future__ import annotations

import struct
import zlib
from functools import lru_cache

BG = (17, 24, 39)        # #111827
RING = (45, 212, 191)    # teal #2dd4bf
PLAY = (229, 231, 235)   # #e5e7eb

SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
<rect width="512" height="512" rx="112" fill="#111827"/>
<circle cx="256" cy="256" r="150" fill="none" stroke="#2dd4bf" stroke-width="34"/>
<path d="M222 182 L338 256 L222 330 Z" fill="#e5e7eb"/>
</svg>"""


def _inside(x: float, y: float, full: bool = False) -> tuple:
    """Colour at a point of the 512x512 design, or None outside the rounded square."""
    r = 112
    cx = min(max(x, r), 512 - r)
    cy = min(max(y, r), 512 - r)
    if not full and (x - cx) ** 2 + (y - cy) ** 2 > r * r:
        return None
    d = ((x - 256) ** 2 + (y - 256) ** 2) ** 0.5
    if 133 <= d <= 167:
        return RING
    # triangle (222,182) (338,256) (222,330)
    if x >= 222 and x <= 338:
        half = (338 - x) * (74 / 116)
        if abs(y - 256) <= half:
            return PLAY
    return BG


@lru_cache(maxsize=4)
def png(size: int = 192, full: bool = False) -> bytes:
    scale = 512.0 / size
    rows = []
    offs = ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75))
    for py in range(size):
        row = bytearray([0])
        for px in range(size):
            acc = [0, 0, 0, 0]
            for ox, oy in offs:
                c = _inside((px + ox) * scale, (py + oy) * scale, full)
                if c:
                    acc[0] += c[0]; acc[1] += c[1]; acc[2] += c[2]; acc[3] += 255
            n = len(offs)
            a = acc[3] // n
            if acc[3]:
                k = acc[3] // 255
                row += bytes((acc[0] // k, acc[1] // k, acc[2] // k, a))
            else:
                row += b"\x00\x00\x00\x00"
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", raw) + chunk(b"IEND", b""))
