#!/usr/bin/env python3
# Home-server energy monitor: samples CPU (Intel RAPL) and GPU (nvidia-smi) energy
# counters, accumulates them into SQLite time buckets, and serves a JSON summary
# plus the web dashboard over HTTP.
import bisect
import glob
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

APP_DIR = os.path.dirname(os.path.abspath(__file__))


def local_zone():
    # Timezone for all day/week/month boundaries: EM_TZ, else /etc/timezone, else UTC.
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


# Configuration, all via environment variables; systemd loads /etc/default/energy-monitor.
TARIFF_P = float(os.environ.get("EM_TARIFF_P", "0"))
TARGET_GBP = float(os.environ.get("EM_TARGET_GBP", "8"))
TZ = local_zone()
SAMPLE_SECONDS = max(0.5, float(os.environ.get("EM_SAMPLE_SECONDS", "2")))
FLUSH_SECONDS = max(5.0, float(os.environ.get("EM_FLUSH_SECONDS", "60")))
PORT = int(os.environ.get("EM_PORT", "8099"))
RAPL_DOMAINS = [x.strip() for x in os.environ.get("EM_RAPL_DOMAINS", "package-0").split(",") if x.strip()]
TAILSCALE = os.environ.get("EM_TAILSCALE", "0") == "1"
EXTRA_HOSTS = [x.strip() for x in os.environ.get("EM_HOSTS", "").split(",") if x.strip()]

RAPL_ROOT = os.environ.get("EM_RAPL_ROOT", "/sys/class/powercap")
DEFAULT_RAPL_MAX = 262143328850


def data_dir():
    # First writable candidate directory holds the SQLite database.
    configured = os.environ.get("EM_DATA_DIR")
    candidates = [configured] if configured else []
    candidates += [
        os.path.join(APP_DIR, "data"),
        os.path.join(os.path.expanduser("~"), ".local", "share", "energy-monitor"),
        "/tmp/energy-monitor",
    ]
    for candidate in candidates:
        try:
            os.makedirs(candidate, exist_ok=True)
            probe = os.path.join(candidate, ".write-test")
            with open(probe, "w") as handle:
                handle.write("ok")
            os.remove(probe)
            return candidate
        except OSError:
            continue
    raise SystemExit("no writable data directory")


class Rapl:
    # Intel RAPL energy counters: cumulative microjoules per domain, with counter-wrap handling.
    def __init__(self, domains):
        self.domains = domains
        self.zones = []
        self.available = False
        self.payload_error = None
        self.last_check = 0.0
        self._discover()

    def _discover(self):
        # Enumerate intel-rapl:* domains; keep the configured ones with counter path + max range.
        found = {}
        for path in sorted(glob.glob(os.path.join(RAPL_ROOT, "intel-rapl:*"))):
            try:
                with open(os.path.join(path, "name")) as handle:
                    name = handle.read().strip()
            except OSError:
                continue
            energy_path = os.path.join(path, "energy_uj")
            max_path = os.path.join(path, "max_energy_range_uj")
            try:
                with open(max_path) as handle:
                    max_range = int(handle.read().strip())
            except (OSError, ValueError):
                max_range = DEFAULT_RAPL_MAX
            found.setdefault(name, (energy_path, max_range))
        self.zones = [(name, found[name][0], found[name][1]) for name in self.domains if name in found]
        self._check()

    def _check(self):
        # Re-check counter readability; udev permission rules may be applied after boot.
        now = time.monotonic()
        self.last_check = now
        self.available = bool(self.zones) and all(os.access(path, os.R_OK) for _, path, _ in self.zones)
        self.payload_error = None if self.available else "rapl-permission"

    def refresh(self):
        self._discover()

    def read_uj(self):
        # Read each domain's cumulative energy counter; None when sensors are unavailable.
        if not self.available:
            self._check()
            if not self.available:
                return None
        values = {}
        try:
            for name, path, max_range in self.zones:
                with open(path) as handle:
                    values[name] = (int(handle.read().strip()), max_range)
        except (OSError, ValueError) as exc:
            self.available = False
            self.payload_error = str(exc)
            return None
        return values


def tailscale_ip():
    # Best-effort tailnet IPv4 address, used as an extra bind address for the dashboard.
    try:
        result = subprocess.run(
            ["ip", "-4", "-o", "addr", "show", "dev", "tailscale0"],
            capture_output=True, text=True, timeout=3,
        )
        match = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", result.stdout)
        if match:
            return match.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        result = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=3)
        ip = result.stdout.strip().splitlines()
        if ip:
            return ip[0].strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def gpu_power_watts():
    # Per-GPU power draw in watts from nvidia-smi; returns (values, error_string).
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=power.draw", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return [], "nvidia-smi-unavailable"
    if result.returncode != 0:
        return [], (result.stderr or "nvidia-smi-failed").strip().splitlines()[0]
    values = []
    for token in result.stdout.replace(",", " ").split():
        try:
            values.append(float(token))
        except ValueError:
            continue
    return values, None


def start_of_day(moment):
    # Local-time boundaries for the day / week (Monday) / month summary windows.
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def start_of_week(moment):
    day = start_of_day(moment)
    return day - timedelta(days=day.weekday())


def start_of_month(moment):
    day = start_of_day(moment)
    return day.replace(day=1)


class Monitor:
    def __init__(self):
        # Open the SQLite database (WAL mode), create the schema, record install time,
        # and initialise the sensor readers and live snapshot.
        self.dir = data_dir()
        self.db_path = os.path.join(self.dir, "energy.db")
        self.lock = threading.Lock()
        self.db = sqlite3.connect(self.db_path, timeout=15, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        # One row per FLUSH_SECONDS bucket: energy totals plus peak wattage.
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS minutes ("
            "ts INTEGER PRIMARY KEY, samples INTEGER NOT NULL DEFAULT 0, "
            "cpu_wh REAL NOT NULL DEFAULT 0, gpu_wh REAL NOT NULL DEFAULT 0, "
            "total_wh REAL NOT NULL DEFAULT 0, max_w REAL NOT NULL DEFAULT 0)"
        )
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        self.db.commit()
        row = self.db.execute("SELECT value FROM meta WHERE key='installed_at'").fetchone()
        if row is None:
            self.installed_at = int(time.time())
            self.db.execute("INSERT INTO meta(key, value) VALUES('installed_at', ?)", (str(self.installed_at),))
            self.db.commit()
        else:
            self.installed_at = int(float(row[0]))
        self.rapl = Rapl(RAPL_DOMAINS)
        self.rapl_prev = None
        self.gpu_prev = None
        self.cur = None
        self.live = {
            "cpu_w": None,
            "gpu_w": None,
            "gpu_watts": [],
            "total_w": None,
            "rapl_available": self.rapl.available,
            "gpu_available": False,
            "errors": [],
            "sampled_at": None,
        }
        self.dashboard_path = os.path.join(APP_DIR, "dashboard.html")
        self.running = True
        self._dt_prev = None

    def _new_bucket(self, bucket_ts):
        return {
            "ts": int(bucket_ts),
            "samples": 0,
            "cpu_wh": 0.0,
            "gpu_wh": 0.0,
            "total_wh": 0.0,
            "max_w": 0.0,
        }

    def _record(self, now_wall, cpu_wh, gpu_wh, total_w):
        # Add a sample to the current time bucket; flush the previous bucket when the window rolls over.
        bucket_ts = int(now_wall // FLUSH_SECONDS) * int(FLUSH_SECONDS)
        with self.lock:
            if self.cur is None:
                self.cur = self._new_bucket(bucket_ts)
                bucket = None
            elif self.cur["ts"] != bucket_ts:
                bucket = self.cur
                self.cur = self._new_bucket(bucket_ts)
            else:
                bucket = None
            if bucket is not None:
                self._write_bucket_locked(bucket)
            self.cur["samples"] += 1
            self.cur["cpu_wh"] += cpu_wh
            self.cur["gpu_wh"] += gpu_wh
            self.cur["total_wh"] += cpu_wh + gpu_wh
            if total_w is not None:
                self.cur["max_w"] = max(self.cur["max_w"], total_w)

    def _write_bucket_locked(self, bucket):
        # Upsert a bucket; re-inserting the same ts accumulates onto the stored totals.
        self.db.execute(
            "INSERT INTO minutes(ts, samples, cpu_wh, gpu_wh, total_wh, max_w) "
            "VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(ts) DO UPDATE SET samples=samples+excluded.samples, "
            "cpu_wh=cpu_wh+excluded.cpu_wh, gpu_wh=gpu_wh+excluded.gpu_wh, "
            "total_wh=total_wh+excluded.total_wh, "
            "max_w=MAX(max_w, excluded.max_w)",
            (bucket["ts"], bucket["samples"], bucket["cpu_wh"], bucket["gpu_wh"],
             bucket["total_wh"], bucket["max_w"]),
        )
        self.db.commit()

    def sample_once(self, now_mono=None, now_wall=None):
        # One sampling pass: energy deltas since the previous read, stored in buckets,
        # with a fresh "live" snapshot for the dashboard footer.
        now_mono = time.monotonic() if now_mono is None else now_mono
        now_wall = time.time() if now_wall is None else now_wall
        dt = None if self._dt_prev is None else now_mono - self._dt_prev
        if dt is not None and dt <= 0:
            dt = None
        errors = []

        if not self.rapl.available and time.monotonic() - self.rapl.last_check > 30:
            self.rapl.refresh()

        cpu_delta_uj = 0.0
        cpu_w = None
        cpu_wh = 0.0
        readings = self.rapl.read_uj()
        if readings is not None:
            if self.rapl_prev is None:
                self.rapl_prev = readings
            else:
                for name, (value, max_range) in readings.items():
                    old, _ = self.rapl_prev.get(name, (value, max_range))
                    delta = value - old
                    if delta < 0:
                        # Counter wrapped: assume it rolled over by its full range.
                        delta += max_range
                    cpu_delta_uj += delta
                self.rapl_prev = readings
                if dt is not None:
                    # Microjoules to watts (rate) and watt-hours (energy since the last sample).
                    cpu_w = (cpu_delta_uj / 1_000_000.0) / dt
                    cpu_wh = (cpu_delta_uj / 1_000_000.0) / 3600.0
                else:
                    cpu_w = None
                    cpu_wh = 0.0
        else:
            self.rapl_prev = None
            cpu_wh = 0.0
            if self.rapl.payload_error:
                errors.append(self.rapl.payload_error)

        gpus, gpu_error = gpu_power_watts()
        if gpu_error:
            errors.append(gpu_error)
        gpu_w = sum(gpus) if gpus else None
        if gpus and self.gpu_prev is not None and dt is not None:
            # nvidia-smi reports instantaneous watts; integrate with a trapezoid between samples.
            gpu_wh = ((self.gpu_prev + gpu_w) / 2.0) * dt / 3600.0
        else:
            gpu_wh = 0.0
        if gpus:
            self.gpu_prev = gpu_w

        total_w = None
        if cpu_w is not None or gpu_w is not None:
            total_w = (cpu_w or 0.0) + (gpu_w or 0.0)

        if dt is not None and (cpu_wh or gpu_wh or total_w is not None):
            self._record(now_wall, cpu_wh, gpu_wh, total_w)

        with self.lock:
            self.live = {
                "cpu_w": None if cpu_w is None else round(cpu_w, 2),
                "gpu_w": None if gpu_w is None else round(gpu_w, 2),
                "gpu_watts": [round(x, 2) for x in gpus],
                "total_w": None if total_w is None else round(total_w, 2),
                "rapl_available": self.rapl.available,
                "gpu_available": bool(gpus),
                "errors": errors,
                "sampled_at": now_wall,
            }
        self._dt_prev = now_mono
        return self.live

    def totals_since(self, start_epoch):
        # Stored buckets plus the in-progress bucket, summed from start_epoch (watt-hours).
        with self.lock:
            row = self.db.execute(
                "SELECT COALESCE(SUM(cpu_wh),0), COALESCE(SUM(gpu_wh),0), COALESCE(SUM(total_wh),0) "
                "FROM minutes WHERE ts >= ?",
                (int(start_epoch),),
            ).fetchone()
            cpu_wh, gpu_wh, total_wh = (float(row[0]), float(row[1]), float(row[2]))
            if self.cur is not None and self.cur["ts"] >= int(start_epoch):
                cpu_wh += self.cur["cpu_wh"]
                gpu_wh += self.cur["gpu_wh"]
                total_wh += self.cur["total_wh"]
        return cpu_wh, gpu_wh, total_wh

    def month_daily(self, now_local):
        # Per-day kWh and cost for the current month, backing the spend chart.
        # Rows are binned by local day-boundary epochs (bisect), so DST transitions stay correct.
        start = start_of_month(now_local)
        start_epoch = int(start.timestamp())
        bounds = []
        day = start
        while day.month == start.month:
            bounds.append(int(day.timestamp()))
            day = day + timedelta(days=1)
        bounds.append(int(day.timestamp()))
        totals = [0.0] * (len(bounds) - 1)
        with self.lock:
            rows = self.db.execute(
                "SELECT ts, total_wh FROM minutes WHERE ts >= ?", (start_epoch,)
            ).fetchall()
            if self.cur is not None and self.cur["ts"] >= start_epoch:
                rows.append((self.cur["ts"], self.cur["total_wh"]))
        for ts, wh in rows:
            idx = bisect.bisect_right(bounds, ts) - 1
            if 0 <= idx < len(totals):
                totals[idx] += float(wh or 0.0)
        return [
            {
                "day": i + 1,
                "kwh": round(wh / 1000.0, 4),
                "cost_gbp": round(wh / 1000.0 * TARIFF_P / 100.0, 4),
            }
            for i, wh in enumerate(totals)
        ]

    def _window(self, start_local, now_local):
        # Aggregate a time window into the kWh / cost / average-watt payload used by the UI.
        start_epoch = int(start_local.timestamp())
        end_epoch = int(now_local.timestamp())
        cpu_wh, gpu_wh, total_wh = self.totals_since(start_epoch)
        hours = max(0.0, (end_epoch - start_epoch) / 3600.0)
        return {
            "start": start_epoch,
            "start_iso": start_local.isoformat(),
            "hours": round(hours, 2),
            "kwh": round(total_wh / 1000.0, 4),
            "cpu_kwh": round(cpu_wh / 1000.0, 4),
            "gpu_kwh": round(gpu_wh / 1000.0, 4),
            "cost_gbp": round(total_wh / 1000.0 * TARIFF_P / 100.0, 4),
            "avg_w": round(total_wh / hours, 1) if hours > 0 else 0.0,
        }

    def summary(self):
        # Assemble the full JSON payload served at /api/summary.
        now_wall = time.time()
        now_local = datetime.fromtimestamp(now_wall, TZ)
        with self.lock:
            live = dict(self.live)
            live["gpu_watts"] = list(self.live["gpu_watts"])
            live["errors"] = list(self.live["errors"])
        with self.lock:
            oldest = self.db.execute("SELECT MIN(ts) FROM minutes").fetchone()[0]
            current_ts = self.cur["ts"] if self.cur is not None else None
        candidates = [value for value in (self.installed_at, oldest, current_ts) if value is not None]
        # Lifetime window starts at the earliest known point: install, oldest data, or current bucket.
        lifetime_start = min(candidates)
        windows = {
            "day": self._window(start_of_day(now_local), now_local),
            "week": self._window(start_of_week(now_local), now_local),
            "month": self._window(start_of_month(now_local), now_local),
            "lifetime": self._window(datetime.fromtimestamp(lifetime_start, TZ), now_local),
        }
        age = None
        if live.get("sampled_at"):
            age = round(now_wall - live["sampled_at"], 1)
        month_daily = self.month_daily(now_local)
        return {
            "generated_at": now_wall,
            "generated_iso": now_local.isoformat(),
            "timezone": str(TZ),
            "currency": "GBP",
            "tariff_p_per_kwh": TARIFF_P,
            "target_gbp": TARGET_GBP,
            "month_label": start_of_month(now_local).strftime("%B %Y"),
            "days_in_month": len(month_daily),
            "today_day": now_local.day,
            "month_daily": month_daily,
            "measurement": "intel-rapl-cpu + nvidia-smi-gpu",
            "current": live,
            "sample_age_s": age,
            "windows": windows,
        }

    def run(self):
        # Sampling loop. A failing sample is recorded as an error rather than killing the service.
        self._dt_prev = None
        self.sample_once()
        next_at = time.monotonic() + SAMPLE_SECONDS
        while self.running:
            remaining = next_at - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            if not self.running:
                break
            started = time.monotonic()
            try:
                self.sample_once(now_mono=started)
            except Exception as exc:
                with self.lock:
                    self.live["errors"] = [f"sample-error: {exc}"]
                print(f"sample error: {exc}", file=sys.stderr, flush=True)
            next_at = max(started + SAMPLE_SECONDS, time.monotonic() + SAMPLE_SECONDS)

    def stop(self):
        # Flush the in-progress bucket so no energy is lost on shutdown.
        self.running = False
        with self.lock:
            if self.cur is not None:
                self._write_bucket_locked(self.cur)
                self.cur = None
            self.db.commit()


class Handler(BaseHTTPRequestHandler):
    # Routes: dashboard HTML at /, JSON summary at /api/summary, /healthz for liveness.
    monitor = None

    def _send(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                with open(self.monitor.dashboard_path, "rb") as handle:
                    body = handle.read()
            except OSError:
                self._send(500, b"dashboard missing\n", "text/plain; charset=utf-8")
                return
            self._send(200, body, "text/html; charset=utf-8")
        elif path in ("/api/summary", "/api/summary/"):
            body = json.dumps(self.monitor.summary(), separators=(",", ":")).encode()
            self._send(200, body, "application/json")
        elif path == "/healthz":
            self._send(200, b"ok\n", "text/plain; charset=utf-8")
        else:
            self._send(404, b"not found\n", "text/plain; charset=utf-8")

    def log_message(self, fmt, *args):
        # Silence per-request access logging.
        return


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(host, monitor):
    # One Monitor instance is shared by every bound address via a handler subclass.
    handler = type("BoundHandler", (Handler,), {"monitor": monitor})
    return Server((host, PORT), handler)


def main():
    # Bind the HTTP server on localhost (plus Tailscale/extra hosts when configured),
    # then run the sampling loop until SIGTERM/SIGINT.
    monitor = Monitor()
    Handler.monitor = monitor
    servers = {}
    lock = threading.Lock()

    def bind_host(host):
        with lock:
            if host in servers:
                return
        try:
            server = make_server(host, monitor)
        except OSError as exc:
            print(f"bind {host}:{PORT} failed: {exc}", file=sys.stderr, flush=True)
            return
        with lock:
            servers[host] = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"listening on http://{host}:{PORT}", flush=True)

    host_list = ["127.0.0.1"]
    if TAILSCALE:
        ip = tailscale_ip()
        if ip:
            host_list.append(ip)
    host_list.extend(EXTRA_HOSTS)
    seen = []
    for host in host_list:
        if host not in seen:
            seen.append(host)
    for host in seen:
        bind_host(host)

    if TAILSCALE:
        def retry_tailscale():
            # Tailscale may initialise after boot; keep trying to bind its address.
            while monitor.running:
                ip = tailscale_ip()
                if ip and ip not in servers:
                    bind_host(ip)
                time.sleep(20)
        threading.Thread(target=retry_tailscale, daemon=True).start()

    def handle_signal(signum, frame):
        monitor.running = False

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        monitor.run()
    finally:
        monitor.stop()
        with lock:
            for server in servers.values():
                server.shutdown()


if __name__ == "__main__":
    main()
