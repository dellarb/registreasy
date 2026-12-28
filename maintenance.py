"""Persistent offline garbage collection controls shared by the app and supervisor."""
import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DATA = pathlib.Path("/data")
LOCK = pathlib.Path("/run/registreasy/gc.lock")
STATE = ".registreasy-maintenance.json"
JOB = ".registreasy-gc-job.json"
PENDING = ".registreasy-gc-pending"
INDEX_CHILDREN = ".registreasy-gc-index-children.json"
DEFAULTS = {"enabled": False, "time": "03:00"}


class Busy(ValueError):
    """An offline collection has been scheduled or is already running."""


@contextmanager
def locked():
    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read(name, default):
    try:
        return json.loads((DATA / name).read_text())
    except FileNotFoundError:
        return default


def save(name, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=DATA, delete=False) as stream:
        path = pathlib.Path(stream.name)
        try:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
            path.replace(DATA / name)
        finally:
            path.unlink(missing_ok=True)


def zone(state=None):
    settings = (state or {}).get("settings", {})
    return ZoneInfo(settings.get("timezone") or os.environ.get("TZ") or "UTC")


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def active():
    return (DATA / JOB).exists()


def view(state, now):
    local = now.astimezone(zone(state))
    settings = state.get("settings", DEFAULTS)
    next_run = None
    if settings["enabled"]:
        hour, minute = map(int, settings["time"].split(":"))
        for offset in range(3):
            day = local.date() + dt.timedelta(days=offset)
            if day.isoformat() == state.get("scheduled_date"):
                continue
            target = dt.datetime.combine(day, dt.time(hour, minute))
            for fold in (0, 1):
                instant = target.replace(tzinfo=local.tzinfo, fold=fold).astimezone(dt.timezone.utc)
                if instant > now and instant.astimezone(local.tzinfo).replace(tzinfo=None) == target:
                    next_run = instant.isoformat()
                    break
            if next_run:
                break
    return {
        **settings,
        "timezone": local.tzinfo.key,
        "next_run": next_run,
        "last_run": state.get("last_run"),
        "active": active(),
        "cleanup_pending": (DATA / PENDING).exists(),
    }


def status():
    return view(read(STATE, {}), utc_now())


def change(action, body):
    with locked():
        if active():
            raise Busy("Garbage collection is already in progress")
        state = read(STATE, {})
        now = utc_now()
        if action == "gc-settings":
            enabled, run_time = body.get("enabled"), body.get("time")
            if type(enabled) is not bool or not isinstance(run_time, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", run_time):
                raise ValueError("Supply an enabled switch and a time in HH:MM format")
            timezone = body.get("timezone", state.get("settings", {}).get("timezone"))
            if "timezone" in body and timezone is None:
                raise ValueError("Supply a valid IANA time zone")
            if timezone is not None:
                try:
                    if not isinstance(timezone, str) or not timezone:
                        raise ValueError
                    ZoneInfo(timezone)
                except (ValueError, ZoneInfoNotFoundError):
                    raise ValueError("Supply a valid IANA time zone") from None
            state["settings"] = {"enabled": enabled, "time": run_time}
            if timezone is not None:
                state["settings"]["timezone"] = timezone
            save(STATE, state)
        else:
            queue("manual", now)
        return view(state, now)


def queue(trigger, now, delete=None):
    job = {"trigger": trigger, "started_at": now.isoformat()}
    if delete:
        job["delete"] = delete
    save(JOB, job)
    return job


def eligible(state, local):
    settings = state.get("settings", DEFAULTS)
    return (settings["enabled"] and settings["time"] == local.strftime("%H:%M")
            and state.get("scheduled_date") != local.date().isoformat()
            and (DATA / PENDING).exists() and not active())


def schedule(now):
    state = read(STATE, {})
    local = now.astimezone(zone(state))
    if eligible(state, local):
        with locked():
            state = read(STATE, {})
            local = utc_now().astimezone(zone(state))
            if eligible(state, local):
                state["scheduled_date"] = local.date().isoformat()
                save(STATE, state)
                queue("scheduled", local.astimezone(dt.timezone.utc))


def run_scheduler():
    while True:
        try:
            schedule(utc_now())
        except (OSError, ValueError) as exc:
            print(f"registreasy-gc: scheduler failed: {exc}", file=sys.stderr, flush=True)
            time.sleep(30)
        time.sleep(1)


def finish(outcome):
    # The supervisor holds the lock through GC and until this result is saved.
    job = read(JOB, None)
    if job is None:
        return
    state = read(STATE, {})
    state["last_run"] = {**job, "outcome": outcome, "finished_at": utc_now().isoformat()}
    save(STATE, state)
    if outcome == "completed":
        (DATA / INDEX_CHILDREN).unlink(missing_ok=True)
        (DATA / PENDING).unlink(missing_ok=True)
    (DATA / JOB).unlink()


if __name__ == "__main__":
    zone()
    finish(sys.argv[1])
