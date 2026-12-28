#!/usr/bin/env python3
"""Read a stopped PID's persistent flight recorder; no private request text."""
import argparse, struct
from pathlib import Path
F=struct.Struct('<7Q4I192s')
N=65536
def read(data, at):
    head=struct.unpack_from('<Q',data,at)[0]
    out=[]
    for i in range(max(0,head-N),head):
        row=F.unpack_from(data,at+8+(i%N)*F.size)
        if row[0]==i+1:
            out.append((*row[:-1],row[-1].split(b'\0',1)[0].decode('utf-8','replace')))
    return out
def main():
    p=argparse.ArgumentParser();p.add_argument('trace',type=Path);a=p.parse_args()
    b=a.trace.read_bytes()
    assert b[:8]==b'TETHYS1\0' and len(b)==8+2*(8+N*F.size)
    api=read(b,8);gpu=read(b,16+N*F.size)
    print('API_RECORDS',len(api),'GPU_RECORDS',len(gpu),'DROPPED',sum(x[4] for x in gpu if x[9]==5))
    # Identify unmatched entry per thread/correlation, and completed GPU activities.
    pending={}
    for x in api:
        key=(x[8],x[7])
        if x[9]==1: pending[key]=x
        elif x[9]==2: pending.pop(key,None)
    def line(x):
        print('serial=%d wall_mono_ns=%d gpu_start=%d gpu_end=%d bytes=%d stream=%d event=%d corr=%d tid=%d kind=%d status=%d %s'%x)
    print('=== UNRETURNED_DRIVER_APIS ===')
    for x in list(pending.values())[-30:]: line(x)
    print('=== LAST_DRIVER_APIS ===')
    for x in api[-120:]: line(x)
    print('=== LAST_GPU_ACTIVITIES_BY_END ===')
    for x in sorted(gpu,key=lambda x:x[3])[-120:]: line(x)
if __name__=='__main__':main()
