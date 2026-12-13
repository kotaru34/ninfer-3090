#!/usr/bin/env python3
"""Local, guarded cutover of the validated Tethys 0.25 SM70 binary. No remote actions."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess as sp
import time
import urllib.request

UNIT = "ninfer.service"
PIN = "177733e6a57a1c2c3612b9a1479b60abaa34cc27e9a1dbb810c4c9c333ccc360"
MODEL = "qwen4exp-iq2xs-mtp-vision.ninfer"
GIB = 1024**3

def run(*a, **kw):
    return sp.run(a, check=True, text=True, **kw)

def out(*a):
    return sp.check_output(a, text=True).strip()

def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)

def digest(p):
    h = hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda: f.read(1024**2), b""):
            h.update(b)
    return h.hexdigest()

def option(a, key):
    hits = []
    for i, x in enumerate(a):
        if x == key:
            require(i+1 < len(a) and not a[i+1].startswith("--"), "missing value: "+key)
            hits.append((i, i+1, a[i+1]))
        elif x.startswith(key+"="):
            hits.append((i, i, x.split("=", 1)[1]))
    require(len(hits)<=1, "duplicate option: "+key)
    return hits[0] if hits else None

def value(a, key, default=None):
    v = option(a, key)
    return v[2] if v else default

def change(a, key, val):
    v = option(a, key)
    if not v:
        a.extend([key, str(val)])
    elif v[0] == v[1]:
        a[v[0]] = key+"="+str(val)
    else:
        a[v[1]] = str(val)

def health(port):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%s/health" % port, timeout=3) as r:
            return r.status == 200
    except Exception:
        return False

def pid():
    return int(out("systemctl", "show", "-p", "MainPID", "--value", UNIT))

def wait_ready(port, binary, seconds=240):
    until = time.monotonic()+seconds
    while time.monotonic()<until:
        p = pid()
        if p > 0 and health(port):
            try:
                if Path("/proc/%d/exe" % p).resolve() == binary.resolve():
                    return
            except OSError:
                pass
        time.sleep(2)
    raise RuntimeError("readiness timeout: "+str(binary))

def quote(s):
    # systemd double quoted argument, literal percent, ExecStart=: disables $ expansion.
    require(not any(ord(c)<32 for c in s), "control character in argument")
    return '"'+s.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")+'"'

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--prune-old", action="store_true",
                    help="irreversibly delete ONLY two obsolete pre-0.23 context stores")
    ap.add_argument("--store-max-gib", type=int)
    ap.add_argument("--nvme-mib", type=int)
    opt = ap.parse_args()
    require(os.geteuid()==0 and os.environ.get("SUDO_USER") not in (None,"root"),
            "run with sudo as the service owner")
    require(not opt.prune_old or opt.apply, "--prune-old requires --apply")
    user = pwd.getpwnam(os.environ["SUDO_USER"])
    home = Path(user.pw_dir)
    require(out("systemctl","show","-p","User","--value",UNIT)==user.pw_name,
            "unexpected service owner")
    base = home/"inference"
    old = base/"ninfer-v100-linux-x64-0.20.0-rtx3090"
    new = base/"backends/ninfer-0.25.0-tethys/ninfer-serve"
    current = base/"current"
    model = base/"models/flash-next"/MODEL
    cache = home/".cache/ninfer/context-store"
    drop = Path("/etc/systemd/system/ninfer.service.d/99-zz-tethys-025.conf")
    require(not drop.exists(), "0.25 drop-in already exists; inspect before retry")
    require(not current.exists() or current.is_symlink(), "current is not a symlink")
    old_link = os.readlink(current) if current.is_symlink() else None
    if old_link is not None:
        require(current.resolve()==(base/"backends/ninfer-0.23.0-tethys").resolve(),
                "unexpected current target")
    p = pid()
    require(p>0 and out("systemctl","is-active",UNIT)=="active","0.23 must be running")
    proc = Path("/proc")/str(p)
    old_exe = (proc/"exe").resolve()
    require(old_exe in (old/"ninfer-serve-v0.23.0-tethys",
                        base/"backends/ninfer-0.23.0-tethys/ninfer-serve"),
            "unexpected live executable: "+str(old_exe))
    cwd = (proc/"cwd").resolve()
    a = [os.fsdecode(x) for x in (proc/"cmdline").read_bytes().split(b"\0") if x]
    env = dict(x.split(b"=",1) for x in (proc/"environ").read_bytes().split(b"\0") if b"=" in x)
    require(env.get(b"NINFER_TETHYS_YARN_FACTOR")==b"2","live YaRN != 2")
    require(value(a,"--max-context")=="524288" and value(a,"--max-concurrency")=="2",
            "unexpected live context/concurrency")
    require(value(a,"--kv-dtype")=="int8" and "--vision" in a,"unexpected KV/vision")
    require(value(a,"--spec")=="mtp" and value(a,"--draft-tokens")=="7","unexpected MTP")
    port = value(a,"--port")
    require(port=="8081" and health(port),"old health unavailable")
    require(new.is_file() and digest(new)==PIN,"new binary hash mismatch")
    for suffix in ("",".part-0001",".ngram"):
        src, dst = old/"models"/(MODEL+suffix), model.parent/(MODEL+suffix)
        require(src.is_file() and dst.is_file() and os.path.samefile(src,dst),
                "model hardlink mismatch: "+str(dst))
    old_store = value(a,"--context-store")
    require(old_store and Path(old_store).resolve()==(cache/"qwen38-flash-next-yarn2-v023").resolve(),
            "unexpected live context store; no changes made")
    require(not any(x.startswith(("--context-store-peer","--context-store-remote",
                                  "--context-store-s3")) for x in a),
            "remote/peer store requires explicit migration")
    old_profile = value(a,"--config")
    require(old_profile,"missing live config")
    op = (cwd/old_profile).resolve()
    require(op==old/"profiles/qwen38-flash-next-tuned.json","unexpected profile path")
    prof = json.loads(op.read_text())
    require(not any(k.startswith(("context-store","context-nvme","expert-state")) for k in prof),
            "profile contains state settings; inspect before migration")
    newprof = base/"profiles/flash-next-yarn2.json"
    newstore = cache/"qwen38-flash-next-yarn2-v025"
    newnvme = cache/"qwen38-flash-next-yarn2-v025-nvme"
    state = home/".cache/ninfer/expert-state/v025-flash-next.expert-state"
    require(not any(x.exists() for x in (newstore,newnvme,state)),
            "new state namespace already exists; inspect before retry")
    require("--no-expert-state" not in a,"unexpected disabled expert state")
    nvme = int(value(a,"--context-nvme-mib","0"))
    sm = value(a,"--context-store-max-gib")
    require(sm is not None,"live store maximum is not explicit")
    store_gib = int(sm)
    if opt.store_max_gib is not None:
        store_gib = opt.store_max_gib
    if opt.nvme_mib is not None:
        nvme = opt.nvme_mib
    require(store_gib>0 and nvme>=0,"invalid disk budgets")
    # Keep every live option except specifically relocated paths, state namespaces,
    # and explicitly requested disk budget overrides.
    b = a[:]
    b[0] = str(current/"ninfer-serve")
    models = [i for i,x in enumerate(b[1:],1)
              if not x.startswith("-") and Path(x).name==MODEL]
    require(len(models)==1,"cannot uniquely identify positional model")
    b[models[0]] = str(model)
    change(b,"--config",newprof)
    change(b,"--context-store",newstore)
    change(b,"--context-nvme-dir",newnvme)
    change(b,"--expert-state",state)
    change(b,"--context-store-max-gib",store_gib)
    change(b,"--context-nvme-mib",nvme)
    # Keep the original cwd for all unrecognized relative options; explicitly
    # relocate the known model, profile, ngram and graft paths.
    ngram = value(b,"--ngram-volume")
    if ngram:
        require((cwd/ngram).resolve()==old/"models"/(MODEL+".ngram"),"unexpected ngram path")
    change(b,"--ngram-volume",model.parent/(MODEL+".ngram"))
    vectors = []
    for i,x in enumerate(b):
        if "=" in x and not x.startswith("--"):
            name,path = x.split("=",1)
            pp=(cwd/path).resolve()
            if pp.parent==old/"vectors" and pp.is_file():
                dest=base/"vectors"/pp.name
                vectors.append((pp,dest))
                b[i]=name+"="+str(dest)
    require(vectors,"could not identify live steering vector")
    # State files from 0.23 must not be used by 0.25. A default read-only
    # expert seed is left in place only if explicitly configured.
    if value(b,"--request-log-jsonl"):
        change(b,"--request-log-jsonl",base/"logs/ninfer-025.jsonl")
    free=shutil.disk_usage(base).free
    need=(store_gib+10)*GIB + nvme*1024**2
    obsolete=[cache/"qwen38-flash-next",cache/"qwen38-flash-next-yarn2"]
    print("LIVE",old_exe,flush=True)
    print("LIVE_HOST_MIB",value(a,"--host-context-mib"),"LIVE_NVME_MIB",value(a,"--context-nvme-mib"),
          "LIVE_STORE_GIB",sm,flush=True)
    print("NEW_NVME_MIB",nvme,"NEW_STORE_GIB",store_gib,
          "FREE_GIB",round(free/GIB,1),"REQUIRED_GIB",round(need/GIB,1),flush=True)
    print("MODEL",model,"PROFILE",newprof,"STORE",newstore,flush=True)
    if not opt.apply:
        print("PLAN_ONLY: no files changed; use --apply after disk preflight")
        return
    if opt.prune_old:
        for x in Path("/proc").iterdir():
            if not x.name.isdigit() or int(x.name)==p:
                continue
            try:
                exe=os.readlink(x/"exe")
            except OSError:
                continue
            require("ninfer-serve" not in Path(exe).name,
                    "another ninfer-serve process is active")
        for d in obsolete:
            if not d.exists():
                continue
            require(d.is_dir() and not d.is_symlink() and d.resolve()==d,
                    "unsafe old cache path: "+str(d))
            require(not any(str(d)==s or str(d)+"/" in s for s in a)
                    and str(d) not in op.read_text(),
                    "old store still referenced: "+str(d))
            q=sp.run(["lsof","-nP","-t","+D",str(d)],text=True,capture_output=True)
            require(q.returncode==1 and not q.stdout and not q.stderr,
                    "cannot prove old store is unused: "+str(d))
        for d in obsolete:
            if d.exists():
                print("PRUNE_OBSOLETE",d,flush=True)
                shutil.rmtree(d)
        free=shutil.disk_usage(base).free
    require(free>=need,"insufficient disk headroom; prune old caches or explicitly lower disk budgets")
    def mkdir(d):
        d.mkdir(parents=True,exist_ok=True)
        os.chown(d,user.pw_uid,user.pw_gid)
    def copy(src,dst):
        mkdir(dst.parent)
        if dst.exists():
            require(dst.is_file() and not dst.is_symlink() and digest(src)==digest(dst),
                    "existing destination differs: "+str(dst))
        else:
            shutil.copy2(src,dst)
            os.chown(dst,user.pw_uid,user.pw_gid)
    copy(op,newprof)
    for src,dst in vectors:
        copy(src,dst)
    for d in (newstore,newnvme,state.parent,base/"logs"):
        mkdir(d)
    # Keep the old cwd until the migration is accepted, so unknown relative
    # assets still resolve. Original unit and drop-ins are never edited.
    stamp=time.strftime("%Y%m%d-%H%M%S")
    backup=Path("/root")/("ninfer-cutover-"+stamp)
    backup.mkdir(mode=0o700)
    (backup/"unit.txt").write_text(out("systemctl","cat","--no-pager","--full",UNIT)+"\n")
    (backup/"argv.json").write_text(json.dumps(a,indent=2)+"\n")
    text="[Service]\nEnvironment=NINFER_TETHYS_YARN_FACTOR=2\nExecStart=\nExecStart=:"+str(current/"ninfer-serve")+" "+" ".join(quote(x) for x in b[1:])+"\n"
    def switch(target):
        tmp=base/(".current-cutover-"+str(os.getpid()))
        tmp.symlink_to(target)
        os.replace(tmp,current)
    changed=False
    try:
        run("systemctl","stop",UNIT)
        changed=True
        switch("backends/ninfer-0.25.0-tethys")
        drop.write_text(text)
        drop.chmod(0o644)
        run("systemctl","daemon-reload")
        run("systemctl","start",UNIT)
        wait_ready(port,new)
        print("CUTOVER_PASS",new,"backup",backup,flush=True)
    except BaseException:
        if changed:
            print("CUTOVER_FAILED: restoring 0.23",flush=True)
            run("systemctl","stop",UNIT)
            drop.unlink(missing_ok=True)
            if old_link is None:
                current.unlink(missing_ok=True)
            else:
                switch(old_link)
            run("systemctl","daemon-reload")
            run("systemctl","start",UNIT)
            wait_ready(port,old_exe)
            print("ROLLBACK_PASS",flush=True)
        raise

if __name__=="__main__":
    main()
