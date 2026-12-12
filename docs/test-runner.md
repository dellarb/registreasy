# Test runner measurements

The runner uses standard-library unittest and the existing Bash report formatter. Unit workers write the same protocol as the serial executable. The formatter validates the planned IDs and the reported counts, then writes summaries, failure locations, per-check output, and timings to `tests/.test-runs/`.

## Reproduce the timings

```bash
time -p bash tests/run-tests.sh
time -p bash tests/run-tests.sh --local-smoke
time -p bash tests/run-tests.sh --local-smoke --smoke-only
```

The container command uses a local Docker daemon reachable over its Linux bridge network. It creates a fresh container and tmpfs for each run, polls the app health and registry auth endpoints, and removes the container afterward. For an existing registry, keep using the `smoke` argument with `SMOKE_ENDPOINT` and credentials. Use `TEST_SMOKE_ANONYMOUS=1` with `--local-smoke` for the anonymous pull configuration.

| Workflow | Baseline wall time | After wall time | Checks |
| --- | ---: | ---: | ---: |
| Unit, same command | 2.45 s first run, 1.6 s warm runner summary | 1.07, 1.07, 1.08 s | 70 |
| Build, start, ready, unit and private smoke | 19.00 s first build, 7.38 s with warm Docker layers | 3.30, 3.12, 3.09 s with the same image inputs | 70 unit, 60 HTTP |
| Local private smoke only | — | 2.95 s with the cached image | 60 HTTP |
| Build and private smoke with serial lanes and image reuse disabled | — | 8.67 s with warm Docker layers | 70 unit, 60 HTTP |
| Local smoke with an image cache miss after the context exclusions changed | — | 20.45 s | 70 unit, 60 HTTP |

The baseline was recorded on clean commit `11df055e04722c9c7dbdb58f55065918a8f46280` using Python 3.13.5, Bash 5.2.37, Docker 29.10.1, Linux 6.12.118 x86-64, six available CPUs, 20,000 MiB host RAM, a 5 GiB cgroup memory limit, and 94 GiB free on the checkout filesystem. The warm serial Docker comparison followed the reporting commit `6104d4d`. The baseline commands were `time bash tests/run-tests.sh` and `docker build`, `docker run --tmpfs /data`, a bounded `/healthz` readiness loop, and `time bash tests/run-tests.sh smoke` against the container's bridge address. The old Docker workflow timings end when checks finish. The new command includes container cleanup.

Baseline artifacts are in runs `20261206T120223.947Z` and `20261206T120349.061Z`. The warm serial Docker comparison is in `20261206T120617.941Z`. Optimized warm samples start with `20261206T121151` for unit and `20261206T121220` for local smoke. Each run's `history.tsv` lists the individual tests and timings. New runs include relative phase timestamps in `phases.tsv`.

The first baseline spent 14.27 s building, 0.45 s starting the container, 0.69 s waiting for readiness, and 3.59 s in the unit and smoke runner. One warm optimized sample spent 0.09 s looking up the cached image, 0.35 s starting the container, 0.35 s waiting for both endpoints, and 1.70 s running HTTP checks. The 0.85 s unit lane overlapped setup and readiness. The equivalent one-worker and four-worker unit measurements were 1.14 and 1.06 s. The 0.60 s telemetry deadline test stayed intact and remains the longest unit check. BuildKit spent 11.2 s collecting licence notices on the measured cache miss.

The raw baseline protocol contains 60 private smoke checks. The original formatter reported 58 because two pairs of sign-out checks shared names. Unique names expose all 60 results. The unit IDs match the baseline and the HTTP assertions still exercise the same requests.

## Overrides and serial checks

| Environment variable | Effect |
| --- | --- |
| `TEST_WORKERS=1` | Single-process execution. The default uses up to four workers, bounded by CPU affinity, cgroup CPU limits, and the memory budget. |
| `TEST_SHARD_BY=test` | Group by independent test. Module and class fixtures retain their normal scopes. The default groups by module. |
| `TEST_MEMORY_MB` | Total unit-worker memory budget in MiB, split between workers and applied as an address-space limit. The default uses half of the smaller of host RAM and the cgroup memory limit. Use `0` to disable the cap. |
| `TEST_REGISTRY_MEMORY=256m` | Docker memory cap for the local smoke container. |
| `TEST_SCRATCH_DIR` | Parent for a private run directory. Defaults to writable `/dev/shm`, with `TMPDIR` or `/tmp` as fallback. |
| `TEST_PYTHON` | Python executable, for example the interpreter in an existing project virtualenv. The runner does not install Python packages. |
| `TEST_PARALLEL_LANES=0` | Run unit and smoke lanes in sequence. |
| `TEST_PARALLEL_READINESS=0` | Poll the app and registry endpoints in sequence. |
| `TEST_READY_TIMEOUT=15` | Readiness deadline in whole seconds. |
| `TEST_CACHE_IMAGE=0` | Always invoke Docker build. BuildKit can reuse its existing layer cache. |

Each private smoke invocation keeps its 60 HTTP checks serial because cookie creation and revocation, authentication throttling, and upload creation and cancellation share session or registry state. In per-test unit mode, the handler class keeps its tests in one worker because they use a class-scoped server and patch application globals for requests. A module with a module fixture also stays together. Fail-fast uses one worker to preserve unittest's stop order.

Image reuse addresses repeated local runs with unchanged inputs. The image tag hashes checkout-relative inputs, including dirty files, so the same inputs can reuse an image from a different checkout on the same Docker daemon. BuildKit retains the dependency and build layers. Use `TEST_CACHE_IMAGE=0` when checking a rebuild. Cold licence collection and the separate release-candidate workflow were deferred to preserve the production build and release coverage. No separate dependency cache was needed because the runner does not resolve or install Python dependencies.
