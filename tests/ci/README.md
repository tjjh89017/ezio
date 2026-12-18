# Loopback CI test

`loopback_test.sh` runs one EZIO seeder and two EZIO leechers on
127.0.0.1 and checks that both leechers get a correct copy of the image.
The workflow `.github/workflows/main.yml` runs it on every pull request
and on every push to `master`.

## What the test does

1. Makes a random image (AES-256-CTR keystream of `openssl`) and a
   single-file v1 torrent with 16 MiB pieces. The file name is
   `0000000000000000` (disk offset 0).
2. Starts `opentracker` on 127.0.0.1 in whitelist mode with the info-hash
   of the test torrent, as in a real deployment.
3. Starts three `ezio` instances with `--allow-multiple-connections-per-ip`
   (all peers share one IP) and `EZIO_STATS_INTERVAL` (default 5 s). Each
   instance has its own gRPC port, BitTorrent port and target file.
4. Adds the torrent to the seeder (seeding mode), then to both leechers,
   and waits until both leechers finish.
5. Shuts down every instance through gRPC and checks the SHA-256 of each
   leecher target against the image.

The test fails when:

- a leecher does not finish within `TIMEOUT` seconds (default 600),
- a leecher target does not match the image,
- an `ezio` process exits with a non-zero status, or does not exit within
  120 s after the shutdown request,
- (ThreadSanitizer build) a report has an EZIO frame in an access stack.

The workflow job also has its own timeout (45 minutes).

## How CI is wired

`.github/workflows/main.yml` (workflow `Main`) has these jobs:

| job | needs | what it does |
|---|---|---|
| `build (debian:sid)`, `build (ubuntu:latest)`, `build (ubuntu:devel)` | - | `Release` build of EZIO in a container of that image |
| `Loopback (optimized build)` | `build-required` | `Release` build, 8 GiB image (`workflow_dispatch` input `image_size_mib` changes it) |
| `Loopback (ThreadSanitizer)` | `build-required` | `Debug` build with `-DEZIO_SANITIZE_THREAD=ON`, 2 GiB image |
| `Loopback (optimized build, upload rate limit)` | `build-required` | `Release` build, 1 GiB image, `SEEDER_UPLOAD_LIMIT_MIB=40` |
| `build-required` | `build` | fails unless every `build (...)` entry succeeded; the gate for all other jobs |
| `Loopback (perf profile)` | `build-required` | `Release` build with `-g -fno-omit-frame-pointer`, 8 GiB image on the runner disk, `EZIO_PROFILE=1`; informational, not in `e2e-required` |
| `Loopback (perf profile, RAM)` | `build-required` | as above, 3072 MiB image on a 9.5 GiB tmpfs, perf at 1999 Hz from 1 s after the start (`WORK_TMPFS_MIB`); informational, not in `e2e-required` |
| `e2e-required` | the loopback jobs | fails unless every job it needs succeeded |
| `CodeQL (c-cpp)`, `CodeQL (python)` | `build-required` | CodeQL `security-extended` analysis with `build-mode: none`; for C/C++ the job installs the build dependencies (headers) and generates the protobuf and gRPC sources first |

The chain is `build` -> `build-required` -> `loopback`,
`loopback-rate-limit`, `loopback-perf`, `codeql` -> `e2e-required`
(which needs only `loopback` and `loopback-rate-limit`).

`build-required` and `e2e-required` are the checks to require on
`master`; their names stay the same when the build matrix or the loopback
jobs change. Both run with `if: always()`. When a `build (...)` entry
fails, `build-required` fails and GitHub skips the jobs after it; a
skipped loopback job is not `success`, so `e2e-required` fails too
instead of ending as skipped (a skipped required check counts as
passed). A new loopback job must be added to the `needs` list of
`e2e-required`; the perf profile job is the exception, because it only
gives information and must not block a merge (both of its matrix
entries). `e2e-required` does not wait for a job that is not in its
`needs` list, and the result of such a job does not change the result
of the gate. The loopback jobs run on the runner itself
(`ubuntu-latest`), so the test covers the runner's distribution only.

`CodeQL (c-cpp)` uses `build-mode: none`. On a pull request the CodeQL
action then builds an overlay (incremental) database on top of a cached
base database from `master`; with `build-mode: manual` it cannot and
warns "Cannot build an overlay database because build-mode is set to
"manual"". Without a build, CodeQL takes the headers from the system
include directories and the workspace, so the job installs the build
dependencies and runs `protoc` for `ezio.proto` before the analysis. A
comparison run extracted the same 22 EZIO source files and headers and
the 4 generated protobuf and gRPC files as the traced `manual` build,
with no extraction warnings.

Two composite actions hold the steps that the jobs share:

- `.github/actions/build`: installs the build dependencies (with `sudo`
  on the runner, without it as root in a container), then runs `cmake`
  and builds into `build/`. Inputs: `build-type` (default
  `Release`), `tsan` (`ON`/`OFF`, default `OFF`), `cxx-flags` (extra
  `CMAKE_CXX_FLAGS`, added to the flags of the build type) and `build`
  (`false` installs the dependencies only, for CodeQL).
- `.github/actions/loopback-test`: installs the test dependencies, runs
  `loopback_test.sh` on `build/ezio`, writes `summary.md` to the job
  summary and uploads the log directory as an artifact (7 days). Inputs:
  `image-size-mib`, `tsan` (`0`/`1`; `1` also sets
  `vm.mmap_rnd_bits=28`), `profile` (`0`/`1`, see below),
  `work-tmpfs-mib` (empty means the runner disk), `profile-delay`
  (default 5), `profile-freq` (default 999), `upload-limit-mib`
  (empty means no limit), `timeout`, `log-dir`,
  `summary-title`, `artifact-name` and `retention-days` (default 7).

The artifacts are `loopback-logs-optimized`, `loopback-logs-tsan`,
`loopback-logs-rate-limit`, `loopback-logs-perf` and
`loopback-logs-perf-ram` (3 days).

In the rate limit job the seeder starts with `--upload-rate-limit 40`.
The run fails when the seeder's payload upload (`total_payload_upload`
over gRPC) divided by the transfer time is not within 0.7x to 1.3x of the
limit. The leechers' uploads to each other are not counted. All peers are
on 127.0.0.1, so this also checks that the peer class filter puts local
peers under the session limit.

## Run it locally

Use the Dockerfile in this directory. It has the build and test
dependencies. The output goes to `$OUT`.

```shell
docker build -t ezio-loopback-test:local tests/ci
OUT=/path/to/out; mkdir -p "$OUT"
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/src:ro" -v "$OUT:/work" \
  ezio-loopback-test:local bash -c 'cmake -S /src -B /work/build &&
    cmake --build /work/build -j8 && EZIO_BIN=/work/build/ezio
    WORK_DIR=/work/data LOG_DIR=/work/logs IMAGE_SIZE_MIB=1024
    /src/tests/ci/loopback_test.sh'
```

The disk needs three times the image size. The page cache drop needs
`sudo`, so the test skips it in the container. For a ThreadSanitizer run,
add `-DEZIO_SANITIZE_THREAD=ON` to the first `cmake` and `EZIO_TSAN=1` to
the environment of the script; the host may need
`sysctl vm.mmap_rnd_bits=28`. The script header lists all variables.

## Read the summary

- The first table has one row per instance: the finish time of each
  leecher (from the time both leechers were added), its MiB/s, the
  SHA-256 result, the exit status, and the cache hit rate from the last
  `[unified_cache]` stats report.
- The CPU table gives the CPU seconds of the libtorrent network thread,
  of all `ezio-aio-*` workers, of the gRPC threads, and of the whole
  process, during the transfer. The network thread has no name of its
  own: it is the busiest thread named `ezio` that is not the main thread.
- Absolute numbers depend on the shared runner. A loopback run does not
  represent a real NVMe disk or a 10 Gbit/s network. Use them to spot
  large regressions, not small ones.

## Perf profile

The two `Loopback (perf profile...)` jobs show where a seeder and a leecher
spend their CPU time: first the libtorrent network thread, then the
`ezio-aio-*` disk workers and the other threads. With `profile: '1'` the
loopback action:

1. installs `perf` (`linux-perf`, else `linux-tools-$(uname -r)`, else
   `linux-tools-generic`; the first binary that runs is used) and
   `libc6-dbg`, so that the glibc allocator internals have names;
2. tries to install the libtorrent debug symbols (`-dbgsym` package from
   `ddebs.ubuntu.com`); this step may fail without failing the job, and
   the libtorrent frames then have no names;
3. sets `kernel.perf_event_paranoid=-1`, `kernel.kptr_restrict=0` and a
   larger `kernel.perf_event_mlock_kb`, so that `perf` runs without root
   and kernel frames have names;
4. runs `loopback_test.sh` with `EZIO_PROFILE=1`.

In that mode the script starts `perf record -e cpu-clock -F <freq> -g -p
<pid> -D -1 --control fifo:...` on the seeder and on `leecher0` before
the leechers are added; `<freq>` is `PROFILE_FREQ` (999 Hz on disk,
1999 Hz in RAM). perf attaches to all threads with the events off (this
can take seconds). `PROFILE_DELAY` s after the leechers are added (5 on
disk, 1 in RAM), the script enables the events through the control fifo
and waits for the ack. Each recording stops with SIGINT when the
transfer ends, before the shutdown. `cpu-clock` is a software event: the
runners are virtual machines without hardware counters. The call graphs
use frame pointers. When perf starts and when it stops, the script also
saves `proc_sched_<instance>_{start,end}.txt`: per thread `comm`,
`schedstat` (on-CPU and run-queue wait time) and the context switch
counts; per process `/proc/<pid>/io`, `VmHWM`, `VmRSS` and the page
faults. The start snapshot follows the ack and the end snapshot comes
just before SIGINT, so perf and `/proc` cover the same window.

The disk entry keeps the test data on the runner disk; there every
thread sleeps most of the time, because the disk limits the transfer.
The RAM entry mounts a tmpfs on the work directory (`WORK_TMPFS_MIB`,
unmounted at exit, also after a failure) and keeps the logs on disk.
Before the transfer it checks that `MemAvailable` is at least 3 x the
image plus `PROC_MARGIN_MIB` (3072) for the processes, and it skips the
page cache drop, which has no effect on tmpfs. In this entry the CPUs
are saturated, which is closer to a deployment on NVMe. Both entries
save `MemAvailable` and `SwapFree` at the start and the end of the
transfer (`meminfo_*.txt`) and `MemAvailable` once per second during it
(`memavailable_kb.txt`); the summary shows them with the lowest value
and warns when `SwapFree` went down by more than 16 MiB. A network
thread with fewer than 1000 samples gets a warning line; only zero
samples fail the job.

`perf_summary.py` reads each recording through `perf script` and writes
`perf_summary.md`, which goes to the job summary:

- a Coverage section: the recorded processes, the storage of the test
  data (runner disk or tmpfs), the recording window, the event and
  frequency, what is not recorded, the run-queue wait share of the
  network thread (above 10 % the runner CPUs were saturated), and the
  runner memory and swap;
- per instance: the network thread and its sample count, the samples
  of the whole process by thread group, the scheduling share (on CPU,
  run-queue wait, asleep) and context switches per thread group, and
  the process counters (peak RSS, page faults, `syscr`/`syscw`);
- the CPU share by category (self time of the leaf frame) of the
  network thread and of all `ezio-aio-*` workers together: allocator,
  memcpy, asio, kernel TCP send, kernel TCP receive, kernel file read
  (pread), kernel file write (pwrite), kernel other, SHA, libtorrent
  other, EZIO cache, EZIO other, other library, unknown;
- the top 25 symbols by self time of the network thread and of the
  workers, the samples of each thread, and the top 5 symbols of each
  other thread group (in collapsed blocks).

Every perf share is a share of on-CPU samples; the tables give the
sample counts, so that a reader can judge the noise.

The network thread has the process name `ezio`, the same as the main
thread. The script takes the thread with the most samples whose leaf
frame is in the libtorrent shared library, and it reports whether the
busiest non-main `ezio` thread is the same thread. The script docstring
gives the exact category rules.

The job has no threshold on any share. It fails only when the transfer
fails, when `perf` records nothing, or when a network thread has no
samples. The shares are relative: the runner has 4 shared vCPUs and the
peers talk over loopback, so the kernel TCP paths differ from a real
network.

The artifact `loopback-logs-perf` has, besides the files of every
loopback run, `perf_summary.md`, `perf_report_<instance>.txt` (`perf
report --stdio` by thread, object and symbol), `perf_record_<instance>.log`,
`perf_summary.log`, the `proc_sched_*` snapshots and
`perf_folded_<instance>.txt.gz`. The folded file has one line per unique
stack of any thread with its sample count, `comm;tid-<tid>;root;...;leaf
<count>` (kernel frames end in `_[k]`); `flamegraph.pl` makes a flame
graph from it without the binaries. A folded file larger than 20 MiB is
not uploaded, and the summary says so. The raw `perf.data` files are
not uploaded: they are useless without the matching binaries and
symbols.

## ThreadSanitizer rule

The distribution builds of libtorrent, Boost and gRPC are not
instrumented, so TSan reports many races that are only inside those
libraries. `tsan_classify.py` counts a report against EZIO only when one
of its access stacks (Read, Write, Previous, Atomic) has a frame in an
EZIO source file. `main.cpp` and `app.cpp` do not count: they are only the
entry frames of every gRPC thread.

A report with an EZIO frame fails the job. Fix the race; do not
suppress it. `tsan.supp` is only for reports whose frames are all inside
the uninstrumented libraries. `tsan_ezio_<instance>.txt` in the artifact
lists the top EZIO frame of each access of such a report; the full
reports are in `tsan_<instance>.<pid>`.
