#!/usr/bin/env bash
# Run the test suite once and write everything to a per-run folder. Read the
# folder afterwards instead of running the suite again.
#
#   bash tests/run-tests.sh                       # unit tests (no container)
#   bash tests/run-tests.sh --local-smoke        # unit + isolated Docker smoke
#   bash tests/run-tests.sh --smoke-only         # HTTP checks only (also with --local-smoke)
#   bash tests/run-tests.sh smoke                 # unit tests + HTTP checks in tests/smoke.sh
#   bash tests/run-tests.sh 'test_auth'           # substring filter on test ids
#   bash tests/run-tests.sh 'tests/test_auth.py::SessionStoreTest.test_delete'   # exact id
#   bash tests/run-tests.sh --exact <test-id>     # exact id without substring matching
#   bash tests/run-tests.sh --last                # reprint the newest run's summary
#   bash tests/run-tests.sh --full <test>         # one test's log from the newest run
#   bash tests/run-tests.sh --prune --keep 5      # keep the 5 newest runs
#   SMOKE_ENDPOINT=http://127.0.0.1:5000 PUSH_PASSWORD=... [PULL_PASSWORD=...] \
#     bash tests/run-tests.sh smoke
#
# Everything verbose lands in tests/.test-runs/<timestamp>/:
#   summary.txt          short report (teed to stdout)
#   failures.txt         every failure with test identity and source line
#   failures.tsv         the same, tab separated, for tools
#   detail/<suite>/*.log one file per test / per check
#   raw.txt              verbatim stdout/stderr of the executables
#   records.txt          the machine records the executables printed
#   meta.txt tests.txt history.tsv
# tests/.test-runs/latest is a symlink to the newest run.
set -Eeuo pipefail
umask 077
shopt -s inherit_errexit 2>/dev/null || true

cd "$(dirname "${BASH_SOURCE[0]}")/.."
ROOT="$PWD"
LOGS_GITIGNORE=tests/.test-runs
LOGS="$ROOT/$LOGS_GITIGNORE"
RUN_TIMEOUT="${TEST_TIMEOUT:-600}"
PYTHON="${TEST_PYTHON:-python3}"
LOCAL_SMOKE=0
RUN_COMMAND="bash tests/run-tests.sh$(for a in "$@"; do printf ' %q' "$a"; done)"
FILTER=""            # substring or substring:substring on test ids
SMOKE=0              # include tests/smoke.sh
SMOKE_ONLY=0
EXACT=0
SHOW_LAST=0
SHOW_FULL=""
PRUNE=0
KEEP=10
FAILFAST="${TEST_FAILFAST:-0}"
SMOKE_ENDPOINT="${SMOKE_ENDPOINT:-http://127.0.0.1:5000}"

usage() { sed -n '2,27p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --exact) FILTER="${2:?--exact needs a test id}"; EXACT=1; shift 2 ;;
        --last) SHOW_LAST=1; shift ;;
        --full) SHOW_FULL="${2:?--full needs a test id, see tests.txt}"; shift 2 ;;
        --prune) PRUNE=1; shift ;;
        --keep) KEEP="${2:?--keep needs a number}"; shift 2 ;;
        --local-smoke) LOCAL_SMOKE=1; SMOKE=1; shift ;;
        --smoke) SMOKE=1; shift ;;
        --smoke-only) SMOKE_ONLY=1; SMOKE=1; shift ;;
        --failfast) FAILFAST=1; shift ;;
        --timeout) RUN_TIMEOUT="${2:?--timeout needs seconds}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        -*) echo "run-tests.sh: unknown option $1" >&2; exit 2 ;;
        *) FILTER="$1"; [[ "$FILTER" == smoke ]] && SMOKE=1; shift ;;
    esac
done

newest_run() {
    # The symlink is the source of truth, so runs copied elsewhere still work.
    local link
    link="$(readlink -f "$LOGS/latest" 2>/dev/null || true)"
    if [[ -n "$link" && -d "$link" ]]; then echo "$link"; return 0; fi
    local last
    last="$(ls -1d "$LOGS"/*/ 2>/dev/null | sort | tail -1)" || true
    [[ -n "$last" ]] || return 1
    echo "${last%/}"
}

if [[ "$SHOW_LAST" == 1 ]]; then
    run="$(newest_run)" || { echo "run-tests.sh: no runs yet" >&2; exit 1; }
    cat "$run/summary.txt"
    exit 0
fi

if [[ -n "$SHOW_FULL" ]]; then
    run="$(newest_run)" || { echo "run-tests.sh: no runs yet" >&2; exit 1; }
    file="$(awk -F'\t' -v want="$SHOW_FULL" '
        $2 == want { exact = $3; exit }
        index($2, want) && !partial { partial = $3 }
        END { print exact ? exact : partial }
    ' "$run/tests.txt")"
    if [[ -z "$file" || ! -f "$run/$file" ]]; then
        echo "run-tests.sh: no test matching '$SHOW_FULL' in $(basename "$run"); see $run/tests.txt" >&2
        exit 1
    fi
    printf '==> %s\n\n' "$file"
    cat "$run/$file"
    exit 0
fi

# Keep the run folders out of git without editing people's tree unnecessarily.
if ! git check-ignore -q "$LOGS_GITIGNORE/" 2>/dev/null; then
    grep -qxF "$LOGS_GITIGNORE/" .gitignore 2>/dev/null || printf '%s/\n' "$LOGS_GITIGNORE" >>.gitignore
fi

if [[ "$PRUNE" == 1 ]]; then
    [[ "$KEEP" =~ ^[0-9]+$ ]] || { echo "run-tests.sh: --keep must be a nonnegative integer" >&2; exit 2; }
    # Real run folders only: the latest symlink also ends in "/" and must not be
    # counted or removed. Newest last, so the newest survive.
    mapfile -t runs < <(find "$LOGS" -maxdepth 1 -mindepth 1 -type d ! -name latest -printf '%f\n' | sort)
    total="${#runs[@]}"
    if (( total > KEEP )); then
        for ((i = 0; i < total - KEEP; i++)); do rm -rf "${LOGS:?}/${runs[$i]}"; done
        echo "pruned $((total - KEEP)) run(s), kept $KEEP"
    else
        echo "nothing to prune ($total run(s), keeping $KEEP)"
    fi
    exit 0
fi

# ---------------------------------------------------------------- setup ----
# Milliseconds keep the sort order stable when two runs start in the same second.
# FIXTURE_TAG is only set by tests/harness/verify-runner.sh, which starts many
# runs inside the same second.
STAMP="$(date -u +%Y%m%dT%H%M%S.%3NZ)"${FIXTURE_TAG:--$$-$RANDOM}
RUN="$LOGS/$STAMP"
RUN_STARTED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
mkdir -p "$RUN/detail" "$RUN/tmp"
: >"$RUN/records.txt"
: >"$RUN/failures.txt"
: >"$RUN/failures.tsv"
: >"$RUN/tests.txt"
: >"$RUN/tmp/expected.tsv"
: >"$RUN/summary.txt"
RAW="$RUN/raw.txt"
: >"$RAW"
ln -s raw.txt "$RUN/raw.log"
UNIT_IDS="$RUN/tmp/unit-ids.txt"

cleanup_children() {
    local pid file
    for file in "$RUN/tmp/unit.pid" "$RUN/tmp/smoke.pid"; do
        if [[ -s "$file" ]]; then
            read -r pid <"$file"
            kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
        fi
    done
    wait || true
}
trap cleanup_children EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

T0="${EPOCHREALTIME:-$(date +%s.%N)}"; T0="${T0/,/.}"
phase() { printf '%s\t%s\n' "$EPOCHREALTIME" "$1" >>"$RUN/phases.tsv"; }
elapsed_s() { awk -v t="${EPOCHREALTIME/,/.}" -v a="$T0" 'BEGIN { printf "%.1f", t - a }'; }

phase setup_start
git_sha="$(git rev-parse HEAD 2>/dev/null || echo unknown)"
git_top="$(git rev-parse --show-toplevel 2>/dev/null || echo "")"
git_branch="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
git_dirty="$(git status --porcelain 2>/dev/null | wc -l | tr -d ' ')"
git_subject="$(git log -1 --format=%s 2>/dev/null || echo unknown)"
cores="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo '?')"
mem="$(awk '/MemTotal/ { printf "%.0f MB", $2 / 1024 }' /proc/meminfo 2>/dev/null || echo '?')"
os_name="$(uname -srm)"

# ------------------------------------------------------- test inventory ----
phase discovery_start
selected=()
plan_smoke="$SMOKE"
if [[ "$SMOKE_ONLY" == 0 ]]; then
    mapfile -t all_ids < <(timeout --kill-after=10 "$RUN_TIMEOUT" "$PYTHON" tests/support/record_runner.py --list 2>>"$RAW" | sort)
    if (( ${#all_ids[@]} == 0 )); then
        printf 'run-tests.sh: no unit tests discovered (see %s)\n' "$RAW" >&2
        exit 1
    fi
    for id in "${all_ids[@]}"; do
        if [[ "$EXACT" == 1 || "$FILTER" == *::* ]]; then
            [[ "$id" == "$FILTER" ]] || continue
        else
            [[ "$FILTER" == smoke || "$id" == *"$FILTER"* ]] || continue
        fi
        selected+=("$id")
    done
    if (( ${#selected[@]} == 0 && plan_smoke == 0 )); then
        echo "run-tests.sh: no test matches '$FILTER' (see tests/run-tests.sh --help)" >&2
        exit 1
    fi
    for id in "${selected[@]}"; do printf 'unit\t%s\n' "$id" >>"$RUN/tmp/expected.tsv"; done
    printf '%s\n' "${selected[@]}" >"$UNIT_IDS"
fi
(( plan_smoke == 1 )) && printf 'smoke\ttests/smoke.sh\n' >>"$RUN/tmp/expected.tsv"
phase discovery_end

# A private scratch directory keeps tempfiles from separate runs apart.
if [[ "${TEST_SCRATCH_DIR:-auto}" == auto ]]; then
    scratch="$(mktemp -d /dev/shm/registreasy-tests.XXXXXXXX 2>/dev/null ||
        mktemp -d "${TMPDIR:-/tmp}/registreasy-tests.XXXXXXXX")"
else
    scratch="$(mktemp -d "$TEST_SCRATCH_DIR/registreasy-tests.XXXXXXXX")"
fi
export TMPDIR="$scratch"
trap 'cleanup_children; rm -rf -- "$scratch"' EXIT

# ------------------------------------------------------------ execution ----
# The execution step is isolated so tests/harness/verify-runner.sh can replace
# it while testing the reporting layer offline. Keep it a plain call that
# returns: bash 5.2 treats "exec" inside a function whose caller redirects
# output as an exit of the whole script.
execute_bounded() {
    local lane="$1"
    shift
    timeout --kill-after=10 "$RUN_TIMEOUT" "$@" &
    local pid=$! status=0
    printf '%s\n' "$pid" >"$RUN/tmp/$lane.pid"
    wait "$pid" || status=$?
    unlink "$RUN/tmp/$lane.pid"
    return "$status"
}

execute_unit() {
    local args=(--run-listed "$UNIT_IDS" --shard-logs "$RUN")
    [[ "$FAILFAST" == 1 ]] && args+=(--failfast)
    PYTHONUNBUFFERED=1 execute_bounded unit "$PYTHON" tests/support/record_runner.py "${args[@]}"
}
execute_smoke() {
    if [[ "$LOCAL_SMOKE" == 1 ]]; then
        execute_bounded smoke bash tests/support/local-smoke.sh "$RUN"
    else
        execute_bounded smoke bash tests/smoke.sh "$SMOKE_ENDPOINT"
    fi
}

# The harness overrides these two names; nothing else in the runner changes.
test_execute_unit() { execute_unit; }
test_execute_smoke() { execute_smoke; }

run_unit() {
    phase unit_start
    local status=0
    test_execute_unit >"$RUN/unit.out" 2>&1 || status=$?
    phase unit_end
    return "$status"
}

run_smoke() {
    phase smoke_lane_start
    local status=0
    test_execute_smoke >"$RUN/smoke.out" 2>&1 || status=$?
    phase smoke_lane_end
    return "$status"
}

smoke_requested="$plan_smoke"
unit_status=0
smoke_status=0
if (( plan_smoke == 1 )) && [[ "${TEST_PARALLEL_LANES:-1}" == 1 && "$FAILFAST" != 1 ]]; then
    run_smoke &
    smoke_pid=$!
fi
if (( ${#selected[@]} > 0 )); then
    run_unit || unit_status=$?
    echo "### unit: ${FILTER:+filter '$FILTER' }timeout ${RUN_TIMEOUT}s" >>"$RAW"
    cat "$RUN/unit.out" >>"$RAW"
    cat "$RUN/unit.out" >>"$RUN/records.txt"
    for shard in "$RUN"/unit-shard-*.log; do
        [[ -f "$shard" ]] || continue
        printf '### %s\n' "${shard##*/}" | tee -a "$RAW" >>"$RUN/records.txt"
        cat "$shard" | tee -a "$RAW" >>"$RUN/records.txt"
    done
fi
if [[ -n "${smoke_pid:-}" ]]; then
    wait "$smoke_pid" || smoke_status=$?
elif (( plan_smoke == 1 )); then
    run_smoke || smoke_status=$?
fi
if (( plan_smoke == 1 )); then
    printf '### smoke: timeout %ss\n' "$RUN_TIMEOUT" | tee -a "$RAW" >>"$RUN/records.txt"
    cat "$RUN/smoke.out" | tee -a "$RAW" >>"$RUN/records.txt"
fi

# Keep the protocol and the complete engine output as separate views.
awk '/^(### |BEGIN |[.sFEx]*TEST |CHECK |ASSERT |NOTE |SUMMARY )/' "$RUN/records.txt" >"$RUN/tmp/protocol.txt"
mv "$RUN/tmp/protocol.txt" "$RUN/records.txt"

# ------------------------------------------------------------- analysis ----
# Exactly one parser. It reads only the records above (BEGIN/TEST/CHECK/ASSERT/
# NOTE/SUMMARY) plus the raw log for stack frames; it never reads the framework's
# or curl's own PASS/FAIL text. Per-test files are slices of raw.txt cut between
# BEGIN and TEST, so the log shows exactly what that test printed.
phase report_start
RUN_ELAPSED="$(elapsed_s)"
export T0 RUN_ELAPSED RUN_STARTED RUN_COMMAND FILTER
# The analyst exits non-zero when the run failed; that is a result, not a bug.
set +e
"$PYTHON" - "$RUN" "$git_sha" "$git_branch" "$git_dirty" "$git_subject" \
    "$cores" "$mem" "$os_name" "$("$PYTHON" --version 2>&1)" \
    "$unit_status" "$smoke_status" "$RUN_TIMEOUT" "$smoke_requested" "$git_top" <<'PY' | tee "$RUN/summary.txt"
import os
import re
import sys

(run_dir, sha, branch, dirty, subject, cores, mem, os_name, pyver,
 unit_status, smoke_status, timeout_s, smoke_requested, git_top) = sys.argv[1:15]
run_dir = os.path.abspath(run_dir)
run_id = os.path.basename(run_dir)
# Paths in reports are relative to the git top level when there is one, so they
# can be pasted into an editor; otherwise to the folder that holds tests/.
root = git_top or os.path.dirname(os.path.dirname(run_dir))
elapsed = float(os.environ.get("RUN_ELAPSED", "0"))
started = os.environ.get("RUN_STARTED", "")
command = os.environ.get("RUN_COMMAND", "")
flt = os.environ.get("FILTER", "")

records = open(os.path.join(run_dir, "records.txt"), errors="replace").read().splitlines()
raw = open(os.path.join(run_dir, "raw.txt"), errors="replace").read().splitlines()

BEGIN = re.compile(r"^BEGIN (\S+)$")
# unittest's progress dots are written without a newline, so a record line can
# start with them; they carry no pass/fail meaning and are stripped.
TEST = re.compile(r"^[.sFEx]*TEST (PASS|FAIL|CRASH|ERROR) (\S+)(?: (\d+))?(?: (\d+))?$")
CHECK = re.compile(r"^CHECK (\S.*?) (PASS|FAIL)(?: (\d+))?(?: (\S+?):(\d+): (.*))?$")
ASSERT = re.compile(r"^ASSERT (\S+?):(\d+): (.*)$")
NOTE = re.compile(r"^NOTE (\S+) (.*)$")
SUMMARY = re.compile(r"^SUMMARY (\d+) (\d+) (\d+)$")
FRAME = re.compile(r'^\s*File "([^"]+)", line (\d+),? in (.*)')
LOAD_FAIL = re.compile(r"(^_FailedTest|Failed to import test module)")


def rel(path):
    path = os.path.abspath(path)
    if path.startswith(root + os.sep):
        return os.path.relpath(path, root)
    return path


tests = {}
order = []
counted = [0, 0, 0]
summary_mismatches = []
completed_ids = set()
duplicate_ids = set()
engine = {}          # id -> output lines between its BEGIN and its record
open_bracket = None


def get(uid):
    if uid not in tests:
        tests[uid] = {"id": uid, "status": None, "ms": 0, "asserts": [], "notes": [], "log": ""}
        order.append(uid)
        engine[uid] = []
    return tests[uid]


# Pass/fail comes from the records only. The raw log supplies what each test
# printed between its BEGIN and its record: stack frames, progress, output.
bracket_span = {}
current = None
for index, line in enumerate(raw):
    m = BEGIN.match(line)
    if line.startswith("### ") or m:
        if current:
            bracket_span[current][1] = index
        current = m.group(1) if m else None
    if m:
        bracket_span.setdefault(current, [index, len(raw)])
        continue
    m = TEST.match(line)
    if m and current == m.group(2):
        bracket_span[current][1] = index + 1
        current = None

OPEN = (BEGIN, TEST, CHECK, ASSERT, NOTE, SUMMARY)
for line in records:
    if line.startswith("### "):
        open_bracket = None
        counted = [0, 0, 0]
    m = SUMMARY.match(line)
    if m:
        declared = list(map(int, m.groups()))
        if declared != counted:
            summary_mismatches.append((declared, counted))
        counted = [0, 0, 0]
        continue
    if not any(pattern.match(line) for pattern in OPEN):
        continue
    m = BEGIN.match(line)
    if m:
        open_bracket = m.group(1)
        get(open_bracket)
        continue
    m = TEST.match(line)
    if m:
        status, uid, ms, _ = m.groups()
        if uid in completed_ids:
            duplicate_ids.add(uid)
        completed_ids.add(uid)
        counted[{"PASS": 0, "FAIL": 1, "ERROR": 2, "CRASH": 2}[status]] += 1
        entry = get(uid)
        entry["status"] = status
        entry["ms"] = int(ms) if ms else 0
        open_bracket = None
        continue
    m = CHECK.match(line)
    if m:
        name, status, ms, where, lineno, detail = m.groups()
        if name in completed_ids:
            duplicate_ids.add(name)
        completed_ids.add(name)
        counted[0 if status == "PASS" else 1] += 1
        entry = get(name.strip())
        entry["status"] = status
        entry["ms"] = int(ms or 0)
        if detail:
            entry["asserts"].append((where, int(lineno), detail))
        open_bracket = None
        continue
    m = ASSERT.match(line)
    if m:
        if open_bracket:
            path, lineno, msg = m.groups()
            tests[open_bracket]["asserts"].append((path, int(lineno), msg))
        continue
    m = NOTE.match(line)
    if m:
        owner, text = m.groups()
        if owner in tests:
            tests[owner]["notes"].append(text)
        elif open_bracket:
            tests[open_bracket]["notes"].append(text)

# Attach the engine's own output (stack frames, progress, prints) to each test
# now that every bracket has registered one.
for uid, (first, last) in bracket_span.items():
    if uid in tests:
        engine[uid] = raw[first:last]

# A bracket with no TEST record means the runner died inside that test. A whole
# file that failed to load is its own CRASH; anything else is an ERROR with the
# engine's last frame. Never a silent pass.
for uid in order:
    entry = tests[uid]
    if entry["status"] is None:
        entry["status"] = "CRASH" if LOAD_FAIL.search(uid) else "ERROR"


def engine_frame(uid):
    """Use only frames whose file matches the active test."""
    own = uid.split("::")[0]
    lines = engine.get(uid, [])
    # Faulthandler prints the innermost frame first, tracebacks print it last.
    if not any("most recent call first" in line for line in lines):
        lines = reversed(lines)
    for line in lines:
        m = FRAME.match(line)
        if m and rel(m.group(1)) == own:
            return own, int(m.group(2))
    return None


def has_source_line(entry):
    """True when at least one recorded assertion carries file:line."""
    return any(where for where, _, _ in entry["asserts"])


# The runner's own NOTE when it had to stop early (timeout, crash): it names the
# unfinished bracket when nothing else can.
pending_reason = next((m.group(2) for m in map(NOTE.match, records)
                       if m and m.group(1).startswith("tests/support/")), "")

for uid in order:
    entry = tests[uid]
    if entry["status"] in ("ERROR", "CRASH"):
        # A dead bracket's ASSERT lines may quote a log line rather than a real
        # assertion; the engine's own frames win, but keep them as extra detail.
        recorded = list(entry["asserts"])
        # A crash has no TEST record; its source line is the last frame the
        # engine printed inside this test's bracket. Only frames from the test's
        # own file are used, so a parse error in the next file cannot land here.
        frame = engine_frame(uid)
        why = ("runner died inside this test" if entry["status"] == "ERROR"
               else "the run crashed inside this test")
        if frame:
            entry["asserts"] = [(frame[0], frame[1], f"{why} (engine exit {unit_status})")] + recorded
    if entry["status"] in ("FAIL", "ERROR", "CRASH") and not has_source_line(entry):
        # Last resort: a line in the test's own output that names a source line,
        # such as an ASSERT printed without a matching record.
        for line in engine[uid]:
            m = ASSERT.match(line)
            if m:
                entry["asserts"] = [(m.group(1), int(m.group(2)), m.group(3))]
                break
    if entry["status"] in ("FAIL", "ERROR", "CRASH") and not has_source_line(entry) and pending_reason:
        # The runner had to stop early: say why, next to the test it stopped in.
        entry["asserts"] = [("tests/run-tests.sh", 1, pending_reason)]
    if entry["status"] in ("FAIL", "ERROR", "CRASH") and not has_source_line(entry):
        # The notes are the only evidence left (a timeout or a killed runner):
        # show the last one and where it came from.
        note = entry["notes"][-1] if entry["notes"] else ""
        where = NOTE.match(f"NOTE {uid} {note}")
        if where and where.group(2).startswith("tests/") and ":" in where.group(2).split(" ", 1)[0]:
            place, _, text = where.group(2).partition(": ")
            path, _, lineno = place.rpartition(":")
            entry["asserts"] = [(path, int(lineno), text or note)]
        else:
            entry["asserts"] = [("", 0, note or "no source line in the records (see the detail log)")]

# Drift guard: compare the run's plan with the records the shell actually counted.
planned = []
exp_path = os.path.join(run_dir, "tmp", "expected.tsv")
if os.path.exists(exp_path):
    for line in open(exp_path):
        parts = line.rstrip("\n").split("\t")
        if len(parts) == 2:
            planned.append(parts[1])
def unit_id(uid):
    return "::" in uid or uid.endswith(".py")


counted_units = [uid for uid in order if unit_id(uid)]
counted_smoke = [uid for uid in order if not unit_id(uid)]
planned_units = [p for p in planned if unit_id(p)]
mismatch = None
if sorted(planned_units) != sorted(counted_units):
    mismatch = {"planned": len(planned_units), "counted": len(counted_units),
                "missing": sorted(set(planned_units) - set(counted_units))[:5],
                "extra": sorted(set(counted_units) - set(planned_units))[:5]}
if smoke_requested == "1" and not counted_smoke:
    mismatch = mismatch or {"planned": 1, "counted": 0, "missing": ["tests/smoke.sh"], "extra": []}

# Per-test logs: raw.txt between BEGIN and TEST, or the smoke section (which
# runs after the unit section and ends at the end of the log).
smoke_line = next((i for i, line in enumerate(raw) if line.startswith("### smoke:")), None)
unit_line = next((i for i, line in enumerate(raw) if line.startswith("### unit:")), 0)
smoke_spans = {}
if smoke_line is not None:
    start = smoke_line
    last = None
    for index in range(smoke_line, len(raw)):
        check = CHECK.match(raw[index])
        if check:
            last = smoke_spans[check.group(1)] = [start, index + 1]
            start = index + 1
    if last is not None:
        last[1] = len(raw)

for uid in order:
    entry = tests[uid]
    if unit_id(uid):
        suite, _, name = uid.partition("::")
        name = name or "load"
        entry["log"] = os.path.join("detail", suite.removesuffix(".py").replace("/", "_"), name + ".log")
        lines = raw[bracket_span[uid][0]:bracket_span[uid][1]] if uid in bracket_span else []
    else:
        entry["log"] = os.path.join("detail", "smoke",
                                    re.sub(r"[^A-Za-z0-9._-]+", "_", uid).strip("_")[:80] + ".log")
        if uid in smoke_spans:
            start, end = smoke_spans[uid]
            lines = raw[start:end]
        else:
            lines = raw[smoke_line:] if smoke_line is not None else raw[unit_line:]
    path = os.path.join(run_dir, entry["log"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(f"# {uid}\n# status: {entry['status']}  ({entry['ms']} ms)\n")
        fh.write(f"# run: {os.path.join('<run>', entry['log'])}\n")
        for where, lineno, msg in entry["asserts"]:
            fh.write(f"ASSERT {where}:{lineno}: {msg}\n")
        for note in entry["notes"]:
            fh.write(f"NOTE {note}\n")
        fh.write("\n")
        fh.write("".join(line + "\n" for line in lines))

bad = [tests[uid] for uid in order if tests[uid]["status"] != "PASS"]
rank = {"FAIL": 0, "ERROR": 1, "CRASH": 2}
bad.sort(key=lambda e: (rank.get(e["status"], 3), e["id"]))
passed = len(order) - len(bad)
failed = sum(1 for e in bad if e["status"] == "FAIL")
errored = sum(1 for e in bad if e["status"] in ("ERROR", "CRASH"))
# A run that did not finish (timeout, crash) proves less than a full one, even
# when every test it reached passed: never report that as PASS.
truncated = bool(pending_reason) or any(entry["status"] == "ERROR" for entry in bad)
ok = not bad and not mismatch and not summary_mismatches and not duplicate_ids and unit_status == "0" and smoke_status == "0" and not truncated

with open(os.path.join(run_dir, "failures.txt"), "w") as fh, \
        open(os.path.join(run_dir, "failures.tsv"), "w") as tsv:
    tsv.write("status\ttest\tfile\tline\tmessage\tlog\n")
    if not bad:
        fh.write("no failures\n")
    for entry in bad:
        where = entry["asserts"][0]
        fh.write(f"{entry['status']} {entry['id']}\n")
        fh.write(f"  at {where[0]}:{where[1]}\n")
        for file, lineno, msg in entry["asserts"]:
            fh.write(f"    ASSERT {file}:{lineno}: {msg}\n")
        for note in list(dict.fromkeys(entry["notes"]))[-3:]:
            fh.write(f"    NOTE {note}\n")
        fh.write(f"    log: {entry['log']}\n\n")
        tsv.write("\t".join([entry["status"], entry["id"], where[0], str(where[1]),
                             " | ".join(m for _, _, m in entry["asserts"]), entry["log"]]) + "\n")

with open(os.path.join(run_dir, "tests.txt"), "w") as fh:
    fh.write("# status\ttest\tlog\n")
    for uid in order:
        fh.write(f"{tests[uid]['status']}\t{uid}\t{tests[uid]['log']}\n")

suites = []
if planned_units or counted_units or unit_status != "0":
    suites.append("unit")
if smoke_requested == "1" or counted_smoke:
    suites.append("smoke")

out = [f"registreasy tests — run {run_id}"]
out.append("  suites   " + (", ".join(suites) or "none") + (f"   (filter: {flt})" if flt else ""))
out.append(f"  result   {'PASS' if ok else 'FAIL'}   {passed} passed, {failed} failed, "
           f"{errored} error/crash, {len(order)} tests   {elapsed:.1f}s")
out.append(f"  git      {sha[:7]} on {branch}" +
           (f"   {dirty} uncommitted file(s)" if dirty not in ("0", "") else "   clean"))
if unit_status not in ("0",) or smoke_status not in ("0",):
    out.append(f"  exit     unit={unit_status} smoke={smoke_status}"
               + ("   (124/137 = timed out after " + timeout_s + "s)" if unit_status in ("124", "137") else ""))
if mismatch:
    out.append(f"  COUNT MISMATCH — runner planned {mismatch['planned']} unit test(s), shell counted "
               f"{mismatch['counted']}; all counts unreliable")
    if mismatch["missing"]:
        out.append(f"    missing records: {', '.join(mismatch['missing'])}")
    if mismatch["extra"]:
        out.append(f"    unexpected records: {', '.join(mismatch['extra'])}")
for declared, observed in summary_mismatches:
    out.append(f"  COUNT MISMATCH — SUMMARY {declared}, shell counted {observed}; all counts unreliable")
if duplicate_ids:
    out.append(f"  COUNT MISMATCH — duplicate results for {', '.join(sorted(duplicate_ids))}; all counts unreliable")
if truncated:
    out.append("  unfinished  " + (pending_reason or "a worker stopped during a test"))
if bad:
    out.append(f"  failures ({min(8, len(bad))} of {len(bad)}, full list in failures.txt):")
    for entry in bad[:8]:
        where = entry["asserts"][0]
        out.append(f"    {entry['status']:<5} {entry['id']}")
        out.append(f"          at {where[0]}:{where[1]}: {where[2]}")
    out.append("  open one with: bash tests/run-tests.sh --full <test>")
else:
    out.append("  failures none")
logs_dir = os.path.join(root, "tests", ".test-runs")
shown = os.path.relpath(run_dir, logs_dir) if run_dir.startswith(logs_dir + os.sep) else run_dir
out.append(f"  run      tests/.test-runs/{shown}")
out.append("  next     read failures.txt and detail/*.log; do not re-run to see more")
for line in out:
    print(line)

with open(os.path.join(run_dir, "meta.txt"), "w") as fh:
    meta = [("run_id", run_id), ("started_utc", started), ("elapsed_s", f"{elapsed:.1f}"),
            ("timeout_s", timeout_s), ("command", command), ("filter", flt),
            ("git_sha", sha), ("git_branch", branch), ("git_dirty_files", dirty),
            ("git_subject", subject), ("python", pyver), ("os", os_name),
            ("cores", cores), ("memory", mem), ("unit_exit", unit_status),
            ("smoke_exit", smoke_status),
            ("tests", f"{len(order)} ({passed} passed, {failed} failed, {errored} error/crash)"),
            ("count_mismatch", "yes" if mismatch or summary_mismatches or duplicate_ids else "no")]
    worker_file = os.path.join(run_dir, "workers.txt")
    if os.path.exists(worker_file):
        with open(worker_file) as worker_meta:
            meta.extend(line.rstrip().split(": ", 1) for line in worker_meta)
    for key, value in meta:
        fh.write(f"{key}: {value}\n")

phase_file = os.path.join(run_dir, "phases.tsv")
with open(phase_file) as phases:
    stamps = [line.strip().split("\t", 1) for line in phases]
with open(phase_file, "w") as phases:
    phases.write("elapsed_s\tphase\n")
    for stamp, name in sorted(stamps):
        phases.write(f"{float(stamp.replace(',', '.')) - float(os.environ['T0']):.6f}\t{name}\n")

with open(os.path.join(run_dir, "history.tsv"), "w") as fh:
    fh.write("# run\tutc\tgit_sha\tbranch\tdirty\ttest\tstatus\tms\n")
    for uid in order:
        fh.write(f"{run_id}\t{started}\t{sha}\t{branch}\t{dirty}\t{uid}\t{tests[uid]['status']}\t"
                 f"{tests[uid]['ms']}\n")

sys.exit(0 if ok else 1)
PY
analysis_status=$?
set -e

rm -rf "$RUN/tmp"   # after the analyst has used the plan file in it

# The run folder keeps its own rows (written by the analyser). The shared ledger
# stays append-only when individual runs are pruned. Publish latest atomically.
"$PYTHON" - "$LOGS" "$RUN" <<'PY'
import fcntl
from pathlib import Path
import sys

logs, run = map(Path, sys.argv[1:])
with (logs / "history.tsv").open("a+") as ledger:
    fcntl.flock(ledger, fcntl.LOCK_EX)
    if ledger.tell() == 0:
        ledger.write("# run\tutc\tgit_sha\tbranch\tdirty\ttest\tstatus\tms\n")
    with (run / "history.tsv").open() as rows:
        next(rows)
        ledger.writelines(rows)
    latest = logs / "latest"
    if not latest.is_symlink() or not latest.exists() or latest.resolve().name < run.name:
        link = run / ".latest"
        link.symlink_to(run, target_is_directory=True)
        link.replace(latest)
    ledger.flush()
PY

exit "$analysis_status"
