#!/usr/bin/env python3
"""Stage and explicitly switch the accepted Tethys 0.25 full power stack."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import shlex
import signal
import subprocess as sp
import time
import urllib.request

STACK=("ninfer.service","ninfer-nvml-helper.service","ninfer-power-proxy.service")
GUARD="tethys-power-guard.timer"
PIN="177733e6a57a1c2c3612b9a1479b60abaa34cc27e9a1dbb810c4c9c333ccc360"
BUILD="0.25.0-rtx3090+edd40baaf"
QID="qwen4-35b-a3b-q8-native1m"
VECTOR_SHA="eba9e50324261b8769ac177c40e49f6af7c00c817f61d5835ff956f59f30c515"
UNIT=Path("/etc/systemd/system/ninfer.service")
DROPINS={"zz-tethys-power-backend.conf","zzz-tethys-driver-required.conf"}
TUNING={"kv-dtype":"int8","prefill-chunk":1024,"max-pending-requests":16,
        "pending-timeout-ms":600000,"shared-expert-stream":True,
        "gdn-head-map":True,"moe-precast-input":True}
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
        for x in iter(lambda:f.read(1024**2),b""):
            h.update(x)
    return h.hexdigest()
def regular(p):
    return p.is_file() and not p.is_symlink()
def q(s):
    s=str(s)
    require(not any(ord(c)<32 for c in s),"control character in argument")
    return '"'+s.replace("\\","\\\\").replace('"','\\"').replace("%","%%")+'"'
def request(path):
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open("http://127.0.0.1:8081"+path,timeout=4) as r:
        return json.load(r)
def active(u):
    return out("systemctl","show","-p","ActiveState","--value",u)=="active"
def check_stack():
    require(all(active(u) for u in STACK),"incomplete power stack")
    require(active(GUARD),"power guard inactive")
def get_pid():
    return int(out("systemctl","show","-p","MainPID","--value",STACK[0]))
def read_argv(pid):
    return [os.fsdecode(x) for x in (Path("/proc")/str(pid)/"cmdline").read_bytes().split(b"\0") if x]
def gpu_only(args):
    # Tethys CPU is unsuitable for routed-expert arithmetic. RAM residency,
    # CPU scheduling/tokenization and ordinary DMA remain allowed.
    require(not any(x=="--cpu-verify-misses" or x.startswith("--cpu-verify-misses=")
                    or x=="--cpu-verify-workers" or x.startswith("--cpu-verify-workers=")
                    for x in args),"CPU expert verification forbidden on Tethys")
    require(args.count("--prefill-cpu-share")==1 and
            args[args.index("--prefill-cpu-share")+1]=="0",
            "Tethys requires explicit --prefill-cpu-share 0")
def models():
    return [x["id"] for x in request("/v1/models")["data"]]
def ready(binary,base,model,expected_id=None,seconds=1800):
    p=get_pid()
    require(p>0,"server PID absent")
    until=time.monotonic()+seconds
    since=None
    report=0
    while time.monotonic()<until:
        check_stack()
        require(get_pid()==p,"server PID changed during startup")
        proc=Path("/proc")/str(p)
        require((proc/"exe").resolve()==binary,"unexpected live executable")
        require((proc/"cwd").resolve()==base,"unexpected working directory")
        live=read_argv(p)
        require(str(model) in live,"wrong live model artifact")
        gpu_only(live)
        now=time.monotonic()
        try:
            ok=request("/health").get("version")==BUILD
            ids=models() if ok else []
        except (OSError,ValueError,KeyError):
            ok=False
            ids=[]
        if ok and ids and (expected_id is None or expected_id in ids):
            if since is None:
                since=now
                print("HTTP_HEALTHY",ids,flush=True)
            if now-since>=35:
                return ids
        else:
            since=None
        if now>=report:
            print("STARTUP_WAIT",p,"all three units active",flush=True)
            report=now+30
        time.sleep(2)
    raise RuntimeError("model readiness timeout")
def diagnostics():
    sp.run(["systemctl","status","--no-pager","-l",*STACK,GUARD],check=False)
    sp.run(["journalctl","-u",STACK[0],"-u",STACK[1],"-u",STACK[2],
            "-u","tethys-power-guard.service","-n","70","--no-pager"],check=False)
def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action",choices=("plan","stage","qwen4","qwen4-vector","flash-next"))
    opt=ap.parse_args()
    require(os.geteuid()==0 and os.environ.get("SUDO_USER") not in (None,"root"),
            "run via sudo as service owner")
    user=pwd.getpwnam(os.environ["SUDO_USER"])
    h=Path(user.pw_dir)
    b=h/"inference"
    binary=b/"backends/ninfer-0.25.0-tethys/ninfer-serve"
    current=b/"current"
    profiles=b/"profiles"
    saved=profiles/"systemd"
    flash=saved/"ninfer-0.25.0.service"
    qwen=saved/"ninfer-qwen4-native-1m.service"
    qwenvec=saved/"ninfer-qwen4-native-1m-vector.service"
    vector=b/"vectors/qwen4-35b-cvec.gguf"
    config=profiles/"qwen4-native-1m.json"
    flashmodel=b/"models/flash-next/qwen4exp-iq2xs-mtp-vision.ninfer"
    model=b/"models/qwen4-35b-a3b/qwen4_35b_a3b_q8_0_vision.ninfer"
    ngram=model.parent/"qwen4_35b_a3b_q8_0.ngram"
    cache=h/".cache/ninfer"
    store=cache/"context-store/qwen4-q8-native1m-v025"
    expert=cache/"expert-state/v025-qwen4-q8.expert-state"
    log=b/"logs/qwen4-q8-native1m.jsonl"
    vector_store=cache/"context-store/qwen4-q8-native1m-vector-v025"
    vector_log=b/"logs/qwen4-q8-native1m-vector.jsonl"
    require(regular(binary) and digest(binary)==PIN,"wrong binary")
    require(current.is_symlink() and current.resolve()==binary.parent,"current must be accepted 0.25")
    require(regular(flash) and regular(UNIT),"missing saved or active unit")
    require(out("systemctl","show","-p","User","--value",STACK[0])==user.pw_name,"wrong service user")
    require(out("systemctl","show","-p","FragmentPath","--value",STACK[0])==str(UNIT),"unexpected unit")
    require(set(out("systemctl","show","-p","DropInPaths","--value",STACK[0]).split())==
            {str(UNIT.with_suffix(".service.d")/x) for x in DROPINS},"unexpected NInfer overrides")
    check_stack()
    require(request("/health").get("version")==BUILD,"accepted 0.25 not healthy")
    p=get_pid()
    require(p>0 and (Path("/proc")/str(p)/"exe").resolve()==binary,"wrong running binary")
    # Match the inventory already accepted by finalize_025. No full model rehash
    # here; size is a completeness check, not provenance or content verification.
    for f,size in ((model,32000000000),(Path(str(model)+".part-0001"),7476022016),
                   (ngram,21845827584)):
        require(regular(f) and f.stat().st_nlink==1 and f.stat().st_size==size,
                "unexpected model asset: "+str(f))
    require(regular(flashmodel),"missing Flash-Next rollback model")
    ft=flash.read_text()
    require("Environment=NINFER_TETHYS_YARN_FACTOR=2" in ft,"unexpected Flash profile")
    require(ft.count("ExecStart=")==1 and "WorkingDirectory="+str(b) in ft,
            "unexpected saved Flash unit")
    # Model-specific flags from pinned run.sh qwen4-35b-a3b/tuned.
    # No Flash-Next graft, hot embedding split, YaRN scaling, disk scratch or
    # DFlash2 drafter. Keep 1M envelope, native QSA, MTP3, BF16 HC.
    # Never offload expert arithmetic to the Tethys CPU.
    args=[str(model),"--host","127.0.0.1","--port","8081",
          "--allowed-host","bs-tethys-core","--allowed-host","bs-tethys-core.local",
          "--allowed-host","host.docker.internal","--model-id",QID,
          "--config",str(config),"--max-concurrency","1","--max-context","1048576",
          "--kv-capacity","1048576","--spec","mtp","--draft-tokens","3",
          "--mtp-joint-acceptance","--mtp-staged-drafts","--gdn-async-commit",
          "--prefill-cpu-share","0",
          "--vision","--host-context-mib","8192","--context-store",str(store),
          "--context-store-max-gib","24","--context-store-ttl-hours","0",
          "--allow-unlocked-host-memory","--ngram-volume",str(ngram),
          "--ngram-ram-mib","auto","--expert-state",str(expert),
          "--no-hc-int8","--default-max-tokens","8192","--max-output-tokens","32768",
          "--reasoning-loop","conclude","--default-thinking-budget","4096",
          "--temperature","1.0","--top-p","0.95","--top-k","20",
          "--request-log-jsonl",str(log)]
    lines=[]
    for line in ft.splitlines():
        if line.startswith("Description="):
            lines.append("Description=NInfer Qwen4-35B-A3B Q8 native 1M on Tesla V100")
        elif line.startswith("Environment=NINFER_TETHYS_YARN_FACTOR="):
            lines.append("Environment=NINFER_TETHYS_YARN_FACTOR=1")
        elif line.startswith("ExecStart="):
            lines.append("ExecStart=:"+str(current/"ninfer-serve")+" "+" ".join(q(x) for x in args))
        else:
            lines.append(line)
    qt="\n".join(lines)+"\n"
    # Separate evaluation profile, same model weights and GPU-only compute.
    va=[str(vector_store) if x==str(store) else str(vector_log) if x==str(log) else x for x in args]
    va.extend(["--graft","qwen4-cvec="+str(vector),"--default-graft","qwen4-cvec"])
    gpu_only(va)
    vt=qt.replace("ExecStart=:"+str(current/"ninfer-serve")+" "+" ".join(q(x) for x in args),
                  "ExecStart=:"+str(current/"ninfer-serve")+" "+" ".join(q(x) for x in va),1)
    require(vt!=qt,"vector command construction failed")
    # Accept only the exact old generated Qwen unit for a one-way correction.
    # This permits migration of a running/staged profile without accepting
    # arbitrary edits or falling back to CPU arithmetic on failure.
    marker=q("--prefill-cpu-share")+" "+q("0")
    require(qt.count(marker)==1,"unexpected GPU-only unit")
    legacy_qt=qt.replace(marker," ".join(q(x) for x in
                         ("--cpu-verify-misses","--cpu-verify-workers","6")),1)
    gpu_only(args)
    flash_exec=next(x for x in ft.splitlines() if x.startswith("ExecStart="))
    require(flash_exec.startswith("ExecStart=:"),"unexpected Flash ExecStart")
    gpu_only(shlex.split(flash_exec[len("ExecStart=:"):]))
    active_text=UNIT.read_text()
    require(active_text in (ft,qt,legacy_qt,vt),"active unit differs from known profiles; no changes")
    if opt.action=="qwen4-vector" or active_text==vt:
        require(regular(vector) and digest(vector)==VECTOR_SHA,"Qwen4 vector missing or SHA256 mismatch")
    old_model=flashmodel if active_text==ft else model
    old_ids=models()
    live=read_argv(p)
    require(str(old_model) in live,"active argv does not match profile")
    if active_text!=legacy_qt:
        gpu_only(live)
    else:
        print("LEGACY_CPU_PROFILE: correction required; rollback target Flash-Next",flush=True)
    require(shutil.disk_usage(b).free>=35*1024**3 or opt.action=="flash-next",
            "less than 35 GiB free for new store")
    for path,allowed in ((config,(json.dumps(TUNING,indent=2)+"\n",)),(qwen,(qt,legacy_qt))):
        require(not path.is_symlink() and (not path.exists() or
                (regular(path) and path.read_text() in allowed)),"profile conflict: "+str(path))
    require(not qwenvec.is_symlink() and (not qwenvec.exists() or
            (regular(qwenvec) and qwenvec.read_text()==vt)),"vector profile conflict")
    print("LIVE_MODEL",old_ids,flush=True)
    print("PLAN Qwen4: native 1048576, C1, MTP3, GPU-only expert compute, INT8 KV, vision",flush=True)
    print("PLAN host 8192 MiB, 24 GiB persistent store; no NVMe scratch; no graft",flush=True)
    print("PLAN separate model id, expert state, cache and measurement log",flush=True)
    if opt.action=="plan":
        print("PLAN_PASS: no changes",flush=True)
        return
    def mkdir(d):
        d.mkdir(parents=True,exist_ok=True)
        os.chown(d,user.pw_uid,user.pw_gid)
    def save(path,content):
        if not path.exists():
            path.write_text(content)
            path.chmod(0o644)
            os.chown(path,user.pw_uid,user.pw_gid)
    for d in (store,expert.parent,log.parent,saved):
        mkdir(d)
    save(config,json.dumps(TUNING,indent=2)+"\n")
    if qwen.exists() and qwen.read_text()==legacy_qt:
        tmp=qwen.with_suffix(".service.gpu-only-tmp")
        require(not tmp.exists() and not tmp.is_symlink(),"stale profile temporary file")
        save(tmp,qt)
        os.replace(tmp,qwen)
        print("UPDATED_QWEN_PROFILE_GPU_ONLY",flush=True)
    else:
        save(qwen,qt)
    if opt.action=="stage":
        print("STAGE_PASS",config,qwen,flush=True)
        return
    if opt.action=="qwen4-vector":
        mkdir(vector_store)
        save(qwenvec,vt)
    target=vt if opt.action=="qwen4-vector" else qt if opt.action=="qwen4" else ft
    target_model=flashmodel if opt.action=="flash-next" else model
    target_id=None if opt.action=="flash-next" else QID
    if active_text==target:
        print("ALREADY_ACTIVE",old_ids,flush=True)
        return
    backup=Path("/root")/("ninfer-model-switch-"+time.strftime("%Y%m%d-%H%M%S"))
    backup.mkdir(mode=0o700)
    shutil.copy2(UNIT,backup/"ninfer.service")
    def write_unit(text):
        tmp=UNIT.with_suffix(".service.switch-tmp")
        tmp.write_text(text)
        tmp.chmod(0o644)
        os.replace(tmp,UNIT)
    def abort(signum,frame):
        raise KeyboardInterrupt("signal "+str(signum))
    for sig in (signal.SIGTERM,signal.SIGHUP):
        signal.signal(sig,abort)
    try:
        run("systemctl","stop",*STACK)
        write_unit(target)
        run("systemctl","daemon-reload")
        run("systemctl","start",*STACK)
        ids=ready(binary,b,target_model,target_id)
        target_exec=next(x for x in target.splitlines() if x.startswith("ExecStart=:"))
        require(read_argv(get_pid())==shlex.split(target_exec[len("ExecStart=:"):]),"live argv differs from selected profile")
        print("MODEL_SWITCH_PASS",ids,"profile",opt.action,"backup",backup,flush=True)
    except BaseException:
        diagnostics()
        print("SWITCH_FAILED: restore previous model profile",flush=True)
        run("systemctl","stop",*STACK)
        # A failed correction must never restart the forbidden CPU profile.
        rollback_text=ft if active_text==legacy_qt else active_text
        rollback_model=flashmodel if active_text==legacy_qt else old_model
        rollback_id=None if active_text==legacy_qt else (old_ids[0] if old_ids else None)
        write_unit(rollback_text)
        run("systemctl","daemon-reload")
        run("systemctl","start",*STACK)
        ids=ready(binary,b,rollback_model,rollback_id)
        print("MODEL_ROLLBACK_PASS",ids,flush=True)
        raise
if __name__=="__main__":
    main()
