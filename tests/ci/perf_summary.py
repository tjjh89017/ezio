#!/usr/bin/env python3
"""Write a Markdown CPU profile summary of EZIO instances to stdout.

Usage: perf_summary.py [--perf PERF] [--script] [--freq HZ] [--proc-dir DIR]
                       [--folded-dir DIR] [--folded-max-mib N] <name>=<file> ...
  <file> is a perf.data file from "perf record -e cpu-clock -g -p <pid>".
  With --script, <file> is the text output of
  "perf script -F comm,pid,tid,time,ip,sym,dso" instead.
  With --proc-dir, read DIR/proc_sched_<name>_start.txt and _end.txt, the
  /proc snapshots that loopback_test.sh takes when perf starts and stops,
  and add the scheduling and process counter tables; also read
  DIR/meminfo_start.txt and DIR/meminfo_end.txt (/proc/meminfo lines at the
  start and the end of the transfer) and DIR/memavailable_kb.txt
  (MemAvailable in kB, one line per second during the transfer).
  An instance whose network thread has fewer than 1000 samples gets a
  warning line.
  --storage TEXT names the backing of the test data in the Coverage section.
  With --folded-dir, also write DIR/perf_folded_<name>.txt.gz: the folded
  stacks of all threads, one line per unique stack with its sample count,
  "comm;tid-<tid>;root frame;...;leaf frame <count>" (kernel frames end in
  "_[k]"). flamegraph.pl makes a flame graph from it without the binaries.
  A file larger than --folded-max-mib (default 20) is deleted, and the
  summary says so.

Exit status 1 when an instance has no samples or its network thread has no
samples, else 0. There is no threshold on any share.

Every perf share is a share of on-CPU samples: cpu-clock samples a thread
only while it runs on a CPU.

Network thread rule: the libtorrent network thread has no name of its own
(comm "ezio", like the main thread), so the rule does not use names. It is
the thread with the most samples whose leaf frame is in the libtorrent
shared library. The summary also prints the thread that the older rule
picks (the busiest thread with comm "ezio" that is not the main thread).
The disk workers are the threads named "ezio-aio-<i>".

Each sample goes to one category by its leaf frame (self time):
- kernel frames (the kernel image and its modules): by the system call in the call chain, in this order:
  socket send -> "kernel TCP send", socket receive -> "kernel TCP
  receive", pread -> "kernel file read (pread)", pwrite -> "kernel file
  write (pwrite)", else "kernel other". On loopback the receive processing
  of the peer often runs inside the sender's send call, so it counts as
  send.
- allocator: malloc/free and the glibc internals, operator new/delete.
- memcpy: the user-space memcpy/memmove/mempcpy variants of glibc.
- SHA: libcrypto, or a symbol with sha1/sha256/sha512 in its name.
- asio: a symbol in the boost::asio namespace.
- EZIO cache: the unified cache classes (unified_cache, cache_partition,
  cache_entry) in the ezio binary.
- other C/C++ runtime frames (pthread, libstdc++) go to the category of
  their first caller outside the runtime.
- libtorrent other, EZIO other, other library: by the shared object;
  [vdso] (user-space clock reads) is an other library.
- unknown: no symbol and no shared object.
"""
import argparse
import collections
import gzip
import io
import os
import re
import subprocess
import sys

CATEGORIES = [
    "allocator", "memcpy", "asio", "kernel TCP send", "kernel TCP receive",
    "kernel file read (pread)", "kernel file write (pwrite)", "kernel other", "SHA",
    "libtorrent other", "EZIO cache", "EZIO other", "other library", "unknown",
]
ALLOC = {
    "malloc", "free", "calloc", "realloc", "cfree", "_int_malloc", "_int_free",
    "_int_realloc", "_int_memalign", "_int_free_merge_chunk", "_int_free_create_chunk",
    "_int_free_maybe_consolidate", "malloc_consolidate", "unlink_chunk", "sysmalloc",
    "__libc_malloc", "__libc_free", "__libc_calloc", "__libc_realloc", "__libc_memalign",
    "aligned_alloc", "posix_memalign", "__posix_memalign", "memalign", "arena_get2",
    "malloc_usable_size", "__malloc_usable_size",
}
# glibc 2.43 adds numbered variants such as __libc_malloc2.
RE_ALLOC = re.compile(r"^__libc_(malloc|free|calloc|realloc|memalign)\d*$")
# perf objects in brackets that are user space, not the kernel.
USER_BRACKETS = {"[unknown]", "[vdso]", "[vsyscall]", "[heap]", "[stack]", "[anon]"}
RE_MEMCPY = re.compile(r"^_*(memcpy|memmove|mempcpy|wmemcpy)")
RE_SHA = re.compile(r"sha(1|256|512)", re.I)
RE_CACHE = re.compile(r"ezio::(unified_cache|cache_partition|cache_entry)\b")
# Kernel functions that mark the system call of a kernel sample, checked in
# this order.
KERNEL_PATHS = [
    ("kernel TCP send", {
        "tcp_sendmsg", "tcp_sendmsg_locked", "sock_sendmsg", "__sys_sendmsg",
        "___sys_sendmsg", "____sys_sendmsg", "__sys_sendto", "sock_write_iter"}),
    ("kernel TCP receive", {
        "tcp_recvmsg", "tcp_recvmsg_locked", "sock_recvmsg", "__sys_recvmsg",
        "___sys_recvmsg", "____sys_recvmsg", "__sys_recvfrom", "sock_read_iter"}),
    ("kernel file read (pread)", {
        "__x64_sys_pread64", "ksys_pread64", "__x64_sys_preadv", "__x64_sys_preadv2",
        "do_preadv"}),
    ("kernel file write (pwrite)", {
        "__x64_sys_pwrite64", "ksys_pwrite64", "__x64_sys_pwritev", "__x64_sys_pwritev2",
        "do_pwritev"}),
]
RUNTIME = ("libc.so", "libc-", "libstdc++", "libgcc_s", "libpthread", "ld-linux", "libm.so")
GRPC_PREFIX = ("grpc", "event_engine", "timer_manager", "resolver-execut", "default-executo",
               "global-executo")
RE_HEAD = re.compile(r"^\s*(.*?)\s+(\d+)/(\d+)(?:\s+([\d.]+):)?\s*$")
RE_FRAME = re.compile(r"^\s*[0-9a-f]+\s+(.*?)\s+\(([^()]*)\)\s*$")
NET = "network thread"
AIO = "ezio-aio-* workers"
TOP = 25
TOP_OTHER = 5
# A SwapFree drop above this (kB) during the transfer gets a warning.
SWAP_WARN_KB = 16 * 1024
# Fewer network thread samples than this make the shares noisy.
FEW_SAMPLES = 1000
# Above this run-queue wait share the network thread often waited for a CPU:
# the runner CPUs were saturated.
CONTENTION_PCT = 10.0


def base(sym):
    """Symbol without offset, arguments, symbol version (@GLIBC_2.2.5) or
    compiler suffix (.isra.0)."""
    sym = sym.split("+0x")[0].split("@")[0]
    if sym.startswith("operator "):
        return sym.split("(")[0]
    return sym.split("(")[0].split(".")[0]


def is_kernel(dso):
    """The kernel image or a kernel module such as [nf_conntrack]."""
    return dso.startswith("[") and dso not in USER_BRACKETS


def is_runtime(dso):
    return os.path.basename(dso).startswith(RUNTIME)


def is_libtorrent(dso):
    return "libtorrent" in os.path.basename(dso)


def frame_category(sym, dso):
    """Category of one user-space frame, or None for a C/C++ runtime frame."""
    b = base(sym)
    # "_int_" covers the glibc malloc internals (_int_malloc, _int_free_chunk).
    if b in ALLOC or RE_ALLOC.match(b) or b.startswith(("_int_", "tcache_", "operator new",
                                                        "operator delete")):
        return "allocator"
    if is_runtime(dso) and RE_MEMCPY.match(b):
        return "memcpy"
    if "libcrypto" in dso or RE_SHA.search(b):
        return "SHA"
    if "boost::asio::" in sym:
        return "asio"
    if is_runtime(dso):
        return None
    if is_libtorrent(dso):
        return "libtorrent other"
    if os.path.basename(dso) == "ezio":
        return "EZIO cache" if RE_CACHE.search(sym) else "EZIO other"
    if dso in ("[unknown]", ""):
        return "unknown"
    return "other library"


def sample_category(frames):
    """frames: [(sym, dso)], leaf first."""
    if not frames:
        return "unknown"
    if is_kernel(frames[0][1]):
        names = {base(s) for s, d in frames if is_kernel(d)}
        for cat, funcs in KERNEL_PATHS:
            if names & funcs:
                return cat
        return "kernel other"
    for s, d in frames:
        cat = frame_category(s, d)
        if cat:
            return cat
    return "unknown"


def read_samples(lines):
    """Yield (comm, pid, tid, time, frames) for each sample of perf script output."""
    head, frames = None, []
    for line in lines:
        line = line.rstrip("\n")
        if not line.strip():
            if head:
                yield head + (frames,)
            head, frames = None, []
            continue
        if head is None:
            m = RE_HEAD.match(line)
            if m:
                t = float(m.group(4)) if m.group(4) else None
                head = (m.group(1), m.group(2), m.group(3), t)
            continue
        m = RE_FRAME.match(line)
        if m:
            frames.append((m.group(1), m.group(2)))
        else:
            frames.append((line.strip(), "[unknown]"))
    if head:
        yield head + (frames,)


def thread_group(comm, pid, tid, net):
    if tid == net:
        return NET
    if tid == pid:
        return "main thread"
    if comm.startswith("ezio-aio"):
        return AIO
    if comm == "ezio-stats":
        return "ezio-stats"
    if comm.startswith(GRPC_PREFIX):
        return "gRPC threads"
    if comm == "ezio":
        return "other threads named ezio"
    return "other threads"


def short(sym, n=110):
    sym = sym.replace("|", "\\|")
    return sym if len(sym) <= n else sym[:n - 3] + "..."


def pct(a, b):
    return "%.1f" % (100.0 * a / b) if b else "-"


def leaf_key(frames):
    if not frames:
        return ("[unknown]", "[unknown]")
    return (frames[0][0].split("+0x")[0], os.path.basename(frames[0][1]))


class Group:
    """Category and leaf symbol counts of a set of samples."""

    def __init__(self):
        self.n = 0
        self.cats = collections.Counter()
        self.syms = collections.Counter()
        self.sym_cat = collections.defaultdict(collections.Counter)

    def add(self, frames):
        c = sample_category(frames)
        key = leaf_key(frames)
        self.n += 1
        self.cats[c] += 1
        self.syms[key] += 1
        self.sym_cat[key][c] += 1


def category_table(p, title, g):
    p("%s CPU share by category (self time, %d on-CPU samples):" % (title, g.n))
    p()
    p("| category | samples | share % |")
    p("|---|---|---|")
    for c in CATEGORIES:
        p("| %s | %d | %s |" % (c, g.cats[c], pct(g.cats[c], g.n)))
    p("| total | %d | %s |" % (g.n, pct(sum(g.cats.values()), g.n)))
    p()


def symbol_table(p, title, g, details):
    if details:
        p("<details><summary>%s: top %d symbols by self time</summary>" % (title, TOP))
    else:
        p("%s: top %d symbols by self time (category: the most common one of the "
          "symbol's samples):" % (title, TOP))
    p()
    p("| # | self % | samples | category | symbol | object |")
    p("|---|---|---|---|---|---|")
    for i, ((s, d), n) in enumerate(g.syms.most_common(TOP), 1):
        cat = g.sym_cat[(s, d)].most_common(1)[0][0]
        p("| %d | %s | %d | %s | `%s` | %s |" % (i, pct(n, g.n), n, cat, short(s), d))
    p()
    if details:
        p("</details>")
        p()


def read_proc(path):
    """Parse a /proc snapshot of loopback_test.sh; None if it is missing."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    snap = {"time": None, "proc": {}, "threads": {}}
    for line in lines:
        w = line.split()
        if len(w) == 2 and w[0] == "time":
            snap["time"] = float(w[1])
        elif len(w) == 3 and w[0] == "proc":
            snap["proc"][w[1]] = int(w[2])
        elif len(w) == 8 and w[0] == "thread":
            snap["threads"][w[1]] = (w[2],) + tuple(int(x) for x in w[3:])
    return snap if snap["time"] is not None else None


def read_meminfo(path):
    """{key: kB} of /proc/meminfo lines; empty if the file is missing."""
    out = {}
    try:
        with open(path) as f:
            for line in f:
                w = line.replace(":", " ").split()
                if len(w) >= 2:
                    out[w[0]] = int(w[1])
    except OSError:
        pass
    return out


def memory_lines(proc_dir):
    a = read_meminfo(os.path.join(proc_dir, "meminfo_start.txt"))
    b = read_meminfo(os.path.join(proc_dir, "meminfo_end.txt"))
    if not a or not b:
        return []
    mib = lambda d, k: "%.0f" % (d.get(k, 0) / 1024.0)  # noqa: E731
    low = "-"
    try:
        with open(os.path.join(proc_dir, "memavailable_kb.txt")) as f:
            kb = [int(x) for x in f.read().split() if x.isdigit()]
        if kb:
            low = "%.0f (%d samples, 1 per second)" % (min(kb) / 1024.0, len(kb))
    except OSError:
        pass
    out = ["- runner memory (/proc/meminfo, start -> end of the transfer, MiB): MemTotal "
           "%s, MemAvailable %s -> %s, lowest MemAvailable %s, SwapFree %s -> %s of "
           "SwapTotal %s" % (mib(b, "MemTotal"), mib(a, "MemAvailable"),
                             mib(b, "MemAvailable"), low, mib(a, "SwapFree"),
                             mib(b, "SwapFree"), mib(b, "SwapTotal"))]
    # A drop of a few kB is normal page movement, not swapping under load.
    drop = a.get("SwapFree", 0) - b.get("SwapFree", 0)
    if drop > SWAP_WARN_KB:
        out.append("- WARNING: SwapFree went down by %d kB during the transfer; the "
                   "runner swapped, so the times and shares can include swap cost" % drop)
    return out


def mean_max(values, fmt="%.1f"):
    if not values:
        return "-"
    if len(values) == 1:
        return fmt % values[0]
    return (fmt + " / " + fmt) % (sum(values) / len(values), max(values))


def sched_tables(p, start, end, pid, net):
    """Scheduling table by thread group and process counter table.

    Return the run-queue wait share of the network thread, or None.
    """
    wall = end["time"] - start["time"]
    if wall <= 0:
        p("No scheduling counters: the /proc snapshots have no time between them.")
        p()
        return None
    rows = collections.defaultdict(lambda: collections.defaultdict(list))
    for tid, (comm, run, wait, _, vol, nonvol) in end["threads"].items():
        s = start["threads"].get(tid, (comm, 0, 0, 0, 0, 0))
        cpu = 100.0 * (run - s[1]) / 1e9 / wall
        rq = 100.0 * (wait - s[2]) / 1e9 / wall
        r = rows[thread_group(comm, pid, tid, net)]
        r["cpu"].append(cpu)
        r["rq"].append(rq)
        r["sleep"].append(max(0.0, 100.0 - cpu - rq))
        r["vol"].append((vol - s[4]) / wall)
        r["nonvol"].append((nonvol - s[5]) / wall)
    p("Scheduling by thread group over the %.1f s window, from /proc schedstat and "
      "status (\"mean / max\" for a group with more than one thread; asleep = the rest "
      "of the wall time):" % wall)
    p()
    p("| thread group | threads | on CPU % | run-queue wait % | asleep % | voluntary cs/s "
      "| involuntary cs/s |")
    p("|---|---|---|---|---|---|---|")
    for g in sorted(rows, key=lambda g: -sum(rows[g]["cpu"])):
        r = rows[g]
        p("| %s | %d | %s | %s | %s | %s | %s |" % (
            g, len(r["cpu"]), mean_max(r["cpu"]), mean_max(r["rq"]), mean_max(r["sleep"]),
            mean_max(r["vol"], "%.0f"), mean_max(r["nonvol"], "%.0f")))
    p()

    a, b = start["proc"], end["proc"]

    def d(k):
        return b.get(k, 0) - a.get(k, 0)

    def per_call(nbytes, calls):
        return "%.0f" % (nbytes / calls) if calls > 0 else "-"

    p("Process counters over the window, from /proc/<pid>/status, stat and io:")
    p()
    p("| peak RSS MiB | RSS MiB at end | minor faults | major faults | syscr/s | syscw/s "
      "| read_bytes / syscr | write_bytes / syscw |")
    p("|---|---|---|---|---|---|---|---|")
    p("| %.0f | %.0f | %d | %d | %.0f | %.0f | %s | %s |" % (
        b.get("VmHWM", 0) / 1024.0, b.get("VmRSS", 0) / 1024.0, d("minflt"), d("majflt"),
        d("syscr") / wall, d("syscw") / wall, per_call(d("read_bytes"), d("syscr")),
        per_call(d("write_bytes"), d("syscw"))))
    p()
    p("`syscr` and `syscw` count the read-family and write-family system calls "
      "(`read`, `pread64`, `readv`, `preadv` and the write forms) on any file "
      "descriptor: the disk target, but also eventfd and pipe wake-ups. They do not "
      "count `recvmsg`/`sendmsg`, which boost.asio uses for the peer sockets. "
      "`read_bytes` and `write_bytes` count bytes that reach the storage layer (block "
      "I/O; page cache hits are not counted, writes count when pages are dirtied), so "
      "the two ratios are storage bytes per syscall, not buffer sizes.")
    p()
    r = rows.get(NET)
    return r["rq"][0] if r else None


def analyze(name, samples, out, proc_dir):
    """Write the Markdown of one instance.

    Return (network thread samples, run-queue wait % of the network thread).
    """
    p = lambda *a: print(*a, file=out)  # noqa: E731
    p("### %s" % name)
    p()
    if not samples:
        p("No samples.")
        p()
        return 0, None
    pid = samples[0][1]
    per_tid = collections.Counter()
    lt_tid = collections.Counter()
    comm_of = {}
    for comm, _, tid, _, frames in samples:
        per_tid[tid] += 1
        comm_of[tid] = comm
        if frames and is_libtorrent(frames[0][1]):
            lt_tid[tid] += 1
    net = lt_tid.most_common(1)[0][0] if lt_tid else None
    old = [t for t in per_tid if comm_of[t] == "ezio" and t != pid]
    old = max(old, key=lambda t: per_tid[t]) if old else None
    total = len(samples)
    net_n = per_tid.get(net, 0)

    p("- samples: %d in the process, %d in the network thread (tid %s, comm `%s`)"
      % (total, net_n, net or "-", comm_of.get(net, "-")))
    p("- network thread rule: most samples with the leaf frame in libtorrent "
      "(%d of its samples); the busiest non-main `ezio` thread is tid %s (%s)"
      % (lt_tid.get(net, 0), old or "-", "same" if old == net else "DIFFERENT"))
    p()

    group_of = {tid: thread_group(comm_of[tid], pid, tid, net) for tid in per_tid}
    groups = collections.defaultdict(Group)
    for _, _, tid, _, frames in samples:
        groups[group_of[tid]].add(frames)
    gthreads = collections.Counter(group_of.values())

    p("Process on-CPU samples by thread group:")
    p()
    p("| thread group | threads | samples | share % |")
    p("|---|---|---|---|")
    for g in sorted(groups, key=lambda k: -groups[k].n):
        p("| %s | %d | %d | %s |" % (g, gthreads[g], groups[g].n, pct(groups[g].n, total)))
    p()

    rq = None
    if proc_dir:
        start = read_proc(os.path.join(proc_dir, "proc_sched_%s_start.txt" % name))
        end = read_proc(os.path.join(proc_dir, "proc_sched_%s_end.txt" % name))
        if start and end:
            rq = sched_tables(p, start, end, pid, net)
        else:
            p("No /proc snapshots for this instance.")
            p()

    if net_n:
        category_table(p, "Network thread", groups[NET])
        symbol_table(p, "Network thread", groups[NET], details=False)
    else:
        p("The network thread has no samples.")
        p()

    if groups[AIO].n:
        title = "Disk workers (all %d `ezio-aio-*` threads together)" % gthreads[AIO]
        category_table(p, title, groups[AIO])
        symbol_table(p, "Disk workers", groups[AIO], details=True)
    else:
        p("The `ezio-aio-*` workers have no samples.")
        p()

    p("<details><summary>On-CPU samples per thread (%d threads with samples)</summary>"
      % len(per_tid))
    p()
    p("| comm | tid | group | samples | share of process % |")
    p("|---|---|---|---|---|")
    for tid, n in per_tid.most_common():
        p("| `%s` | %s | %s | %d | %s |" % (comm_of[tid], tid, group_of[tid], n, pct(n, total)))
    p()
    p("</details>")
    p()

    rest = [g for g in sorted(groups, key=lambda k: -groups[k].n) if g not in (NET, AIO)]
    if rest:
        p("<details><summary>Other thread groups: top %d symbols by self time</summary>"
          % TOP_OTHER)
        p()
        p("| thread group | threads | samples | share of process % | top symbols (self % of "
          "the group) |")
        p("|---|---|---|---|---|")
        for g in rest:
            gr = groups[g]
            tops = "<br>".join("%s `%s`" % (pct(n, gr.n), short(s, 70))
                               for (s, _), n in gr.syms.most_common(TOP_OTHER))
            p("| %s | %d | %d | %s | %s |" % (g, gthreads[g], gr.n, pct(gr.n, total), tops))
        p()
        p("</details>")
        p()
    return net_n, rq


def fold(sym, dso):
    sym = sym.split("+0x")[0].replace(";", ":").replace(" ", "_") or "[unknown]"
    return sym + "_[k]" if is_kernel(dso) else sym


def write_folded(path, samples):
    """Folded stacks of all threads; return the file size in bytes."""
    stacks = collections.Counter()
    for comm, _, tid, _, frames in samples:
        names = [fold(s, d) for s, d in reversed(frames)]
        stacks[";".join([comm.replace(" ", "_"), "tid-" + tid] + names)] += 1
    with gzip.open(path, "wt") as f:
        for k, n in sorted(stacks.items()):
            f.write("%s %d\n" % (k, n))
    return os.path.getsize(path)


def window(samples):
    times = [t for _, _, _, t, _ in samples if t is not None]
    return max(times) - min(times) if times else None


def perf_script(perf, data):
    cmd = [perf, "script", "-i", data, "-F", "comm,pid,tid,time,ip,sym,dso", "--no-inline"]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, errors="replace")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--perf", default="perf")
    ap.add_argument("--script", action="store_true")
    ap.add_argument("--freq", default="-", help="perf sample frequency in Hz, for the summary")
    ap.add_argument("--proc-dir")
    ap.add_argument("--folded-dir")
    ap.add_argument("--storage", help="backing of the test data, for the summary")
    ap.add_argument("--folded-max-mib", type=float, default=20)
    ap.add_argument("inputs", nargs="+", metavar="name=file")
    args = ap.parse_args()

    ok = True
    body = io.StringIO()
    windows, folded, contention, few = [], [], [], []
    for item in args.inputs:
        name, path = item.split("=", 1)
        if args.script:
            with open(path, errors="replace") as f:
                samples = list(read_samples(f))
        else:
            proc = perf_script(args.perf, path)
            samples = list(read_samples(proc.stdout))
            if proc.wait() != 0:
                print("perf script failed for %s" % name, file=sys.stderr)
                ok = False
        w = window(samples)
        windows.append("%s %s s" % (name, "%.1f" % w if w is not None else "-"))
        if args.folded_dir and samples:
            fname = "perf_folded_%s.txt.gz" % name
            fpath = os.path.join(args.folded_dir, fname)
            mib = write_folded(fpath, samples) / 1048576.0
            if mib > args.folded_max_mib:
                os.remove(fpath)
                folded.append("`%s` is %.1f MiB, more than %g MiB: not uploaded"
                              % (fname, mib, args.folded_max_mib))
            else:
                folded.append("`%s` (%.1f MiB)" % (fname, mib))
        net_n, rq = analyze(name, samples, body, args.proc_dir)
        if rq is not None:
            contention.append("%s %.1f %%" % (name, rq))
        if not net_n:
            print("%s: the network thread has no samples" % name, file=sys.stderr)
            ok = False
        elif net_n < FEW_SAMPLES:
            few.append("%s %d" % (name, net_n))
        del samples

    p = print
    p("## CPU profile (perf, cpu-clock)")
    p()
    p("Each perf share is a share of on-CPU samples, with the sample count next to it to "
      "judge the noise. Relative shares on a shared 4-vCPU runner over loopback; no "
      "threshold. Categories are by self time of the leaf frame. The network thread is "
      "the thread with the most samples whose leaf frame is in libtorrent.")
    p()
    p("### Coverage")
    p()
    p("- recorded: every thread of the processes %s that existed when perf attached"
      % ", ".join("`%s`" % i.split("=", 1)[0] for i in args.inputs))
    if args.storage:
        p("- test data (image and leecher targets): %s" % args.storage)
    p("- recording window (first to last sample): %s" % ", ".join(windows))
    p("- event: `cpu-clock` (software timer), %s Hz per thread while it runs on a CPU, "
      "frame-pointer call graphs" % args.freq)
    p("- not recorded: the other leecher, the tracker, the test scripts and all other "
      "processes; threads created after perf attached; the time a thread waits or "
      "sleeps (off-CPU time); the start and the end of the transfer outside the window")
    if contention:
        p("- network thread run-queue wait (share of wall time): %s. Above %g %% the "
          "runner CPUs were saturated: threads waited for a CPU, so the transfer was "
          "CPU bound; the shares still show where the CPU time went."
          % (", ".join(contention), CONTENTION_PCT))
    if few:
        p("- WARNING: few network thread samples (%s, fewer than %d): the shares are "
          "noisy" % (", ".join(few), FEW_SAMPLES))
    if args.proc_dir:
        for line in memory_lines(args.proc_dir):
            p(line)
    if folded:
        p("- folded stacks of all threads, in the log artifact (input for `flamegraph.pl`): "
          + "; ".join(folded))
    p()
    sys.stdout.write(body.getvalue())
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
