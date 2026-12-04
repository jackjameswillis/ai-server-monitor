#!/usr/bin/env python3
import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

API = os.environ.get("EM_API", "http://127.0.0.1:8099/api/summary")
FB = os.environ.get("EM_FB", "/dev/fb0")


def local_zone():
    name = os.environ.get("EM_TZ")
    if not name:
        try:
            with open("/etc/timezone") as handle:
                name = handle.read().strip()
        except OSError:
            name = "UTC"
    try:
        return ZoneInfo(name or "UTC")
    except Exception:
        return ZoneInfo("UTC")


TZ = local_zone()
REFRESH = max(1.0, float(os.environ.get("EM_REFRESH_SECONDS", "5")))

BG = (10, 14, 19)
PANEL = (22, 32, 43)
LINE = (36, 50, 63)
TEXT = (230, 237, 243)
MUTED = (139, 152, 165)
FAINT = (95, 107, 118)
ACCENT = (63, 185, 80)
AMBER = (210, 153, 34)
RED = (248, 81, 73)

BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def font(path, size):
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default(size=size)


F_BRAND = font(BOLD, 20)
F_STAMP = font(REG, 14)
F_LABEL = font(BOLD, 16)
F_SUB = font(REG, 12)
F_UNIT = font(REG, 14)
F_COST = font(BOLD, 30)
F_AVG = font(REG, 12)
F_NOW_LABEL = font(BOLD, 12)
F_NOW = font(BOLD, 30)
F_DETAIL = font(REG, 13)
F_STATUS = font(BOLD, 12)
F_NOTE = font(REG, 11)
F_ERROR = font(BOLD, 22)
F_ERROR_SUB = font(REG, 13)
VALUE_FONTS = {n: font(BOLD, n) for n in (34, 40, 46, 52, 58)}


def fb_geometry(path):
    name = os.path.basename(path)
    base = os.path.join("/sys/class/graphics", name)
    def read(field):
        with open(os.path.join(base, field)) as handle:
            return handle.read().strip()
    width, height = (int(x) for x in read("virtual_size").split(","))
    stride = int(read("stride"))
    bpp = int(read("bits_per_pixel"))
    return width, height, stride, bpp


def fetch_summary(api):
    with urllib.request.urlopen(api, timeout=4) as response:
        return json.load(response)


def fmt_kwh(value):
    if value is None:
        return "--"
    if value >= 100:
        return f"{value:.0f}"
    if value >= 10:
        return f"{value:.1f}"
    return f"{value:.2f}"


def fmt_gbp(value):
    if value is None:
        return "\u00a3--"
    return f"\u00a3{value:,.2f}"


def value_font(text):
    count = len(text)
    if count <= 4:
        return VALUE_FONTS[58]
    if count <= 6:
        return VALUE_FONTS[52]
    if count <= 8:
        return VALUE_FONTS[46]
    if count <= 10:
        return VALUE_FONTS[40]
    return VALUE_FONTS[34]


def text_len(draw, text, fnt):
    box = draw.textbbox((0, 0), text, font=fnt)
    return box[2] - box[0]


def panel(draw, x0, y0, x1, y1, label, sub, value, cost, avg):
    draw.rounded_rectangle((x0, y0, x1, y1), radius=16, fill=PANEL, outline=LINE, width=1)
    cx = (x0 + x1) / 2
    draw.text((cx, y0 + 28), label, font=F_LABEL, fill=ACCENT, anchor="mm")
    draw.text((cx, y0 + 50), sub, font=F_SUB, fill=MUTED, anchor="mm")
    draw.text((cx, y0 + 110), value, font=value_font(value), fill=TEXT, anchor="mm")
    draw.text((cx, y0 + 154), "kWh", font=F_UNIT, fill=MUTED, anchor="mm")
    draw.text((cx, y0 + 210), cost, font=F_COST, fill=AMBER, anchor="mm")
    draw.text((cx, y0 + 252), avg, font=F_AVG, fill=FAINT, anchor="mm")


def render(summary, size, error=None, stale=False):
    width, height = size
    image = Image.new("RGB", (width, height), BG)
    draw = ImageDraw.Draw(image)

    now = datetime.now(TZ)
    if summary:
        try:
            now = datetime.fromisoformat(summary["generated_iso"])
        except (KeyError, ValueError):
            pass
    stamp = now.strftime("%a %d %b  %H:%M")
    draw.text((24, 30), "SERVER ENERGY", font=F_BRAND, fill=TEXT, anchor="lm")
    draw.text((width - 24, 30), stamp, font=F_STAMP, fill=MUTED, anchor="rm")

    if summary is None:
        draw.text((width / 2, height / 2 - 30), "WAITING FOR MONITOR", font=F_ERROR, fill=AMBER, anchor="mm")
        draw.text((width / 2, height / 2 + 8), error or "starting up", font=F_ERROR_SUB, fill=MUTED, anchor="mm")
        draw.text((width / 2, height / 2 + 40), "retrying...", font=F_ERROR_SUB, fill=FAINT, anchor="mm")
        return image

    windows = summary.get("windows", {})
    top = 66
    bottom = 352
    margin = 24
    gap = 16
    panel_w = (width - 2 * margin - 2 * gap) / 3
    specs = [
        ("DAY", "since midnight", "day"),
        ("WEEK", "since Monday", "week"),
        ("MONTH", "since the 1st", "month"),
    ]
    for index, (label, sub, key) in enumerate(specs):
        window = windows.get(key, {})
        x0 = margin + index * (panel_w + gap)
        x1 = x0 + panel_w
        avg = window.get("avg_w")
        avg_text = f"avg {avg:.0f} W" if isinstance(avg, (int, float)) else "avg --"
        panel(
            draw,
            x0, top, x1, bottom,
            label, sub,
            fmt_kwh(window.get("kwh")),
            fmt_gbp(window.get("cost_gbp")),
            avg_text,
        )

    draw.line((margin, 368, width - margin, 368), fill=LINE, width=1)

    current = summary.get("current", {})
    total = current.get("total_w")
    now_text = "-- W" if total is None else f"{total:.0f} W"
    draw.text((24, 398), "NOW", font=F_NOW_LABEL, fill=MUTED, anchor="lm")
    draw.text((70, 398), now_text, font=F_NOW, fill=TEXT, anchor="lm")

    cpu = current.get("cpu_w")
    gpus = current.get("gpu_watts") or []
    cpu_text = "CPU --" if cpu is None else f"CPU {cpu:.0f} W"
    if gpus:
        gpu_text = "GPU " + "/".join(f"{g:.0f}" for g in gpus) + " W"
    else:
        gpu_text = "GPU --"
    draw.text((width - 24, 398), f"{cpu_text}  \u00b7  {gpu_text}", font=F_DETAIL, fill=MUTED, anchor="rm")

    if error:
        mode, status, dot = "warn", "STALE", AMBER
    elif current.get("rapl_available") and current.get("gpu_available"):
        mode, status, dot = "ok", "LIVE", ACCENT
    elif current.get("gpu_available"):
        mode, status, dot = "warn", "GPU ONLY", AMBER
    else:
        mode, status, dot = "bad", "NO SENSORS", RED

    draw.ellipse((24, 430, 34, 440), fill=dot)
    updated = ""
    if summary.get("generated_iso"):
        try:
            updated = " \u00b7 updated " + datetime.fromisoformat(summary["generated_iso"]).strftime("%H:%M:%S")
        except ValueError:
            updated = ""
    draw.text((42, 435), status + updated, font=F_STATUS, fill=dot, anchor="lm")
    tariff = summary.get("tariff_p_per_kwh")
    if isinstance(tariff, (int, float)):
        draw.text((width - 24, 435), f"{tariff:.2f}p/kWh", font=F_DETAIL, fill=MUTED, anchor="rm")

    draw.text((width / 2, 460), "software estimate \u2014 CPU package + GPU board power", font=F_NOTE, fill=FAINT, anchor="mm")
    return image


def write_fb(image, path, geometry):
    width, height, stride, bpp = geometry
    if bpp != 32:
        raise RuntimeError(f"unsupported framebuffer depth: {bpp} bpp")
    if image.size != (width, height):
        image = image.resize((width, height))
    rows = image.convert("RGBA").tobytes("raw", "BGRA")
    row_bytes = width * 4
    if stride != row_bytes:
        pad = b"\x00" * (stride - row_bytes)
        rows = b"".join(rows[y * row_bytes:(y + 1) * row_bytes] + pad for y in range(height))
    with open(path, "r+b", buffering=0) as handle:
        handle.seek(0)
        handle.write(rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--preview")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--api", default=API)
    parser.add_argument("--fb", default=FB)
    args = parser.parse_args()

    try:
        geometry = fb_geometry(args.fb)
    except OSError as exc:
        if not args.preview:
            print(f"cannot read framebuffer geometry: {exc}", file=sys.stderr, flush=True)
            raise SystemExit(1)
        geometry = (800, 480, 3200, 32)

    size = (geometry[0], geometry[1])
    last = None
    last_error = None
    while True:
        try:
            last = fetch_summary(args.api)
            last_error = None
        except Exception as exc:
            last_error = str(exc)
        image = render(last, size, error=last_error if last else None, stale=bool(last and last_error))
        if args.preview:
            image.save(args.preview)
            print(f"wrote {args.preview} ({size[0]}x{size[1]})", flush=True)
            if args.once or not last:
                return
        if not args.preview:
            try:
                write_fb(image, args.fb, geometry)
            except OSError as exc:
                print(f"framebuffer write failed: {exc}", file=sys.stderr, flush=True)
                raise SystemExit(1)
        if args.once:
            return
        time.sleep(REFRESH)


if __name__ == "__main__":
    main()
