#!/usr/bin/env python3
"""Measure and install only the Flash-Next QSA split regression fix.

Keeps the existing clocks, power guard, model configuration, MTP and all
checkpoint paths. Uses the already-reviewed 0.28.2 deployment transaction.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import signal
import statistics
import types
import uuid

BASE = '0.28.2-rtx3090+d7fbadb84'
BASE_COMMIT = 'd7fbadb8406ee8f1e360319b1f5198a558e7d8b0'
ENGINE_SHA = 'e7f502d5eef32906fc07180361170a32f6d8ca92e650f6757146840c7908afe8'
DEPLOY_SHA = 'edee90005e39692a4c143e8a7b619179f5ef9ff836f40d997b3d440159d7103e'
BACKUP = Path('/var/backups/tethys-qsa-decode-0282')
PARAM = Path('/sys/module/nvidia_rs/parameters')

def load_helper(checkout):
    path = checkout / 'deploy_0282.py'
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != DEPLOY_SHA:
        raise RuntimeError('Unexpected deployment helper; no changes made')
    d = types.ModuleType('deploy0282')
    d.__file__ = str(path)
    exec(compile(raw, str(path), 'exec'), d.__dict__)
    return d

def samples(v, version, phase, session):
    # Identical requests, same stock clocks, one lane, no tools. Warm each
    # workload once, then use the backend's raw decode intervals (not UI text).
    cases = {
        'prose': ('A technical note on distributed storage and recovery. ' * 270 +
                  '\nWrite a detailed essay about the tradeoffs in replicated storage, '
                  'at least 800 words, without a preamble.'),
        'code': ('# Reference: a typed Python module for storage request processing.\n' * 240 +
                 '\nWrite a complete Python module with classes and functions for a '
                 'durable FIFO task queue, with extensive tests. Output code only.'),
    }
    result = {}
    for name, prompt in cases.items():
        speeds = []
        for i in range(3):
            v.require(v.idle(v.ready(version)) and v.idle(v.api('/v1/load', port=8081)),
                      'Other requests running: stop new chats for the measurement')
            reply = v.api('/v1/chat/completions', {
                'model': 'Qwen3.8-Flash-Next', 'messages': [{'role': 'user', 'content': prompt}],
                'temperature': 0, 'max_tokens': 256, 'stream': False,
                'chat_template_kwargs': {'enable_thinking': False},
                'prompt_cache_key': 'tethys-qsa-ab-' + session + '-' + phase + '-' + name,
            }, timeout=120)
            t = reply['timings']
            n = t['predicted_n']
            rate = t['predicted_per_second']
            v.report('DECODE_SAMPLE', phase, name, 'warmup' if i == 0 else 'measured',
                     json.dumps({k: t.get(k) for k in ('predicted_n','predicted_per_second',
                         'predicted_ms','prompt_n','cache_n','draft_n','draft_n_accepted')}))
            if i and n >= 64 and rate > 0:
                speeds.append(rate)
        result[name] = statistics.median(speeds) if len(speeds) == 2 else None
    return result

def main():
    p = argparse.ArgumentParser()
    p.add_argument('--checkout', type=Path, required=True)
    p.add_argument('--apply', action='store_true', required=True)
    a = p.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError('Run using sudo')
    checkout = a.checkout.resolve(strict=True)
    d = load_helper(checkout)
    v = d.v
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda s, f: (_ for _ in ()).throw(KeyboardInterrupt(s)))
    with open('/run/lock/tethys-ninfer-validation.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        owner = pwd.getpwnam(v.prop(v.STACK[2], 'User'))
        user = v.user_args(owner)
        v.require(owner.pw_uid != 0 and checkout.stat().st_uid == owner.pw_uid, 'Unexpected checkout owner')
        git = ('git', '-C', str(checkout))
        commit = v.output(*git, 'rev-parse', 'HEAD', **user)
        v.require(v.output(*git, 'rev-parse', 'HEAD^', **user) == BASE_COMMIT and
                  not v.output(*git, 'status', '--porcelain', '--untracked-files=no', **user),
                  'Unexpected patch checkout')
        v.require(all(v.active(u) for u in (*v.STACK, v.TIMER, v.DRIVER)), 'Incomplete protected stack')
        guard = v.GUARD
        v.require(guard.is_file() and not guard.is_symlink() and guard.stat().st_uid == 0 and
                  not guard.stat().st_mode & 0o022, 'Unexpected guard ownership')
        v.no_recovery(); v.kernel_safe()
        v.require(not (v.STATE/'pause-until').exists(), 'Existing maintenance pause')
        v.require((PARAM/'v100_hbm_ndiv').read_text().strip() == '0' and
                  (PARAM/'v100_p0_gpc_ndiv').read_text().strip() == '184',
                  'Stock clock profile must remain active')
        args, env, cwd, oldexe, inv = d.live()
        v.require(v.sha(oldexe) == ENGINE_SHA and env.get(b'NINFER_SM70_TENSOR_CORES', b'').startswith(b'1')
                  and b'CUDA_INJECTION64_PATH' not in env, 'Unexpected engine, QSA route, or CUDA injection')
        old = d.preflight_unit(args)
        load = v.ready(BASE)
        v.require(v.idle(load) and v.idle(v.api('/v1/load', port=8081)), 'Production busy')
        candidate = checkout/'build-v100-0282/apps/ninfer-serve'
        version = '0.28.2-rtx3090+' + commit[:9]
        v.require(candidate.is_file() and not candidate.is_symlink() and
                  v.output(str(candidate), '--version', **user) == 'ninfer-serve ' + version,
                  'Build the committed patch before installation')
        effective = d.settings(oldexe, args, env, cwd, owner)
        v.require(effective.get('spec') == 'mtp' and str(effective.get('draft-tokens')) == '7',
                  'MTP7 is not active; investigate effective settings before changing the kernel')
        v.require(effective == d.settings(candidate, args, env, cwd, owner),
                  'Candidate effective settings changed')
        dest = oldexe.with_name('ninfer-serve.qsa-split-' + commit[:9])
        v.require(not dest.exists() and not BACKUP.exists(), 'Existing deployment backup; inspect before retry')
        session = uuid.uuid4().hex[:12]
        v.report('QSA_PRECHECK_PASS', 'MTP7 active; stock clocks; 24:2 SIMT split route')
        before = samples(v, BASE, 'before', session)
        v.require(v.idle(v.ready(BASE)) and v.idle(v.api('/v1/load',port=8081)), 'Production busy')
        # Preserve the old executable and its unit. All state paths remain identical.
        BACKUP.mkdir(mode=0o700)
        d.atom(BACKUP/'ninfer.service', old, 0o600)
        digest = v.sha(candidate)
        d.atom(dest, candidate.read_bytes(), 0o755)
        v.require(v.sha(dest) == digest, 'Installed binary differs')
        newargs = [str(dest), *args[1:]]
        new = d.replace_exec(old, newargs)
        d.switch(old, new, oldexe, dest, args, newargs, BASE, version,
                 load['capacity'], inv)
        v.report('QSA_DECODE_DEPLOY_PASS', version)
        # Protection is already restored; failure to measure post-deploy is not
        # evidence of a throughput gain, nor a reason to interrupt active chats.
        after = samples(v, version, 'after', session)
        summary = {k: {'before_tps': before[k], 'after_tps': after[k],
                       'ratio': after[k]/before[k] if before[k] and after[k] else None}
                   for k in before}
        d.atom(BACKUP/'measurement.json', (json.dumps(summary, indent=2)+'\n').encode(), 0o600)
        v.report('QSA_DECODE_AB', json.dumps(summary, sort_keys=True))
        v.report('QSA_DECODE_AB_COMPLETE', 'Only measured deltas are attributable to this deployment; '
                 'expert cache warmup and user scheduling still vary across runs.')

if __name__ == '__main__':
    main()
