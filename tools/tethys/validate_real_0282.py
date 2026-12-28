#!/usr/bin/env python3
"""Real Flash-Next regression gate on the pinned SM70 candidate; never installs it."""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import signal
import subprocess as sp
import tempfile
import types

# Reuse the exact already exercised maintenance and rollback implementation.
BASE_HASH = '4996b9e8f22b7021a4a0e180b10de85c3c8052b564932ab16e7956c4c8e8fd20'
BASE_PATH = Path(__file__).with_name('validate_gpu_0282.py')
source = BASE_PATH.read_bytes()
if hashlib.sha256(source).hexdigest() != BASE_HASH:
    raise RuntimeError('synthetic validation helper hash mismatch')
v = types.ModuleType('validate_gpu_0282')
exec(compile(source, str(BASE_PATH), 'exec'), v.__dict__)

MODEL = 'qwen4exp-iq2xs-mtp-vision.ninfer'
SUFFIXES = ('', '.part-0001', '.ngram')
PAUSE_MINUTES = 85
# The graph test compares eager/plain tokens against MTP7 after injected graph OOM.
# Lanes exercises MTP7 (including the wide-row fallback), cache resume and cancellation.
TESTS = (
    ('graph-oom-mtp7', 'tests/ninfer_tethys_tests',
     ('ninfer_qwen4_exp_engine_real_test','--graph-oom-recovery','--mtp'), 1200),
    ('lanes-cache-mtp7', 'tests/ninfer_qwen4_exp_lanes_real_test',
     ('--exact','--mtp','7','--cache','--max-context','16384','--generate','96'), 1800),
)


def inventory(owner):
    model = Path(owner.pw_dir)/'inference/models/flash-next'/MODEL
    assets = tuple(Path(str(model)+s) for s in SUFFIXES)
    for p in assets:
        v.require(p.is_file() and p.stat().st_size > 4096, 'missing model asset: '+str(p))
        v.require(p.resolve().parent == model.parent.resolve(),
                  'model asset escapes reviewed models directory: '+str(p))
    # Confirm the live model and the YaRN setting before touching the old stack.
    proc = Path('/proc')/v.prop(v.STACK[2], 'MainPID')
    args = [os.fsdecode(x) for x in (proc/'cmdline').read_bytes().split(b'\0') if x]
    env = dict(x.split(b'=', 1) for x in (proc/'environ').read_bytes().split(b'\0') if b'=' in x)
    v.require(str(model) in args, 'live artifact differs from test inventory')
    v.require(env.get(b'NINFER_TETHYS_YARN_FACTOR') == b'2', 'live YaRN 2 not verified')
    registered = env.get(b'NINFER_TETHYS_REGISTERED_HOST', b'0')
    v.require(registered in (b'0', b'1'), 'unknown production host allocation mode')
    return assets, registered == b'1'


def verify_readonly(assets):
    # systemd's service-specific mount namespace makes model files read-only even
    # though the original production unit can still use its usual filesystem.
    for p in assets:
        v.require(os.statvfs(p).f_flag & os.ST_RDONLY,
                  'model assets are not mounted read-only; use documented systemd-run property')


def setup(checkout, owner, assets):
    scratch = Path(tempfile.mkdtemp(prefix='validation-real-0282-', dir=checkout))
    os.chown(scratch, owner.pw_uid, owner.pw_gid)
    model = scratch/MODEL
    for p, suffix in zip(assets, SUFFIXES):
        (Path(str(model)+suffix)).symlink_to(p)
    v.report('SCRATCH', scratch)
    return scratch, model


def test_args(owner, scratch, model, registered, checkout):
    env = v.test_env(owner, scratch, registered)
    env.update(NINFER_TETHYS_YARN_FACTOR='2', NINFER_TEST_QWEN4EXP_ARTIFACT=str(model),
               NINFER_TEST_QWEN4EXP_RECOVERY_PROMPT=str(checkout/'tests/fixtures/qwen4_exp/ppl_tokens-chat.ids'))
    return env


def run_test(owner, build, scratch, env, case):
    name, binary, args, timeout = case
    v.require(v.stopped(), 'production unexpectedly restarted')
    v.no_recovery()
    v.empty_gpu()
    v.kernel_safe()
    v.report('REAL_TEST_BEGIN', name, v.gpu_info())
    # Line-buffer C stdio (graph test emits its detailed output late otherwise).
    proc = sp.Popen(['/usr/bin/stdbuf','-oL','-eL',str(build/binary),*args],
                    cwd=scratch, env=env, start_new_session=True, **v.user_args(owner))
    try:
        code = proc.wait(timeout=timeout)
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=15)
        except sp.TimeoutExpired:
            v.report('TEST_PROCESS_NOT_EXITED', proc.pid)
        raise
    v.require(code == 0, f'{name} exit={code}; not a pass')
    v.empty_gpu()
    v.kernel_safe()
    v.report('REAL_TEST_PASS', name)


def execute(checkout, owner, build, exe, invocation, assets, registered):
    verify_readonly(assets)
    scratch, model = setup(checkout, owner, assets)
    env = test_args(owner, scratch, model, registered, checkout)
    def still_idle():
        return (v.prop(v.STACK[2], 'InvocationID') == invocation and
                v.idle(v.ready(v.OLD)) and v.idle(v.api('/v1/load', port=8081)))
    v.require(still_idle(), 'production changed during preflight')
    try:
        v.control('python3', str(v.GUARD), '--pause-minutes', str(PAUSE_MINUTES), timeout=45)
        v.require(still_idle(), 'new request arrived; retry later')
    except BaseException:
        if (v.STATE/'pause-until').exists():
            v.resume()
        raise
    try:
        v.control('systemctl', 'stop', *v.STACK)
        v.require(v.stopped(), 'stack did not stop')
        v.empty_gpu()
        for case in TESTS:
            run_test(owner, build, scratch, env, case)
    finally:
        v.restore(exe)
    v.report('TETHYS_0282_REAL_GPU_PASS')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout', type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--check', action='store_true')
    group.add_argument('--run', action='store_true')
    args = parser.parse_args()
    checkout = args.checkout.resolve(strict=True)
    v.require(os.geteuid() == 0, 'root required')
    with open('/run/lock/tethys-ninfer-validation.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = v.preflight(checkout)
        assets, registered = inventory(result[0])
        v.require(Path('/usr/bin/stdbuf').is_file(), 'missing stdbuf')
        v.require((checkout/'tests/fixtures/qwen4_exp/ppl_tokens-chat.ids').is_file(), 'missing test prompt')
        v.report('MODEL_ASSETS', [(p.name,p.stat().st_size) for p in assets],
                 'registered='+str(int(registered)))
        v.report('PLAN: real MTP7 graph recovery and two-lane 16K envelope with prefix reuse/cancel; restore old production; no install')
        if args.check:
            return
        def interrupted(signum, _frame):
            raise KeyboardInterrupt(f'signal {signum}')
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, interrupted)
        execute(checkout, *result, assets, registered)


if __name__ == '__main__':
    main()
