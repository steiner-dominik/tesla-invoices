#!/bin/sh
# Drop root before starting the app: it holds a token with full Tesla-account
# access and never needs root itself. Both deployments start the container as
# root (Docker default, HA Supervisor), so fix ownership of the writable
# volumes first, then re-exec as the unprivileged user. When the container is
# started with --user directly, just run.
#
# PUID/PGID choose that user, so the files in a bind mount can belong to
# someone on the host instead of an id that only exists in this image.
set -e

if [ "$(id -u)" = "0" ]; then
    uid="${PUID:-$(id -u tesla)}"
    gid="${PGID:-$(id -g tesla)}"
    case "$uid$gid" in
        *[!0-9]*) echo "ERROR: PUID and PGID must be numbers (got '$uid' and '$gid')" >&2; exit 1 ;;
    esac
    if [ "$uid" -eq 0 ]; then
        echo "ERROR: PUID=0 would run the app as root; choose an ordinary user" >&2
        exit 1
    fi
    for dir in /data /opt/tesla-invoices/invoices /opt/tesla-invoices/secrets; do
        if [ -d "$dir" ]; then
            # find instead of `chown -R`: symlinks are skipped entirely, so a
            # malicious link planted inside a mounted volume can never redirect
            # the chown to a host file (e.g. /etc/shadow), and -xdev keeps the
            # walk on the volume itself. Files that are right already are left
            # alone: years of invoices would otherwise be rewritten every start.
            find "$dir" -xdev ! -type l \( ! -user "$uid" -o ! -group "$gid" \) -exec chown "$uid:$gid" {} + 2>/dev/null \
                || echo "WARNING: could not chown $dir (read-only mount?)" >&2
        fi
    done
    exec su-exec "$uid:$gid" "$@"
fi

exec "$@"
