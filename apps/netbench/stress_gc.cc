// stress_gc: a best-effort antagonist with garbage-collection phases, a
// stand-in for the Caladan paper's swaptions-GC (OSDI '20, Figures 1 and 5).
//
// The paper ran PARSEC swaptions linked against the Boehm GC, which needed
// stop-the-world support in the runtime ("enable_gc"). Upstream removed that
// support in 2025 (commit 5c6ea08, "runtime: remove broken gc support"), so
// this program reproduces the same interference pattern without it:
//
//   - Mutator phase: every thread runs CPU-bound work with a tiny working set
//     (like swaptions' Monte Carlo pricing) and "allocates": it initialises a
//     few random heap objects per unit of work. Little memory bandwidth.
//   - When the threads have allocated --gc_every_mb since the last
//     collection, the world stops: every thread joins a parallel collection
//     over the whole heap, as Boehm's parallel markers do.
//       mark:  stream through the heap and visit the object each one points
//              to (random reads, prefetched for memory-level parallelism)
//       sweep: stream through the heap again, reading the mark bits and
//              relinking every unmarked object (read + write)
//     Both phases saturate DRAM bandwidth when given all the cores.
//   - Collections are driven by work, not by time. If Caladan takes cores
//     away during a collection, the collection takes longer, and with fewer
//     cores the mutators allocate more slowly, so collections come less often.
//     A real GC behaves the same way.
//
// Output:
//   - Per-thread mutator op counters in a SysV shm segment, in the same layout
//     as stress_shm (one cache line per thread), so stress_shm_query can
//     sample BE throughput: stress_shm_query KEY:FREQ_US:THREADS
//   - One stdout line per collection event, with wall-clock and TSC times:
//       clock <unix_ns> <tsc> <cycles_per_us>     (once, at start)
//       gc <n> start|mark_done|end <unix_ns> <tsc>
//
// usage: stress_gc CONFIG THREADS [--heap_mb N] [--gc_every_mb N]
//                  [--work_iters N] [--alloc_objs N] [--shmkey K]

extern "C" {
#include <base/log.h>
#include <base/time.h>
}

#include "runtime.h"
#include "sync.h"
#include "thread.h"

#include <sys/mman.h>
#include <sys/shm.h>
#include <time.h>
#include <unistd.h>

#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <iostream>
#include <string>

namespace {

constexpr size_t kObjSize = 64;            // one cache line per object
constexpr size_t kChunkObjs = 1 << 14;     // 1 MiB of objects per work chunk
constexpr int kPrefetchDist = 16;          // objects ahead in the mark loop

struct alignas(kObjSize) Obj {
  uint64_t next;  // index of the object this one points to
  uint64_t payload[7];
};
static_assert(sizeof(Obj) == kObjSize, "object must be one cache line");

enum Phase : int { kMutate = 0, kMark = 1, kSweep = 2 };

// configuration
int threads;
size_t heap_mb = 1024;
size_t gc_every_mb = 8192;
uint64_t work_iters = 2000;
uint64_t alloc_objs = 4;
key_t shmkey = 0x124;

// heap
Obj *heap;
uint8_t *marks;  // one byte per object; written by any marker thread
size_t nobjs;
size_t nchunks;

// Collector state: one word holds (collection number, phase, next chunk to
// claim), and chunks are claimed by CAS on the whole word. A thread that
// was delayed between reading the state and claiming therefore cannot
// claim work from a later phase or a later collection.
std::atomic<uint64_t> state{0};
constexpr uint64_t kIdxBits = 30;
constexpr uint64_t kIdxMask = (1ull << kIdxBits) - 1;
inline uint64_t St(uint64_t seq, int ph, uint64_t idx) {
  return (seq << 32) | (uint64_t(ph) << kIdxBits) | idx;
}
inline uint64_t StSeq(uint64_t w) { return w >> 32; }
inline int StPhase(uint64_t w) { return int((w >> kIdxBits) & 3); }
inline uint64_t StIdx(uint64_t w) { return w & kIdxMask; }

std::atomic<uint64_t> allocated{0};    // bytes since the last collection
std::atomic<size_t> done_chunks{0};    // chunks finished in the current phase
std::atomic<uint64_t> freed{0};        // sink so sweeps aren't elided

uint64_t *cnt;  // per-thread op counters, one cache line apart

uint64_t unix_ns() {
  struct timespec ts;
  clock_gettime(CLOCK_REALTIME, &ts);
  return uint64_t(ts.tv_sec) * 1000000000ull + ts.tv_nsec;
}

void log_event(uint64_t n, const char *what) {
  printf("gc %lu %s %lu %lu\n", n, what, unix_ns(), rdtsc());
  fflush(stdout);
}

uint64_t xorshift(uint64_t *s) {
  uint64_t x = *s;
  x ^= x << 13;
  x ^= x >> 7;
  x ^= x << 17;
  return *s = x;
}

void MarkChunk(size_t c) {
  size_t lo = c * kChunkObjs, hi = std::min(nobjs, lo + kChunkObjs);
  for (size_t i = lo; i < hi; i++) {
    if (i + kPrefetchDist < hi)
      __builtin_prefetch(&heap[heap[i + kPrefetchDist].next], 0, 0);
    uint64_t t = heap[i].next;
    // reading the target is what makes marking a random-access DRAM workload
    marks[t] = 1 + (heap[t].payload[0] & 1);
  }
}

void SweepChunk(size_t c) {
  size_t lo = c * kChunkObjs, hi = std::min(nobjs, lo + kChunkObjs);
  uint64_t nfreed = 0, free_head = lo;
  for (size_t i = lo; i < hi; i++) {
    if (marks[i]) {
      marks[i] = 0;
      continue;
    }
    // relink the dead object onto this chunk's free list
    heap[i].payload[0] = free_head;
    free_head = i;
    nfreed++;
  }
  freed.fetch_add(nfreed, std::memory_order_relaxed);
}

// Work through the chunks of the current phase. The thread that finishes
// the phase's last chunk advances the phase, so a phase ends only when all
// of its work is done, however many cores are still running.
void Collect() {
  while (true) {
    uint64_t w = state.load(std::memory_order_acquire);
    int ph = StPhase(w);
    if (ph == kMutate) return;
    if (StIdx(w) >= nchunks) {
      // nothing left to claim: wait for the others to finish this phase
      while (state.load(std::memory_order_acquire) == w) rt::Yield();
      continue;
    }
    if (!state.compare_exchange_weak(w, w + 1, std::memory_order_acq_rel))
      continue;
    if (ph == kMark)
      MarkChunk(StIdx(w));
    else
      SweepChunk(StIdx(w));
    if (done_chunks.fetch_add(1, std::memory_order_acq_rel) + 1 != nchunks)
      continue;
    // finished the phase's last chunk; no other claim of this phase is
    // outstanding, so the counter can be reset before the state moves on
    done_chunks.store(0, std::memory_order_relaxed);
    uint64_t n = StSeq(w);
    if (ph == kMark) {
      log_event(n, "mark_done");
      state.store(St(n, kSweep, 0), std::memory_order_release);
    } else {
      allocated.store(0, std::memory_order_relaxed);
      log_event(n, "end");
      state.store(St(n, kMutate, 0), std::memory_order_release);
      return;
    }
  }
}

void MaybeStartGC() {
  if (allocated.load(std::memory_order_relaxed) < (gc_every_mb << 20)) return;
  uint64_t w = state.load(std::memory_order_acquire);
  if (StPhase(w) != kMutate) return;
  uint64_t n = StSeq(w) + 1;
  if (!state.compare_exchange_strong(w, St(n, kMark, 0),
                                     std::memory_order_acq_rel))
    return;
  log_event(n, "start");
}

void Worker(int id) {
  uint64_t seed = 0x9E3779B97F4A7C15ull * (id + 1);
  double x = 1.0 + id;
  while (true) {
    if (StPhase(state.load(std::memory_order_acquire)) != kMutate) {
      Collect();
      continue;
    }
    // compute with a register-sized working set
    for (uint64_t i = 0; i < work_iters; i++) x = std::sqrt(x + i);
    asm volatile("" ::"x"(x));
    // allocate: initialise a few objects that point somewhere in the heap
    for (uint64_t i = 0; i < alloc_objs; i++) {
      size_t o = xorshift(&seed) % nobjs;
      heap[o].next = xorshift(&seed) % nobjs;
      heap[o].payload[0] = seed;
    }
    allocated.fetch_add(alloc_objs * kObjSize, std::memory_order_relaxed);
    cnt[id * 8]++;
    MaybeStartGC();
    rt::Yield();
  }
}

void MainHandler(void *arg) {
  int shmid = shmget(shmkey, sizeof(uint64_t) * threads * 8, 0777 | IPC_CREAT);
  if (shmid < 0) {
    perror("shmget");
    exit(1);
  }
  cnt = static_cast<uint64_t *>(shmat(shmid, nullptr, 0));
  if (cnt == reinterpret_cast<uint64_t *>(-1)) {
    perror("shmat");
    exit(1);
  }
  memset(cnt, 0, sizeof(uint64_t) * threads * 8);

  nobjs = (heap_mb << 20) / kObjSize;
  nchunks = (nobjs + kChunkObjs - 1) / kChunkObjs;
  if (nchunks >= kIdxMask) {
    fprintf(stderr, "stress_gc: heap too large\n");
    exit(1);
  }
  heap = static_cast<Obj *>(mmap(nullptr, nobjs * kObjSize,
                                 PROT_READ | PROT_WRITE,
                                 MAP_PRIVATE | MAP_ANONYMOUS | MAP_POPULATE,
                                 -1, 0));
  marks = static_cast<uint8_t *>(calloc(nobjs, 1));
  if (heap == MAP_FAILED || !marks) {
    fprintf(stderr, "stress_gc: cannot allocate a %zu MiB heap\n", heap_mb);
    exit(1);
  }
  uint64_t seed = 42;
  for (size_t i = 0; i < nobjs; i++) {
    heap[i].next = xorshift(&seed) % nobjs;
    heap[i].payload[0] = seed;
  }

  printf("clock %lu %lu %d\n", unix_ns(), rdtsc(), cycles_per_us);
  printf("config threads=%d heap_mb=%zu gc_every_mb=%zu work_iters=%lu "
         "alloc_objs=%lu shmkey=%d\n",
         threads, heap_mb, gc_every_mb, work_iters, alloc_objs, shmkey);
  fflush(stdout);

  for (int i = 0; i < threads; ++i) rt::Spawn([i]() { Worker(i); });

  rt::WaitGroup wg(1);
  wg.Wait();  // never returns
}

void Usage() {
  std::cerr << "usage: stress_gc CONFIG THREADS [--heap_mb N] "
               "[--gc_every_mb N] [--work_iters N] [--alloc_objs N] "
               "[--shmkey K]"
            << std::endl;
}

}  // anonymous namespace

int main(int argc, char *argv[]) {
  if (argc < 3) {
    Usage();
    return -EINVAL;
  }
  threads = std::stoi(argv[2], nullptr, 0);
  for (int i = 3; i < argc; i += 2) {
    std::string opt = argv[i];
    if (i + 1 >= argc) {
      Usage();
      return -EINVAL;
    }
    uint64_t v = std::stoull(argv[i + 1], nullptr, 0);
    if (opt == "--heap_mb")
      heap_mb = v;
    else if (opt == "--gc_every_mb")
      gc_every_mb = v;
    else if (opt == "--work_iters")
      work_iters = v;
    else if (opt == "--alloc_objs")
      alloc_objs = v;
    else if (opt == "--shmkey")
      shmkey = v;
    else {
      Usage();
      return -EINVAL;
    }
  }
  if (threads <= 0 || heap_mb == 0 || alloc_objs == 0) {
    Usage();
    return -EINVAL;
  }

  int ret = runtime_init(argv[1], MainHandler, NULL);
  if (ret) {
    printf("failed to start runtime\n");
    return ret;
  }
  return 0;
}
