#!/usr/bin/env python3
"""Set Flash-Next 64 GiB NVMe tier and 4-hour persistent context TTL."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import shlex
import shutil
import signal
import subprocess as sp
import tempfile
import time
import urllib.request

STACK=("ninfer.service","ninfer-nvml-helper.service","ninfer-power-proxy.service")
GUARD="tethys-power-guard.timer"
UNIT=Path("/etc/systemd/system/ninfer.service")
BUILD="0.25.0-rtx3090+edd40baaf"
GIB=1024**3
NEW=65536
TTL=4

def require(ok,msg):
    if not ok: raise RuntimeError(msg)
def out(*a):
    return sp.check_output(a,text=True).strip()
def run(*a):
    sp.run(a,check=True)
def active(u):
    return out("systemctl","show","-p","ActiveState","--value",u)=="active"
def check_stack():
    require(all(active(u) for u in STACK) and active(GUARD),"incomplete guarded power stack")
def pid():
    return int(out("systemctl","show","-p","MainPID","--value",STACK[0]))
def argv(p):
    return [os.fsdecode(x) for x in (Path("/proc")/str(p)/"cmdline").read_bytes().split(b"\0") if x]
def request(path):
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open("http://127.0.0.1:8081"+path,timeout=5) as r:
        return json.load(r)
def idle(load):
    return all(load["requests"].get(k,0)==0 for k in ("running","waiting","admitted","queue_total","materializing"))
def atomic(path,data):
    st=path.stat()
    fd,tmp=tempfile.mkstemp(prefix=".nvme-resize-",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.fchown(f.fileno(),st.st_uid,st.st_gid)
            os.fchmod(f.fileno(),st.st_mode & 0o777)
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
def args_of(data):
    lines=[x for x in data.decode().splitlines() if x.startswith("ExecStart=")]
    require(len(lines)==1 and lines[0].startswith("ExecStart=:"),"unexpected ExecStart")
    return shlex.split(lines[0][len("ExecStart=:"):])
def val(a,key):
    require(a.count(key)==1 and a.index(key)+1<len(a),"missing/duplicate "+key)
    return a[a.index(key)+1]
def ready(binary,expected,capacity,seconds=1800):
    p=pid()
    require(p>0,"missing main PID")
    until=time.monotonic()+seconds
    since=None
    report=0
    while time.monotonic()<until:
        check_stack()
        require(pid()==p,"main PID changed")
        require((Path("/proc")/str(p)/"exe").resolve()==binary,"unexpected live executable")
        require(argv(p)==expected,"unexpected live argv")
        now=time.monotonic()
        try:
            ok=request("/health").get("version")==BUILD
            load=request("/v1/load") if ok else None
        except (OSError,ValueError,KeyError):
            load=None
        if load:
            require(load["model"]=="Qwen3.8-Flash-Next","unexpected model")
            cap=load["capacity"]["host_context_bytes"]
            require(capacity-2*1024**2<=cap<=capacity,"effective cache size differs from target: "+str(cap))
            if since is None:
                since=now
                print("HTTP_HEALTHY",json.dumps(load["capacity"]),flush=True)
            if now-since>=35: return load
        else:
            since=None
        if now>=report:
            print("STARTUP_WAIT",p,flush=True)
            report=now+30
        time.sleep(2)
    raise RuntimeError("HTTP readiness timeout")
def diagnose():
    sp.run(["journalctl","-u",STACK[0],"-u","tethys-power-guard.service","-n","60","--no-pager"],check=False)

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply",action="store_true")
    opt=ap.parse_args()
    require(os.geteuid()==0 and os.environ.get("SUDO_USER") not in (None,"root"),"use sudo as service owner")
    user=pwd.getpwnam(os.environ["SUDO_USER"])
    base=Path(user.pw_dir)/"inference"
    saved=base/"profiles/systemd/ninfer-0.25.0.service"
    binary=base/"backends/ninfer-0.25.0-tethys/ninfer-serve"
    require(out("systemctl","show","-p","User","--value",STACK[0])==user.pw_name,"wrong service owner")
    require(out("systemctl","show","-p","FragmentPath","--value",STACK[0])==str(UNIT),"unexpected unit")
    require(all(x.is_file() and not x.is_symlink() for x in (UNIT,saved,binary)),"unexpected profile paths")
    check_stack()
    require(request("/health").get("version")==BUILD,"unexpected version")
    load=request("/v1/load")
    require(load["model"]=="Qwen3.8-Flash-Next","Flash-Next must be active")
    require(idle(load),"wait until all requests are complete")
    old=UNIT.read_bytes()
    require(saved.read_bytes()==old,"active unit differs from saved Flash-Next profile")
    a=args_of(old)
    require(a==argv(pid()) and (Path("/proc")/str(pid())/"exe").resolve()==binary,"live command mismatch")
    for k,v in (("--host-context-mib","5120"),
                ("--context-store-max-gib","24"),("--prefill-cpu-share","0"),
                ("--max-concurrency","2"),("--max-context","524288")):
        require(val(a,k)==v,"unexpected "+k)
    require(not any(x.startswith("--cpu-verify-") for x in a),"CPU expert compute forbidden")
    require("Environment=NINFER_TETHYS_YARN_FACTOR=2" in old.decode(),"unexpected YaRN")
    old_mib=int(val(a,"--context-nvme-mib"))
    old_ttl=int(val(a,"--context-store-ttl-hours"))
    require(old_mib in (24576,65536) and old_ttl in (0,4),"unexpected cache profile")
    new=old
    expected=a[:]
    for key,before,after in (("--context-nvme-mib",old_mib,NEW),
                             ("--context-store-ttl-hours",old_ttl,TTL)):
        marker=('"'+key+'" "'+str(before)+'"').encode()
        require(new.count(marker)==1,"unexpected unit quoting: "+key)
        new=new.replace(marker,('"'+key+'" "'+str(after)+'"').encode(),1)
        expected[expected.index(key)+1]=str(after)
    require(args_of(new)==expected,"argument diff not isolated")
    oldcap=load["capacity"]["host_context_bytes"]
    require(old_mib*1024**2-2*1024**2<=oldcap<=old_mib*1024**2,"unexpected actual tier capacity")
    if old==new:
        print("ALREADY_CONFIGURED: 64 GiB NVMe, 4h persistent TTL",flush=True)
        return
    disk=Path(val(a,"--context-nvme-dir"))
    require(disk.is_dir(),"missing NVMe scratch directory")
    free=shutil.disk_usage(disk).free
    # The current scratch file is unlinked but still open; its allocated blocks
    # are reclaimed on stop. Check actual free space again after stopping.
    scratch_bytes=0
    for fd in (Path("/proc")/str(pid())/"fd").iterdir():
        try:
            if ".tier (deleted)" in os.readlink(fd) and str(disk)+"/" in os.readlink(fd):
                scratch_bytes=max(scratch_bytes,fd.stat().st_blocks*512)
        except OSError:
            pass
    require(free+scratch_bytes>=128*GIB,"insufficient disk headroom for 64 GiB tier (half-free cap)")
    print("LIVE_CACHE_BYTES",load["occupancy"]["host_context_bytes"],oldcap,flush=True)
    print("PLAN: NVMe tier",old_mib,"->",NEW,"MiB; persistent TTL",old_ttl,"->",TTL,"hours",flush=True)
    print("PLAN: RAM 5 GiB, persistent store 24 GiB unchanged; expired persistent sessions may be deleted",flush=True)
    print("FREE_DISK_GIB",round(free/GIB,2),flush=True)
    print("PLAN: update active AND saved Flash-Next units; keep other profiles and all caches",flush=True)
    if not opt.apply:
        print("PLAN_PASS",flush=True)
        return
    require(idle(request("/v1/load")),"new active request; retry later")
    backup=Path(tempfile.mkdtemp(prefix="ninfer-nvme-resize-",dir="/root"))
    shutil.copy2(UNIT,backup/"ninfer.service")
    shutil.copy2(saved,backup/"saved-flash.service")
    (backup/"load-before.json").write_text(json.dumps(load,indent=2)+"\n")
    def abort(signum,frame):
        raise KeyboardInterrupt("signal "+str(signum))
    for sig in (signal.SIGTERM,signal.SIGHUP):
        signal.signal(sig,abort)
    try:
        run("systemctl","stop",*STACK)
        require(shutil.disk_usage(disk).free>=128*GIB,"insufficient disk after scratch release")
        atomic(UNIT,new)
        atomic(saved,new)
        run("systemctl","daemon-reload")
        run("systemctl","start",*STACK)
        after=ready(binary,expected,64*GIB)
        (backup/"load-after.json").write_text(json.dumps(after,indent=2)+"\n")
        print("NVME_TTL_PASS",after["capacity"]["host_context_bytes"],"ttl_hours",TTL,"backup",backup,flush=True)
    except BaseException:
        diagnose()
        print("RESIZE_FAILED: restoring prior profile; expired caches cannot be restored",flush=True)
        run("systemctl","stop",*STACK)
        atomic(UNIT,old)
        atomic(saved,old)
        run("systemctl","daemon-reload")
        run("systemctl","start",*STACK)
        ready(binary,a,old_mib*1024**2)
        print("ROLLBACK_PASS",backup,flush=True)
        raise
if __name__=="__main__":
    main()
