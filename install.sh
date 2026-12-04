#!/usr/bin/env bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "run with sudo: sudo $0" >&2
    exit 1
fi

# Where the app lives, which user it runs as (sudo user or EM_USER), and where data goes.
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${EM_USER:-${SUDO_USER:-}}"
if [ -z "$RUN_USER" ]; then
    echo "run with sudo from the target user, or set EM_USER" >&2
    exit 1
fi
if ! id "$RUN_USER" >/dev/null 2>&1; then
    echo "user not found: $RUN_USER" >&2
    exit 1
fi
RUN_GROUP="$(id -gn "$RUN_USER")"
HOME_DIR="$(getent passwd "$RUN_USER" | cut -d: -f6)"
DATA_DIR="/var/lib/energy-monitor"

echo "app:  $APP_DIR"
echo "user: $RUN_USER"
echo "data: $DATA_DIR"

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 is required" >&2
    exit 1
fi

# The framebuffer kiosk needs Pillow; install it for the run user if missing.
if ! runuser -u "$RUN_USER" -- env HOME="$HOME_DIR" python3 -c 'import PIL' >/dev/null 2>&1; then
    echo "installing Pillow for $RUN_USER"
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update -qq || true
        DEBIAN_FRONTEND=noninteractive apt-get install -y python3-pil || true
    fi
    if ! runuser -u "$RUN_USER" -- env HOME="$HOME_DIR" python3 -c 'import PIL' >/dev/null 2>&1; then
        runuser -u "$RUN_USER" -- env HOME="$HOME_DIR" python3 -m pip install --user --break-system-packages pillow || true
    fi
fi
if ! runuser -u "$RUN_USER" -- env HOME="$HOME_DIR" python3 -c 'import PIL' >/dev/null 2>&1; then
    echo "warning: Pillow is unavailable, the framebuffer display will not start" >&2
fi

install -d -o "$RUN_USER" -g "$RUN_GROUP" -m 0755 "$DATA_DIR"

# udev rule + immediate chmod so the RAPL energy counters are readable without root.
install -m 0644 "$APP_DIR/udev/90-rapl-readable.rules" /etc/udev/rules.d/90-rapl-readable.rules
udevadm control --reload-rules || true
udevadm trigger --subsystem-match=powercap || true
for counter in /sys/class/powercap/intel-rapl:*/energy_uj; do
    [ -e "$counter" ] && chmod 0444 "$counter" || true
done

# Framebuffer prep helper, plus default config files (created once; existing installs untouched).
install -m 0755 "$APP_DIR/scripts/energy-fb-prepare" /usr/local/sbin/energy-fb-prepare
if [ ! -e /etc/default/energy-kiosk ]; then
    printf 'UNBIND_FBCON=1\n' > /etc/default/energy-kiosk
    chmod 0644 /etc/default/energy-kiosk
fi
if [ ! -e /etc/default/energy-monitor ]; then
    DEFAULT_TZ="${EM_TZ:-$(cat /etc/timezone 2>/dev/null || echo UTC)}"
    printf 'EM_TARIFF_P=%s\nEM_TARGET_GBP=%s\nEM_TZ=%s\n' "${EM_TARIFF_P:-0}" "${EM_TARGET_GBP:-8}" "$DEFAULT_TZ" > /etc/default/energy-monitor
    chmod 0644 /etc/default/energy-monitor
fi

# Substitute the __PLACEHOLDER__ values in a systemd unit template.
render_unit() {
    sed \
        -e "s|__APP_DIR__|$APP_DIR|g" \
        -e "s|__RUN_USER__|$RUN_USER|g" \
        -e "s|__HOME__|$HOME_DIR|g" \
        -e "s|__DATA_DIR__|$DATA_DIR|g" \
        "$1" > "$2"
    chmod 0644 "$2"
}

render_unit "$APP_DIR/systemd/energy-monitor.service.in" /etc/systemd/system/energy-monitor.service
render_unit "$APP_DIR/systemd/energy-kiosk.service.in" /etc/systemd/system/energy-kiosk.service
install -m 0644 "$APP_DIR/systemd/rapl-permissions.service" /etc/systemd/system/rapl-permissions.service
install -m 0644 "$APP_DIR/systemd/energy-fb-prepare.service" /etc/systemd/system/energy-fb-prepare.service

# Enable and (re)start the monitor, kiosk, and their helper services, then report status.
systemctl daemon-reload
systemctl enable rapl-permissions.service energy-fb-prepare.service energy-monitor.service energy-kiosk.service >/dev/null
systemctl restart rapl-permissions.service
systemctl restart energy-fb-prepare.service
systemctl restart energy-monitor.service
systemctl restart energy-kiosk.service

sleep 3

echo
systemctl --no-pager --lines=0 status energy-monitor.service energy-kiosk.service || true
echo
TAILSCALE_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
echo "dashboard: http://127.0.0.1:8099/"
if [ -n "$TAILSCALE_IP" ]; then
    echo "tailscale: http://$TAILSCALE_IP:8099/"
fi
echo "logs: journalctl -u energy-monitor -u energy-kiosk -f"
