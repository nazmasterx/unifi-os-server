#!/bin/sh
# Set the local discovery URL or opt in to the Site Manager adapter on 6.0.24.
# Neither mode reads, copies or rewrites the Core bundle.
set -eu
app=/usr/share/unifi-core/app
unit=/usr/lib/systemd/system/unifi-core.service
self=/usr/local/sbin/uos-lan-report
dropin=/run/systemd/system/unifi-core.service.d
run=/run/uos-lan-report
stock=$app/service.js
adapter=/usr/local/sbin/uos-endpoint.cjs

configure() {
    [ -r "$unit" ] && [ -r "$stock" ] && [ -x /usr/bin/node24 ] || return 1
    grep -qx 'Type=notify' "$unit" || return 1
    # Do not replace a custom launch command.
    for f in /etc/systemd/system/unifi-core.service /run/systemd/system/unifi-core.service \
        /etc/systemd/system/unifi-core.service.d/*.conf \
        /usr/lib/systemd/system/unifi-core.service.d/*.conf "$dropin"/*.conf; do
        if [ -f "$f" ] && grep -Eq '^[[:space:]]*(Type|ExecStart)[[:space:]]*=' "$f"; then
            return 1
        fi
    done
    line=$(grep '^ExecStart=' "$unit")
    [ "$(printf '%s\n' "$line" | wc -l)" -eq 1 ] || return 1
    case "$line" in
        "ExecStart=/usr/bin/node24 "*' '"$stock") ;;
        *) return 1 ;;
    esac
    /usr/bin/node24 "$adapter" validate || return 1
    mkdir -p "$dropin" || return 1
    if [ "$1" = discovery ]; then
        launch=--launch-discovery
        cat > "$dropin/.uos-report-tmp" <<'UNIT' || return 1
[Unit]
After=uos-discovery-client.service
UNIT
    else
        launch=--launch
        cat > /run/systemd/system/uos-endpoint.service <<'UNIT' || return 1
[Unit]
Description=UniFi bridge management address adapter
After=uos-discovery-client.service

[Service]
User=uos-endpoint
NoNewPrivileges=yes
PassEnvironment=UOS_MANAGEMENT_IP UOS_MANAGEMENT_PORT
ExecStart=/usr/bin/node24 /usr/local/sbin/uos-endpoint.cjs serve
Restart=on-failure
RestartSec=3
UNIT
        cat > "$dropin/.uos-report-tmp" <<'UNIT' || return 1
[Unit]
Wants=uos-endpoint.service
After=uos-endpoint.service
UNIT
    fi
    # Keep the vendor command, including systemd's argument expansion.
    cat >> "$dropin/.uos-report-tmp" <<UNIT || return 1

[Service]
PassEnvironment=UOS_MANAGEMENT_IP UOS_MANAGEMENT_PORT
ExecStart=
ExecStart=/bin/sh $self $launch ${line#ExecStart=}
ExecStartPost=-/bin/rm -f $run/pending
UNIT
    mv -f "$dropin/.uos-report-tmp" "$dropin/99-uos-lan-report.conf"
}

case "${1:-}" in
    --configure) configure report ;;
    --configure-discovery) configure discovery ;;
    --launch|--launch-discovery)
        mode=configure
        [ "$1" != --launch-discovery ] || mode=configure-discovery
        shift
        # READY clears pending. A failed start falls back for this boot.
        # Capture separately so failure never clears the original NODE_CONFIG.
        if mkdir -p "$run" && [ ! -e "$run/pending" ] && [ ! -e "$run/stock" ] &&
           config=$(/usr/bin/node24 "$adapter" "$mode") && [ -n "$config" ] &&
           touch "$run/pending"; then
            export NODE_CONFIG="$config"
            if [ "$mode" = configure-discovery ]; then
                echo 'Using the in-container discovery client with stock Core' >&2
            else
                echo 'Using bridge management configuration with stock Core' >&2
            fi
        else
            touch "$run/stock" 2>/dev/null || :
            echo 'Using original UniFi Core configuration' >&2
        fi
        exec "$@"
        ;;
    *) exit 1 ;;
esac
