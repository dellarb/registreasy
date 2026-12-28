#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

case "${PUSH_PASSWORD:-}" in
    "") echo "ERROR: PUSH_PASSWORD must be set and non-empty (use long random secrets)" >&2; exit 1 ;;
    change-me-*|your-long-*|replace-with-*)
        echo "ERROR: PUSH_PASSWORD is a published example password (use a long random secret)" >&2; exit 1 ;;
    *$'\n'*) echo "ERROR: passwords cannot contain newlines" >&2; exit 1 ;;
esac
PUSH_USERNAME="${PUSH_USERNAME:-push}"
PULL_USERNAME="${PULL_USERNAME:-pull}"
case "${REQUIRE_HTTPS:-0}" in
    1|true|yes) REQUIRE_HTTPS=1 ;;
    0|false|no|"") REQUIRE_HTTPS=0 ;;
    *) echo "ERROR: REQUIRE_HTTPS must be 0 or 1" >&2; exit 1 ;;
esac
GC_DRAIN_SECONDS="${GC_DRAIN_SECONDS:-30}"
GC_TIMEOUT_SECONDS="${GC_TIMEOUT_SECONDS:-900}"
for seconds in "$GC_DRAIN_SECONDS" "$GC_TIMEOUT_SECONDS"; do
    if [[ ! "$seconds" =~ ^[1-9][0-9]{0,4}$ ]]; then
        echo 'ERROR: GC_DRAIN_SECONDS and GC_TIMEOUT_SECONDS must be integers from 1 to 99999' >&2
        exit 1
    fi
done
if [[ -n "${PULL_PASSWORD:-}" ]]; then
    PULL_AUTH_REQUIRED=1
    case "$PULL_PASSWORD" in
        change-me-*|your-long-*|replace-with-*)
            echo "ERROR: PULL_PASSWORD is a published example password (use a long random secret)" >&2; exit 1 ;;
        *$'\n'*) echo "ERROR: passwords cannot contain newlines" >&2; exit 1 ;;
    esac
    if [[ "$PUSH_PASSWORD" == "$PULL_PASSWORD" ]]; then
        echo "ERROR: PUSH_PASSWORD and PULL_PASSWORD must differ" >&2
        exit 1
    fi
else
    PULL_AUTH_REQUIRED=0
fi

for username in "$PUSH_USERNAME" "$PULL_USERNAME"; do
    if [[ ! "$username" =~ ^[a-zA-Z0-9._-]+$ ]]; then
        echo "ERROR: usernames may contain only letters, digits, dot, hyphen and underscore" >&2
        exit 1
    fi
done
# Case-insensitive: nginx's map lowercases $remote_user before matching it.
if [[ -n "${PULL_PASSWORD:-}" && "${PUSH_USERNAME,,}" == "${PULL_USERNAME,,}" ]]; then
    echo "ERROR: PUSH_USERNAME and PULL_USERNAME must differ (ignoring case)" >&2
    exit 1
fi

mkdir -p /run/registreasy /data
chown root:nginx /run/registreasy
chmod 0750 /run/registreasy

# Use stdin to avoid leaking plaintext passwords through process arguments.
# push.htpasswd identifies the publisher; users.htpasswd (every account that
# may authenticate) guards Basic-auth writes. Without a pull password, it
# holds only the publisher.
printf '%s\n' "$PUSH_PASSWORD" | htpasswd -niB -C 10 "$PUSH_USERNAME" > /run/registreasy/push.htpasswd
: > /run/registreasy/users.htpasswd
if [[ -n "${PULL_PASSWORD:-}" ]]; then
    printf '%s\n' "$PULL_PASSWORD" | htpasswd -niB -C 10 "$PULL_USERNAME" >> /run/registreasy/users.htpasswd
fi
cat /run/registreasy/push.htpasswd >> /run/registreasy/users.htpasswd
chown root:nginx /run/registreasy/*.htpasswd
chmod 0640 /run/registreasy/*.htpasswd

# Usernames are validated above, so they are safe inside a quoted nginx string.
cat > /etc/nginx/registreasy-users.conf <<NGINX_USERS
map \$remote_user \$registreasy_role {
    default other;
    ""      anon;
    "$PUSH_USERNAME" push;
}
# REQUIRE_HTTPS=1 refuses plain HTTP even from private (LAN) addresses.
map \$server_port \$registreasy_require_https {
    default $REQUIRE_HTTPS;
}
# Without a pull password, image reads are public and the registry ping
# advertises Bearer authentication.
map \$server_port \$registreasy_pull_auth_required {
    default $PULL_AUTH_REQUIRED;
}
NGINX_USERS
chmod 0644 /etc/nginx/registreasy-users.conf

# HTTPS deployments must explicitly identify the only trusted TCP peer.
: > /etc/nginx/registreasy-real-ip.conf
: > /etc/nginx/registreasy-forwarders.conf
if [[ -n "${TRUSTED_PROXY:-}" ]]; then
    trusted_proxy="$(python3 -c '
import ipaddress, os
peer = ipaddress.ip_address(os.environ["TRUSTED_PROXY"])
if "%" in str(peer):
    raise SystemExit("TRUSTED_PROXY must be an IP address without a scope")
print(peer)
')"
    printf 'set_real_ip_from %s;\n' "$trusted_proxy" > /etc/nginx/registreasy-real-ip.conf
    printf '%s 1;\n' "$trusted_proxy" > /etc/nginx/registreasy-forwarders.conf
elif [[ "$REQUIRE_HTTPS" == 0 ]]; then
    # Preserve LAN/VPN forwarding compatibility on private deployments.
    for peer in 127.0.0.0/8 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 ::1/128 fc00::/7; do
        printf 'set_real_ip_from %s;\n' "$peer" >> /etc/nginx/registreasy-real-ip.conf
        printf '%s 1;\n' "$peer" >> /etc/nginx/registreasy-forwarders.conf
    done
fi

# The HTTP secret must remain stable across restarts for resumable uploads.
if [[ ! -s /data/.registry-http-secret ]]; then
    temp_secret="$(mktemp /data/.registry-http-secret.XXXXXX)"
    head -c 48 /dev/urandom | base64 | tr -d '\n' > "$temp_secret"
    chmod 0600 "$temp_secret"
    mv "$temp_secret" /data/.registry-http-secret
fi
export REGISTRY_HTTP_SECRET="$(cat /data/.registry-http-secret)"

# Child services need no plain-text password.
unset PUSH_PASSWORD PULL_PASSWORD

nginx -t
python3 /opt/registreasy/maintenance.py interrupted
registry serve /etc/distribution/config.yml &
registry_pid=$!
python3 /opt/registreasy/inventory.py &
inventory_pid=$!
nginx -g 'daemon off;' &
nginx_pid=$!

gc_log() {
    echo "registreasy-gc: $*" >&2
    # A host syslog socket is optional; container logs are always available.
    logger -t registreasy-gc -- "$*" 2>/dev/null || true
}

wait_for_exit() {
    local pid="$1" deadline=$((SECONDS + $2))
    while kill -0 "$pid" 2>/dev/null; do
        (( SECONDS < deadline )) || return 1
        sleep 0.1
    done
}

# The caller only resumes serving after the stopped process has been reaped.
stop_process() {
    local pid="$1"
    kill -TERM "$pid" 2>/dev/null || true
    if ! wait_for_exit "$pid" 5; then
        kill -KILL "$pid" 2>/dev/null || true
        wait_for_exit "$pid" 5 || return 1
    fi
    wait "$pid" || true
}

wait_for_gc_lock() {
    local deadline=$((SECONDS + GC_DRAIN_SECONDS))
    until flock -xn 9; do
        (( SECONDS < deadline )) || return 1
        sleep 0.1
    done
}

run_gc_step() {
    if (( SECONDS >= gc_deadline )); then
        outcome=timed_out
        return
    fi
    "$@" 9>&- &
    gc_pid=$!
    if ! wait_for_exit "$gc_pid" "$((gc_deadline - SECONDS))"; then
        stop_process "$gc_pid" || exit 1
        outcome=timed_out
    elif wait "$gc_pid"; then
        outcome=completed
    else
        outcome=failed
    fi
    unset gc_pid
}

cleanup() {
    trap - EXIT INT TERM
    if [[ -n "${gc_pid:-}" ]]; then
        stop_process "$gc_pid" || true
    fi
    kill "$registry_pid" "$nginx_pid" "$inventory_pid" 2>/dev/null || true
    for pid in "$registry_pid" "$nginx_pid" "$inventory_pid"; do
        if wait_for_exit "$pid" 2; then wait "$pid" || true; fi
    done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Check each process separately: kill with several PIDs succeeds if any is alive.
services_running() {
    local pid
    for pid in "$registry_pid" "$nginx_pid" "$inventory_pid"; do
        kill -0 "$pid" 2>/dev/null || return 1
    done
}

# Nginx owns the only public listener. Quit stops admission while requests drain.
while services_running; do
    if [[ -f /data/.registreasy-gc-job.json ]]; then
        gc_log 'maintenance requested; closing listener and draining requests'
        kill -QUIT "$nginx_pid" 2>/dev/null || true
        # Keep the live registry running if the drain cannot finish. Never kill
        # the Nginx master alone here: it still owns its draining workers.
        if ! wait_for_exit "$nginx_pid" "$GC_DRAIN_SECONDS"; then
            gc_log 'request drain timed out; skipping collection'
            kill -TERM "$nginx_pid" 2>/dev/null || true
            wait_for_exit "$nginx_pid" 5 || exit 1
            outcome=drain_timeout
        else
            outcome=lock_timeout
        fi
        wait "$nginx_pid" || exit 1
        exec 9>/run/registreasy/gc.lock
        if [[ "$outcome" != drain_timeout ]]; then
            # A disconnected client can leave its delete handler running.
            if wait_for_gc_lock; then
                gc_deadline=$((SECONDS + GC_TIMEOUT_SECONDS))
                # A queued delete runs first. A stale or failed one skips collection.
                run_gc_step python3 /opt/registreasy/inventory.py apply-delete
                if [[ "$outcome" == completed && -f /data/.registreasy-gc-index-children.json ]]; then
                    gc_log 'requests drained; checking untagged children of deleted indexes'
                    run_gc_step python3 /opt/registreasy/inventory.py prune-index-children
                fi
                # Reap the registry even after a timed-out DELETE before reopening traffic.
                gc_log 'requests drained; stopping registry'
                kill -TERM "$registry_pid" 2>/dev/null || exit 1
                wait_for_exit "$registry_pid" 5 || exit 1
                wait "$registry_pid" || true
                if [[ "$outcome" == completed ]]; then
                    gc_log 'registry stopped; starting garbage collection'
                    if mkdir -p /data/docker/registry/v2/{repositories,blobs}; then
                        run_gc_step registry garbage-collect /etc/distribution/config.yml
                    else
                        outcome=failed
                    fi
                fi
                registry serve /etc/distribution/config.yml 9>&- &
                registry_pid=$!
            fi
        fi
        if ! python3 /opt/registreasy/maintenance.py "$outcome"; then
            # Recover through the entrypoint so a persistence failure never loops GC.
            exit 1
        fi
        gc_log "garbage collection $outcome; reopening listener"
        nginx -g 'daemon off;' 9>&- &
        nginx_pid=$!
        exec 9>&-
    else
        sleep 1
    fi
done
echo 'ERROR: a service exited unexpectedly' >&2
exit 1
