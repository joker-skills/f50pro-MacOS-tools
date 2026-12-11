#!/system/bin/sh
# f50-soft-router-v1: software only; no watchdog or firmware operations.
ROOT=/data/adb/f50-soft-router
service() { /data/adb/magisk/busybox ash "$ROOT/service.sh" "$@"; }
lan_ready() {
    local addresses
    addresses=$(/system/bin/ip -4 addr show dev br0) || return 1
    printf '%s\n' "$addresses" | /data/adb/magisk/busybox awk '
        $1 == "inet" && $0 !~ /(^|[[:space:]])(tentative|dadfailed)([[:space:]]|$)/ {
            if (split($2, cidr, "/") != 2 || cidr[2] !~ /^[0-9]+$/ ||
                cidr[2] < 1 || cidr[2] > 30 || split(cidr[1], a, ".") != 4) next
            for (i=1; i<=4; i++) if (a[i] !~ /^[0-9]+$/ || a[i] > 255) next
            if (!(a[1] == 10 && cidr[2] >= 8 ||
                  a[1] == 172 && a[2] >= 16 && a[2] <= 31 && cidr[2] >= 12 ||
                  a[1] == 192 && a[2] == 168 && cidr[2] >= 16)) next
            size = 2 ^ (32 - cidr[2])
            host = (((a[1] * 256 + a[2]) * 256 + a[3]) * 256 + a[4]) % size
            if (host > 0 && host < size - 1) ready=1
        }
        END { exit !ready }'
}
count=0
while [ -f "$ROOT/boot-enabled" ] && [ "$count" -lt 180 ]; do
    if [ "$(/system/bin/getprop sys.boot_completed)" = 1 ]; then
        if [ -f "$ROOT/recovery.enabled" ] && [ -f "$ROOT/recovery/pending" ]; then
            service recovery-rescue || :
        fi
        if lan_ready && service uplink >/dev/null 2>&1; then
            service boot >> "$ROOT/boot.log" 2>&1
            result=$?
            [ "$result" = 0 ] && exit 0
            [ "$result" = 28 ] && exit 28
            service stop >> "$ROOT/boot.log" 2>&1
            exit 1
        fi
    fi
    count=$((count + 1))
    sleep 2
done
exit 1
