#!/usr/bin/env bash
# Run smoke against an isolated Docker registry on its bridge address.
set -Eeuo pipefail
run="$1"
name="registreasy-test-${run##*/}"
name="${name,,}"
image="$name"
export DOCKER_CONFIG="${DOCKER_CONFIG:-$run/tmp/docker}"
export PUSH_USERNAME=push PULL_USERNAME=pull
export PUSH_PASSWORD="push-$name" PULL_PASSWORD="pull-$name"
if [[ "${TEST_SMOKE_ANONYMOUS:-0}" == 1 ]]; then unset PULL_PASSWORD; fi

stage=build
cleanup() {
    local status="$1" failed_at="$2"
    if (( status != 0 )) && [[ "$stage" != smoke ]]; then
        echo "CHECK local smoke setup FAIL tests/support/local-smoke.sh:$failed_at: $stage failed (exit $status)"
        docker logs "$name" 2>&1 || true
    fi
    # The registry and its tmpfs are disposable, so cleanup can be immediate.
    docker container rm --force --volumes "$name" >/dev/null 2>&1 || true
    phase container_removed
    if [[ "$image" == "$name" ]]; then docker image rm "$image" >/dev/null 2>&1 || true; fi
}
trap 'cleanup "$?" "$LINENO"' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

phase() { printf '%s\t%s\n' "$EPOCHREALTIME" "$1" >>"$run/phases.tsv"; }
phase build_start
if [[ "${TEST_CACHE_IMAGE:-1}" == 1 ]]; then
    # Include dirty/new inputs and relative paths. Docker's own layer cache handles misses.
    digest="$(git ls-files -co --exclude-standard -z |
        "${TEST_PYTHON:-python3}" -c '
import hashlib, os, sys
digest = hashlib.sha256()
for entry in sorted(set(sys.stdin.buffer.read().split(b"\0")) - {b""}):
    if entry.startswith(b"tests/"):
        continue
    digest.update(entry + b"\0")
    if os.path.islink(entry):
        digest.update(b"link\0" + os.readlink(entry))
    elif os.path.isfile(entry):
        with open(entry, "rb") as source:
            digest.update(hashlib.file_digest(source, "sha256").digest())
print(digest.hexdigest())
')"
    image="registreasy-test-cache:$digest"
fi
if [[ "$image" != "$name" ]] && docker image inspect "$image" >/dev/null 2>&1; then
    phase build_cache_hit
    printf 'Reusing %s\n' "$image"
else
    docker build -t "$image" .
fi
phase build_end

stage=container_start
docker run -d --name "$name" --tmpfs /data --memory "${TEST_REGISTRY_MEMORY:-256m}" \
    -e PUSH_USERNAME -e PULL_USERNAME -e PUSH_PASSWORD -e PULL_PASSWORD -e DO_NOT_TRACK=1 "$image"
address="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$name")"
[[ -n "$address" ]]
endpoint="http://$address:5000"
export no_proxy="${no_proxy:+$no_proxy,}$address" NO_PROXY="${NO_PROXY:+$NO_PROXY,}$address"
phase container_started

stage=readiness
ready_timeout="${TEST_READY_TIMEOUT:-15}"
[[ "$ready_timeout" =~ ^[1-9][0-9]*$ ]]
deadline=$((SECONDS + ready_timeout))
poll() {
    local path="$1" expected="$2" actual
    while (( SECONDS < deadline )); do
        actual="$(curl -s --max-time 1 -o /dev/null -w '%{http_code}' "$endpoint$path")" || true
        if [[ "$actual" == "$expected" ]]; then return 0; fi
        sleep .1
    done
    printf '%s readiness expected %s, got %s\n' "$path" "$expected" "${actual:-no response}"
    return 1
}
if [[ "${TEST_PARALLEL_READINESS:-1}" == 1 ]]; then
    poll /healthz 200 & health_pid=$!
    poll /v2/ 401 & auth_pid=$!
    readiness_status=0
    wait "$health_pid" || readiness_status=$?
    wait "$auth_pid" || readiness_status=$?
    (( readiness_status == 0 ))
else
    poll /healthz 200
    poll /v2/ 401
fi
phase registry_ready

stage=smoke
phase smoke_start
status=0
bash tests/smoke.sh "$endpoint" || status=$?
phase smoke_end
exit "$status"
