#!/usr/bin/env python3
"""Install the already GPU-validated Flash-Next 0.28.2 build, retaining 0.25 rollback."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess as sp
import tempfile
import time
import types

BASE_SHA = '4996b9e8f22b7021a4a0e180b10de85c3c8052b564932ab16e7956c4c8e8fd20'
base_path = Path(__file__).with_name('validate_gpu_0282.py')
source = base_path.read_bytes()
if hashlib.sha256(source).hexdigest() != BASE_SHA:
    raise RuntimeError('maintenance helper hash mismatch')
v = types.ModuleType('validate_gpu_0282')
exec(compile(source, str(base_path), 'exec'), v.__dict__)
UNIT = Path('/etc/systemd/system/ninfer.service')
BACKUP = Path('/var/backups/tethys-ninfer-0282')
MODEL = 'qwen4exp-iq2xs-mtp-vision.ninfer'
MIB = 1024**2
PATH_KEYS = ('context-store','context-nvme-dir','expert-state','request-log-jsonl')
CAP_KEYS = ('max_context','max_concurrency','kv_capacity_tokens')


def live():
    pid = v.prop(v.STACK[2], 'MainPID')
    v.require(pid != '0', 'missing engine')
    proc = Path('/proc')/pid
    args = [os.fsdecode(x) for x in (proc/'cmdline').read_bytes().split(b'\0') if x]
    env = dict(x.split(b'=',1) for x in (proc/'environ').read_bytes().split(b'\0') if b'=' in x)
    return args, env, (proc/'cwd').resolve(), (proc/'exe').resolve(), v.prop(v.STACK[2],'InvocationID')


def unit_args(data):
    lines = [x for x in data.decode().splitlines() if x.startswith('ExecStart=')]
    v.require(len(lines)==1 and lines[0].startswith('ExecStart=:') and not lines[0].endswith('\\'),
              'unexpected ExecStart layout')
    return shlex.split(lines[0][len('ExecStart=:'):])


def quote(s):
    v.require(not any(ord(c)<32 for c in s), 'control character in unit argument')
    return '"' + s.replace('\\','\\\\').replace('"','\\"').replace('%','%%') + '"'


def replace_exec(data, args):
    old = data.decode()
    line = next(x for x in old.splitlines() if x.startswith('ExecStart='))
    unit_args(data)
    return old.replace(line, 'ExecStart=:'+' '.join(map(quote,args)),1).encode()


def atom(path,data,mode=0o644,uid=0,gid=0):
    fd,tmp = tempfile.mkstemp(prefix='.tethys-0282-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(data); f.flush(); os.fchmod(f.fileno(),mode)
            os.fchown(f.fileno(),uid,gid); os.fsync(f.fileno())
        os.replace(tmp,path)
        dfd = os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try: os.fsync(dfd)
        finally: os.close(dfd)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


def settings(binary, args, env, cwd, owner):
    # This upstream command parses the effective config and exits BEFORE model loading.
    # Do not log the argv or settings; they may contain private credentials.
    p = sp.run([str(binary),*args[1:],'--print-settings'],cwd=cwd,env=env,
               capture_output=True,text=True,timeout=60,**v.user_args(owner))
    v.require(p.returncode==0,'0.28.2 rejected live CLI/config (parser exit '+str(p.returncode)+')')
    return json.loads(p.stdout)


def get_path(value,cwd):
    v.require(isinstance(value,str) and bool(value),'invalid mutable path')
    path = (cwd/value).resolve()
    v.require(path.is_absolute() and path.parent.is_dir(),'missing parent for '+str(path))
    return path


def set_option(args, key, value):
    flag = '--'+key
    hits=[i for i,x in enumerate(args) if x==flag or x.startswith(flag+'=')]
    v.require(len(hits)<=1,'duplicate '+flag)
    if not hits: args.extend([flag,str(value)])
    elif args[hits[0]]==flag:
        i=hits[0]; v.require(i+1<len(args) and not args[i+1].startswith('--'),'missing '+flag)
        args[i+1]=str(value)
    else: args[hits[0]]=flag+'='+str(value)


def plan(args, effective, cwd, home, binary):
    v.require(str(home/'inference/models/flash-next'/MODEL) in args,'unexpected live artifact')
    v.require(str(effective.get('max-context'))=='524288' and str(effective.get('max-concurrency'))=='2'
              and str(effective.get('spec'))=='mtp' and str(effective.get('draft-tokens'))=='7'
              and effective.get('kv-dtype')=='int8' and str(effective.get('prefill-cpu-share'))=='0'
              and not effective.get('cpu-verify-misses'),'unexpected 512K/MTP7/GPU-only profile')
    v.require(not any(k.startswith(('context-store-peer','context-store-s3','context-store-remote'))
                      for k in effective),'remote/shared checkpoint store not reviewed')
    v.require(not effective.get('no-expert-state'),'unexpected disabled expert state')
    v.require(all(k in effective for k in PATH_KEYS[:3]),'mutable state paths must be explicit')
    out = args[:]; out[0] = str(binary)
    # Older server has no implicit tuned profile. Do not opt into new auto tuning.
    set_option(out,'profile','none')
    paths = {}
    for key in PATH_KEYS:
        if key not in effective:
            continue
        old = get_path(effective[key],cwd)
        new = old.with_name(old.name+'.v0282')
        v.require(not new.exists() and not new.is_symlink(),'new state path already exists: '+str(new))
        v.require(new not in paths.values(),'duplicate target path')
        paths[key]=new
        set_option(out,key,new)
    v.require(not any(a == b or a in b.parents or b in a.parents
                      for i,a in enumerate(paths.values()) for b in list(paths.values())[i+1:]),
              'overlapping state targets')
    return out, paths


def enforce_effective(before,after,paths):
    # Relocation and no auto-tuning are the ONLY effective-option differences allowed.
    for key,value in paths.items():
        v.require(after.get(key)==str(value),'state relocation not effective: '+key)
    for k in set(before)|set(after):
        if k not in paths and k!='profile':
            v.require(before.get(k)==after.get(k),'unexpected effective option change: '+k)
    v.require(after.get('profile')=='none','unexpected tuned settings')


def preflight_unit(args):
    v.require(v.prop(v.STACK[2],'FragmentPath')==str(UNIT) and not UNIT.is_symlink()
              and v.prop(v.STACK[2],'NeedDaemonReload')=='no','unexpected systemd unit or reload pending')
    data=UNIT.read_bytes()
    v.require(unit_args(data)==args,'live argv differs from actual unit')
    for p in v.prop(v.STACK[2],'DropInPaths').split():
        v.require(not any(x.lstrip().startswith('ExecStart=') for x in Path(p).read_text().splitlines()),
                  'ExecStart overridden by drop-in: '+p)
    return data


def prepare_binary(src,dest,owner):
    v.require(not dest.parent.exists(),'candidate installation directory already exists')
    dest.parent.mkdir(mode=0o755)
    try:
        shutil.copyfile(src,dest)
        os.chmod(dest,0o755)
        v.require(v.sha(dest)==v.HASHES['apps/ninfer-serve'],'installed binary digest mismatch')
        v.require(v.output(str(dest),'--version',**v.user_args(owner))=='ninfer-serve '+v.VERSION,
                  'installed binary version mismatch')
    except BaseException:
        dest.unlink(missing_ok=True)
        dest.parent.rmdir()
        raise


def wait_ready(version,binary,expected,capacity,seconds=900):
    deadline=time.monotonic()+seconds
    last=0
    while time.monotonic()<deadline:
        v.no_recovery()
        try:
            if all(v.active(u) for u in (*v.STACK,v.TIMER,v.DRIVER)):
                args,env,_,exe,_=live()
                v.require(exe==binary and args==expected,'unexpected active executable/argv')
                load=v.ready(version)
                if v.api('/health',port=8081).get('version')==version:
                    break
        except (OSError,ValueError,KeyError,RuntimeError,sp.SubprocessError) as exc:
            if time.monotonic()>=last:
                v.report('STARTUP_WAIT',type(exc).__name__); last=time.monotonic()+30
        time.sleep(3)
    else:
        raise RuntimeError('startup timeout: '+version)
    for k in CAP_KEYS:
        v.require(load['capacity'].get(k)==capacity.get(k),'runtime capacity changed: '+k)
    # Preserve the old effective NVMe tier, allowing slab/page alignment changes.
    v.require(load['capacity']['host_context_bytes']+2*MIB>=capacity['host_context_bytes'],
              'cache capacity regressed')
    data=v.api('/v1/chat/completions',{'model':'Qwen3.8-Flash-Next',
             'messages':[{'role':'user','content':'Reply OK.'}],'max_tokens':1,
             'temperature':0,'stream':False},timeout=60)
    v.require(data.get('choices') and data['usage']['completion_tokens']>=1,'readiness generation failed')
    v.report('HTTP_HEALTHY',version,load['capacity'])


def safe_stop():
    v.control('systemctl','stop',*v.STACK)
    v.require(v.stopped(),'stack did not stop')
    v.empty_gpu(); v.kernel_safe(); v.no_recovery()


def switch(old,new,oldexe,newexe,oldargs,newargs,oldver,newver,capacity,invocation,after_stop=None):
    v.require(UNIT.read_bytes()==old and live()[4]==invocation and v.idle(v.ready(oldver))
              and v.idle(v.api('/v1/load',port=8081)), 'production changed or busy')
    try:
        v.pause()
        v.require(live()[4]==invocation and v.idle(v.ready(oldver))
                  and v.idle(v.api('/v1/load',port=8081)), 'new request arrived')
    except BaseException:
        if (v.STATE/'pause-until').exists(): v.resume()
        raise
    try:
        safe_stop()
        if after_stop: after_stop()
        atom(UNIT,new)
        v.control('systemctl','daemon-reload')
        v.control('systemctl','start',*v.STACK)
        wait_ready(newver,newexe,newargs,capacity)
    except BaseException:
        v.report('CUTOVER_FAILED: restoring prior unit')
        # Restore the configuration even if the driver is unsafe to start.
        atom(UNIT,old)
        v.control('systemctl','daemon-reload')
        safe_stop()
        v.control('systemctl','start',*v.STACK)
        wait_ready(oldver,oldexe,oldargs,capacity)
        v.report('ROLLBACK_PASS',oldver)
        raise
    finally:
        if (v.STATE/'pause-until').exists(): v.resume()


def deploy(checkout):
    owner,build,oldexe,invocation=v.preflight(checkout)
    args,env,cwd,exe,inv=live()
    v.require(exe==oldexe and inv==invocation and env.get(b'NINFER_TETHYS_YARN_FACTOR')==b'2',
              'live executable or YaRN changed')
    old=preflight_unit(args)
    home=Path(owner.pw_dir)
    dest=home/'inference/backends/ninfer-0.28.2-tethys/ninfer-serve'
    saved=home/'inference/profiles/systemd/ninfer-0.28.2.service'
    v.require(not BACKUP.exists() and not dest.parent.exists() and not saved.exists(),
              'prior deployment files exist; inspect before retry')
    candidate=build/'apps/ninfer-serve'
    initial=args[:]
    set_option(initial,'profile','none')
    before=settings(candidate,initial,env,cwd,owner)
    newargs,paths=plan(args,before,cwd,home,dest)
    after=settings(candidate,newargs,env,cwd,owner)
    enforce_effective(before,after,paths)
    new=replace_exec(old,newargs)
    capacity=v.ready(v.OLD)['capacity']
    v.require(capacity.get('max_context')==524288 and capacity.get('max_concurrency')==2,'old capacity mismatch')
    # Candidate's NVMe scratch consumes at most half available filesystem space.
    nvme=int(before.get('context-nvme-mib',0))*MIB
    def after_stop():
        if nvme:
            free=shutil.disk_usage(paths['context-nvme-dir']).free
            v.require(free>=2*nvme,'insufficient NVMe free space after releasing old scratch; no cache deleted')
    v.report('PLAN',v.OLD,'->',v.VERSION,'isolated cache paths',*[str(p) for p in paths.values()])
    prepare_binary(candidate,dest,owner)
    BACKUP.mkdir(mode=0o700)
    atom(BACKUP/'old.service',old,0o600)
    atom(BACKUP/'new.service',new,0o600)
    atom(BACKUP/'state.json',json.dumps({'oldexe':str(oldexe),'newexe':str(dest),
         'oldsha':v.sha(oldexe),'capacity':capacity,'oldargs':args,'newargs':newargs}).encode(),0o600)
    for key,path in paths.items():
        if key in ('context-store','context-nvme-dir'):
            path.mkdir(mode=0o700); os.chown(path,owner.pw_uid,owner.pw_gid)
    switch(old,new,oldexe,dest,args,newargs,v.OLD,v.VERSION,capacity,invocation,after_stop)
    atom(saved,new,uid=owner.pw_uid,gid=owner.pw_gid)
    v.report('TETHYS_0282_DEPLOY_PASS',v.VERSION,'backup',BACKUP)


def rollback():
    v.require(BACKUP.is_dir() and not BACKUP.is_symlink(),'deployment backup missing')
    state=json.loads((BACKUP/'state.json').read_text())
    old=(BACKUP/'old.service').read_bytes(); new=(BACKUP/'new.service').read_bytes()
    oldexe=Path(state['oldexe']); newexe=Path(state['newexe'])
    v.require(v.sha(oldexe)==state['oldsha'] and v.sha(newexe)==v.HASHES['apps/ninfer-serve'],
              'rollback binary mismatch')
    v.require(v.sha(v.GUARD)==v.GUARD_HASH and all(v.active(u) for u in (*v.STACK,v.TIMER,v.DRIVER)),
              'guarded stack mismatch')
    v.no_recovery(); v.kernel_safe()
    v.require(not (v.STATE/'pause-until').exists(),'maintenance already pending')
    args,_,_,exe,inv=live()
    v.require(exe==newexe and preflight_unit(args)==new and args==state['newargs'],'candidate unit changed')
    switch(new,old,newexe,oldexe,args,state['oldargs'],v.VERSION,v.OLD,state['capacity'],inv)
    v.report('TETHYS_0282_ROLLBACK_PASS',v.OLD)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout',type=Path,required=True)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--apply',action='store_true')
    group.add_argument('--rollback',action='store_true')
    a=parser.parse_args()
    v.require(os.geteuid()==0,'root required')
    def interrupted(signum,_frame): raise KeyboardInterrupt('signal '+str(signum))
    for sig in (signal.SIGTERM,signal.SIGHUP): signal.signal(sig,interrupted)
    with open('/run/lock/tethys-ninfer-validation.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if a.apply: deploy(a.checkout.resolve(strict=True))
        else: rollback()

if __name__=='__main__': main()
