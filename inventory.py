#!/usr/bin/env python3
"""Registry inventory, deletion and health service. Only listens on loopback."""
import datetime as dt
import hashlib
import hmac
import http.client
import json
import logging
import os
import pathlib
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from graphlib import TopologicalSorter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple

import maintenance
import telemetry

REGISTRY = "http://127.0.0.1:5001"
DATA = pathlib.Path("/data")
ASSETS = pathlib.Path(__file__).resolve().parent / "web"
PAGE_SIZE = 100
MAX_ITEMS = 2000
CACHE_SECONDS = 20
FETCH_WORKERS = 8
CACHE = {"at": 0, "data": None}
LOCK = threading.Lock()
SIZE_LOCK = threading.Lock()
MEASURED_SIZE = None
ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))


USERS_HTPASSWD = "/run/registreasy/users.htpasswd"
PUSH_HTPASSWD = "/run/registreasy/push.htpasswd"
BASIC_RE = re.compile(r"Basic ([A-Za-z0-9+/=]{1,512})")
REGISTRY_TOKEN_KEY = secrets.token_bytes(32)
REGISTRY_TOKEN_SECONDS = 3600
REGISTRY_WRITE_TOKEN_RE = re.compile(r"Bearer ([0-9]{1,12})\.([a-f0-9]{64})", re.IGNORECASE)


def sign_registry_expiry(expiry):
    return hmac.digest(REGISTRY_TOKEN_KEY, expiry.encode("ascii"), "sha256").hex()


def valid_registry_write_token(header):
    match = REGISTRY_WRITE_TOKEN_RE.fullmatch(header or "")
    if not match:
        return False
    expiry, signature = match.groups()
    return int(expiry) > time.time() and hmac.compare_digest(signature, sign_registry_expiry(expiry))


USER_RE = re.compile(r"[a-zA-Z0-9._-]{1,64}")


def parse_basic(header):
    """(user, password) from a Basic Authorization header, or None."""
    import base64
    match = BASIC_RE.fullmatch(header or "")
    if not match:
        return None
    try:
        user, password = base64.b64decode(match.group(1), validate=True).decode("utf-8").split(":", 1)
    except (ValueError, UnicodeDecodeError):
        return None
    return user, password


def verify_password(user, password, htpasswd):
    """True when user/password matches htpasswd (bcrypt via htpasswd -v).

    The password goes through stdin, never argv, so it stays out of the process list.
    """
    import subprocess
    if not isinstance(user, str) or not isinstance(password, str):
        return False
    if not USER_RE.fullmatch(user) or not password or len(password) > 1024 or "\n" in password:
        return False
    try:
        result = subprocess.run(
            ["htpasswd", "-v", "-i", htpasswd, user],
            input=password + "\n", capture_output=True, text=True, timeout=10,
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def role_for(user, password):
    """'push', 'pull' or None for a username/password pair.

    Anonymous pulls and token requests without credentials skip this check.
    Browsing the inventory always requires a real account.
    """
    if verify_password(user, password, PUSH_HTPASSWD):
        return "push"
    if verify_password(user, password, USERS_HTPASSWD):
        return "pull"
    return None


# --- Browser sessions -------------------------------------------------------
# Sessions live in memory: a restart signs everyone out, and since passwords
# only change on restart, a password change always ends every session.
# Only sha256(token) is stored, so a memory dump cannot be replayed as a cookie.

def env_int(name, default, low, high):
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        value = default
    return max(low, min(high, value))


SESSION_IDLE_SECONDS = env_int("SESSION_IDLE_SECONDS", 7 * 86400, 1, 7 * 86400)
SESSION_MAX_SECONDS = env_int("SESSION_MAX_SECONDS", 30 * 86400, 1, 30 * 86400)
SESSION_LIMIT = env_int("SESSION_LIMIT", 1000, 1, 100000)
SECURE_COOKIE = "__Host-registreasy_session"
PLAIN_COOKIE = "registreasy_session"
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")


def now():
    return time.time()


def digest_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


class SessionStore:
    def __init__(self, idle=SESSION_IDLE_SECONDS, maximum=SESSION_MAX_SECONDS, limit=SESSION_LIMIT):
        self.idle, self.maximum, self.limit = idle, maximum, limit
        self.items = {}
        self.lock = threading.Lock()

    def _expired(self, item, at):
        return at - item["last_seen"] >= self.idle or at - item["created"] >= self.maximum

    def _sweep(self, at):
        for key in [k for k, v in self.items.items() if self._expired(v, at)]:
            del self.items[key]

    def create(self, user, role):
        token = secrets.token_urlsafe(32)
        at = now()
        with self.lock:
            self._sweep(at)
            while len(self.items) >= self.limit:
                oldest = min(self.items, key=lambda k: self.items[k]["last_seen"])
                del self.items[oldest]
            self.items[digest_token(token)] = {"user": user, "role": role, "created": at, "last_seen": at}
        return token

    def get(self, token):
        """The session for token (refreshing its idle timer), or None."""
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            return None
        key = digest_token(token)
        at = now()
        with self.lock:
            item = self.items.get(key)
            if item is None:
                return None
            if self._expired(item, at):
                del self.items[key]
                return None
            item["last_seen"] = at
            return dict(item, idle_expires_at=min(at + self.idle, item["created"] + self.maximum),
                        expires_at=item["created"] + self.maximum)

    def delete(self, token):
        if isinstance(token, str) and TOKEN_RE.fullmatch(token):
            with self.lock:
                self.items.pop(digest_token(token), None)


# --- Password-guessing backoff ----------------------------------------------
# nginx rate limits per client; this additionally locks out a client address
# after repeated failures. A per-username lock applies only to public clients,
# so an internet attacker can never lock LAN users out of their own registry.

FAIL_WINDOW = 900
FAIL_LIMIT_CLIENT = 10
FAIL_LIMIT_USER = 30


class Throttle:
    def __init__(self, window=FAIL_WINDOW, per_client=FAIL_LIMIT_CLIENT, per_user=FAIL_LIMIT_USER):
        self.window, self.per_client, self.per_user = window, per_client, per_user
        self.failures = {}
        self.lock = threading.Lock()

    def _recent(self, key, at):
        stamps = [t for t in self.failures.get(key, ()) if at - t < self.window]
        if stamps:
            self.failures[key] = stamps
        else:
            self.failures.pop(key, None)
        return stamps

    def _keys(self, client, user, private):
        keys = [("client", client, self.per_client)]
        if not private and isinstance(user, str) and USER_RE.fullmatch(user):
            keys.append(("user", user.lower(), self.per_user))
        return keys

    def retry_after(self, client, user, private):
        """Seconds until another attempt is allowed (0 = allowed now)."""
        at = now()
        wait = 0
        with self.lock:
            for kind, value, limit in self._keys(client, user, private):
                stamps = self._recent((kind, value), at)
                if len(stamps) >= limit:
                    wait = max(wait, int(stamps[-limit] + self.window - at) + 1)
        return wait

    def fail(self, client, user, private):
        at = now()
        with self.lock:
            if len(self.failures) > 20000:
                for key in list(self.failures):
                    self._recent(key, at)
            for kind, value, limit in self._keys(client, user, private):
                stamps = self._recent((kind, value), at)
                stamps.append(at)
                self.failures[(kind, value)] = stamps[-limit:]


SESSIONS = SessionStore()
THROTTLE = Throttle()
SECRET_QUERY_RE = re.compile(r"(^|&)(password|passwd|pass|pw|token|auth|authorization|session|secret)=", re.I)


def same_host(origin, host):
    """True when an Origin header names this host (scheme ignored; ports compared)."""
    if not origin or not host:
        return False
    try:
        parsed = urllib.parse.urlsplit(origin)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        default = 443 if parsed.scheme == "https" else 80
        origin_host = parsed.hostname.lower(), parsed.port or default
        target = urllib.parse.urlsplit("//" + host)
        if not target.hostname:
            return False
        return origin_host == (target.hostname.lower(), target.port or default)
    except ValueError:  # malformed port or IPv6 address
        return False


def log_auth_failure(client, user):
    shown = user if isinstance(user, str) and USER_RE.fullmatch(user) else "<invalid>"
    print(f"registreasy: authentication failed client={client} user={shown}", file=sys.stderr, flush=True)


def stamp(seconds):
    if seconds is None:
        return None
    return dt.datetime.fromtimestamp(seconds, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def request(path, accept="application/json"):
    req = urllib.request.Request(REGISTRY + path, headers={"Accept": accept})
    with urllib.request.urlopen(req, timeout=5) as response:
        return json.load(response), response.headers


def call(method, path, accept="application/json"):
    req = urllib.request.Request(REGISTRY + path, method=method, headers={"Accept": accept})
    with urllib.request.urlopen(req, timeout=10) as response:
        return response.status, response.headers


REPO_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
REPO_RE = re.compile(rf"{REPO_COMPONENT}(?:/{REPO_COMPONENT})*")
# Registry paths may also have a leading underscore component (test/test__app).
REPO_DIR_RE = re.compile(rf"_?(?:{REPO_COMPONENT}/)*{REPO_COMPONENT}")
TAG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
DIGEST_RE = re.compile(r"sha256:[a-f0-9]{64}")
PLAN_RE = re.compile(r"[a-f0-9]{64}")


class LimitExceeded(ValueError):
    """The registry holds more than MAX_ITEMS repositories or tags."""


class Conflict(ValueError):
    """The registry changed between a delete preview and its confirmation."""


def paged(path, key):
    results = []
    last = None
    while True:
        query = urllib.parse.urlencode({"n": PAGE_SIZE, **({"last": last} if last else {})})
        payload, headers = request(path + ("&" if "?" in path else "?") + query)
        items = payload.get(key) or []
        if not isinstance(items, list):
            raise ValueError("Malformed registry listing")
        results.extend(items)
        if len(results) > MAX_ITEMS:
            raise LimitExceeded("Registry exceeds inventory limit")
        if not items or not headers.get("Link"):
            return results
        if items[-1] == last:
            raise ValueError("Registry pagination made no progress")
        last = items[-1]


def valid_repo(repo, pattern=REPO_RE):
    return isinstance(repo, str) and len(repo) <= 255 and pattern.fullmatch(repo) is not None


def tag_updated(repo, tag):
    # Registry v2 filesystem tag-link mtime, NOT an authoritative push audit log.
    if not valid_repo(repo, REPO_DIR_RE):
        return None
    if not TAG_RE.fullmatch(tag):
        return None
    link = DATA / "docker/registry/v2/repositories" / repo / "_manifests/tags" / tag / "current/link"
    try:
        return stamp(link.stat().st_mtime) if link.is_file() and not link.is_symlink() else None
    except OSError:
        return None


def tag_metadata(repo, tag):
    encoded = urllib.parse.quote(repo, safe="/")
    manifest, headers = request(f"/v2/{encoded}/manifests/{urllib.parse.quote(tag, safe='')}", ACCEPT)
    digest = headers.get("Docker-Content-Digest")
    media_type = manifest.get("mediaType")
    platform = None
    platforms = []
    is_index = "manifests" in manifest
    if is_index:
        choices = manifest.get("manifests") or []
        for item in choices:
            p = item.get("platform") or {}
            if p.get("os") and p.get("architecture") and p["os"] != "unknown" and p["architecture"] != "unknown":
                label = "/".join(str(p[key]) for key in ("os", "architecture", "variant") if p.get(key))
                if label not in platforms:
                    platforms.append(label)
        choice = next((v for v in choices if v.get("platform", {}).get("os") == "linux" and v.get("platform", {}).get("architecture") == "amd64"), None)
        choice = choice or next((v for v in choices if v.get("platform", {}).get("os") == "linux"), None)
        choice = choice or (choices[0] if choices else None)
        if choice:
            platform = choice.get("platform") or {}
            platform = "/".join(str(platform[key]) for key in ("os", "architecture", "variant") if platform.get(key)) or None
            manifest, _ = request(f"/v2/{encoded}/manifests/{urllib.parse.quote(choice['digest'], safe=':')}", ACCEPT)
    created = (manifest.get("annotations") or {}).get("org.opencontainers.image.created")
    config = manifest.get("config")
    if isinstance(config, dict) and isinstance(config.get("digest"), str):
        try:
            config_data, _ = request(f"/v2/{encoded}/blobs/{urllib.parse.quote(config['digest'], safe=':')}")
            created = config_data.get("created") or created
            if not is_index and config_data.get("os") and config_data.get("architecture"):
                platform = "/".join(str(config_data[key]) for key in ("os", "architecture", "variant") if config_data.get(key))
                platforms = [platform]
        except (OSError, ValueError):
            pass
    layers = manifest.get("layers")
    descriptors = [config, *layers] if isinstance(layers, list) else []
    size = sum(d["size"] for d in descriptors) if descriptors and all(
        isinstance(d, dict) and type(d.get("size")) is int and d["size"] >= 0 for d in descriptors
    ) else None
    return {"digest": digest, "media_type": media_type, "built_at": created, "size_bytes": size, "platform": platform, "platforms": platforms}


def tag_entry(repo, tag):
    metadata = {"digest": None, "media_type": None, "built_at": None, "size_bytes": None, "platform": None, "platforms": []}
    try:
        metadata = tag_metadata(repo, tag)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # Concurrent tag updates or unusual manifests may break one tag; keep the rest.
        pass
    return {"tag": tag, "tag_updated_at": tag_updated(repo, tag), **metadata}


def registry_size():
    root = DATA / "docker/registry/v2"
    try:
        if not root.exists():
            return 0
        def fail(error):
            raise error
        return sum((pathlib.Path(directory) / name).stat().st_size
                   for directory, _, files in os.walk(root, onerror=fail) for name in files)
    except OSError:
        return None


def inventory():
    listing = []
    tag_count = 0
    for repo in paged("/v2/_catalog", "repositories"):
        error = None
        try:
            tags = paged("/v2/" + urllib.parse.quote(repo, safe="/") + "/tags/list", "tags")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                tags, error = [], "tags_unavailable"
            else:
                tags = []
        except LimitExceeded:
            raise
        except (OSError, ValueError):
            tags, error = [], "tags_unavailable"
        if error:
            telemetry.count("tags_unavailable")
        elif not tags:
            continue
        tag_count += len(tags)
        if tag_count > MAX_ITEMS:
            raise LimitExceeded("Registry exceeds inventory limit")
        listing.append((repo, tags, error))

    entries = []
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        pending = [(repo, error, [pool.submit(tag_entry, repo, t) for t in tags]) for repo, tags, error in listing]
        for repo, error, futures in pending:
            tags = [future.result() for future in futures]
            tags.sort(key=lambda x: (x["tag_updated_at"] or "", x["tag"]), reverse=True)
            entry = {"name": repo, "tags": tags, "updated_at": tags[0]["tag_updated_at"] if tags else None}
            if error:
                entry["error"] = error
            entries.append(entry)
    entries.sort(key=lambda x: (x["updated_at"] or "", x["name"]), reverse=True)
    return {
        "generated_at": stamp(time.time()),
        "repository_count": len(entries),
        "tag_count": tag_count,
        "repositories": entries,
        "date_note": "Tag updated date is filesystem link mtime (approximate); image built date comes from image metadata. Neither is a push audit history.",
    }


def cached_inventory():
    with LOCK:
        now = time.monotonic()
        if CACHE["data"] is not None and now - CACHE["at"] < CACHE_SECONDS:
            return CACHE["data"]
        value = inventory()
        # A queued delete runs in another process, which cannot invalidate this cache.
        if not maintenance.active():
            CACHE.update(at=time.monotonic(), data=value)
        return value


def invalidate_cache():
    with LOCK:
        CACHE.update(at=0, data=None)


def tag_digests(repo, tags):
    encoded = urllib.parse.quote(repo, safe="/")
    digests = {}
    for tag in tags:
        _, headers = call("HEAD", f"/v2/{encoded}/manifests/{urllib.parse.quote(tag, safe='')}", ACCEPT)
        digest = headers.get("Docker-Content-Digest") or ""
        if not DIGEST_RE.fullmatch(digest):
            raise ValueError(f"could not resolve digest for {repo}:{tag}")
        digests[tag] = digest
    return digests


class ManifestLinks(NamedTuple):
    children: set[str]
    references: set[str]


def manifest_dependencies(encoded, digest):
    manifest, _ = request(f"/v2/{encoded}/manifests/{digest}", ACCEPT)
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 2:
        raise ValueError("Could not inspect a repository manifest")
    # Go clients write an empty list or absent subject as null.
    descriptors = manifest.get("manifests")
    if descriptors is None:
        descriptors = []
    if not isinstance(descriptors, list):
        raise ValueError("Could not inspect manifest dependencies")
    subject = [manifest["subject"]] if manifest.get("subject") is not None else []
    for descriptor in descriptors + subject:
        if not isinstance(descriptor, dict) or not DIGEST_RE.fullmatch(str(descriptor.get("digest", ""))):
            raise ValueError("Could not inspect a manifest dependency")
    children = {descriptor["digest"] for descriptor in descriptors}
    return ManifestLinks(children, children | {descriptor["digest"] for descriptor in subject})


def manifest_graph(repo, encoded):
    revisions = DATA / "docker/registry/v2/repositories" / repo / "_manifests/revisions/sha256"
    try:
        paths = list(revisions.iterdir())
    except FileNotFoundError:
        paths = []
    digests = []
    for revision in paths:
        digest = "sha256:" + revision.name
        if DIGEST_RE.fullmatch(digest) and (revision / "link").is_file():
            digests.append(digest)
            if len(digests) > MAX_ITEMS:
                raise LimitExceeded("Repository exceeds the manifest inspection limit")
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        dependencies = pool.map(lambda digest: manifest_dependencies(encoded, digest), digests)
        return dict(zip(digests, dependencies))


def reachable(graph, roots, *, children_only=False, stop=()):
    seen = set(stop)
    pending = list(roots)
    while pending:
        digest = pending.pop()
        if digest in graph and digest not in seen:
            seen.add(digest)
            links = graph[digest]
            pending.extend((links.children if children_only else links.references) - seen)
    return seen.difference(stop)


def delete_order(graph, selected):
    # Delete referring manifests before their dependencies.
    order = TopologicalSorter({digest: () for digest in sorted(selected)})
    for digest in sorted(graph):
        for target in sorted(graph[digest].references & selected):
            if digest not in selected:
                raise ValueError(f"Manifest {target} is referenced by retained manifest {digest}")
            order.add(target, digest)
    return list(order.static_order())


def repository_tags(encoded):
    try:
        return paged(f"/v2/{encoded}/tags/list", "tags")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        return []


def prune_index_children():
    # The supervisor has drained public traffic and holds the maintenance lock.
    queue = maintenance.read(maintenance.INDEX_CHILDREN, {})
    for repo, digests in queue.items():
        encoded = urllib.parse.quote(repo, safe="/")
        graph = manifest_graph(repo, encoded)
        candidates = graph.keys() & set(digests)
        if not candidates:
            continue
        tagged = set(tag_digests(repo, repository_tags(encoded)).values())
        retained = reachable(graph, (graph.keys() - candidates) | tagged)
        for digest in delete_order(graph, candidates - retained):
            if remove_manifest(encoded, digest) != "deleted":
                raise RuntimeError(f"Could not remove untagged index child {repo}@{digest}")


def delete_images(body):
    """Preview or delete a subset of tagged manifests in a single repository.

    The subset is the repository (no tag/tags), one tag, or an explicit list
    of tags (bulk selection; each listed digest must be selected whole).
    """
    repo = body.get("repo")
    tag = body.get("tag")
    tags = body.get("tags")
    preview = body.get("preview") is True
    expected_plan = None if preview else body.get("plan_id")
    if not preview and (not isinstance(expected_plan, str) or not PLAN_RE.fullmatch(expected_plan)):
        raise ValueError("confirmation requires a valid plan_id")
    if not valid_repo(repo):
        raise ValueError("invalid repository name")
    if tag is not None and tags is not None:
        raise ValueError("specify either tag or tags, not both")
    if tag is not None and (not isinstance(tag, str) or not TAG_RE.fullmatch(tag)):
        raise ValueError("invalid tag")
    if tags is not None:
        if (not isinstance(tags, list) or not tags or len(tags) > MAX_ITEMS
                or any(not isinstance(t, str) or not TAG_RE.fullmatch(t) for t in tags)):
            raise ValueError("invalid tags")
        tags = sorted(set(tags))

    with maintenance.locked():
        if maintenance.active():
            raise maintenance.Busy("Garbage collection is in progress")
        if not preview and body.get("collect") is True:
            return queue_delete(repo, tag, tags, expected_plan)
        return delete_tagged_manifests(repo, tag, tags, preview, expected_plan)


def queue_delete(repo, tag, tags, expected_plan):
    """Leave a confirmed delete for the supervisor to run once requests have drained."""
    plan = delete_tagged_manifests(repo, tag, tags, True, expected_plan)
    job = maintenance.queue("manual", maintenance.utc_now(), {
        "repo": repo, "tag": tag, "tags": tags, "plan_id": expected_plan, "status": "queued"})
    invalidate_cache()
    return {**plan, "preview": False, "queued": True, "started_at": job["started_at"]}


def apply_queued_delete():
    """Run the current job's delete, if it has one. False means do not collect."""
    # The supervisor has drained public traffic and holds the maintenance lock.
    job = maintenance.read(maintenance.JOB, {})
    delete = job.get("delete")
    if delete is None:
        return True
    if delete["status"] != "queued":
        return False  # never run a delete twice
    selection = delete["repo"], delete["tag"], delete["tags"]
    try:
        delete_tagged_manifests(*selection, True, delete["plan_id"])
    except Exception as exc:  # nothing has been changed yet
        delete.update(status="not_deleted", message=str(exc)[:150])
        maintenance.save(maintenance.JOB, job)
        return False
    # Saved first, so an interrupted run is reported as uncertain.
    delete["status"] = "started"
    maintenance.save(maintenance.JOB, job)
    result = delete_tagged_manifests(*selection, False, delete["plan_id"])
    delete.update(status=result["outcome"], outcomes=result["outcomes"])
    maintenance.save(maintenance.JOB, job)
    return result["deleted"]


def delete_tagged_manifests(repo, tag, tags, preview, expected_plan):
    encoded = urllib.parse.quote(repo, safe="/")
    repo_tags = repository_tags(encoded)
    requested = tags if tags is not None else ([tag] if tag is not None else None)
    if not repo_tags or (requested is not None and any(t not in repo_tags for t in requested)):
        if expected_plan is not None:
            raise Conflict("registry changed since the preview; review the new plan and try again")
        raise ValueError("tag not found" if requested is not None else "repository not found or has no tags to delete")
    digests = tag_digests(repo, repo_tags)
    # Bind a subset plan to the exact selection; keep the existing hash inputs
    # for the single-tag and whole-repository plans.
    plan_scope = tags if tags is not None else tag
    plan_id = hashlib.sha256(json.dumps([repo, plan_scope, digests], sort_keys=True).encode()).hexdigest()
    if expected_plan is not None and expected_plan != plan_id:
        raise Conflict("registry changed since the preview; review the new plan and try again")
    if tags is not None:
        removed_tags = list(tags)
        selected_digests = {digests[t] for t in removed_tags}
        aliases = sorted(t for t, digest in digests.items() if t not in removed_tags and digest in selected_digests)
        if aliases:
            raise ValueError("This manifest also has tags: " + ", ".join(aliases))
    elif tag is None:
        removed_tags = sorted(digests)
    else:
        aliases = sorted(t for t, digest in digests.items() if t != tag and digest == digests[tag])
        if aliases:
            raise ValueError("This manifest also has tags: " + ", ".join(aliases))
        removed_tags = [tag]
    graph = manifest_graph(repo, encoded)
    selected = {digests[t] for t in removed_tags}
    if not selected <= graph.keys():
        raise Conflict("registry changed since the preview; review the new plan and try again")
    remove_digests = delete_order(graph, selected)
    result = {
        "repository": repo,
        "scope": "selected" if tags is not None else ("repository" if tag is None else "tag"),
        "tag": tag,
        "tags": removed_tags,
        "digests": remove_digests,
        "plan_id": plan_id,
        "preview": preview,
        "deleted": False,
    }
    if preview:
        return result

    # Record potential cleanup before any mutation, including requests whose
    # responses are lost. This marker never stops the registry by itself.
    pending = DATA / maintenance.PENDING
    was_pending = pending.exists()
    pending.touch()
    children = reachable(graph, selected, children_only=True, stop=set(digests.values()) - selected) - selected
    if children:
        queue = maintenance.read(maintenance.INDEX_CHILDREN, {})
        maintenance.save(maintenance.INDEX_CHILDREN, {**queue, repo: sorted(children | set(queue.get(repo, [])))})
    outcomes = []
    for digest in remove_digests:
        if outcomes and outcomes[-1]["status"] != "deleted":
            outcome = "unattempted"
        else:
            outcome = remove_manifest(encoded, digest)
        outcomes.append({"digest": digest, "status": outcome})
    invalidate_cache()
    statuses = {entry["status"] for entry in outcomes}
    if not was_pending and statuses <= {"refused", "unattempted"}:
        pending.unlink(missing_ok=True)
    result["outcomes"] = outcomes
    result["deleted"] = statuses == {"deleted"}
    if result["deleted"]:
        result["outcome"] = "confirmed"
    elif "deleted" in statuses:
        result["outcome"] = "partial"
    else:
        result["outcome"] = "unknown" if "unknown" in statuses else "refused"
    return result


def remove_manifest(encoded, digest):
    try:
        status, _ = call("DELETE", f"/v2/{encoded}/manifests/{digest}")
    except urllib.error.HTTPError as exc:
        status = exc.code
    except (OSError, http.client.HTTPException):
        return "unknown"
    if status in (200, 202):
        return "deleted"
    if status in (400, 401, 403, 404, 405, 409, 415, 429):
        return "refused"
    return "unknown"


def telemetry_gauges():
    """Installation-wide gauges for telemetry. Cheap: reads caches and one statvfs, never walks storage."""
    gauges = {}
    cached = CACHE["data"]
    if cached:
        gauges["repositories_total"] = cached["repository_count"]
        gauges["tags_total"] = cached["tag_count"]
    if MEASURED_SIZE is not None:
        gauges["registry_size_mib"] = MEASURED_SIZE // (1 << 20)
    try:
        gauges["pull_auth_required"] = len(pathlib.Path(USERS_HTPASSWD).read_text().split()) > 1
    except OSError:
        pass
    try:
        state = maintenance.read(maintenance.STATE, {})
        gauges["gc_schedule_enabled"] = bool(state.get("settings", maintenance.DEFAULTS)["enabled"])
        if state.get("last_run"):
            gauges["gc_last_run_succeeded"] = state["last_run"].get("outcome") == "completed"
        stats = os.statvfs(DATA)
        gauges["storage_writable"] = os.access(DATA, os.W_OK)
        if stats.f_blocks:
            gauges["storage_free_percent"] = round(100 * stats.f_bavail / stats.f_blocks)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return gauges


telemetry.GAUGES = telemetry_gauges


def health():
    upstream = False
    writable = False
    free = None
    try:
        value, _ = request("/v2/")
        upstream = isinstance(value, dict)
    except (OSError, ValueError):
        pass
    try:
        stats = os.statvfs(DATA)
        free = stats.f_bavail * stats.f_frsize
        probe = DATA / f".health-probe-{os.getpid()}-{threading.get_ident()}"
        try:
            probe.write_text("ok")
            writable = True
        finally:
            # A full disk can create the file but fail the write.
            probe.unlink(missing_ok=True)
    except OSError:
        telemetry.count("storage_unwritable")
    return {
        "status": "ok" if upstream and writable else "degraded",
        "registry": "ok" if upstream else "unavailable",
        "storage": {"writable": writable, "free_bytes": free},
        "checked_at": stamp(time.time()),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "Registreasy/1.0"
    sys_version = ""

    # --- request context (set by nginx; the app only listens on loopback) ---
    # nginx overwrites these headers on every proxied request, so clients cannot
    # inject them. They carry the real client address and transport scheme.

    def scheme(self):
        return "https" if self.headers.get("X-Registreasy-Scheme") == "https" else "http"

    def client(self):
        return (self.headers.get("X-Registreasy-Client") or self.client_address[0])[:64]

    def client_private(self):
        return self.headers.get("X-Registreasy-Private") == "1"

    def cookie_name(self):
        return SECURE_COOKIE if self.scheme() == "https" else PLAIN_COOKIE

    def cookie_token(self):
        # Browsers share cookies across ports, so other apps on this host can add
        # values that make SimpleCookie discard the whole header.
        token = None
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == self.cookie_name():
                token = value
        return token

    def cookie_header(self, token, clear=False, max_age=None):
        # A persistent cookie so a browser restart keeps the signed-in session;
        # its lifetime never exceeds the server-side absolute limit.
        parts = [f"{self.cookie_name()}={'' if clear else token}", "Path=/", "HttpOnly", "SameSite=Strict"]
        if self.scheme() == "https":
            parts.append("Secure")
        if clear:
            parts.append("Max-Age=0")
        elif max_age is not None:
            parts.append(f"Max-Age={max_age}")
        return "; ".join(parts)

    # --- responses ---

    def respond(self, status, mime, payload, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        if self.scheme() == "https":
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def as_json(self, status, value, extra=()):
        self.respond(status, "application/json; charset=utf-8", json.dumps(value, separators=(",", ":")).encode(), extra)

    def log_message(self, fmt, *args):
        # Nginx handles access logging without the query string.
        pass

    # --- authentication ---

    def check_password(self, user, password):
        """role, or None; applies failure backoff. Returns ('locked', seconds) when throttled."""
        client, private = self.client(), self.client_private()
        wait = THROTTLE.retry_after(client, user, private)
        if wait:
            return ("locked", wait)
        role = role_for(user, password)
        if role is None:
            THROTTLE.fail(client, user, private)
            log_auth_failure(client, user)
        return role

    def authenticate(self):
        """(principal, error_response). principal = {user, role, via}."""
        token = self.cookie_token()
        if token:
            item = SESSIONS.get(token)
            if item:
                return {"user": item["user"], "role": item["role"], "via": "session", "session": item}, None
        header = self.headers.get("Authorization")
        if header:
            pair = parse_basic(header)
            role = self.check_password(*pair) if pair else None
            if isinstance(role, tuple):
                return None, (429, {"error": "too_many_failures", "message": "too many failed sign-ins; try again later"},
                              [("Retry-After", str(role[1]))])
            if role:
                return {"user": pair[0], "role": role, "via": "basic"}, None
        return None, (401, {"error": "unauthorized"}, [])

    def require_action(self, action, need_origin):
        """CSRF guard for state-changing requests. Returns an error tuple or None.

        A custom header cannot be sent cross-site without a CORS preflight, which
        is never granted. Browser requests must also come from this host's Origin.
        """
        if self.headers.get("X-Registreasy-Action") != action:
            return 403, {"error": "missing_action_header", "message": f"send X-Registreasy-Action: {action}"}
        origin = self.headers.get("Origin")
        if origin is None and not need_origin:
            return None
        if not same_host(origin, self.headers.get("Host")):
            return 403, {"error": "bad_origin", "message": "request origin does not match this host"}
        return None

    def read_json(self, limit=4096):
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise ValueError("Content-Type must be application/json")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not 0 < length <= limit:
            raise ValueError(f"body must be 1-{limit} bytes of JSON")
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        return body

    def secret_in_query(self):
        query = urllib.parse.urlsplit(self.path).query
        if query and SECRET_QUERY_RE.search(query):
            self.as_json(400, {"error": "secret_in_url", "message": "credentials are never accepted in the URL; use the Authorization header or the sign-in form"})
            return True
        return False

    def session_view(self, principal):
        item = principal.get("session")
        return {
            "username": principal["user"],
            "role": principal["role"],
            "can_delete": principal["role"] == "push",
            "idle_expires_at": stamp(item["idle_expires_at"]) if item else None,
            "expires_at": stamp(item["expires_at"]) if item else None,
        }

    # --- routes ---

    def sign_in(self):
        error = self.require_action("signin", need_origin=True)
        if error:
            self.as_json(*error)
            return
        try:
            body = self.read_json()
        except ValueError as exc:
            self.as_json(400, {"error": "bad_request", "message": str(exc)[:150]})
            return
        user, password = body.get("username"), body.get("password")
        role = self.check_password(user, password) if isinstance(user, str) and isinstance(password, str) else None
        if isinstance(role, tuple):
            telemetry.count("sign_in_throttled")
            self.as_json(429, {"error": "too_many_failures", "message": "too many failed sign-ins; try again later"},
                         [("Retry-After", str(role[1]))])
            return
        if role is None:
            self.as_json(401, {"error": "unauthorized", "message": "username or password not accepted"})
            return
        # Always a fresh token (no session fixation); an old cookie is replaced.
        SESSIONS.delete(self.cookie_token())
        token = SESSIONS.create(user, role)
        item = SESSIONS.get(token)
        principal = {"user": user, "role": role, "session": item}
        telemetry.count("sign_ins_total")
        max_age = max(1, int(item["expires_at"] - now()))
        self.as_json(200, self.session_view(principal), [("Set-Cookie", self.cookie_header(token, max_age=max_age))])

    def sign_out(self):
        error = self.require_action("signout", need_origin=True)
        if error:
            self.as_json(*error)
            return
        SESSIONS.delete(self.cookie_token())
        self.as_json(200, {"signed_out": True}, [("Set-Cookie", self.cookie_header("", clear=True))])

    def do_DELETE(self):
        if self.secret_in_query():
            return
        if urllib.parse.urlsplit(self.path).path == "/api/session":
            self.sign_out()
        else:
            self.as_json(404, {"error": "not_found"})

    def telemetry_post(self, path):
        """Feedback is open to either account; telemetry consent is push-only."""
        principal, error = self.authenticate()
        if error:
            self.as_json(*error)
            return
        action = "telemetry-consent" if path == "/api/telemetry" else "feedback"
        if action == "telemetry-consent" and principal["role"] != "push":
            self.as_json(403, {"error": "forbidden", "message": "only the publisher account can change telemetry consent"})
            return
        error = self.require_action(action, need_origin=principal["via"] == "session")
        if error:
            self.as_json(*error)
            return
        try:
            body = self.read_json(8192 if action == "feedback" else 4096)
            if action == "feedback":
                telemetry.send_feedback(body, principal["user"])
                self.as_json(200, {"sent": True})
            else:
                self.as_json(200, telemetry.set_consent(body))
        except ValueError as exc:
            self.as_json(400, {"error": "bad_request", "message": str(exc)[:150]})
        except telemetry.FeedbackError as exc:
            self.as_json(exc.status, {"error": "feedback_failed", "message": exc.message})
        except OSError:
            self.as_json(503, {"error": "telemetry_unavailable", "message": "Could not save the choice."})

    def do_POST(self):
        if self.secret_in_query():
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/session":
            self.sign_in()
            return
        if path in ("/api/telemetry", "/api/feedback"):
            self.telemetry_post(path)
            return
        if path not in ("/api/delete", "/api/maintenance"):
            self.as_json(404, {"error": "not_found"})
            return
        principal, error = self.authenticate()
        if error:
            self.as_json(*error)
            return
        if principal["role"] != "push":
            self.as_json(403, {"error": "forbidden", "message": "only the publisher account can delete"})
            return
        # Cookie sessions must prove same-origin; Basic-auth scripts need only the header.
        action = "delete" if path == "/api/delete" else self.headers.get("X-Registreasy-Action")
        if path == "/api/maintenance" and action not in ("gc-settings", "gc-run"):
            self.as_json(403, {"error": "missing_action_header", "message": "send gc-settings or gc-run"})
            return
        error = self.require_action(action, need_origin=principal["via"] == "session")
        if error:
            self.as_json(*error)
            return
        try:
            # A bulk selection can list up to MAX_ITEMS tags; other actions stay small.
            body = self.read_json(512 * 1024 if action == "delete" else 4096)
        except ValueError as exc:
            self.as_json(400, {"error": "bad_request", "message": str(exc)[:150]})
            return
        try:
            if action == "delete":
                result = delete_images(body)
                telemetry.count("delete_previews_total" if result["preview"] else "delete_requests_total")
                if result.get("outcome") in ("confirmed", "partial"):
                    telemetry.count("tags_deleted_total", len(result["tags"]))
                self.as_json(202 if result.get("queued") else 200, result)
            else:
                self.as_json(202 if action == "gc-run" else 200, maintenance.change(action, body))
        except maintenance.Busy as exc:
            self.as_json(409, {"error": "maintenance_in_progress", "message": str(exc)})
        except Conflict as exc:
            telemetry.count("delete_conflict")
            self.as_json(409, {"error": "changed_since_preview", "message": str(exc)[:150]})
        except ValueError as exc:
            if action == "delete":
                telemetry.count("delete_refused")
            self.as_json(400, {"error": "delete_refused" if action == "delete" else "bad_request", "message": str(exc)[:350]})
        except (OSError, http.client.HTTPException) as exc:
            telemetry.count("registry_unavailable")
            self.as_json(503, {"error": "registry_unavailable", "message": str(exc)[:150]})

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/api/") and self.secret_in_query():
            return
        if path == "/registry/token":
            header = self.headers.get("Authorization")
            if header is None:
                self.as_json(200, {"token": "anonymous", "expires_in": REGISTRY_TOKEN_SECONDS})
                return
            pair = parse_basic(header)
            role = self.check_password(*pair) if pair else None
            if isinstance(role, tuple):
                self.as_json(429, {"error": "too_many_failures"}, [("Retry-After", str(role[1]))])
            elif role == "push":
                expiry = str(int(time.time()) + REGISTRY_TOKEN_SECONDS)
                self.as_json(200, {"token": f"{expiry}.{sign_registry_expiry(expiry)}",
                                   "expires_in": REGISTRY_TOKEN_SECONDS})
            else:
                self.as_json(401, {"error": "unauthorized"})
        elif path == "/registry/write":
            allowed = valid_registry_write_token(self.headers.get("Authorization"))
            self.as_json(200 if allowed else 401, {})
        elif path == "/healthz":
            state = health()
            self.as_json(200 if state["status"] == "ok" else 503, state)
        elif path == "/api/session":
            principal, error = self.authenticate()
            if error:
                self.as_json(*error)
                return
            self.as_json(200, self.session_view(principal))
        elif path == "/api/telemetry":
            _, error = self.authenticate()
            self.as_json(*(error or (200, telemetry.view())))
        elif path == "/api/maintenance":
            principal, error = self.authenticate()
            if error:
                self.as_json(*error)
            elif principal["role"] != "push":
                self.as_json(403, {"error": "forbidden"})
            else:
                try:
                    self.as_json(200, maintenance.status())
                except (OSError, ValueError):
                    self.as_json(503, {"error": "maintenance_unavailable"})
        elif path == "/api/registry-size":
            _, error = self.authenticate()
            if error:
                self.as_json(*error)
                return
            if not SIZE_LOCK.acquire(blocking=False):
                self.as_json(409, {"error": "measurement_in_progress"})
                return
            global MEASURED_SIZE
            try:
                MEASURED_SIZE = registry_size()
                value = MEASURED_SIZE
            finally:
                SIZE_LOCK.release()
            self.as_json(200, {"size_bytes": value})
        elif path == "/api/inventory":
            principal, error = self.authenticate()
            if error:
                self.as_json(*error)
                return
            try:
                value = dict(cached_inventory())
                value["size_bytes"] = MEASURED_SIZE
                value["can_delete"] = principal["role"] == "push"
                telemetry.count("inventory_loads_total")
                self.as_json(200, value)
            except LimitExceeded:
                telemetry.count("inventory_limit_exceeded")
                self.as_json(503, {"error": "inventory_limit", "limit": MAX_ITEMS})
            except (OSError, ValueError) as exc:
                telemetry.count("registry_unavailable")
                self.as_json(503, {"error": "inventory_unavailable", "message": str(exc)[:150]})
        elif path in ("/", "/index.html"):
            self.respond(200, "text/html; charset=utf-8", (ASSETS / "inventory.html").read_bytes())
        elif path == "/inventory.js":
            self.respond(200, "text/javascript; charset=utf-8", (ASSETS / "inventory.js").read_bytes())
        elif path == "/inventory.css":
            self.respond(200, "text/css; charset=utf-8", (ASSETS / "inventory.css").read_bytes())
        elif path in {
            "/reggie-light.svg", "/reggie-dark.svg", "/favicon.svg", "/favicon.ico",
            "/apple-touch-icon.png", "/icon-192.png", "/icon-512.png",
            "/icon-maskable-512.png", "/site.webmanifest",
        }:
            mime = {"svg": "image/svg+xml", "ico": "image/x-icon", "png": "image/png",
                    "webmanifest": "application/manifest+json"}[path.rsplit(".", 1)[1]]
            self.respond(200, mime, (ASSETS / path[1:]).read_bytes())
        else:
            self.as_json(404, {"error": "not_found"})


if __name__ == "__main__":
    if sys.argv[1:] == ["prune-index-children"]:
        prune_index_children()
        sys.exit(0)
    if sys.argv[1:] == ["apply-delete"]:
        sys.exit(0 if apply_queued_delete() else 1)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    threading.Thread(target=maintenance.run_scheduler, daemon=True).start()
    telemetry.start()
    try:
        ThreadingHTTPServer(("127.0.0.1", 5003), Handler).serve_forever()
    finally:
        telemetry.stop()
