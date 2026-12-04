#!/usr/bin/env python3
# Framebuffer kiosk: polls the monitor's /api/summary and renders the display
# straight to /dev/fb0 with PIL, for an HDMI screen with no browser involved.
import argparse
import json
import math
import os
import sys
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

# API endpoint, framebuffer device, and refresh interval (env-overridable).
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

# Colour palette mirroring the web dashboard.
BG = (10, 14, 19)
LINE = (36, 50, 63)
TEXT = (230, 237, 243)
MUTED = (139, 152, 165)
FAINT = (95, 107, 118)
ACCENT = (63, 185, 80)
BAR = (36, 110, 50)
AMBER = (210, 153, 34)
RED = (248, 81, 73)

# DejaVu TrueType fonts; font() falls back to a bitmap default if unavailable.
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
F_NOW_LABEL = font(BOLD, 12)
F_NOW = font(BOLD, 30)
F_DETAIL = font(REG, 13)
F_STATUS = font(BOLD, 12)
F_NOTE = font(REG, 11)
F_ERROR = font(BOLD, 22)
F_ERROR_SUB = font(REG, 13)


def fb_geometry(path):
    # Framebuffer size, stride, and pixel depth, read from sysfs.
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


def nice_step(raw):
    # Rounded axis step (1/2/2.5/5 x 10^n) so gridline labels stay readable.
    if raw <= 0:
        return 1.0
    mag = 10.0 ** math.floor(math.log10(raw))
    for mult in (1, 2, 2.5, 5, 10):
        if mag * mult >= raw:
            return mag * mult
    return mag * 10


def month_stats(summary):
    # Month-to-date cumulative spend and the configured target, for the chart title.
    days = summary.get("month_daily") or []
    today = summary.get("today_day") or len(days)
    target = summary.get("target_gbp")
    target = float(target) if isinstance(target, (int, float)) else 0.0
    cum = sum(float(d.get("cost_gbp") or 0.0) for d in days[:today])
    return cum, target


def draw_month_chart(draw, x0, y0, x1, y1, summary):
    # Month-spend chart: one bar per day, a cumulative-spend line up to today, and a
    # dotted target line, all on one shared axis scaled to max(target, cumulative).
    days = summary.get("month_daily") or []
    if not days:
        return
    n = len(days)
    today = max(0, min(n, summary.get("today_day") or n))
    target = summary.get("target_gbp")
    target = float(target) if isinstance(target, (int, float)) else 0.0
    costs = [float(d.get("cost_gbp") or 0.0) for d in days]
    cums = []
    cum = 0.0
    for i in range(n):
        if i < today:
            cum += costs[i]
        cums.append(cum if i < today else None)
    peak = max(costs)
    # Axis ceiling covers the target and everything drawn so far, with 10% headroom.
    y_max = max(target, cum, peak, 0.01) * 1.1

    def y_of(value):
        return y1 - (value / y_max) * (y1 - y0)

    slot = (x1 - x0) / n
    bar_w = max(2.0, slot * 0.62)
    step = nice_step(y_max / 4)
    dec = 0 if step >= 1 and step == int(step) else (1 if step >= 0.1 else 2)
    value = 0.0
    while value <= y_max + 1e-9:
        # Gridline and pound label for each axis tick.
        y = y_of(value)
        if value > 0:
            draw.line((x0, y, x1, y), fill=LINE, width=1)
        draw.text((x0 - 8, y), f"\u00a3{value:.{dec}f}", font=F_SUB, fill=MUTED, anchor="rm")
        value += step
    draw.line((x0, y1, x1, y1), fill=LINE, width=1)
    for i, cost in enumerate(costs):
        # One bar per day, today's highlighted; day numbers every 5 days.
        cx = x0 + slot * (i + 0.5)
        if cost > 0:
            top = y_of(cost)
            fill = ACCENT if i + 1 == today else BAR
            draw.rectangle((cx - bar_w / 2, top, cx + bar_w / 2, y1), fill=fill)
        day = i + 1
        if day == 1 or day % 5 == 0 or day == n:
            draw.text((cx, y1 + 12), str(day), font=F_SUB, fill=FAINT, anchor="mm")
    points = [
        (x0 + slot * (i + 0.5), y_of(cums[i]))
        for i in range(today) if cums[i] is not None
    ]
    # Cumulative spend line, stopping at today, with a dot at the latest value.
    if len(points) >= 2:
        draw.line(points, fill=AMBER, width=2, joint="curve")
    if points:
        lx, ly = points[-1]
        draw.ellipse((lx - 3, ly - 3, lx + 3, ly + 3), fill=AMBER)
    if target > 0:
        # Dotted horizontal target line.
        ty = y_of(target)
        x = x0
        while x < x1:
            draw.line((x, ty, min(x + 5, x1), ty), fill=MUTED, width=2)
            x += 9


def render(summary, size, error=None, stale=False):
    # Compose one full frame. summary=None shows the waiting screen; a failed fetch
    # after a successful one marks the data stale.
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

    margin = 24
    cum, target = month_stats(summary)
    draw.text((24, 58), "MONTH SPEND", font=F_LABEL, fill=ACCENT, anchor="lm")
    draw.text((width - 24, 58), f"\u00a3{cum:,.2f} of \u00a3{target:,.2f} target", font=F_DETAIL, fill=AMBER, anchor="rm")
    draw_month_chart(draw, 64, 80, width - 24, 340, summary)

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

    # Status dot: green when both sensors report, amber for GPU-only or stale, red for none.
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
    # Write an RGB frame to the framebuffer device, handling stride padding (32bpp BGRA).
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
    # Fetch -> render -> write loop. --preview saves a PNG instead of touching the framebuffer.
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
        # No framebuffer in preview mode: assume a typical 800x480 panel.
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
