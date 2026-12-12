"""Process isolation for unittest shards while preserving the runner protocol."""
import multiprocessing
import os
from pathlib import Path
import resource
import sys
import unittest

from support import records


def limits():
    try:
        cpus = len(os.sched_getaffinity(0))
        memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        cpus, memory = os.cpu_count() or 1, 0

    try:
        group = next(line.split(":", 2)[2] for line in Path("/proc/self/cgroup").read_text().splitlines()
                     if line.startswith("0::"))
        cgroup = Path("/sys/fs/cgroup", group.lstrip("/"))
        for directory in (cgroup, *cgroup.parents):
            if directory == Path("/sys/fs"):
                break
            mem_limit = directory / "memory.max"
            if mem_limit.is_file():
                limit = mem_limit.read_text().strip()
                if limit.isdigit():
                    memory = min(memory or int(limit), int(limit))
            cpu_limit = directory / "cpu.max"
            if cpu_limit.is_file():
                quota, period = cpu_limit.read_text().split()
                if quota.isdigit():
                    cpus = min(cpus, max(1, int(quota) // int(period)))
    except (OSError, ValueError, StopIteration):
        pass

    budget_mb = int(os.environ.get("TEST_MEMORY_MB", str(memory // (2 * 1024**2))))
    if budget_mb < 0:
        raise ValueError("TEST_MEMORY_MB must be nonnegative")
    default_jobs = max(1, min(cpus, 4, budget_mb // 128 or 1))
    jobs = int(os.environ.get("TEST_WORKERS", str(default_jobs)))
    if jobs < 1:
        raise ValueError("TEST_WORKERS must be positive")
    if budget_mb:
        jobs = min(jobs, max(1, budget_mb // 128))
    return jobs, budget_mb


def run(tests, directory, failfast):
    mode = os.environ.get("TEST_SHARD_BY", "module")
    if mode not in ("module", "test"):
        raise ValueError("TEST_SHARD_BY must be module or test")
    groups = {}
    for test in records._walk(tests):
        cls = type(test)
        module = sys.modules[cls.__module__]
        # Keep unittest's class and module fixture lifetimes in per-test mode.
        group = [cls.__module__]
        if mode == "test" and not any(hasattr(module, name) for name in ("setUpModule", "tearDownModule")):
            group.append(cls)
            if not any(name in base.__dict__ for base in cls.__mro__ if base is not unittest.TestCase
                       for name in ("setUpClass", "tearDownClass")):
                group.append(test)
        groups.setdefault(tuple(group), []).append(test)

    jobs, budget_mb = limits()
    jobs = 1 if failfast else min(jobs, len(groups))
    cap = budget_mb // jobs if budget_mb else 0
    if cap:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = min(n for n in (cap * 1024**2, soft, hard) if n != resource.RLIM_INFINITY)
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    (directory / "workers.txt").write_text(f"unit_workers: {jobs}\nunit_shard_by: {mode}\n"
                                          f"unit_worker_memory_mb: {cap}\n")
    if jobs == 1:
        return records.run_suite(stream=sys.stderr, failfast=failfast, tests=tests)

    shards = [[] for _ in range(jobs)]
    for group in sorted(groups.values(), key=len, reverse=True):
        min(shards, key=len).extend(group)
    context = multiprocessing.get_context("fork")
    processes = [context.Process(target=run_shard, args=(shard, directory / f"unit-shard-{i}.log"))
                 for i, shard in enumerate(shards, 1)]
    for process in processes:
        process.start()
    for process in processes:
        process.join()
    return max(process.exitcode if process.exitcode >= 0 else 128 - process.exitcode
               for process in processes)


def run_shard(tests, path):
    with path.open("w") as log:
        os.dup2(log.fileno(), sys.stdout.fileno())
        os.dup2(log.fileno(), sys.stderr.fileno())
        sys.exit(records.run_suite(stream=sys.stderr, tests=unittest.TestSuite(tests)))
