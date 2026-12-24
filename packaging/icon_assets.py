#!/usr/bin/env python3
"""Derive the icon assets from a rendered 1024x1024 icon.png (stdlib only).

`packaging/gen-assets.sh` carries these three steps as inline heredocs so the
macOS/Linux build keeps working without a second file. Windows has no bash, so
`packaging/gen-assets.ps1` renders icon.svg to icon.png and calls this script for
the rest: the transparency check (both directions — blank render, and a render
that lost its alpha channel), the 512/256 copies, and the multi-size icon.ico.
Same pngutil helpers, same assertions, one implementation of each rule.

Usage: python3 packaging/icon_assets.py check <icon.png>
       python3 packaging/icon_assets.py sizes <icon.png> <outdir>
       python3 packaging/icon_assets.py ico   <icon.png> <icon.ico>
"""

import os
import struct
import sys

sys.path.insert(0, os.environ.get("PNGUTIL_DIR", os.path.dirname(os.path.abspath(__file__))))
import pngutil


def check(src):
    w, h, bpp, px = pngutil.read_png(src)
    if (w, h) != (1024, 1024):
        sys.stderr.write(f"ERROR: expected 1024x1024 PNG, got {w}x{h} — renderer failed\n")
        return 1
    print(f"    icon.png OK: {w}x{h}")
    if bpp != 4:
        sys.stderr.write(
            "ERROR: icon.png has NO alpha channel (colortype 2/RGB) — the render "
            "flattened the transparent background to a solid colour.\n"
        )
        return 1
    ratio = pngutil.opaque_ratio(w, h, bpp, px)
    print(f"    icon.png alpha: {ratio:.1%} opaque")
    if ratio < 0.10:
        sys.stderr.write(
            f"ERROR: icon.png is {1-ratio:.1%} transparent — renderer failed to paint the SVG.\n"
        )
        return 1
    corners = (("top-left", 0, 0), ("top-right", w - 1, 0),
               ("bottom-left", 0, h - 1), ("bottom-right", w - 1, h - 1))
    for name, cx, cy in corners:
        o = (cy * w + cx) * 4
        if px[o + 3] != 0:
            sys.stderr.write(
                f"ERROR: icon.png's {name} corner is opaque (alpha={px[o + 3]}, "
                f"rgb={tuple(px[o:o + 3])}) — a background was baked into the render.\n"
            )
            return 1
    print("    icon.png corners: all four transparent")
    return 0


def sizes(src, outdir):
    w, h, bpp, px = pngutil.read_png(src)
    rgba = pngutil.to_rgba(w, h, bpp, px)
    for size in (512, 256):
        p = os.path.join(outdir, f"icon-{size}.png")
        pngutil.write_png(p, size, size, pngutil.resize_area(rgba, w, h, size, size))
        print("    wrote", p)
    return 0


def ico(src, dst):
    w, h, bpp, px = pngutil.read_png(src)
    rgba = pngutil.to_rgba(w, h, bpp, px)
    sizes_wanted = [16, 24, 32, 48, 64, 128, 256]
    imgs = [(s, pngutil.write_png_bytes(s, s, pngutil.resize_area(rgba, w, h, s, s))) for s in sizes_wanted]
    header = struct.pack("<HHH", 0, 1, len(imgs))
    offset = 6 + 16 * len(imgs)
    entries = b""
    for s, png in imgs:
        entries += struct.pack("<BBBBHHII", s if s < 256 else 0, s if s < 256 else 0, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
    with open(dst, "wb") as f:
        f.write(header + entries + b"".join(p for _, p in imgs))
    print("    wrote", dst)
    return 0


def main(argv):
    if len(argv) >= 3 and argv[1] == "check":
        return check(argv[2])
    if len(argv) >= 4 and argv[1] == "sizes":
        return sizes(argv[2], argv[3])
    if len(argv) >= 4 and argv[1] == "ico":
        return ico(argv[2], argv[3])
    sys.stderr.write(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
