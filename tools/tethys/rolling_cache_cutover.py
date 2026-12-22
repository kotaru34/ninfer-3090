#!/usr/bin/env python3
"""Guarded binary-only cutover for a locally built Tethys 0.25 rolling-cache fix."""
import argparse
import hashlib
import os
from pathlib import Path
import pwd
import shutil
import subprocess as sp
import tempfile

import cache_policy_025 as policy

BASE = Path(__file__).resolve().parents[2]
OLD = "0.25.0-rtx3090+4f3b46ca7"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect", required=True, help="exact tested source commit")
    parser.add_argument("--build-dir", type=Path, default=BASE / "build-v100")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    require = policy.require
    require(os.geteuid() == 0 and os.environ.get("SUDO_USER") not in (None, "root"),
            "run through sudo as the service owner")
    owner = pwd.getpwnam(os.environ["SUDO_USER"])
    require(policy.out("systemctl", "show", "-p", "User", "--value", policy.STACK[0]) == owner.pw_name,
            "wrong service owner")
    git = ["sudo", "-u", owner.pw_name, "--", "git", "-C", str(BASE)]
    require(policy.out(*git, "rev-parse", "HEAD") == args.expect and
            not policy.out(*git, "status", "--porcelain", "--untracked-files=no"),
            "wrong source commit or dirty source tree")
    expected = "0.25.0-rtx3090+" + args.expect[:9]
    require(expected != OLD, "old revision is not the fixed version")
    build = args.build_dir.resolve()
    candidate = build / "apps/ninfer-serve"
    require(candidate.is_file() and not candidate.is_symlink(),
            "built server executable missing")
    require(policy.out("sudo", "-u", owner.pw_name, "--", str(candidate), "--version") ==
            "ninfer-serve " + expected, "candidate build version mismatch")
    binary = Path(owner.pw_dir) / "inference/backends/ninfer-0.25.0-tethys/ninfer-serve"
    require(binary.is_file() and not binary.is_symlink(), "unexpected installed executable")
    policy.check_stack()
    pid = policy.pid()
    require((Path("/proc") / str(pid) / "exe").resolve() == binary, "unexpected live executable")
    old_version = policy.request("/health").get("version")
    load = policy.request("/v1/load")
    require(load["model"] == "Qwen3.8-Flash-Next", "wrong active model")
    require(policy.idle(load), "wait until all requests complete")
    if old_version == expected:
        require(digest(candidate) == digest(binary), "same version but different installed binary")
        print("ALREADY_APPLIED", expected, flush=True)
        return
    require(old_version == OLD, "unrecognized running version; refusing binary replacement")
    live_args = policy.argv(pid)
    capacity = load["capacity"]["host_context_bytes"]
    require(capacity >= 512 * 1024**2, "unexpected live cache capacity")
    print("PLAN", OLD, "->", expected, "binary", binary, "sha256", digest(candidate), flush=True)
    print("PLAN: preserve active and saved units, model, NVMe tier configuration and persistent store; restart may discard volatile checkpoints", flush=True)
    if not args.apply:
        print("PLAN_PASS", flush=True)
        return
    # Prepare the replacement beside the installed executable so both renames are atomic.
    backup = binary.with_name(binary.name + ".before-rolling-" + args.expect[:9])
    require(not backup.exists(), "rollback binary already exists; inspect before retry")
    fd, stage_name = tempfile.mkstemp(prefix=".rolling-cache-stage-", dir=binary.parent)
    os.close(fd)
    stage = Path(stage_name)
    original_stat = binary.stat()
    switched = False
    try:
        shutil.copyfile(candidate, stage)
        os.chmod(stage, original_stat.st_mode & 0o777)
        os.chown(stage, original_stat.st_uid, original_stat.st_gid)
        require(digest(stage) == digest(candidate), "staged binary hash mismatch")
        with stage.open("rb") as f:
            os.fsync(f.fileno())
        require(policy.idle(policy.request("/v1/load")), "new active request; retry later")
        require(policy.pid() == pid and policy.argv(pid) == live_args, "live process changed")
        policy.run("systemctl", "stop", *policy.STACK)
        # Keep the original binary until operator accepts the real tool-loop behavior.
        os.replace(binary, backup)
        switched = True
        os.replace(stage, binary)
        policy.run("systemctl", "start", *policy.STACK)
        policy.BUILD = expected
        after = policy.ready(binary, live_args, capacity)
        require(after["capacity"]["host_context_bytes"] == capacity, "cache capacity changed")
        print("ROLLING_CACHE_CUTOVER_PASS", expected, "rollback", backup, flush=True)
    except BaseException:
        policy.diagnose()
        if switched:
            policy.run("systemctl", "stop", *policy.STACK)
            require(backup.is_file(), "rollback binary missing")
            os.replace(backup, binary)
        policy.run("systemctl", "start", *policy.STACK)
        policy.BUILD = OLD
        policy.ready(binary, live_args, capacity)
        print("ROLLBACK_PASS", OLD, flush=True)
        raise
    finally:
        stage.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
