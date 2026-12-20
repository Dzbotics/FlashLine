"""Draw the FlashLine app icon (bolt in a chip outline) -> flashline/ui/static/flashline.ico.

Pure standard library, so it runs anywhere:   python scripts/make_icon.py
The icon is committed; you only need this to change the design.
"""
import math
import struct
import zlib
from pathlib import Path

SIZE, SS = 256, 3                       # output size, supersampling per axis (anti-aliasing)
INK, CYAN = (13, 13, 13), (0, 229, 255)
BOLT = [(17.5, 8), (10, 17.5), (15.5, 17.5), (14, 24), (22, 14), (16.5, 14)]   # same path as the logo SVG
BOLT = [(x * 8, y * 8) for x, y in BOLT]


def rounded_box(px, py, cx, cy, half, r):
    qx, qy = abs(px - cx) - (half - r), abs(py - cy) - (half - r)
    return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - r


def in_poly(x, y, poly):
    inside = False
    for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def sample(x, y):
    """Colour + alpha at one point."""
    if rounded_box(x, y, 128, 128, 128, 56) > 0:
        return (0, 0, 0, 0)
    if in_poly(x, y, BOLT) or abs(rounded_box(x, y, 128, 128, 88, 40)) <= 8:
        return CYAN + (255,)
    return INK + (255,)


rows = []
for j in range(SIZE):
    row = bytearray([0])                # PNG filter byte
    for i in range(SIZE):
        acc = [0, 0, 0, 0]
        for sj in range(SS):
            for si in range(SS):
                r, g, b, a = sample(i + (si + .5) / SS, j + (sj + .5) / SS)
                acc[0] += r * a; acc[1] += g * a; acc[2] += b * a; acc[3] += a
        a = acc[3]
        row += bytes([round(acc[0] / a), round(acc[1] / a), round(acc[2] / a), round(a / SS / SS)] if a else [0, 0, 0, 0])
    rows.append(bytes(row))


def chunk(tag, data):
    body = tag + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))


png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0))
       + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))
ico = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 22) + png
out = Path(__file__).resolve().parent.parent / "flashline" / "ui" / "static" / "flashline.ico"
out.write_bytes(ico)
print(f"wrote {out} ({len(ico)} bytes)")
