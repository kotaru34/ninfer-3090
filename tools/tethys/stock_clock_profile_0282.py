#!/usr/bin/env python3
"""Retain the deployed NInfer and model/cache; remove the V100 custom high-clock profile."""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import signal
import stat
import time
import types

VERSION='0.28.2-rtx3090+d7fbadb84'
STOCK_SHA='efdd6449eea894e3482e1eaa9343dcc9a6be2f3c8b67af4f831bc60dbc43fede'
DEPLOY_SHA='edee90005e39692a4c143e8a7b619179f5ef9ff836f40d997b3d440159d7103e'
ENGINE_SHA='e7f502d5eef32906fc07180361170a32f6d8ca92e650f6757146840c7908afe8'
BOOT=Path('/usr/local/libexec/tethys-nvdriver/boot-service.sh')
BACKUP=Path('/var/backups/tethys-v100-stock-clock-0282')
PARAM=Path('/sys/module/nvidia_rs/parameters')
BACKEND=Path('/opt/ninfer-power/rust_clock_backend.py')
ACCEPTED={
    '985ea2bb8f069d21064f859440a8382c78cb4c841d17b66875baf19c9126de69',
    '07d60359a48d6a4e5722022a7205fe09447ed53621106629d9afb406e1c9bb3e',
}
def sha(data): return hashlib.sha256(data).hexdigest()
def load_helper(checkout):
    p=checkout/'deploy_0282.py'; raw=p.read_bytes()
    if sha(raw)!=DEPLOY_SHA: raise RuntimeError('Unexpected maintenance helper; no changes made')
    d=types.ModuleType('deploy0282');d.__file__=str(p);exec(compile(raw,str(p),'exec'),d.__dict__)
    return d

def query(v):
    row=v.output('nvidia-smi','-i','0','--query-gpu=name,pstate,clocks.sm,clocks.mem,ecc.errors.corrected.volatile.total,ecc.errors.uncorrected.volatile.total','--format=csv,noheader,nounits',timeout=10)
    name,ps,sm,mem,sbe,dbe=[x.strip() for x in row.split(',')]
    v.require('Tesla V100' in name and int(dbe)==0,'unexpected GPU or uncorrected ECC error')
    return ps,int(sm),int(mem),int(sbe),int(dbe)

def verify(v):
    # The accepted boot procedure requires actual NVML readback, not just sysfs requests.
    consecutive=0
    for i in range(20):
        r=query(v)
        if r[0]=='P0' and r[1]==1380 and r[2] in (877,878) and r[3:]==(0,0):
            consecutive+=1
            if consecutive>=2: return r
        else: consecutive=0
        time.sleep(1)
    raise RuntimeError(f'Conservative clock readback not verified: {r}')

def main():
    p=argparse.ArgumentParser();p.add_argument('--checkout',type=Path,required=True)
    a=p.parse_args()
    if os.geteuid()!=0: raise RuntimeError('Run using sudo')
    checkout=a.checkout.resolve(strict=True);d=load_helper(checkout);v=d.v
    proposed=(checkout/'boot_stock_0282.sh').read_bytes()
    v.require(sha(proposed)==STOCK_SHA,'Stock boot script hash mismatch')
    v.control('bash','-n',str(checkout/'boot_stock_0282.sh'))
    for sig in (signal.SIGTERM,signal.SIGHUP):
        signal.signal(sig,lambda s,f: (_ for _ in ()).throw(KeyboardInterrupt(s)))
    with open('/run/lock/tethys-ninfer-validation.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        v.require(BOOT.is_file() and not BOOT.is_symlink() and BOOT.stat().st_uid==0
                  and not BOOT.stat().st_mode&(stat.S_IWGRP|stat.S_IWOTH),'unexpected boot file')
        original=BOOT.read_bytes()
        v.require(sha(original) in ACCEPTED|{STOCK_SHA},'Boot script differs from reviewed profiles; no changes made')
        v.require(v.sha(v.GUARD)==v.GUARD_HASH and all(v.active(u) for u in (*v.STACK,v.TIMER,v.DRIVER)),
                  'Guarded production stack mismatch; no changes made')
        v.no_recovery();v.kernel_safe()
        v.require(not (v.STATE/'pause-until').exists(),'Existing maintenance pause; no changes made')
        args,env,_,exe,inv=d.live()
        v.require(v.sha(exe)==ENGINE_SHA and b'CUDA_INJECTION64_PATH' not in env,'Unexpected engine or CUDA injection')
        unit=d.preflight_unit(args);load=v.ready(VERSION)
        v.require(v.idle(load) and v.idle(v.api('/v1/load',port=8081)),'Production busy; stop new chats before retry')
        v.require(Path('/sys/bus/pci/devices/0000:01:00.0/driver').resolve().name=='nvidia_rs','Unexpected driver')
        v.require(not (PARAM/'v100_hbm_ndiv_map').read_text().strip(),'Unexpected per-GPU HBM override')
        hbm=(PARAM/'v100_hbm_ndiv').read_text().strip();gpc=(PARAM/'v100_p0_gpc_ndiv').read_text().strip()
        v.require(hbm in ('0','82') and gpc in ('184','204'),'Unexpected clock profile; no changes made')
        v.report('CURRENT_CLOCKS',query(v),'HBM_NDIV',hbm,'GPC_NDIV',gpc)
        if (hbm,gpc)==('0','184') and original==proposed:
            v.report('ALREADY_CONSERVATIVE');return
        if original!=proposed:
            v.require(not BACKUP.exists(),'Previous profile backup exists; inspect before retry')
            BACKUP.mkdir(mode=0o700);d.atom(BACKUP/'boot-service.sh',original,0o700)
        stopped=False
        try:
            v.pause()
            v.require(d.live()[4]==inv and d.UNIT.read_bytes()==unit and v.idle(v.ready(VERSION))
                      and v.idle(v.api('/v1/load',port=8081)),'Production changed or busy')
            stopped=True
            d.safe_stop()
            v.control('python3',str(BACKEND),'active',timeout=20)
            # No CUDA contexts remain; use the existing reviewed runtime module parameters.
            (PARAM/'v100_hbm_ndiv').write_text('0\n')
            (PARAM/'v100_p0_gpc_ndiv').write_text('184\n')
            verified=verify(v)
            v.report('CONSERVATIVE_CLOCKS_VERIFIED',verified)
            if original!=proposed: d.atom(BOOT,proposed,0o755)
            v.control('systemctl','start',*v.STACK)
            d.wait_ready(VERSION,exe,args,load['capacity'],seconds=240)
            v.require((PARAM/'v100_hbm_ndiv').read_text().strip()=='0' and
                      (PARAM/'v100_p0_gpc_ndiv').read_text().strip()=='184','Clock target changed after startup')
            v.report('STOCK_CLOCK_PROFILE_PASS','HBM 877.5 MHz, GPC 1380 MHz, idle 135 MHz')
        except BaseException:
            if stopped:
                # Do not silently restore the potentially unstable overclock or leave a partial stack.
                v.report('PROFILE_SWITCH_FAILED: stopping stack; clock/boot state retained for inspection')
                v.control('systemctl','stop',*v.STACK,timeout=180)
            raise
        finally:
            if (v.STATE/'pause-until').exists(): v.resume()

if __name__=='__main__':main()
