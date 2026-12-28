#!/usr/bin/env python3
"""Exclusive synthetic SM70 tests on the pinned 0.28.2 build; never installs a candidate."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import signal
import subprocess as sp
import tempfile
import time
import urllib.request

PIN = 'd7fbadb8406ee8f1e360319b1f5198a558e7d8b0'
VERSION = '0.28.2-rtx3090+d7fbadb84'
OLD = '0.25.0-rtx3090+0210032d3'
HASHES = {
    'apps/ninfer-serve': 'e7f502d5eef32906fc07180361170a32f6d8ca92e650f6757146840c7908afe8',
    'tests/ninfer_tethys_tests': '8275188b0a33854c224c43bbe7c774743e2857b0255bc092e48e9fe60ef7fb46',
    'tests/ninfer_qwen4_exp_lanes_real_test': '9d25f021a71a41325347f9ca09fd2c220bfbf380e57093b55b370990e80a51cb',
}
STACK = ('ninfer-power-proxy.service', 'ninfer-nvml-helper.service', 'ninfer.service')
TIMER = 'tethys-power-guard.timer'
DRIVER = 'tethys-nvdriver.service'
GUARD = Path('/usr/local/libexec/tethys-nvdriver/power-guard.py')
GUARD_HASH = 'ec6879ebe7208ba292281e56fabd47a921ec6804ff8dc4cb173b8ea86282516b'
STATE = Path('/run/tethys-power-guard')
# Full QSA, not --small, includes 512K and 1M envelope tests. No model loads.
TESTS = (
    ('ninfer_decode_graph_test', 120, False),
    ('ninfer_rope_test', 180, False),
    ('ninfer_qsa_test', 900, False),
    ('ninfer_qwen4_exp_nvme_tier_test', 180, False),
    ('ninfer_qwen4_exp_nvme_tier_test', 180, True),
)
COUNTS = ('admitted', 'running', 'waiting', 'paused', 'prefilling', 'decode_ready', 'materializing', 'replaying')


def require(ok, why):
    if not ok:
        raise RuntimeError(why)


def report(*parts):
    print(*parts, flush=True)


def output(*args, timeout=15, **kw):
    return sp.check_output(args, timeout=timeout, text=True, **kw).strip()


def control(*args, timeout=300):
    sp.run(args, check=True, timeout=timeout)


def prop(unit, key):
    return output('systemctl', 'show', '-p', key, '--value', unit)


def active(unit):
    return prop(unit, 'ActiveState') == 'active'


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def api(path, data=None, timeout=8, port=8080):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f'http://127.0.0.1:{port}'+path,
                                 data=None if data is None else json.dumps(data).encode(),
                                 headers={'Content-Type': 'application/json'})
    with opener.open(req, timeout=timeout) as response:
        return json.load(response)


def idle(load):
    requests = load['requests']
    return all(type(requests.get(k)) is int and requests[k] == 0 for k in COUNTS)


def ready(version):
    health = api('/health')
    load = api('/v1/load')
    require(health.get('status') == 'ok' and health.get('version') == version and
            load.get('model') == 'Qwen3.8-Flash-Next', 'unexpected production health/model/version')
    return load


def no_recovery():
    require(not (STATE/'recovery.json').exists(), 'power guard recovery/latch present; inspect before continuing')


def stopped():
    return all(prop(u, 'ActiveState') in ('inactive', 'failed') and prop(u, 'MainPID') == '0' for u in STACK)


def gpu_info():
    return output('nvidia-smi', '-i', '0', '--query-gpu=name,pstate,clocks.sm,memory.used', '--format=csv,noheader,nounits')


def empty_gpu():
    apps = output('nvidia-smi', '-i', '0', '--query-compute-apps=pid', '--format=csv,noheader,nounits')
    used = int(output('nvidia-smi', '-i', '0', '--query-gpu=memory.used', '--format=csv,noheader,nounits'))
    require(not apps and used <= 256, 'GPU still occupied; refuse concurrent load or automatic restart')


def kernel_safe():
    require(not int(Path('/proc/sys/kernel/tainted').read_text()) & (1 << 7), 'kernel oops taint set')
    log = output('journalctl', '-k', '-b', '--since=-15min', '-n', '2000', '--no-pager', timeout=10)
    require(not re.search(r'\bXid\b|AER:.*(?<!non-)(?:fatal|uncorrected)|\bOops:|BUG:|GPU.*fallen off', log, re.I),
            'recent GPU/kernel fault; automatic restart blocked')


def user_args(owner):
    return dict(user=owner.pw_uid, group=owner.pw_gid,
                extra_groups=os.getgrouplist(owner.pw_name, owner.pw_gid))


def test_env(owner, scratch, registered):
    # Explicit, clean process environment; do not inherit production cache or model options.
    return {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(scratch),
            'USER': owner.pw_name, 'TMPDIR': str(scratch), 'CUDA_VISIBLE_DEVICES': '0',
            'NINFER_TETHYS_REGISTERED_HOST': '1' if registered else '0'}


def preflight(checkout):
    require(os.geteuid() == 0, 'run using sudo/systemd-run')
    owner = pwd.getpwnam(prop(STACK[2], 'User'))
    require(owner.pw_uid != 0 and checkout.stat().st_uid == owner.pw_uid, 'unexpected owner')
    git = ('git', '-C', str(checkout))
    require(output(*git, 'rev-parse', 'HEAD', **user_args(owner)) == PIN and
            not output(*git, 'status', '--porcelain', '--untracked-files=no', **user_args(owner)), 'candidate source differs from tested pin')
    build = checkout/'build-v100-0282'
    for relative, expected in HASHES.items():
        path = build/relative
        require(path.is_file() and not path.is_symlink() and sha(path) == expected, 'candidate hash mismatch: '+relative)
    require(output(str(build/'apps/ninfer-serve'), '--version', **user_args(owner)) == 'ninfer-serve '+VERSION,
            'candidate version mismatch')
    require(GUARD.is_file() and not GUARD.is_symlink() and sha(GUARD) == GUARD_HASH,
            'installed guard differs from reviewed maintenance implementation')
    require(all(active(u) for u in (*STACK, TIMER, DRIVER)), 'incomplete guarded production stack')
    no_recovery()
    require(not (STATE/'pause-until').exists(), 'existing maintenance pause; finish that maintenance first')
    kernel_safe()
    load = ready(OLD)
    require(idle(load), 'production is busy; stop new chats/tasks and retry')
    require(idle(api('/v1/load', port=8081)), 'direct engine is busy')
    gpu = gpu_info()
    require('V100' in gpu, 'expected Tesla V100 at device 0')
    pid = prop(STACK[2], 'MainPID')
    exe = (Path('/proc')/pid/'exe').resolve(strict=True)
    invocation = prop(STACK[2], 'InvocationID')
    report('PREFLIGHT_PASS', OLD, gpu)
    return owner, build, exe, invocation


def pause():
    control('python3', str(GUARD), '--pause-minutes', '55', timeout=45)


def resume():
    no_recovery()  # never clear a newly created recovery latch
    control('python3', str(GUARD), '--resume', timeout=45)


def run_test(owner, bundle, scratch, name, seconds, registered):
    require(stopped(), 'production unexpectedly restarted; aborting GPU tests')
    no_recovery()
    empty_gpu()
    kernel_safe()
    report('GPU_TEST_BEGIN', name, 'registered='+str(int(registered)), gpu_info())
    proc = sp.Popen([str(bundle), name], cwd=scratch, env=test_env(owner, scratch, registered),
                    start_new_session=True, **user_args(owner))
    try:
        code = proc.wait(timeout=seconds)
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=15)
        except sp.TimeoutExpired:
            report('TEST_PROCESS_NOT_EXITED', proc.pid)
        raise
    require(code == 0, f'{name} exit={code} (including SKIP=77, not a pass)')
    empty_gpu()
    kernel_safe()
    report('GPU_TEST_PASS', name, 'registered='+str(int(registered)))


def wait_old(exe, seconds=900):
    until = time.monotonic()+seconds
    last = 0
    while time.monotonic() < until:
        no_recovery()
        try:
            pid = prop(STACK[2], 'MainPID')
            if all(active(u) for u in (*STACK, TIMER, DRIVER)) and pid != '0' and (Path('/proc')/pid/'exe').resolve(strict=True) == exe:
                ready(OLD)
                break
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            if time.monotonic() >= last:
                report('RESTORE_WAIT', type(exc).__name__)
                last = time.monotonic()+30
        time.sleep(3)
    else:
        raise RuntimeError('old stack did not pass readiness in time')
    # One request only: never loop inference on an unhealthy or stalled GPU.
    data = api('/v1/chat/completions', {'model':'Qwen3.8-Flash-Next', 'messages':[{'role':'user','content':'Reply OK.'}],
                                        'max_tokens':1,'temperature':0,'stream':False}, timeout=60)
    require(data.get('choices') and data['usage']['completion_tokens'] >= 1, 'old engine smoke test failed')
    report('PRODUCTION_RESTORED', OLD)


def restore(exe):
    # If a CUDA client remains or a kernel fault occurred, do not launch the model on top of it.
    # The guard is resumed in all safe maintenance-exit paths; a fresh latch is not cleared.
    try:
        no_recovery()
        require(stopped(), 'incomplete stop; inspect stack state rather than force GPU restart')
        empty_gpu()
        kernel_safe()
        control('systemctl', 'start', *STACK)
        wait_old(exe)
    finally:
        if (STATE/'pause-until').exists():
            resume()


def execute(checkout, owner, build, exe, invocation):
    scratch = Path(tempfile.mkdtemp(prefix='validation-gpu-0282-', dir=checkout))
    os.chown(scratch, owner.pw_uid, owner.pw_gid)
    report('SCRATCH', scratch)
    require(idle(ready(OLD)) and idle(api('/v1/load', port=8081)) and
            prop(STACK[2], 'InvocationID') == invocation, 'production changed during preflight')
    try:
        pause()
        # A request can arrive between checks; abort before stopping if it has.
        require(idle(ready(OLD)) and idle(api('/v1/load', port=8081)), 'new request arrived; retry later')
    except BaseException:
        if (STATE/'pause-until').exists():
            resume()
        raise
    try:
        control('systemctl', 'stop', *STACK)
        require(stopped(), 'stack did not stop')
        empty_gpu()
        # Deliberately leave driver and clock configuration unchanged. These are correctness tests.
        for name, seconds, registered in TESTS:
            run_test(owner, build/'tests/ninfer_tethys_tests', scratch, name, seconds, registered)
    finally:
        restore(exe)
    report('TETHYS_0282_SYNTHETIC_GPU_PASS')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout', type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--check', action='store_true')
    group.add_argument('--run', action='store_true')
    args = parser.parse_args()
    checkout = args.checkout.resolve(strict=True)
    require(os.geteuid() == 0, 'root required')
    with open('/run/lock/tethys-ninfer-validation.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = preflight(checkout)
        if args.check:
            report('PLAN: stop full stack only during explicit --run; 5 synthetic tests, then old production; no candidate install')
            return
        def interrupted(signum, _frame):
            raise KeyboardInterrupt(f'signal {signum}')
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, interrupted)
        execute(checkout, *result)


if __name__ == '__main__':
    main()
