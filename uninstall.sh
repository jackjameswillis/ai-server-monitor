#!/usr/bin/env bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "run with sudo: sudo $0" >&2
    exit 1
fi

for service in energy-kiosk energy-monitor energy-fb-prepare rapl-permissions; do
    systemctl disable --now "$service.service" 2>/dev/null || true
done

rm -f /etc/systemd/system/energy-kiosk.service
rm -f /etc/systemd/system/energy-monitor.service
rm -f /etc/systemd/system/energy-fb-prepare.service
rm -f /etc/systemd/system/rapl-permissions.service
rm -f /etc/udev/rules.d/90-rapl-readable.rules
rm -f /usr/local/sbin/energy-fb-prepare
rm -f /etc/default/energy-kiosk
rm -f /etc/default/energy-monitor

for bind in /sys/class/vtconsole/vtcon*/bind; do
    [ -e "$bind" ] || continue
    dir=$(dirname "$bind")
    name=$(cat "$dir/name" 2>/dev/null || true)
    case "$name" in
        *"frame buffer"*) echo 1 > "$bind" 2>/dev/null || true ;;
    esac
done

udevadm control --reload-rules || true
systemctl daemon-reload

if [ "${1:-}" = "--purge" ]; then
    rm -rf /var/lib/energy-monitor
fi

echo "uninstalled"
