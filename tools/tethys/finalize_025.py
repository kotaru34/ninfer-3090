#!/usr/bin/env python3
"""Finalize an accepted Tethys 0.25 layout. Default: read-only plan."""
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
import tarfile
import time
import urllib.request

UNIT="ninfer.service"
STACK=(UNIT,"ninfer-nvml-helper.service","ninfer-power-proxy.service")
GUARD="tethys-power-guard.timer"
PIN="177733e6a57a1c2c3612b9a1479b60abaa34cc27e9a1dbb810c4c9c333ccc360"
OLDNAME="ninfer-v100-linux-x64-0.20.0-rtx3090"
MODEL="qwen4exp-iq2xs-mtp-vision.ninfer"
LEGACY_CONF=("90-yarn512k.conf","99-tethys-023.conf","99-zz-tethys-025.conf")
INTEGRATIONS=("zz-tethys-power-backend.conf","zzz-tethys-driver-required.conf")
PROFILES=("qwen36-35b-a3b-tuned-none.json","qwen36-35b-a3b-tuned-mtp.json",
          "qwen38-27b-tuned-none.json","qwen38-27b-tuned-mtp.json",
          "qwen38-27b-tuned-dflash2.json","qwen38-27b-int8.json","qwen38-27b-c8.json",
          "qwen38-flash-next-tuned.json")
VECTORS=("refusal-4-44.gguf","refusal.gguf","control_vector_layers.py")
META=("RELEASE_NOTES_0.20.0.md","LICENSE","VERSION","SHA256SUMS.txt",
      "run-v100.sh","THIRD_PARTY_NOTICES.txt","download-model.sh","run.sh","README.md")
WEIGHTS={
    "flash-next":(MODEL,MODEL+".part-0001",MODEL+".ngram"),
    "qwen4-35b-a3b":("qwen4_35b_a3b_q8_0_vision.ninfer",
                   "qwen4_35b_a3b_q8_0_vision.ninfer.part-0001","qwen4_35b_a3b_q8_0.ngram")
}
BINARIES={"0.20.0":"ninfer-serve","0.21.0":"ninfer-serve-v0.21.0-tethys",
          "0.23.0":"ninfer-serve-v0.23.0-tethys"}

def require(ok,msg):
    if not ok:
        raise RuntimeError(msg)

def out(*a):
    return sp.check_output(a,text=True).strip()

def run(*a):
    sp.run(a,check=True)

def digest(p):
    h=hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda:f.read(1024**2),b""):
            h.update(b)
    return h.hexdigest()

def regular(p):
    return p.is_file() and not p.is_symlink()

def line(text,key):
    hits=[l.split("=",1)[1] for l in text.splitlines() if l.startswith(key+"=") and l.split("=",1)[1]]
    require(len(hits)==1,"unexpected "+key)
    return hits[0]

def quote(s):
    require(not any(ord(c)<32 for c in s),"control character in argument")
    return '"'+s.replace("\\","\\\\").replace('"','\\"').replace("%","%%")+'"'

def health():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8081/health",timeout=3) as r:
            return r.status==200 and "edd40baaf" in json.load(r).get("version","")
    except Exception:
        return False

def pid():
    return int(out("systemctl","show","-p","MainPID","--value",UNIT))

def argv(p):
    return [os.fsdecode(x) for x in (Path("/proc")/str(p)/"cmdline").read_bytes().split(b"\0") if x]

def stack_states():
    return {u:out("systemctl","show","-p","ActiveState","--value",u) for u in STACK}

def require_stack():
    states=stack_states()
    require(all(v=="active" for v in states.values()),"incomplete power stack: "+str(states))
    require(out("systemctl","is-active",GUARD)=="active","power guard timer inactive")

def diagnostics():
    sp.run(["systemctl","status","--no-pager","-l",*STACK,GUARD],check=False)
    sp.run(["journalctl","-u",UNIT,"-u","ninfer-nvml-helper.service",
            "-u","ninfer-power-proxy.service","-u","tethys-power-guard.service",
            "-n","60","--no-pager"],check=False)

def ready(binary,cwd,args,seconds=1800):
    until=time.monotonic()+seconds
    initial_pid=pid()
    healthy_since=None
    next_report=0
    try:
        require(initial_pid>0,"server has no main PID after stack start")
        while time.monotonic()<until:
            require_stack()
            p=pid()
            require(p==initial_pid,"NInfer main PID disappeared or changed during startup")
            proc=Path("/proc")/str(p)
            require((proc/"exe").resolve()==binary.resolve(),"unexpected server executable")
            require((proc/"cwd").resolve()==cwd,"unexpected working directory")
            require(argv(p)==args,"running argv changed")
            now=time.monotonic()
            if health():
                if healthy_since is None:
                    healthy_since=now
                    print("HTTP_HEALTHY: checking full stack across guard cycles",flush=True)
                if now-healthy_since>=35:
                    return
            else:
                healthy_since=None
            if now>=next_report:
                print("STARTUP_WAIT: all three units active; PID",p,flush=True)
                next_report=now+30
            time.sleep(2)
        raise RuntimeError("0.25 HTTP readiness timeout with full stack active")
    except BaseException:
        diagnostics()
        raise

def inventory(root):
    require(root.is_dir() and not root.is_symlink(),"unsafe tree: "+str(root))
    result=set()
    for path in root.rglob("*"):
        require(not path.is_symlink() and not os.path.ismount(path),"link or mount: "+str(path))
        require(path.is_file() or path.is_dir(),"unexpected special file: "+str(path))
        if path.is_file():
            result.add(str(path.relative_to(root)))
    return result

def unused(root):
    q=sp.run(["lsof","-nP","-t","+D",str(root)],capture_output=True,text=True)
    require(q.returncode==1 and not q.stdout and not q.stderr,
            "legacy tree is still open or lsof failed: "+str(root))

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply",action="store_true",help="restart and remove verified legacy duplicates")
    opt=ap.parse_args()
    require(os.geteuid()==0 and os.environ.get("SUDO_USER") not in (None,"root"),
            "run via sudo as the service owner")
    user=pwd.getpwnam(os.environ["SUDO_USER"])
    h=Path(user.pw_dir)
    b=h/"inference"
    old=b/OLDNAME
    retired=b/".retired-019-1796459549"
    current=b/"current"
    new=b/"backends/ninfer-0.25.0-tethys/ninfer-serve"
    rollback=b/"backends/ninfer-0.23.0-tethys/ninfer-serve"
    mainunit=Path("/etc/systemd/system/ninfer.service")
    dropdir=mainunit.with_suffix(".service.d")
    prebackup=mainunit.with_suffix(".service.pre-v021")
    require(out("systemctl","show","-p","User","--value",UNIT)==user.pw_name,"wrong service user")
    require(out("systemctl","show","-p","FragmentPath","--value",UNIT)==str(mainunit),"unexpected unit fragment")
    expected={str(dropdir/x) for x in LEGACY_CONF+INTEGRATIONS}
    require(set(out("systemctl","show","-p","DropInPaths","--value",UNIT).split())==expected,
            "drop-in set changed; inspect first")
    require(set(x.name for x in dropdir.iterdir())==set(LEGACY_CONF+INTEGRATIONS),
            "unexpected files in drop-in directory")
    for f in (mainunit,*(dropdir/x for x in LEGACY_CONF+INTEGRATIONS)):
        require(regular(f),"not a regular unit file: "+str(f))
    require(current.is_symlink() and current.resolve()==new.parent,"wrong current target")
    require(regular(new) and digest(new)==PIN,"0.25 binary identity mismatch")
    require_stack()
    p=pid()
    require(p>0 and health() and (Path("/proc")/str(p)/"exe").resolve()==new,"0.25 not healthy")
    require((Path("/proc")/str(p)/"cwd").resolve()==old,"unexpected live cwd")
    live=argv(p)
    start=line((dropdir/LEGACY_CONF[2]).read_text(),"ExecStart")
    require(start.startswith(":"),"unexpected ExecStart prefix")
    require(shlex.split(start[1:])==live,"live argv differs from accepted drop-in")
    require(not any(str(old) in x or OLDNAME in x for x in live),"legacy path in live argv")
    require(all(x in live for x in ("524288","--vision","--mtp-staged-drafts","--context-nvme-dir")),"unexpected live flags")
    require("NINFER_TETHYS_YARN_FACTOR=2" in (dropdir/LEGACY_CONF[2]).read_text(),"YaRN config changed")
    for x in ("--config","--ngram-volume"):
        require(regular(Path(live[live.index(x)+1])),"missing live asset: "+x)
    require(regular(b/"vectors/refusal-4-44.gguf"),"missing graft")
    require(regular(b/"profiles/flash-next-yarn2.json"),"missing profile")
    require(OLDNAME not in (b/"profiles/flash-next-yarn2.json").read_text(),"legacy path in profile")
    wanted=set(META)|set(BINARIES.values())|{"ninfer","models/"+MODEL+".expert-state"}
    wanted|={"profiles/"+x for x in PROFILES}|{"vectors/"+x for x in VECTORS}
    pairs=[]
    for group,names in WEIGHTS.items():
        for name in names:
            src=old/"models"/name
            dst=b/"models"/group/name
            wanted.add("models/"+name)
            require(regular(src) and regular(dst) and os.path.samefile(src,dst)
                    and dst.stat().st_nlink==2,"model not exactly two hard links: "+name)
            pairs.append((src,dst))
    require(inventory(old)==wanted,"legacy inventory changed; no deletion")
    retired_files=inventory(retired)
    require(all((retired/x).stat().st_size<1024**2 for x in retired_files),
            "unexpected large retired file")
    require(all(x.startswith("profiles/") or "/" not in x for x in retired_files),
            "unexpected retired tree")
    for v,name in BINARIES.items():
        src=old/name
        dst=b/"backends"/("ninfer-"+v+"-tethys")/"ninfer-serve"
        require(regular(src) and regular(dst) and digest(src)==digest(dst),"backend mismatch: "+v)
        require(inventory(dst.parent)=={"ninfer-serve"},"unexpected backend files: "+v)
    copies=[]
    for name in PROFILES:
        dst=b/"profiles"/("flash-next-yarn2.json" if name=="qwen38-flash-next-tuned.json" else name)
        copies.append((old/"profiles"/name,dst))
    for name in VECTORS:
        copies.append((old/"vectors"/name,b/"vectors"/name))
    for src,dst in copies:
        require(not dst.is_symlink() and (not dst.exists() or (regular(dst) and digest(src)==digest(dst))),
                "destination differs: "+str(dst))
    cli=b/"tools/ninfer-cli-0.20.0"
    require(not cli.exists() and not cli.is_symlink(),"legacy CLI target already exists")
    # Keep driver and power integration drop-ins independently managed.
    original=mainunit.read_text()
    require("WorkingDirectory="+str(old) in original,"unexpected unit cwd")
    # A line-oriented replacement avoids consuming the rest of the unit.
    lines=original.splitlines()
    result=[]
    i=0
    count=0
    while i<len(lines):
        l=lines[i]
        if l.startswith("ExecStart="):
            count+=1
            while l.endswith("\\"):
                i+=1
                require(i<len(lines),"truncated unit continuation")
                l=lines[i]
            result.append("ExecStart="+start)
        elif l.startswith("WorkingDirectory="):
            result.append("WorkingDirectory="+str(b))
        else:
            result.append(l)
            if l=="Environment=NINFER_SM70_TENSOR_CORES=1":
                result.append("Environment=NINFER_TETHYS_YARN_FACTOR=2")
        i+=1
    require(count==1,"unexpected base ExecStart count")
    consolidated="\n".join(result)+"\n"
    require(OLDNAME not in consolidated,"legacy path in new unit")
    require("Environment=NINFER_TETHYS_YARN_FACTOR=2" in consolidated,"missing YaRN environment")
    oldargs=shlex.split(line((dropdir/LEGACY_CONF[1]).read_text(),"ExecStart"))
    require(oldargs[0]==str(old/"ninfer-serve-v0.23.0-tethys"),"unexpected 0.23 command")
    oldargs[0]=str(current/"ninfer-serve")
    replacements={"models/"+MODEL:str(b/"models/flash-next"/MODEL),
                  "profiles/qwen38-flash-next-tuned.json":str(b/"profiles/flash-next-yarn2.json"),
                  "uncensored=vectors/refusal-4-44.gguf":"uncensored="+str(b/"vectors/refusal-4-44.gguf")}
    require(all(k in oldargs for k in replacements),"unexpected 0.23 argument paths")
    oldargs=[replacements.get(x,x) for x in oldargs]
    rollbacktext=consolidated.replace("ExecStart="+start,"ExecStart=:"+oldargs[0]+" "+" ".join(quote(x) for x in oldargs[1:]),1)
    require(OLDNAME not in rollbacktext,"legacy path in rollback unit")
    profiles=b/"profiles/systemd"
    for path,content in ((profiles/"ninfer-0.23.0.service",rollbacktext),
                         (profiles/"ninfer-0.25.0.service",consolidated)):
        require(not path.is_symlink() and (not path.exists() or
                (regular(path) and path.read_text()==content)),
                "saved unit differs: "+str(path))
    print("PLAN: preserve 0.25 live argv, change only cwd and unit layout",flush=True)
    print("PLAN: keep power and driver drop-ins, 0.23 backend and caches",flush=True)
    print("PLAN: stop/start all three power-stack units; guard remains enabled",flush=True)
    print("PLAN: unlink six legacy weight names; retain one regular file per asset",flush=True)
    print("PLAN: retire 0.20/0.21 server binaries; retain unique 0.20 CLI in tools/",flush=True)
    print("PLAN: preserve profiles, vectors, small legacy metadata; no context-cache deletion",flush=True)
    if not opt.apply:
        print("PLAN_PASS: no changes made",flush=True)
        return
    stamp=time.strftime("%Y%m%d-%H%M%S")
    backup=Path("/root")/("ninfer-finalize-"+stamp)
    backup.mkdir(mode=0o700)
    for f in (mainunit,*(dropdir/x for x in LEGACY_CONF+INTEGRATIONS)):
        shutil.copy2(f,backup/f.name)
    if prebackup.exists():
        require(regular(prebackup),"unexpected historical service backup")
        shutil.copy2(prebackup,backup/prebackup.name)
    with tarfile.open(backup/"legacy-metadata.tar.gz","w:gz") as t:
        for name in sorted(wanted-set(BINARIES.values())-{"ninfer"}-{str(s.relative_to(old)) for s,d in pairs}):
            t.add(old/name,arcname=OLDNAME+"/"+name,recursive=False)
        t.add(retired,arcname=retired.name)
    def mkdir(path):
        path.mkdir(parents=True,exist_ok=True)
        os.chown(path,user.pw_uid,user.pw_gid)
    def save(path,text):
        path.write_text(text)
        os.chown(path,user.pw_uid,user.pw_gid)
        path.chmod(0o644)
    for src,dst in copies:
        if not dst.exists():
            mkdir(dst.parent)
            shutil.copy2(src,dst)
            os.chown(dst,user.pw_uid,user.pw_gid)
    mkdir(profiles)
    save(profiles/"ninfer-0.23.0.service",rollbacktext)
    save(profiles/"ninfer-0.25.0.service",consolidated)
    mkdir(cli.parent)
    parked=b/(".finalize-legacy-"+stamp)
    parked_retired=b/(".finalize-retired-"+stamp)
    require(not parked.exists() and not parked_retired.exists(),"quarantine already exists")
    def unitwrite(text):
        tmp=mainunit.with_suffix(".service.finalize-tmp")
        tmp.write_text(text)
        tmp.chmod(0o644)
        os.replace(tmp,mainunit)
    def abort(signum,frame):
        raise KeyboardInterrupt("signal "+str(signum))
    for sig in (signal.SIGTERM,signal.SIGHUP):
        signal.signal(sig,abort)
    try:
        run("systemctl","stop",*STACK)
        unused(old)
        unused(retired)
        old.rename(parked)
        retired.rename(parked_retired)
        unitwrite(consolidated)
        for name in LEGACY_CONF:
            (dropdir/name).unlink()
        run("systemctl","daemon-reload")
        require(set(out("systemctl","show","-p","DropInPaths","--value",UNIT).split())==
                {str(dropdir/x) for x in INTEGRATIONS},"effective integrations changed")
        require("tethys-nvdriver.service" in out("systemctl","show","-p","Requires","--value",UNIT).split(),
                "driver dependency lost")
        require("/opt/ninfer-power/rust_clock_backend.py" in out("systemctl","show","-p","ExecStartPre","--value",UNIT),
                "power preparation lost")
        run("systemctl","start",*STACK)
        ready(new,b,live)
    except BaseException:
        print("FINALIZE_FAILED: restoring prior 0.25 layout",flush=True)
        run("systemctl","stop",*STACK)
        if parked.exists():
            parked.rename(old)
        if parked_retired.exists():
            parked_retired.rename(retired)
        unitwrite(original)
        for name in LEGACY_CONF:
            shutil.copy2(backup/name,dropdir/name)
        run("systemctl","daemon-reload")
        run("systemctl","start",*STACK)
        ready(new,old,live)
        print("ROLLBACK_PASS",flush=True)
        raise
    print("SERVICE_PASS: 0.25 healthy without legacy directory",flush=True)
    # Only after the healthy restart. No rm -rf, no cache deletion. If an
    # unexpected file appeared, stop cleanup without touching the healthy unit.
    require(inventory(parked)==wanted and inventory(parked_retired)==retired_files,
            "quarantine inventory changed; cleanup incomplete")
    for src,dst in pairs:
        require(os.path.samefile(parked/src.relative_to(old),dst) and dst.stat().st_nlink==2,
                "model link changed before cleanup")
    (parked/"ninfer").rename(cli)
    for name in sorted(wanted-{"ninfer"}):
        (parked/name).unlink()
    for name in sorted(retired_files):
        (parked_retired/name).unlink()
    for root in (parked,parked_retired):
        for d in sorted((p for p in root.rglob("*") if p.is_dir()),key=lambda p:len(p.parts),reverse=True):
            d.rmdir()
        root.rmdir()
    for v in ("0.20.0","0.21.0"):
        folder=b/"backends"/("ninfer-"+v+"-tethys")
        (folder/"ninfer-serve").unlink()
        folder.rmdir()
    if prebackup.exists():
        prebackup.unlink()
    for src,dst in pairs:
        require(regular(dst) and dst.stat().st_nlink==1,"unexpected remaining model links")
        print("MODEL_SINGLE_LINK",dst,flush=True)
    require_stack()
    require(health() and not old.exists(),"final health or layout check failed")
    print("FINALIZE_PASS",backup,flush=True)

if __name__=="__main__":
    main()
