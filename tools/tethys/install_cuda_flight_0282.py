#!/usr/bin/env python3
"""Diagnostic-only switch of the same installed 0.28.2 binary; guarded rollback."""
import argparse, fcntl, hashlib, os, pwd, shutil, subprocess as sp, types, json, signal
from pathlib import Path
HELPER_SHA='edee90005e39692a4c143e8a7b619179f5ef9ff836f40d997b3d440159d7103e'
VERSION='0.28.2-rtx3090+d7fbadb84'
OLDHASH='e7f502d5eef32906fc07180361170a32f6d8ca92e650f6757146840c7908afe8'
ROOT=Path('/var/lib/tethys-cuda-flight-0282')
BACKUP=Path('/var/backups/tethys-cuda-flight-0282')
def main():
    p=argparse.ArgumentParser();p.add_argument('--checkout',type=Path,required=True)
    s=p.add_mutually_exclusive_group(required=True);s.add_argument('--apply',action='store_true');s.add_argument('--remove',action='store_true')
    a=p.parse_args()
    assert os.geteuid()==0
    base=a.checkout.resolve()/'deploy_0282.py'
    raw=base.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=HELPER_SHA: raise RuntimeError('unexpected deployment helper')
    d=types.ModuleType('deploy0282');d.__file__=str(base);exec(compile(raw,str(base),'exec'),d.__dict__)
    v=d.v
    def interrupted(sig,frame): raise KeyboardInterrupt('signal '+str(sig))
    for sig in (signal.SIGTERM,signal.SIGHUP): signal.signal(sig,interrupted)
    with open('/run/lock/tethys-ninfer-validation.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        v.require(v.sha(v.GUARD)==v.GUARD_HASH and all(v.active(u) for u in (*v.STACK,v.TIMER,v.DRIVER)), 'guard stack mismatch')
        v.no_recovery();v.kernel_safe()
        v.require(not (v.STATE/'pause-until').exists(),'maintenance already pending')
        args,env,cwd,exe,inv=d.live()
        v.require(v.sha(exe)==OLDHASH,'unexpected production executable')
        old=d.preflight_unit(args);capacity=v.ready(VERSION)['capacity']
        v.require(v.idle(v.ready(VERSION)) and v.idle(v.api('/v1/load',port=8081)),'production busy')
        if a.apply:
            so=a.checkout.resolve()/'cuda_flight_0282.so'
            v.require(so.is_file() and not so.is_symlink(),'compile recorder first')
            v.require(not BACKUP.exists() and not ROOT.exists() and b'CUDA_INJECTION64_PATH' not in env,'recorder already present')
            owner=pwd.getpwnam(v.prop(v.STACK[2],'User'))
            ROOT.mkdir(mode=0o755)
            trace=ROOT/'traces';trace.mkdir(mode=0o700);os.chown(trace,owner.pw_uid,owner.pw_gid)
            lib=ROOT/'flight.so';shutil.copyfile(so,lib);os.chmod(lib,0o755)
            new=old.replace(b'[Service]\n',b'[Service]\nEnvironment=CUDA_INJECTION64_PATH='+os.fsencode(lib)+b'\nEnvironment=TETHYS_CUDA_FLIGHT_DIR='+os.fsencode(trace)+b'\n',1)
            v.require(new!=old and d.unit_args(new)==args,'unexpected service layout')
            BACKUP.mkdir(mode=0o700);d.atom(BACKUP/'old.service',old,0o600);d.atom(BACKUP/'new.service',new,0o600)
            # Same executable/version; readiness also confirms the recorder actually loaded.
            wait=d.wait_ready
            def verified(version,binary,expected,capacity,seconds=900):
                wait(version,binary,expected,capacity,seconds)
                _,actual,_,_,invocation=d.live()
                if actual.get(b'CUDA_INJECTION64_PATH')==os.fsencode(lib):
                    log=v.output('journalctl','_SYSTEMD_INVOCATION_ID='+invocation,'--no-pager','-o','cat',timeout=15)
                    v.require('TETHYS_CUDA_FLIGHT_READY' in log and 'TETHYS_CUDA_FLIGHT_ERROR' not in log,'CUPTI recorder did not initialize')
            d.wait_ready=verified
            d.switch(old,new,exe,exe,args,args,VERSION,VERSION,capacity,inv)
            v.report('CUDA_FLIGHT_INSTALLED',trace)
        else:
            new=(BACKUP/'old.service').read_bytes()
            v.require(old==(BACKUP/'new.service').read_bytes(),'production unit changed')
            d.switch(old,new,exe,exe,args,args,VERSION,VERSION,capacity,inv)
            v.report('CUDA_FLIGHT_REMOVED; evidence retained',ROOT)
if __name__=='__main__':main()
