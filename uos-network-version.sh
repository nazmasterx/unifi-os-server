#!/bin/bash
# The v5 package database belongs to the old container. Only trust an unpack
# action with an unambiguous Network archive in the persistent package cache.
set -eu

cached_version() {
    local dir="/persistent/dpkg/$1" deb arch version previous=
    [ "$(cat "$dir/actions/unifi")" = unpack ] || return 1
    shopt -s nullglob
    for deb in "$dir/packages/unifi_"*.deb; do
        [[ -f "$deb" && ! -L "$deb" ]] || return 1
        [ "$(dpkg-deb -f "$deb" Package)" = unifi ] || return 1
        arch=$(dpkg-deb -f "$deb" Architecture) || return 1
        [[ "$arch" = all || "$arch" = "$(dpkg --print-architecture)" ]] || return 1
        version=$(dpkg-deb -f "$deb" Version) || return 1
        dpkg --validate-version "$version" || return 1
        [[ -z "$previous" || "$previous" = "$version" ]] || return 1
        # The control metadata can survive a truncated package payload.
        if [ "$1" = trixie ]; then
            dpkg-deb --contents "$deb" >/dev/null || return 1
        fi
        previous=$version
    done
    [ -n "$previous" ] || return 1
    echo "$previous"
}

case "$1" in
    previous)
        cached_version bullseye || {
            echo "Cannot identify a unique cached Network version. Check the Debian 11 unifi archives before retrying." >&2
            exit 1
        }
        ;;
    start|ready)
        minimum=$2
        dpkg --validate-version "$minimum" || exit 255
        current=$(dpkg-query -W -f '${Version}' unifi) || exit 255
        dpkg --validate-version "$current" || exit 255
        if ! dpkg --compare-versions "$current" ge "$minimum"; then
            echo "Deferring Network $current until $minimum or newer is installed" >&2
            exit 1
        fi

        # postinst starts the new service while dpkg still says half-configured.
        # Only the worker needs a finished installation and a restorable cache.
        if [ "$1" = ready ]; then
            [ "$(dpkg-query -W -f '${Status}' unifi)" = "install ok installed" ] &&
                [ "$(cached_version trixie)" = "$current" ] || {
                echo "Network $current is not fully installed and cached. Keeping it queued." >&2
                exit 1
            }
        fi
        ;;
    *) exit 2 ;;
esac
