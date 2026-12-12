#!/usr/bin/env bash
# Use an immutable image reference in release CI. A local image tag also works.
set -Eeuo pipefail
image="${1:?Supply the release candidate image reference}"
previous="ghcr.io/dellarb/registreasy:0.1.0-beta.3"
root="$(cd "$(dirname "$0")/.." && pwd)"
work="$(mktemp -d)"
export DOCKER_CONFIG="$work/docker-config"
mkdir -p "$DOCKER_CONFIG" "$work/source/data" "$work/restore/data"
source_project="registreasy-source-${work##*.}"
restore_project="registreasy-restore-${work##*.}"
source_compose=(docker compose -p "${source_project,,}" -f "$work/source/compose.yaml")
restore_compose=(docker compose -p "${restore_project,,}" -f "$work/restore/compose.yaml")
references=()

cleanup() {
    set +e
    for directory in source restore; do
        if [[ "$directory" == source ]]; then compose=("${source_compose[@]}"); else compose=("${restore_compose[@]}"); fi
        [[ -s "$work/$directory/compose.yaml" ]] || continue
        if [[ "$1" != 0 ]]; then "${compose[@]}" logs --tail 50 >&2; fi
        "${compose[@]}" down -v
        "${compose[@]}" run --rm -T --no-deps --entrypoint sh registreasy -c 'find /data -mindepth 1 -delete'
        "${compose[@]}" down -v
    done
    docker buildx rm "${source_project,,}" >/dev/null 2>&1 || true
    if (( ${#references[@]} )); then docker image rm "${references[@]}" >/dev/null 2>&1; fi
    rm -rf "$work"
}
trap 'cleanup "$?"' EXIT

# Run the README's Compose quick start from an otherwise empty directory.
export PUSH_PASSWORD="$(openssl rand -hex 24)" PULL_PASSWORD="$(openssl rand -hex 24)"
sed -n '/^```yaml$/,/^```$/p' "$root/README.md" | sed '1d; /^```$/,$d' |
    sed -e "s|^    image: .*|    image: $image|" \
        -e 's|"0.0.0.0:5000:5000"|"127.0.0.1::5000"|' \
        -e "s|replace-with-a-long-random-push-password|$PUSH_PASSWORD|" \
        -e "s|replace-with-a-long-random-pull-password|$PULL_PASSWORD|" > "$work/source/compose.yaml"
grep -q '"127.0.0.1::5000"' "$work/source/compose.yaml" || { echo "README quick start port line not found" >&2; exit 1; }
cp "$work/source/compose.yaml" "$work/restore/compose.yaml"
sed -i '/^    environment:/a\      GC_DRAIN_SECONDS: "4"\n      GC_TIMEOUT_SECONDS: "4"' "$work/source/compose.yaml"

login() {
    printf '%s\n' "$2" | docker login "$registry" -u "$1" --password-stdin
}

check_web_signin() {
    curl -fsS "$endpoint/" > "$work/page"
    grep -q 'id="signin-form"' "$work/page"
    curl -fsS -c "$work/cookies" -H "Origin: $endpoint" -H 'X-Registreasy-Action: signin' \
        -H 'Content-Type: application/json' -d "{\"username\":\"push\",\"password\":\"$PUSH_PASSWORD\"}" \
        "$endpoint/api/session" >/dev/null
    curl -fsS -b "$work/cookies" "$endpoint/api/inventory" >/dev/null
}

wait_healthy() {
    for _ in {1..45}; do
        if curl --max-time 2 -fsS "$endpoint/healthz" >/dev/null 2>&1; then return; fi
        sleep 1
    done
    return 1
}

# A semver image tag (v1.2.3, 1.2.3-beta.1) must be the version the image was built with.
version() {
    local tag reported expected
    tag="${1##*:}"
    reported="$(docker run --rm --entrypoint sh "$1" -c 'printf %s "$REGISTREASY_VERSION"')"
    if [[ "$1" == *@sha256:* ]]; then
        [[ "$reported" != dev && -n "$reported" ]] || { echo "image reports version '$reported'" >&2; return 1; }
        return
    fi
    expected="${tag#v}"
    [[ "$reported" == "$expected" ]] || { echo "image reports version '$reported', expected '$expected'" >&2; return 1; }
}

maintenance() {
    curl --max-time 5 -fsS "${push[@]}" "$@" "$endpoint/api/maintenance"
}

wait_gc() {
    local expected="$1"
    for _ in {1..35}; do
        if maintenance 2>/dev/null | python3 -c '
import json, sys
state = json.load(sys.stdin)
expected = sys.argv[1]
assert not state["active"] and state["last_run"]["outcome"] == expected
assert state["cleanup_pending"] == (expected != "completed")
' "$expected" 2>/dev/null; then return; fi
        sleep 1
    done
    maintenance >&2 || true
    return 1
}

run_gc() {
    local started
    started="$(maintenance -H 'Content-Type: application/json' -H 'X-Registreasy-Action: gc-run' -d '{}')"
    grep -q '"active":true' <<< "$started"
    wait_gc "${1:-completed}"
}

"${source_compose[@]}" up -d --pull never
endpoint="http://$("${source_compose[@]}" port registreasy 5000)"
registry="localhost:${endpoint##*:}"
wait_healthy
# The release image must report its own tag to the collector, not the "dev" build-arg default.
version "$image"
push=(-u "push:$PUSH_PASSWORD")
pull=(-u "pull:$PULL_PASSWORD")
check_web_signin
maintenance | python3 -c 'import json,sys; s=json.load(sys.stdin); assert not s["enabled"] and s["next_run"] is None'
run_gc
empty_run="$(maintenance | python3 -c 'import json,sys; print(json.load(sys.stdin)["last_run"]["started_at"])')"
SMOKE_ENDPOINT="$endpoint" bash "$root/tests/run-tests.sh" smoke
login push "$PUSH_PASSWORD"
for name in retain remove; do
    ref="$registry/test/$name:one"
    references+=("$ref")
    printf '%s\n' "$name" > "$work/image.txt"
    tar -C "$work" -cf - image.txt | docker import - "$ref"
    docker push "$ref"
done
docker logout "$registry"
docker image rm "$registry/test/retain:one"
login pull "$PULL_PASSWORD"
docker pull "$registry/test/retain:one"
curl -fsS "${pull[@]}" "$endpoint/api/registry-size" |
    python3 -c 'import json,sys; assert json.load(sys.stdin)["size_bytes"] > 0'
manifest() {
    curl -fsS "${push[@]}" -H 'Accept: application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json' "$endpoint/v2/test/$1/manifests/one"
}
retain="$(manifest retain)"
retain_digest="sha256:$(printf %s "$retain" | sha256sum | cut -d ' ' -f 1)"
remove="$(manifest remove)"
remove_digest="sha256:$(printf %s "$remove" | sha256sum | cut -d ' ' -f 1)"
retain_blob="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["layers"][0]["digest"])' <<< "$retain")"
remove_blob="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["layers"][0]["digest"])' <<< "$remove")"

# A retained OCI index protects its child. A second tag protects its shared digest.
alias_ref="$registry/test/remove:alias"
references+=("$alias_ref")
login push "$PUSH_PASSWORD"
docker tag "$registry/test/remove:one" "$alias_ref"
docker push "$alias_ref"
index="$(printf '%s' "$retain" | python3 -c '
import json, sys
manifest = sys.stdin.read()
media_type = json.loads(manifest)["mediaType"]
print(json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
    "manifests": [{"digest": sys.argv[1], "mediaType": media_type, "size": len(manifest),
                   "platform": {"os": "linux", "architecture": sys.argv[2]}}]}))
' "$retain_digest" "$(docker info --format '{{.Architecture}}' | sed 's/x86_64/amd64/; s/aarch64/arm64/')")"
put_index() {
    curl -fsS "${push[@]}" -X PUT -H 'Content-Type: application/vnd.oci.image.index.v1+json' \
        -d "$index" "$endpoint/v2/test/retain/manifests/$1"
}
index_digest="sha256:$(printf %s "$index" | sha256sum | cut -d ' ' -f 1)"
put_index "$index_digest"

delete() {
    curl -sS "${push[@]}" -w '%{http_code}' -o "$work/delete.json" -H 'Content-Type: application/json' \
        -H 'X-Registreasy-Action: delete' -d "$1" "$endpoint/api/delete"
}
[[ "$(delete '{"repo":"test/retain","tag":"one","preview":true}')" == 400 ]]
grep -q 'referenced by retained manifest' "$work/delete.json"
put_index multi
[[ "$(delete '{"repo":"test/remove","tag":"one","preview":true}')" == 400 ]]
grep -q 'also has tags' "$work/delete.json"
for path in "manifests/$remove_digest" "blobs/$remove_blob"; do
    [[ "$(curl -sS "${push[@]}" -X DELETE -w '%{http_code}' -o /dev/null "$endpoint/v2/test/remove/$path")" == 403 ]]
done

# Buildx pushes an index whose image and provenance manifests have no tags.
mkdir "$work/index"
printf 'FROM scratch\nCOPY payload /payload\n' > "$work/index/Dockerfile"
head -c 1048576 /dev/urandom > "$work/index/payload"
index_ref="$registry/test/index:one"
docker buildx create --name "${source_project,,}" --driver docker-container --driver-opt network=host
docker buildx build --builder "${source_project,,}" --provenance=true --push -t "$index_ref" "$work/index"
accept_index='Accept: application/vnd.oci.image.index.v1+json'
accept_manifest='Accept: application/vnd.oci.image.manifest.v1+json'
curl -fsS "${push[@]}" -H "$accept_index" "$endpoint/v2/test/index/manifests/one" > "$work/buildx-index.json"
mapfile -t index_children < <(python3 -c '
import json, sys
manifests = json.load(sys.stdin)["manifests"]
assert len(manifests) == 2
manifests.sort(key=lambda m: m["platform"]["os"] == "unknown")
for manifest in manifests:
    print(manifest["digest"])
' < "$work/buildx-index.json")
[[ "${#index_children[@]}" == 2 ]]
index_blob="$(curl -fsS "${push[@]}" -H "$accept_manifest" \
    "$endpoint/v2/test/index/manifests/${index_children[0]}" |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["layers"][0]["digest"])')"
curl -fsS "${push[@]}" -H "$accept_manifest" "$endpoint/v2/test/index/manifests/${index_children[1]}" > /dev/null
[[ "$(delete '{"repo":"test/index","tag":"one","preview":true}')" == 200 ]]
plan="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["plan_id"])' < "$work/delete.json")"
[[ "$(delete "{\"repo\":\"test/index\",\"tag\":\"one\",\"plan_id\":\"$plan\"}")" == 200 ]]
python3 -c 'import json,sys; assert json.load(sys.stdin)["outcome"] == "confirmed"' < "$work/delete.json"
index_blob_path="/data/docker/registry/v2/blobs/sha256/${index_blob:7:2}/${index_blob:7}/data"
"${source_compose[@]}" exec -T registreasy test -f "$index_blob_path"

[[ "$(delete '{"repo":"test/remove","preview":true}')" == 200 ]]
plan="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["plan_id"])' < "$work/delete.json")"
extra_ref="$registry/test/remove:extra"
references+=("$extra_ref")
docker tag "$alias_ref" "$extra_ref"
docker push "$extra_ref"
[[ "$(delete "{\"repo\":\"test/remove\",\"plan_id\":\"$plan\"}")" == 409 ]]
[[ "$(delete '{"repo":"test/remove","preview":true}')" == 200 ]]
plan="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["plan_id"])' < "$work/delete.json")"
registry_pid="$("${source_compose[@]}" exec -T registreasy pidof registry)"
[[ "$(delete "{\"repo\":\"test/remove\",\"plan_id\":\"$plan\"}")" == 200 ]]
python3 -c 'import json,sys; assert json.load(sys.stdin)["outcome"] == "confirmed"' < "$work/delete.json"
docker logout "$registry"
login pull "$PULL_PASSWORD"
docker pull "$registry/test/retain:multi"
references+=("$registry/test/retain:multi")
[[ "$("${source_compose[@]}" exec -T registreasy pidof registry)" == "$registry_pid" ]]
[[ "$(curl -sS "${push[@]}" -w '%{http_code}' -o /dev/null "$endpoint/v2/test/remove/manifests/one")" == 404 ]]

[[ "$(curl -sS "${pull[@]}" -w '%{http_code}' -o /dev/null "$endpoint/api/maintenance")" == 403 ]]
[[ "$(curl -sS "${push[@]}" -w '%{http_code}' -o /dev/null -d '{}' "$endpoint/api/maintenance")" == 403 ]]
maintenance | python3 -c '
import json, sys
s = json.load(sys.stdin)
assert s["cleanup_pending"] and not s["active"] and s["last_run"]["started_at"] == sys.argv[1]
' "$empty_run"
maintenance -H 'Content-Type: application/json' -H 'X-Registreasy-Action: gc-settings' -d '{"enabled":false,"time":"04:15"}' >/dev/null

# Leave an upload request mid-body so Nginx cannot finish draining normally.
upload="$(curl -fsS "${push[@]}" -X POST -D - -o /dev/null "$endpoint/v2/test/retain/blobs/uploads/" |
    tr -d '\r' | awk 'tolower($1) == "location:" {print $2}')"
python3 - "$endpoint" "$upload" <<'PYTHON'
import base64
import os
import socket
import sys
import time
import urllib.parse
import urllib.request

endpoint, upload = sys.argv[1:]
host = urllib.parse.urlsplit(endpoint)
location = urllib.parse.urlsplit(upload)
auth = base64.b64encode(("push:" + os.environ["PUSH_PASSWORD"]).encode()).decode()
with socket.create_connection((host.hostname, host.port), timeout=15) as connection:
    path = urllib.parse.urlunsplit(("", "", location.path, location.query, ""))
    connection.sendall((
        f"PATCH {path} HTTP/1.1\r\nHost: {host.netloc}\r\nAuthorization: Basic {auth}\r\n"
        "Content-Type: application/octet-stream\r\nContent-Length: 1024\r\n\r\nx"
    ).encode())
    time.sleep(1)
    request = urllib.request.Request(endpoint + "/api/maintenance", data=b"{}", headers={
        "Authorization": "Basic " + auth,
        "Content-Type": "application/json",
        "X-Registreasy-Action": "gc-run",
    })
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 202
    assert connection.recv(1) == b""
PYTHON
wait_gc drain_timeout
[[ "$("${source_compose[@]}" exec -T registreasy pidof registry)" == "$registry_pid" ]]
docker pull "$registry/test/retain:multi"

# Replace only the disposable container's collector command for fault injection.
"${source_compose[@]}" exec -T registreasy sh -c '
    mv /usr/local/bin/registry /usr/local/bin/registry-real
    cat > /usr/local/bin/registry
    chmod +x /usr/local/bin/registry
' <<'SH'
#!/bin/sh
if [ "$1" = garbage-collect ] && [ -f /tmp/gc-fault ]; then
    case "$(cat /tmp/gc-fault)" in
        fail) exit 1 ;;
        hang) exec sleep 300 ;;
    esac
fi
exec /usr/local/bin/registry-real "$@"
SH
"${source_compose[@]}" exec -T registreasy sh -c 'echo fail > /tmp/gc-fault'
run_gc failed
docker pull "$registry/test/retain:multi"
"${source_compose[@]}" exec -T registreasy sh -c 'echo hang > /tmp/gc-fault'
run_gc timed_out
"${source_compose[@]}" exec -T registreasy sh -c '! ps | grep -q "[s]leep 300"'
docker pull "$registry/test/retain:multi"
"${source_compose[@]}" exec -T registreasy rm /tmp/gc-fault
run_gc
blob_path="/data/docker/registry/v2/blobs/sha256/${remove_blob:7:2}/${remove_blob:7}/data"
"${source_compose[@]}" exec -T registreasy test ! -e "$blob_path"
"${source_compose[@]}" exec -T registreasy test ! -e "$index_blob_path"
for child in "${index_children[@]}"; do
    [[ "$(curl -sS "${push[@]}" -H "$accept_manifest" -w '%{http_code}' -o /dev/null "$endpoint/v2/test/index/manifests/$child")" == 404 ]]
done
curl -fsS "${push[@]}" "$endpoint/api/inventory" | python3 -c '
import json, sys
inventory = json.load(sys.stdin)
assert inventory["repository_count"] == 1 and inventory["tag_count"] == 2, inventory
assert [repo["name"] for repo in inventory["repositories"]] == ["test/retain"], inventory
'

start_restore() {
    "${restore_compose[@]}" up -d --pull never
    endpoint="http://$("${restore_compose[@]}" port registreasy 5000)"
    registry="localhost:${endpoint##*:}"
    wait_healthy
}

clear_restore() {
    "${restore_compose[@]}" down -v
    "${restore_compose[@]}" run --rm --no-deps -T --entrypoint sh registreasy -c 'find /data -mindepth 1 -delete'
}

secret_hash="$("${source_compose[@]}" exec -T registreasy sha256sum /data/.registry-http-secret)"
"${source_compose[@]}" stop
"${source_compose[@]}" run --rm --no-deps -T --entrypoint tar registreasy -C /data -cf - . > "$work/backup.tar"
"${restore_compose[@]}" run --rm --no-deps -T --entrypoint tar registreasy -C /data -xf - < "$work/backup.tar"
start_restore
login pull "$PULL_PASSWORD"
references+=("$registry/test/retain@$retain_digest" "$registry/test/retain:multi")
docker pull "$registry/test/retain@$retain_digest"
docker pull "$registry/test/retain:multi"
restored_blob="$(curl -fsS "${pull[@]}" "$endpoint/v2/test/retain/blobs/$retain_blob" | sha256sum | cut -d ' ' -f 1)"
[[ "sha256:$restored_blob" == "$retain_blob" ]]
[[ "$("${restore_compose[@]}" exec -T registreasy sha256sum /data/.registry-http-secret)" == "$secret_hash" ]]
[[ "$(curl -sS "${pull[@]}" -w '%{http_code}' -o /dev/null "$endpoint/v2/test/remove/manifests/one")" == 404 ]]
maintenance | python3 -c 'import json,sys; s=json.load(sys.stdin); assert not s["enabled"] and s["time"] == "04:15"'
# Use separate storage for the upgrade, rollback, and anonymous installations.
clear_restore
cp "$work/restore/compose.yaml" "$work/candidate.yaml"
docker pull "$previous"
sed "s|^    image: .*|    image: $previous|" "$work/candidate.yaml" > "$work/restore/compose.yaml"
start_restore
check_web_signin
login push "$PUSH_PASSWORD"
legacy="$registry/test/legacy:one"
references+=("$legacy")
printf 'upgrade fixture\n' > "$work/image.txt"
tar -C "$work" -cf - image.txt | docker import - "$legacy"
docker push "$legacy"
docker logout "$registry"
docker image rm "$legacy"
login pull "$PULL_PASSWORD"
docker pull "$legacy"
legacy_digest="$(docker image inspect --format '{{index .RepoDigests 0}}' "$legacy")"
legacy_digest="${legacy_digest##*@}"
"${restore_compose[@]}" stop
"${restore_compose[@]}" run --rm --no-deps -T --entrypoint tar registreasy -C /data -cf - . > "$work/pre-upgrade.tar"
cp "$work/candidate.yaml" "$work/restore/compose.yaml"
start_restore
login pull "$PULL_PASSWORD"
docker pull "$registry/test/legacy@$legacy_digest"
references+=("$registry/test/legacy@$legacy_digest")

clear_restore
sed "s|^    image: .*|    image: $previous|" "$work/candidate.yaml" > "$work/restore/compose.yaml"
"${restore_compose[@]}" run --rm --no-deps -T --entrypoint tar registreasy -C /data -xf - < "$work/pre-upgrade.tar"
start_restore
login pull "$PULL_PASSWORD"
docker pull "$registry/test/legacy@$legacy_digest"
references+=("$registry/test/legacy@$legacy_digest")

clear_restore
sed '/^      PULL_PASSWORD:/d' "$work/candidate.yaml" > "$work/restore/compose.yaml"
start_restore
login push "$PUSH_PASSWORD"
anonymous="$registry/test/anonymous:one"
references+=("$anonymous")
tar -C "$work" -cf - image.txt | docker import - "$anonymous"
docker push "$anonymous"
docker logout "$registry"
docker image rm "$anonymous"
docker pull "$anonymous"

echo "Passed the quick start, guarded deletes, GC recovery, cold restore, upgrade, rollback, and anonymous pull"
