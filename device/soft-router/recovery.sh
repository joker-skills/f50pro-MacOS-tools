# Internal functions; service.sh holds lifecycle.lock. Sourcing has no side effects.
recovery_now() { awk -F. 'NR == 1 {print $1}' /proc/uptime; }
recovery_boot() { cat /proc/sys/kernel/random/boot_id; }
recovery_remaining() {
    local now
    now=$(recovery_now) && recovery_uint "$now" || return 1
    # Uptime is rounded down; leave one second for the fractional part.
    [ "$((rec_deadline - now))" -gt 1 ] || return 3
    printf '%s\n' "$((rec_deadline - now - 1))"
}

recovery_timeout() {
    local limit=5 kill=2
    if [ -n "${rec_deadline:-}" ]; then
        limit=$(recovery_remaining) || return "$?"
        [ "$limit" -gt 1 ] || return 3
        kill=1
        limit=$((limit - kill))
        [ "$limit" -le 5 ] || limit=5
    fi
    # Status 3 means the deadline prevented starting the command.
    "${BB:-/data/adb/magisk/busybox}" timeout -k "$kill" "$limit" "$@" || return 1
}
recovery_setting() { recovery_timeout /system/bin/settings get global "$1" 2>/dev/null; }
recovery_phone() { recovery_timeout /system/bin/cmd phone data "$1" >/dev/null 2>&1; }
recovery_flush() {
    recovery_timeout "${BB:-/data/adb/magisk/busybox}" sync "$rec_dir/state" "$rec_dir/pending" "$rec_dir" 2>/dev/null
}

# Hardware Doppler HSR flag (Unisoc +SPHIGHRAILINFO -> Settings.Global.high_rail_state0).
recovery_hsr_signal() {
    local value
    [ -x /system/bin/settings ] || { echo 0; return 0; }
    value=$(recovery_timeout /system/bin/settings get global high_rail_state0 2>/dev/null || true)
    case "$value" in 1) echo 1;; *) echo 0;; esac
}

# Lightweight serving-cell tag (PCI@ARFCN) for Huawei-style handover-rate detection.
recovery_cell_tag() {
    local key value keys="slot0_dl_nr_pccscc slot0_dl_lte_pccscc" rat=""
    [ -x /system/bin/settings ] || return 0
    if [ -x /system/bin/getprop ]; then
        rat=$(recovery_timeout /system/bin/getprop gsm.network.type 2>/dev/null || true)
        rat=${rat%%,*}
        case "$rat" in
            LTE*) keys="slot0_dl_lte_pccscc slot0_dl_nr_pccscc";;
        esac
    fi
    for key in $keys; do
        value=$(recovery_timeout /system/bin/settings get global "$key" 2>/dev/null || true)
        value=${value%%;*}
        case "$value" in
            ''|null|*[!0-9@]*) ;;
            *@*) printf '%s:%s\n' "$key" "$value"; return 0;;
        esac
    done
}

# Tunnel / out-of-service guard: avoid destructive redial while modem has no RF service.
recovery_radio_state() {
    local rat
    [ -x /system/bin/getprop ] || { echo unknown; return 0; }
    rat=$(recovery_timeout /system/bin/getprop gsm.network.type 2>/dev/null || true)
    rat=${rat%%,*}
    case "$rat" in
        ''|null) echo unknown;;
        Unknown|UNKNOWN|none|NONE) echo out-of-service;;
        *) echo in-service;;
    esac
}

# Keep a bounded 5-sample cell history (within 600s) and count cell transitions.
recovery_mobility_count() {
    local file="$1" boot="$2" now="$3" current="${4:-}" persist="${5:-0}"
    local lines="" count=0 changes=0 prev="" b ts tag kept=""
    if [ -f "$file" ] && [ ! -L "$file" ]; then
        while read -r b ts tag; do
            [ "$b" = "$boot" ] && recovery_uint "$ts" || continue
            [ "$ts" -le "$now" ] && [ "$((now - ts))" -le 600 ] || continue
            case "$tag" in ''|*[!A-Za-z0-9_:@-]*) continue;; esac
            lines="${lines}${b} ${ts} ${tag}
"
        done < "$file"
    fi
    if [ -n "$current" ]; then
        case "$current" in *[!A-Za-z0-9_:@-]*) current='';; esac
    fi
    if [ -n "$current" ]; then
        lines="${lines}${boot} ${now} ${current}
"
    fi
    kept=$(printf '%s' "$lines" | awk 'NF == 3 {a[++n] = $0} END {s = n > 5 ? n - 4 : 1; for (i = s; i <= n; i++) print a[i]}')
    if [ "$persist" = 1 ] && [ -n "${rec_dir:-}" ] && [ -d "$rec_dir" ] && [ ! -L "$rec_dir" ] && [ -n "$current" ]; then
        printf '%s\n' "$kept" > "$file.tmp" 2>/dev/null && mv -f "$file.tmp" "$file" 2>/dev/null || rm -f "$file.tmp" 2>/dev/null
    fi
    while read -r b ts tag; do
        [ -n "$tag" ] || continue
        if [ -n "$prev" ] && [ "$tag" != "$prev" ]; then
            changes=$((changes + 1))
        fi
        prev=$tag
        count=$((count + 1))
    done <<EOF
$kept
EOF
    printf '%s\n' "$changes"
}

recovery_profile() {
    local tag=""
    rec_manual_hsr=0
    if [ -f "$ROOT/hsr.enabled" ] && [ ! -L "$ROOT/hsr.enabled" ]; then
        rec_manual_hsr=1
    fi
    rec_modem_hsr=$(recovery_hsr_signal)
    case "$rec_modem_hsr" in 1) ;; *) rec_modem_hsr=0;; esac
    tag=$(recovery_cell_tag)
    if [ -n "${rec_dir:-}" ] && [ -n "${rec_boot:-}" ] && [ -n "${rec_now:-}" ]; then
        rec_cell_changes=$(recovery_mobility_count "$rec_dir/mobility" "$rec_boot" "$rec_now" "$tag" 1)
    else
        rec_cell_changes=0
    fi
    case "$rec_cell_changes" in ''|*[!0-9]*) rec_cell_changes=0;; esac
    rec_auto_hsr=0
    if [ "$rec_modem_hsr" = 1 ] || [ "$rec_cell_changes" -ge 3 ]; then
        rec_auto_hsr=1
    fi
    if [ "$rec_manual_hsr" = 1 ] || [ "$rec_auto_hsr" = 1 ]; then
        rec_mode=hsr
        rec_rounds=3
        rec_wait=30
        rec_cooldown=1200
        rec_probe_connect=7
        rec_probe_max=10
    else
        rec_mode=normal
        rec_rounds=2
        rec_wait=15
        rec_cooldown=600
        rec_probe_connect=5
        rec_probe_max=8
    fi
}

# Refresh transparent TPROXY bypass rules after a cellular IP/prefix change.
recovery_refresh_network() {
    [ -f "$ROOT/mode" ] && [ "$(cat "$ROOT/mode" 2>/dev/null)" = transparent ] || return 0
    [ -f "$ROOT/network.sh" ] && [ ! -L "$ROOT/network.sh" ] || return 0
    "${RECOVERY_SH:-/system/bin/sh}" "$ROOT/network.sh" prepare >/dev/null 2>&1 &&
        "${RECOVERY_SH:-/system/bin/sh}" "$ROOT/network.sh" enable >/dev/null 2>&1 &&
        "${RECOVERY_SH:-/system/bin/sh}" "$ROOT/network.sh" check >/dev/null 2>&1
}

recovery_mark_network_refresh() {
    [ -f "$ROOT/mode" ] && [ "$(cat "$ROOT/mode" 2>/dev/null)" = transparent ] || return 0
    [ -d "$rec_dir" ] && [ ! -L "$rec_dir" ] || return 0
    printf '%s\n' "$rec_boot" > "$rec_dir/network-refresh.pending.tmp" 2>/dev/null &&
        mv -f "$rec_dir/network-refresh.pending.tmp" "$rec_dir/network-refresh.pending" 2>/dev/null ||
        rm -f "$rec_dir/network-refresh.pending.tmp" 2>/dev/null
}

recovery_flush_network_refresh() {
    local marker="$rec_dir/network-refresh.pending" saved_boot=""
    [ -e "$marker" ] || [ -L "$marker" ] || return 0
    if [ -L "$marker" ] || [ ! -f "$marker" ]; then
        rm -f "$marker" 2>/dev/null || :
        return 0
    fi
    read -r saved_boot < "$marker" 2>/dev/null || saved_boot=""
    if [ "$saved_boot" != "$rec_boot" ]; then
        rm -f "$marker" 2>/dev/null || :
        return 0
    fi
    if recovery_refresh_network; then
        rm -f "$marker" 2>/dev/null || :
        return 0
    fi
    recovery_log "network-refresh=failed mode=${rec_mode:-normal}" || :
    return 1
}

# ---- High-Speed Rail (HSR) mode control (manual toggle, default OFF) ----
HSR_DEFAULT_NR_MASK=11000101001110000100
HSR_LTE_FALLBACK_MASK=01000001000000000000

hsr_get_nettypes_raw() {
    [ -x /system/bin/cmd ] || return 1
    recovery_timeout /system/bin/cmd phone get-allowed-network-types-for-users -s 0 2>/dev/null
}

hsr_set_nettypes_mask() {
    [ -x /system/bin/cmd ] || return 1
    case "$1" in
        [01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01]) ;;
        *) return 1;;
    esac
    recovery_timeout /system/bin/cmd phone set-allowed-network-types-for-users -s 0 "$1" >/dev/null 2>&1
}

# Convert Android `cmd phone get-allowed-network-types-for-users` output to a 20-bit MSB-first mask.
hsr_names_to_mask() {
    printf '%s\n' "$1" | awk -F'|' '
        BEGIN {
            idx["GPRS"]=0; idx["EDGE"]=1; idx["UMTS"]=2; idx["CDMA"]=3;
            idx["EVDO_0"]=4; idx["EVDO_A"]=5; idx["1xRTT"]=6; idx["CDMA - 1xRTT"]=6;
            idx["HSDPA"]=7; idx["HSUPA"]=8; idx["HSPA"]=9; idx["IDEN"]=10; idx["iDEN"]=10;
            idx["EVDO_B"]=11; idx["LTE"]=12; idx["EHRPD"]=13; idx["eHRPD"]=13;
            idx["HSPA+"]=14; idx["HSPAP"]=14; idx["GSM"]=15; idx["TD_SCDMA"]=16;
            idx["IWLAN"]=17; idx["LTE_CA"]=18; idx["NR"]=19;
        }
        {
            for (i = 1; i <= NF; i++) {
                t = $i; gsub(/^[ \t\r]+|[ \t\r]+$/, "", t);
                if (t in idx) bits[idx[t]] = 1;
            }
        }
        END {
            out = ""; any = 0;
            for (b = 19; b >= 0; b--) {
                v = (b in bits) ? 1 : 0;
                if (v) any = 1;
                out = out v;
            }
            if (!any) exit 1;
            print out;
        }'
}

hsr_mask_without_nr() {
    local mask="$1" tail
    case "$mask" in
        [01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01]) ;;
        *) echo "$HSR_LTE_FALLBACK_MASK"; return 0;;
    esac
    tail=${mask#?}
    case "$tail" in
        *1*) printf '0%s\n' "$tail";;
        *) echo "$HSR_LTE_FALLBACK_MASK";;
    esac
}

hsr_read_sysctl() {
    local path="${HSR_SYSCTL_ROOT:-/proc/sys/net/ipv4}/$1"
    [ -r "$path" ] && cat "$path" 2>/dev/null || true
}

hsr_write_sysctl() {
    local path="${HSR_SYSCTL_ROOT:-/proc/sys/net/ipv4}/$1"
    [ -w "$path" ] || return 0
    printf '%s\n' "$2" > "$path" 2>/dev/null || true
}

hsr_restore_sysctl() {
    local path="${HSR_SYSCTL_ROOT:-/proc/sys/net/ipv4}/$1" actual=""
    [ -e "$path" ] || return 0
    [ -w "$path" ] || return 1
    printf '%s\n' "$2" > "$path" 2>/dev/null || return 1
    actual=$(cat "$path" 2>/dev/null || true)
    [ "$actual" = "$2" ]
}

hsr_apply_tcp() {
    local avail
    avail=$(hsr_read_sysctl tcp_available_congestion_control)
    case " $avail " in
        *' bbr '*) hsr_write_sysctl tcp_congestion_control bbr;;
    esac
    hsr_write_sysctl tcp_slow_start_after_idle 0
}

hsr_read_saved() {
    local file="$ROOT/hsr.enabled" key val
    hsr_saved_nettypes=""
    hsr_saved_cc=""
    hsr_saved_ssai=""
    [ -f "$file" ] && [ ! -L "$file" ] || return 1
    while IFS='=' read -r key val; do
        case "$key" in
            prev_nettypes) hsr_saved_nettypes=$val;;
            prev_cc) hsr_saved_cc=$val;;
            prev_ssai) hsr_saved_ssai=$val;;
        esac
    done < "$file"
}

hsr_status() {
    local rec_dir="$ROOT/recovery" rec_boot rec_now rat cc nettypes manual auto effective modem
    rec_boot=$(recovery_boot 2>/dev/null || echo unknown)
    rec_now=$(recovery_now 2>/dev/null || echo 0)
    recovery_uint "$rec_now" || rec_now=0
    # Status is read-only: count mobility from existing history without mutating files.
    rec_manual_hsr=0
    if [ -f "$ROOT/hsr.enabled" ] && [ ! -L "$ROOT/hsr.enabled" ]; then
        rec_manual_hsr=1
    fi
    rec_modem_hsr=$(recovery_hsr_signal)
    case "$rec_modem_hsr" in 1) ;; *) rec_modem_hsr=0;; esac
    rec_cell_changes=$(recovery_mobility_count "$rec_dir/mobility" "$rec_boot" "$rec_now" "" 0)
    case "$rec_cell_changes" in ''|*[!0-9]*) rec_cell_changes=0;; esac
    rec_auto_hsr=0
    if [ "$rec_modem_hsr" = 1 ] || [ "$rec_cell_changes" -ge 3 ]; then
        rec_auto_hsr=1
    fi
    if [ "$rec_manual_hsr" = 1 ] || [ "$rec_auto_hsr" = 1 ]; then
        rec_mode=hsr rec_rounds=3 rec_wait=30 rec_cooldown=1200
    else
        rec_mode=normal rec_rounds=2 rec_wait=15 rec_cooldown=600
    fi
    rat=unknown
    if [ -x /system/bin/getprop ]; then
        rat=$(recovery_timeout /system/bin/getprop gsm.network.type 2>/dev/null || echo unknown)
        rat=${rat%%,*}
        [ -n "$rat" ] || rat=unknown
    fi
    cc=$(hsr_read_sysctl tcp_congestion_control)
    [ -n "$cc" ] || cc=unknown
    nettypes=$(hsr_get_nettypes_raw || true)
    case "$rat" in *[!A-Za-z0-9_+.-]*) rat=unknown;; esac
    case "$cc" in *[!A-Za-z0-9_-]*) cc=unknown;; esac
    case "$nettypes" in *[!A-Za-z0-9_|+-]*) nettypes='';; esac
    manual=false; [ "$rec_manual_hsr" = 1 ] && manual=true
    auto=false; [ "$rec_auto_hsr" = 1 ] && auto=true
    modem=false; [ "$rec_modem_hsr" = 1 ] && modem=true
    printf '{"manual":%s,"auto":%s,"effective":"%s","modem_hsr":%s,"cell_changes":%s,"rat":"%s","net_types":"%s","cc":"%s","profile":{"rounds":%s,"wait":%s,"cooldown":%s}}\n' \
        "$manual" "$auto" "$rec_mode" "$modem" "$rec_cell_changes" "$rat" "$nettypes" "$cc" \
        "$rec_rounds" "$rec_wait" "$rec_cooldown"
}

hsr_enable() {
    local created=0 raw="" prev_mask="" lte_mask="" prev_cc="" prev_ssai=""
    if [ -L "$ROOT/hsr.enabled" ]; then
        return 20
    fi
    if [ -f "$ROOT/hsr.enabled" ]; then
        hsr_read_saved || :
        prev_mask=$hsr_saved_nettypes
        prev_cc=$hsr_saved_cc
        prev_ssai=$hsr_saved_ssai
    else
        created=1
        raw=$(hsr_get_nettypes_raw) || return 21
        prev_mask=$(hsr_names_to_mask "$raw") || return 21
        prev_cc=$(hsr_read_sysctl tcp_congestion_control)
        prev_ssai=$(hsr_read_sysctl tcp_slow_start_after_idle)
        printf 'prev_nettypes=%s\nprev_cc=%s\nprev_ssai=%s\n' \
            "$prev_mask" "${prev_cc:-cubic}" "${prev_ssai:-1}" > "$ROOT/hsr.enabled.tmp" &&
            mv -f "$ROOT/hsr.enabled.tmp" "$ROOT/hsr.enabled" || { rm -f "$ROOT/hsr.enabled.tmp"; return 20; }
    fi
    lte_mask=$(hsr_mask_without_nr "${prev_mask:-$HSR_DEFAULT_NR_MASK}")
    if ! hsr_set_nettypes_mask "$lte_mask"; then
        if [ "$created" = 1 ]; then
            local cur_raw="" cur_mask=""
            cur_raw=$(hsr_get_nettypes_raw 2>/dev/null || true)
            cur_mask=$(hsr_names_to_mask "$cur_raw" 2>/dev/null || true)
            if [ "$cur_mask" = "$prev_mask" ]; then
                rm -f "$ROOT/hsr.enabled"
            elif [ -n "$cur_mask" ] && hsr_set_nettypes_mask "$prev_mask"; then
                cur_raw=$(hsr_get_nettypes_raw 2>/dev/null || true)
                cur_mask=$(hsr_names_to_mask "$cur_raw" 2>/dev/null || true)
                [ "$cur_mask" = "$prev_mask" ] && rm -f "$ROOT/hsr.enabled"
            fi
        fi
        return 21
    fi
    hsr_apply_tcp
    hsr_status
}

hsr_disable() {
    local restore_mask="" restore_cc="" restore_ssai=""
    if [ -L "$ROOT/hsr.enabled" ]; then
        return 20
    fi
    if [ ! -f "$ROOT/hsr.enabled" ]; then
        hsr_status
        return 0
    fi
    hsr_read_saved || :
    restore_mask=${hsr_saved_nettypes:-$HSR_DEFAULT_NR_MASK}
    case "$restore_mask" in
        [01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01][01]) ;;
        *) restore_mask=$HSR_DEFAULT_NR_MASK;;
    esac
    restore_cc=${hsr_saved_cc:-cubic}
    restore_ssai=${hsr_saved_ssai:-1}
    hsr_set_nettypes_mask "$restore_mask" || return 21
    case "$restore_cc" in
        ''|*[!A-Za-z0-9_-]*) ;;
        *) hsr_restore_sysctl tcp_congestion_control "$restore_cc" || return 21;;
    esac
    case "$restore_ssai" in
        0|1) hsr_restore_sysctl tcp_slow_start_after_idle "$restore_ssai" || return 21;;
    esac
    rm -f "$ROOT/hsr.enabled" || return 20
    hsr_status
}

recovery_allowed() {
    rec_reason=settings-unknown
    rec_data=$(recovery_setting mobile_data) || {
        [ "$?" != 3 ] || return 3
        rec_data=unknown
    }
    rec_air=$(recovery_setting airplane_mode_on) || {
        # An observed manual-off or unknown value still blocks retry.
        if [ "$?" = 3 ] && [ "$rec_data" = 1 ]; then return 3; fi
        rec_air=unknown
    }
    case "$rec_data" in 0|1) ;; *) rec_data=unknown;; esac
    case "$rec_air" in 0|1) ;; *) rec_air=unknown;; esac
    case "$rec_data:$rec_air" in
        0:0) rec_reason=manual-off; return 1;;
        0:1|1:1) rec_reason=airplane-mode; return 1;;
        1:0) ;;
        *) return 1;;
    esac
    rec_reason=no-cellular-uplink
    if [ -n "${rec_deadline:-}" ]; then
        # The service's read-only uplink action runs before the lifecycle lock.
        rec_if=$(recovery_timeout "${BB:-/data/adb/magisk/busybox}" ash "$ROOT/service.sh" uplink 2>/dev/null) || return 1
    else
        rec_if=$(uplink 2>/dev/null) || return 1
    fi
    rec_reason=no-curl
    command -v curl >/dev/null
}

# HEAD gets the TLS and HTTP result without transferring or retaining a body.
# -q suppresses curlrc; if! forbids fallback to resolving the interface name.
recovery_probe() {
    local limit max_limit connect_limit
    max_limit=${rec_probe_max:-8}
    connect_limit=${rec_probe_connect:-5}
    rec_probes=
    rec_invalid=0
    for rec_host in www.baidu.com www.qq.com www.jd.com; do
        limit=$max_limit
        if [ -n "${rec_deadline:-}" ]; then
            if ! limit=$(recovery_remaining); then
                [ "$rec_invalid" = 0 ] || return 2
                return 3
            fi
            [ "$limit" -le "$max_limit" ] || limit=$max_limit
        fi
        rec_rc=0
        rec_metrics=$(curl -q -4 --silent --noproxy '*' --interface "if!$rec_if" \
            --proto '=https' --head --output /dev/null --max-time "$limit" --connect-timeout "$connect_limit" \
            --write-out '%{remote_ip} %{http_code} %{time_connect} %{time_appconnect} %{time_total}' \
            "https://$rec_host/" 2>/dev/null) || rec_rc=$?
        # Curl write-out contains only numeric transport fields, with an optional IPv4 address.
        case "$rec_metrics" in ''|*[!0-9.\ ]*) rec_metrics='unavailable';; esac
        [ "${#rec_metrics}" -le 100 ] || rec_metrics='unavailable'
        rec_probes="${rec_probes}${rec_probes:+; }$rec_host rc=$rec_rc ip/http/connect/tls/total=$rec_metrics"
        if [ "$rec_rc" = 0 ] && printf '%s\n' "$rec_metrics" | awk 'NF >= 4 && $(NF-3) ~ /^[1-5][0-9][0-9]$/ {ok=1} END {exit !ok}'; then
            return 0
        fi
        # An unusable local probe is not evidence of a cellular outage.
        case "$rec_rc" in 0|1|2|3|4|27|43|45|48|77|126|127) rec_invalid=1;; esac
    done
    [ "$rec_invalid" = 0 ] || return 2
    return 1
}

recovery_log() {
    local size
    size=$(wc -c 2>/dev/null < "$rec_dir/events.log") || size=0
    if [ "$size" -ge 64512 ]; then
        mv -f "$rec_dir/events.log" "$rec_dir/events.previous" || return 1
    fi
    printf '%s boot=%s uptime=%s %s\n' "$(date -u +%FT%TZ)" "$rec_boot" "$rec_now" "$*" >> "$rec_dir/events.log"
}

recovery_capture() {
    # Ten fixed slots, at most 8 KiB each. Never sample packet payloads or raw logs.
    df -Pk "$rec_dir" | awk 'NR == 2 && $4 >= 1024 {ok=1} END {exit !ok}' || return 1
    local slot
    slot=$(cat "$rec_dir/slot" 2>/dev/null) || slot=9
    case "$slot" in [0-9]) ;; *) slot=9;; esac
    slot=$(((slot + 1) % 10))
    rec_incident="$rec_dir/incident.$slot"
    (
        printf '%s boot=%s uptime=%s mode=%s manual_hsr=%s auto_hsr=%s cell_changes=%s interface=%s mobile_data=%s airplane_mode=%s\n%s\n' \
            "$(date -u +%FT%TZ)" "$rec_boot" "$rec_now" "${rec_mode:-normal}" "${rec_manual_hsr:-0}" "${rec_auto_hsr:-0}" "${rec_cell_changes:-0}" "$rec_if" "$rec_data" "$rec_air" "$rec_probes"
        /system/bin/ip -4 addr show dev "$rec_if" | awk '$1=="inet" {print "address", $2}'
        /system/bin/ip -4 route show table all dev "$rec_if"
        for name in mihomo tailscaled; do
            if read -r p start 2>/dev/null < "$ROOT/$name.pid"; then
                case "$p:$start" in *[!0-9:]*) ;; *) printf '%s pid/start=%s/%s\n' "$name" "$p" "$start";; esac
            fi
        done
        cat /proc/net/sockstat /proc/net/sockstat6 /proc/loadavg
        awk '/^(MemTotal|MemAvailable|SwapFree):/' /proc/meminfo
        for name in nf_conntrack_count nf_conntrack_max; do
            if [ -r "/proc/sys/net/netfilter/$name" ]; then
                printf '%s=%s\n' "$name" "$(cat "/proc/sys/net/netfilter/$name")"
            fi
        done
    ) 2>/dev/null | head -c 7680 > "$rec_dir/incident.tmp" || return 1
    printf '%s\n' "$slot" > "$rec_dir/slot" &&
        mv -f "$rec_dir/incident.tmp" "$rec_incident"
}

recovery_rescue() {
    local marker_boot marker_time extra now
    [ -f "$rec_dir/pending" ] && [ ! -L "$rec_dir/pending" ] || return 1
    read -r marker_boot marker_time extra < "$rec_dir/pending" || return 1
    [ -n "$marker_boot" ] && [ -z "$extra" ] && recovery_uint "$marker_time" || return 1
    now=$(recovery_now) && recovery_uint "$now" || return 1
    if [ "$marker_boot" != "$rec_boot" ] || [ "$now" -lt "$marker_time" ] ||
        [ "$((now - marker_time))" -gt 180 ]; then
        rm -f "$rec_dir/pending" || return 1
        recovery_log 'pending=expired' || :
        return 2
    fi
    [ "$(recovery_setting airplane_mode_on)" = 0 ] || return 1
    case "$(recovery_setting mobile_data)" in
        0|1) recovery_phone enable || return 1;;
        *) return 1;;
    esac
    [ "$(recovery_setting mobile_data)" = 1 ] && rm -f "$rec_dir/pending"
}

recovery_redial() (
    [ ! -e "$rec_dir/pending" ] &&
        printf '%s %s\n' "$rec_boot" "$rec_now" > "$rec_dir/pending.tmp" &&
        mv -f "$rec_dir/pending.tmp" "$rec_dir/pending" || exit 2
    trap 'rm -f "$rec_dir/pending"' EXIT
    trap 'exit 1' HUP INT TERM
    # Make the budget and rescue marker durable before touching the radio.
    recovery_flush && recovery_allowed || exit 2
    trap 'if [ -e "$rec_dir/pending" ]; then recovery_rescue || :; fi' EXIT
    recovery_phone disable || exit 1
    sleep 4
    recovery_rescue
)

recovery_post() {
    local rec_deadline rec_wait result saw_failure=0
    rec_outcome=post-unavailable
    rec_deadline=$(recovery_now) && recovery_uint "$rec_deadline" || return 0
    rec_deadline=$((rec_deadline + 60))
    while rec_wait=$(recovery_remaining) && [ "$rec_wait" -gt 1 ]; do
        if recovery_allowed; then
            result=0
            recovery_probe || result=$?
            case "$result" in
                0) rec_outcome=post-healthy; return 0;;
                1) saw_failure=1;;
                3) break;;
                *) return 0;;
            esac
        elif [ "$?" = 3 ]; then
            break
        elif [ "$rec_reason" != no-cellular-uplink ]; then
            return 0
        fi
        rec_wait=$(recovery_remaining) || break
        [ "$rec_wait" -le 3 ] || rec_wait=3
        sleep "$rec_wait"
    done
    if [ "$saw_failure" = 1 ]; then rec_outcome=post-failed; fi
}

recovery_uint() {
    case "$1" in ''|*[!0-9]*|0[0-9]*) return 1;; esac
    [ "${#1}" -le 10 ]
}

recovery_load() {
    local saved_boot last streak extra n
    read -r saved_boot last streak a1 a2 a3 hold extra < "$rec_dir/state" || return 1
    [ -n "$saved_boot" ] && [ -z "$extra" ] || return 1
    for n in "$last" "$streak" "$a1" "$a2" "$a3" "$hold"; do recovery_uint "$n" || return 1; done
    [ "$a3" -le "$a2" ] && [ "$a2" -le "$a1" ] && [ "$a1" -le "$last" ] &&
        [ "$streak" -le 3 ] || return 1
    if [ "$saved_boot" != "$rec_boot" ]; then
        if [ "$hold" -gt "$last" ] || { [ "$a1" -ne 0 ] && [ "$((last - a1))" -lt 3600 ]; }; then
            hold=3600
        else
            hold=0
        fi
        a1=0 a2=0 a3=0
        return 0
    fi
    [ "$last" -le "$rec_now" ]
}

recovery_save() {
    # Keep the legacy streak field readable by the previous overlay.
    printf '%s %s 0 %s %s %s %s\n' "$rec_boot" "$rec_now" "$a1" "$a2" "$a3" "$hold" \
        > "$rec_dir/state.tmp" && mv -f "$rec_dir/state.tmp" "$rec_dir/state"
}

recovery_tick() (
    umask 077
    [ -f "$ROOT/recovery.enabled" ] || exit 0
    rec_dir=$ROOT/recovery
    mkdir -p "$rec_dir" && [ ! -L "$rec_dir" ] || exit 20
    rec_boot=$(recovery_boot) && rec_now=$(recovery_now) && recovery_uint "$rec_now" || exit 20
    [ -n "$rec_boot" ] || exit 20
    if [ -e "$rec_dir/pending" ]; then
        if recovery_rescue; then
            recovery_mark_network_refresh
            recovery_log 'pending=rescued' || :
        elif [ "$?" = 1 ]; then recovery_log 'pending=waiting' || :; fi
        exit 0
    fi
    [ -f "$ROOT/active" ] || exit 0
    a1=0 a2=0 a3=0 hold=0
    if [ -e "$rec_dir/state" ] && ! recovery_load; then
        a1=0 a2=0 a3=0 hold=$((rec_now + 3600))
        recovery_log 'state=reset budget=held' || :
    fi
    rec_reason=boot-grace
    rec_probes=
    recovery_profile
    recovery_save || exit 20
    round=1
    while [ "$round" -le "$rec_rounds" ]; do
        if [ "$rec_now" -lt 60 ] || ! recovery_allowed; then
            recovery_log "skipped=$rec_reason mode=$rec_mode mobile_data=${rec_data:-unknown} airplane_mode=${rec_air:-unknown}" || :
            exit 0
        fi
        result=0
        recovery_probe || result=$?
        case "$result" in
            0)
                recovery_flush_network_refresh || :
                recovery_log "healthy mode=$rec_mode $rec_probes" || :
                exit 0
                ;;
            1) recovery_log "failed=$round mode=$rec_mode $rec_probes" || :;;
            *) recovery_log "probe-unavailable mode=$rec_mode $rec_probes" || :; exit 0;;
        esac
        if [ "$round" -lt "$rec_rounds" ]; then
            if [ "$rec_now" -lt "$hold" ] ||
                { [ "$a1" -ne 0 ] && [ "$((rec_now - a1))" -lt "$rec_cooldown" ]; } ||
                { [ "$a3" -ne 0 ] && [ "$((rec_now - a3))" -lt 3600 ]; }; then
                exit 0
            fi
            sleep "$rec_wait"
        fi
        round=$((round + 1))
    done

    if [ "$(recovery_radio_state)" = out-of-service ]; then
        recovery_log "skipped=no-radio-service mode=$rec_mode" || :
        exit 0
    fi

    rec_incident=
    recovery_capture || { rec_incident=; recovery_log 'capture=unavailable' || :; }
    # Only the second attempt in this tick bypasses the cooldown.
    for attempt in 1 2; do
        attempt_now=$(recovery_now) && recovery_uint "$attempt_now" &&
            [ "$attempt_now" -ge "$rec_now" ] || exit 20
        rec_now=$attempt_now
        [ "$a3" -eq 0 ] || [ "$((rec_now - a3))" -ge 3600 ] || exit 0
        [ ! -e "$rec_dir/pending" ] && recovery_allowed || exit 0
        if [ "$(recovery_radio_state)" = out-of-service ]; then
            recovery_log "skipped=no-radio-service mode=$rec_mode" || :
            exit 0
        fi
        a3=$a2 a2=$a1 a1=$rec_now
        recovery_save || exit 20 # Spend the budget even if the attempt fails or is interrupted.
        recovery_mark_network_refresh
        rec_probes=
        rec_outcome=redial-failed
        result=0
        recovery_redial || result=$?
        if [ "$result" = 0 ]; then
            recovery_post
            if [ "$rec_outcome" = post-healthy ]; then
                recovery_flush_network_refresh || :
            fi
        fi
        recovery_log "attempt=$rec_outcome mode=$rec_mode $rec_probes" || :
        if [ -n "$rec_incident" ]; then
            printf 'attempt=%s %.230s\n' "$rec_outcome" "$rec_probes" >> "$rec_incident" || :
        fi
        case "$rec_outcome:$result" in post-failed:0|redial-failed:1) ;; *) break;; esac
    done
)
