// Diagnostic-only CUPTI flight recorder, CUDA 12.9. No prompt or buffer contents.
#include <cuda.h>
#include <cupti.h>
#include <generated_cuda_meta.h>
#include <atomic>
#include <cstdlib>
#include <cstdio>
#include <cstring>
#include <cstdint>
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>
#include <time.h>

namespace {
constexpr unsigned N = 65536;
struct Rec {
    uint64_t serial, ns, start, end, extra, stream, event;
    uint32_t corr, tid, kind, status;
    char name[192];
};
static_assert(sizeof(Rec)==264);
struct Ring { uint64_t head{}; Rec rec[N]; };
struct Trace { char magic[8]; Ring api, gpu; };
Trace* trace=nullptr;
CUpti_SubscriberHandle sub{};
uint64_t clock_ns() {
    timespec t{}; clock_gettime(CLOCK_MONOTONIC,&t);
    return uint64_t(t.tv_sec)*1000000000+t.tv_nsec;
}
void put(Ring& r, Rec& x) {
    auto pos=__atomic_fetch_add(&r.head,1,__ATOMIC_RELAXED);
    auto& d=r.rec[pos%N];
    __atomic_store_n(&d.serial,0,__ATOMIC_RELAXED);
    x.serial=0;
    memcpy(reinterpret_cast<char*>(&d)+8,reinterpret_cast<char*>(&x)+8,sizeof(Rec)-8);
    __atomic_store_n(&d.serial,pos+1,__ATOMIC_RELEASE);
}
void name(Rec& r,const char* s) {
    if(s) snprintf(r.name,sizeof(r.name),"%s",s);
}
bool interesting(const char* f) {
    return f && (strstr(f,"Launch") || strstr(f,"Memcpy") || strstr(f,"Memset") ||
                 strstr(f,"Event") || strstr(f,"Synchronize") || strstr(f,"MemMap") ||
                 strstr(f,"MemUnmap") || strstr(f,"MemSetAccess"));
}
// Only inspect documented by-value driver ABI arguments for exact standard callback IDs.
void CUPTIAPI callback(void*,CUpti_CallbackDomain dom,CUpti_CallbackId id,const void* data) {
    if(!trace || dom!=CUPTI_CB_DOMAIN_DRIVER_API) return;
    auto* c=static_cast<const CUpti_CallbackData*>(data);
    if(!interesting(c->functionName)) return;
    Rec r{}; r.ns=clock_ns(); r.corr=c->correlationId;
    r.tid=static_cast<uint32_t>(syscall(SYS_gettid)); r.kind=c->callbackSite==CUPTI_API_ENTER?1:2;
    if(r.kind==2 && c->functionReturnValue) r.status=*static_cast<const CUresult*>(c->functionReturnValue);
    name(r,c->symbolName?c->symbolName:c->functionName);
    // Record stream/event dependencies and geometry, never the contents of any buffer.
    if(c->functionParams) {
        const auto* f=c->functionName;
        if(!strcmp(f,"cuEventRecord")) {
            auto* p=static_cast<const cuEventRecord_params*>(c->functionParams);
            r.stream=reinterpret_cast<uintptr_t>(p->hStream); r.event=reinterpret_cast<uintptr_t>(p->hEvent);
        } else if(!strcmp(f,"cuStreamWaitEvent")) {
            auto* p=static_cast<const cuStreamWaitEvent_params*>(c->functionParams);
            r.stream=reinterpret_cast<uintptr_t>(p->hStream); r.event=reinterpret_cast<uintptr_t>(p->hEvent);
        } else if(!strcmp(f,"cuLaunchKernel")) {
            auto* p=static_cast<const cuLaunchKernel_params*>(c->functionParams);
            r.stream=reinterpret_cast<uintptr_t>(p->hStream);
        } else if(!strcmp(f,"cuMemcpy2DAsync_v2")) {
            auto* p=static_cast<const cuMemcpy2DAsync_v2_params*>(c->functionParams);
            r.stream=reinterpret_cast<uintptr_t>(p->hStream);
            if(p->pCopy){r.start=p->pCopy->WidthInBytes;r.end=p->pCopy->Height;r.extra=r.start*r.end;}
        }
    }
    put(trace->api,r);
}
void CUPTIAPI request(uint8_t** buffer,size_t* size,size_t* max) {
    *size=256*1024; *buffer=static_cast<uint8_t*>(malloc(*size)); *max=0;
    if(!*buffer) *size=0;
}
void CUPTIAPI complete(CUcontext ctx,uint32_t sid,uint8_t* buf,size_t,size_t valid) {
    CUpti_Activity* a=nullptr;
    while(valid && cuptiActivityGetNextRecord(buf,valid,&a)==CUPTI_SUCCESS) {
        Rec r{}; r.ns=clock_ns();
        if(a->kind==CUPTI_ACTIVITY_KIND_CONCURRENT_KERNEL || a->kind==CUPTI_ACTIVITY_KIND_KERNEL) {
            auto* k=reinterpret_cast<CUpti_ActivityKernel9*>(a);
            r.kind=3; r.start=k->start; r.end=k->end; r.corr=k->correlationId;
            r.stream=k->streamId; name(r,k->name);
        } else if(a->kind==CUPTI_ACTIVITY_KIND_MEMCPY) {
            auto* k=reinterpret_cast<CUpti_ActivityMemcpy6*>(a);
            r.kind=4; r.start=k->start; r.end=k->end; r.corr=k->correlationId;
            r.stream=k->streamId; r.extra=k->bytes; r.status=k->copyKind; name(r,"MEMCPY");
        } else continue;
        put(trace->gpu,r);
    }
    size_t lost=0;
    if(cuptiActivityGetNumDroppedRecords(ctx,sid,&lost)==CUPTI_SUCCESS && lost) {
        Rec r{};r.ns=clock_ns(); r.kind=5;r.extra=lost;name(r,"DROPPED");put(trace->gpu,r);
    }
    free(buf);
}
bool check(CUptiResult r,const char* step) {
    if(r==CUPTI_SUCCESS) return true;
    fprintf(stderr,"TETHYS_CUDA_FLIGHT_ERROR %s %d\n",step,int(r));return false;
}
}
extern "C" int InitializeInjection() {
    if(trace) return 1;
    const char* dir=getenv("TETHYS_CUDA_FLIGHT_DIR");
    if(!dir) return 0;
    char path[512];
    int n=snprintf(path,sizeof(path),"%s/%ld.bin",dir,long(getpid()));
    if(n<0 || n>=int(sizeof(path))) return 0;
    int fd=open(path,O_RDWR|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW,0600);
    if(fd<0) return 0;
    if(ftruncate(fd,sizeof(Trace))!=0){close(fd);return 0;}
    void* m=mmap(nullptr,sizeof(Trace),PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);close(fd);
    if(m==MAP_FAILED) return 0;
    trace=static_cast<Trace*>(m);memcpy(trace->magic,"TETHYS1",8);
    if(!check(cuptiActivityRegisterCallbacks(request,complete),"buffers") ||
       !check(cuptiSubscribe(&sub,callback,nullptr),"subscribe") ||
       !check(cuptiEnableDomain(1,sub,CUPTI_CB_DOMAIN_DRIVER_API),"driver callbacks") ||
       !check(cuptiActivityEnable(CUPTI_ACTIVITY_KIND_CONCURRENT_KERNEL),"kernel activity") ||
       !check(cuptiActivityEnable(CUPTI_ACTIVITY_KIND_MEMCPY),"copy activity") ||
       !check(cuptiActivityFlushPeriod(100),"flush period")) return 1;
    fprintf(stderr,"TETHYS_CUDA_FLIGHT_READY %s\n",path);
    return 1;
}
