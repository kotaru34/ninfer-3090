#!/usr/bin/env python3
"""Bounded incremental Linux/SM70 build; never starts or stops an inference service."""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import signal
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]
TARGETS = {
    "ninfer-serve": "apps/ninfer-serve",
    "ninfer_tethys_tests": "tests/ninfer_tethys_tests",
    "ninfer_qwen4_exp_lanes_real_test": "tests/ninfer_qwen4_exp_lanes_real_test",
}
stop_signal = None


def request_stop(signum, _frame):
    global stop_signal
    stop_signal = signum


def available_mib():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    raise RuntimeError("MemAvailable is missing")


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True).strip()


def cache_values(path):
    result = {}
    for line in path.read_text().splitlines():
        if line and not line.startswith(("#", "//")) and "=" in line:
            lhs, value = line.split("=", 1)
            result[lhs.split(":", 1)[0]] = value
    return result


def stop_group(process):
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGINT)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", default="build-v100", type=Path)
    parser.add_argument("--expect", required=True, help="exact source commit SHA")
    parser.add_argument("--log", required=True, type=Path, help="new build log (never overwritten)")
    parser.add_argument("--seconds", default=810, type=int)
    parser.add_argument("--jobs", default=6, type=int)
    parser.add_argument("--min-start-mib", default=14336, type=int)
    parser.add_argument("--min-free-mib", default=6144, type=int)
    parser.add_argument("--target", action="append", choices=TARGETS)
    args = parser.parse_args()
    targets = args.target or list(TARGETS)
    if not 1 <= args.seconds <= 810:
        parser.error("--seconds must be in [1, 810] for a 900-second job")
    if not 1 <= args.jobs <= len(os.sched_getaffinity(0)):
        parser.error("--jobs must not exceed the CPU affinity")
    if args.min_start_mib < args.min_free_mib or args.min_free_mib < 1024:
        parser.error("invalid memory thresholds")
    if git("rev-parse", "HEAD") != args.expect or git("status", "--porcelain", "--untracked-files=no"):
        raise SystemExit("refusing a different source commit or dirty tracked tree")
    build = (ROOT / args.build_dir).resolve()
    log = (ROOT / args.log).resolve()
    values = cache_values(build / "CMakeCache.txt")
    if values.get("CMAKE_HOME_DIRECTORY") != str(ROOT):
        raise SystemExit("build tree belongs to a different source directory")
    if values.get("CMAKE_CUDA_ARCHITECTURES") != "70" or values.get("CMAKE_BUILD_TYPE") != "Release":
        raise SystemExit("expected SM70 Release build")
    if "ninfer_tethys_tests" in targets and values.get("NINFER_TETHYS_VALIDATION_BUNDLE") != "ON":
        raise SystemExit("configure the focused validation bundle first")
    with (build / ".tethys-build.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another Tethys build slice is active")
        if subprocess.run(["pgrep", "-u", str(os.getuid()), "-x", "ninja"],
                          stdout=subprocess.DEVNULL, check=False).returncode == 0:
            raise SystemExit("another Ninja process is active")
        low = available_mib()
        if low < args.min_start_mib:
            raise SystemExit(f"insufficient available RAM: {low} MiB")
        log.parent.mkdir(parents=True, exist_ok=True)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, request_stop)
        start = time.monotonic()
        reason = "complete"
        print(f"BUILD_START {args.expect} RAM_MiB {low} jobs {args.jobs}", flush=True)
        with log.open("xb") as file:
            process = subprocess.Popen(
                ["nice", "-n", "10", "ninja", "-C", str(build), "-j", str(args.jobs), *targets],
                stdout=file, stderr=subprocess.STDOUT, start_new_session=True,
            )
            try:
                while process.poll() is None:
                    free = available_mib()
                    low = min(low, free)
                    if stop_signal is not None:
                        reason = "signal"
                    elif free < args.min_free_mib:
                        reason = "memory_guard"
                    elif time.monotonic() - start >= args.seconds:
                        reason = "time_slice"
                    else:
                        time.sleep(2)
                        continue
                    break
            finally:
                stop_group(process)
        print(f"BUILD_REASON {reason} NINJA_EXIT {process.returncode} MIN_AVAILABLE_MiB {low}", flush=True)
        with log.open("rb") as file:
            file.seek(max(0, log.stat().st_size - 4000))
            print(file.read().decode(errors="replace"), flush=True)
        if reason == "complete" and process.returncode == 0:
            for target in targets:
                path = build / TARGETS[target]
                print(f"{digest(path)}  {path}", flush=True)
            print("FOCUSED_BUILD_PASS", flush=True)
            return 0
        if reason in ("time_slice", "memory_guard"):
            print("FOCUSED_BUILD_CHECKPOINT (not a completed build)", flush=True)
            dry = subprocess.run(["ninja", "-C", str(build), "-n", *targets],
                                 capture_output=True, text=True, timeout=30, check=False)
            print("\n".join(dry.stdout.splitlines()[-3:]), flush=True)
            if dry.returncode:
                print(dry.stderr[-1000:], flush=True)
                return dry.returncode
            return 0
        if reason == "signal":
            return 128 + (stop_signal or signal.SIGTERM)
        return process.returncode if process.returncode and process.returncode > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
