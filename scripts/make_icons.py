"""Generate VeloStream PNG, ICNS (macOS), and ICO (Windows) app icons with pure Python."""

from __future__ import annotations

import math
from pathlib import Path
import shutil
import struct
import zlib


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _encode_png(width: int, height: int, rgba: bytearray) -> bytes:
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)
        raw.extend(rgba[y * stride : (y + 1) * stride])
    compressed = zlib.compress(bytes(raw), level=9)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _point_in_triangle(
    px: float,
    py: float,
    a: tuple[float, float],
    b: tuple[float, float],
    c: tuple[float, float],
) -> bool:
    def sign(p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float]) -> float:
        return (p1[0] - p3[0]) * (p2[1] - p3[1]) - (p2[0] - p3[0]) * (p1[1] - p3[1])

    p = (px, py)
    d1 = sign(p, a, b)
    d2 = sign(p, b, c)
    d3 = sign(p, c, a)
    has_neg = (d1 < 0) or (d2 < 0) or (d3 < 0)
    has_pos = (d1 > 0) or (d2 > 0) or (d3 > 0)
    return not (has_neg and has_pos)


def render_icon_png(size: int) -> bytes:
    rgba = bytearray(size * size * 4)
    radius = size * 0.22
    half = size / 2.0

    tri_a = (0.37 * size, 0.28 * size)
    tri_b = (0.37 * size, 0.72 * size)
    tri_c = (0.74 * size, 0.50 * size)

    for y in range(size):
        t = y / max(1, size - 1)
        for x in range(size):
            u = x / max(1, size - 1)
            dx = max(abs(x + 0.5 - half) - (half - radius), 0.0)
            dy = max(abs(y + 0.5 - half) - (half - radius), 0.0)
            dist = math.hypot(dx, dy) - radius
            if dist > 1.0:
                continue
            alpha = int(max(0.0, min(1.0, 1.0 - dist)) * 255)

            r = int(20 + 28 * u + 12 * (1 - t))
            g = int(54 + 62 * (1 - t) + 25 * u)
            b = int(175 + 68 * (1 - u * 0.5))

            if -size * 0.03 < dist < 0:
                r = min(255, r + 24)
                g = min(255, g + 28)
                b = min(255, b + 24)

            if _point_in_triangle(x + 0.5, y + 0.5, tri_a, tri_b, tri_c):
                r, g, b = 255, 255, 255
            elif 0.20 <= u <= 0.31 and (0.36 <= t <= 0.41 or 0.48 <= t <= 0.53 or 0.60 <= t <= 0.65):
                r, g, b = 96, 215, 255

            idx = (y * size + x) * 4
            rgba[idx] = r
            rgba[idx + 1] = g
            rgba[idx + 2] = b
            rgba[idx + 3] = alpha

    return _encode_png(size, size, rgba)


def write_ico(path: Path, sizes: tuple[int, ...] = (256, 128, 64, 32, 16)) -> None:
    images = [(s, render_icon_png(s)) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = bytearray()
    blobs = bytearray()
    for sz, png in images:
        dim = 0 if sz >= 256 else sz
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png), offset))
        offset += len(png)
        blobs.extend(png)
    path.write_bytes(header + bytes(entries) + bytes(blobs))


def write_icns(path: Path) -> None:
    # Modern PNG-based Apple ICNS icon types
    specs = (
        (b"icp4", 16),
        (b"ic11", 32),
        (b"icp5", 32),
        (b"ic12", 64),
        (b"ic07", 128),
        (b"ic13", 256),
        (b"ic08", 256),
        (b"ic14", 512),
        (b"ic09", 512),
        (b"ic10", 1024),
    )
    rendered: dict[int, bytes] = {}
    body = bytearray()
    for tag, size in specs:
        if size not in rendered:
            rendered[size] = render_icon_png(size)
        png = rendered[size]
        body.extend(tag + struct.pack(">I", len(png) + 8) + png)
    path.write_bytes(b"icns" + struct.pack(">I", len(body) + 8) + bytes(body))


def build_all_icons(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(out_dir / "VeloStream.iconset", ignore_errors=True)
    (out_dir / "icon.png").write_bytes(render_icon_png(512))
    write_ico(out_dir / "icon.ico")
    write_icns(out_dir / "icon.icns")


if __name__ == "__main__":
    build_all_icons(Path(__file__).resolve().parent.parent / "assets")
