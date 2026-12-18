#!/usr/bin/env bash
# Loopback transfer test: one seeder and two leechers on 127.0.0.1.
# Each leecher must finish in time, its target must match the image
# (SHA-256), and every ezio process must exit with status 0.
#
# Usage: tests/ci/loopback_test.sh
# Environment (all optional):
#   EZIO_BIN        ezio binary (default: build/ezio)
#   IMAGE_SIZE_MIB  test image size in MiB (default: 1024)
#   WORK_DIR        image and targets (default: a new dir under /var/tmp)
#   LOG_DIR         logs and summary.md (default: ./loopback_logs)
#   STATS_INTERVAL  EZIO_STATS_INTERVAL for every instance (default: 5)
#   TIMEOUT         seconds to wait for both leechers (default: 600)
#   EZIO_EXTRA      extra ezio options, for example "--aio-threads 8"
#   SEEDER_UPLOAD_LIMIT_MIB
#                   start the seeder with --upload-rate-limit <value>; the run
#                   fails if the seeder's average payload upload rate is not
#                   within 0.7x to 1.3x of it (default: 0, no limit, no check)
#   KEEP_WORK=1     keep WORK_DIR after the run (not with WORK_TMPFS_MIB)
#   WORK_TMPFS_MIB  mount a tmpfs of this size on WORK_DIR (needs sudo), so
#                   the image and the targets are in RAM; the run stops early
#                   if MemAvailable is below 3 x the image + PROC_MARGIN_MIB.
#                   It is unmounted at exit (default: 0, no tmpfs)
#   PROC_MARGIN_MIB memory for the three ezio processes in that check
#                   (default: 3072)
#   EZIO_TSAN=1     the binary has ThreadSanitizer: each instance writes its
#                   reports to LOG_DIR/tsan_<name>.<pid>; a report with an
#                   EZIO frame in an access stack fails the run
#   EZIO_PROFILE=1  record a perf CPU profile (cpu-clock, frame-pointer call
#                   graphs) and /proc scheduling counters of the seeder and
#                   leecher0 during the transfer; write LOG_DIR/perf_summary.md
#                   and the folded stacks; the run fails if perf records
#                   nothing or a network thread has no samples
#   PERF            perf binary (default: perf)
#   PROFILE_DELAY   seconds after the leechers are added before perf starts
#                   recording (default: 5); it stops when the transfer ends
#   PROFILE_FREQ    perf sample frequency in Hz (default: 999)
#   PERF_DIR        perf data files (default: WORK_DIR/perf)
#   PIECE_SIZE_MIB  torrent piece size in MiB (default: 16)
#   IMAGE_FILE, TORRENT_FILE, IMAGE_SHA256
#                   probe only: use this image, torrent and image SHA-256
#                   instead of making new ones (all three or none)
#   PROBE_ANNOTATE=1
#                   probe only: write perf annotate of request_a_block and
#                   add_blocks_downloading of leecher0 to LOG_DIR
#
# Needs: opentracker, python3 with libtorrent and grpc_tools (a venv with
# grpcio is made if grpc is missing), openssl, sha256sum.
# See tests/ci/README.md for a local run in Docker.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
EZIO_BIN="$(realpath "${EZIO_BIN:-$REPO/build/ezio}")"
IMAGE_SIZE_MIB="${IMAGE_SIZE_MIB:-1024}"
WORK_DIR="${WORK_DIR:-$(mktemp -d /var/tmp/ezio_loopback.XXXXXX)}"
LOG_DIR="${LOG_DIR:-$PWD/loopback_logs}"
STATS_INTERVAL="${STATS_INTERVAL:-5}"
TIMEOUT="${TIMEOUT:-600}"
EZIO_EXTRA="${EZIO_EXTRA:-}"
EZIO_TSAN="${EZIO_TSAN:-0}"
SEEDER_UPLOAD_LIMIT_MIB="${SEEDER_UPLOAD_LIMIT_MIB:-0}"
EZIO_PROFILE="${EZIO_PROFILE:-0}"
PERF="${PERF:-perf}"
PROFILE_DELAY="${PROFILE_DELAY:-5}"
PROFILE_FREQ="${PROFILE_FREQ:-999}"
WORK_TMPFS_MIB="${WORK_TMPFS_MIB:-0}"
PROC_MARGIN_MIB="${PROC_MARGIN_MIB:-3072}"
TMPFS_MOUNTED=0

TRACKER_PORT=6979
NAMES=(seeder leecher0 leecher1)
GRPC=(127.0.0.1:50061 127.0.0.1:50062 127.0.0.1:50063)
BT=(6891 6892 6893)
PIECE_SIZE=$((${PIECE_SIZE_MIB:-16} * 1024 * 1024))
IMAGE_FILE="${IMAGE_FILE:-}"
TORRENT_FILE="${TORRENT_FILE:-}"
IMAGE_SHA256="${IMAGE_SHA256:-}"
PROBE_ANNOTATE="${PROBE_ANNOTATE:-0}"
REUSE=0
[[ -z "$IMAGE_FILE" ]] || REUSE=1
# The single torrent file is named by its disk offset (0).
IMAGE="${IMAGE_FILE:-$WORK_DIR/0000000000000000}"
TORRENT="${TORRENT_FILE:-$WORK_DIR/test.torrent}"
TARGETS=("$IMAGE" "$WORK_DIR/leecher0.img" "$WORK_DIR/leecher1.img")
PIDS=()
EZIO_PIDS=()
# Instances that perf records (indexes into NAMES) and their perf pids.
PROFILED=(0 1)
PERF_PIDS=()
PERF_DIR="${PERF_DIR:-$WORK_DIR/perf}"

mkdir -p "$WORK_DIR" "$LOG_DIR"
LOG_DIR="$(cd "$LOG_DIR" && pwd)"
exec > >(tee "$LOG_DIR/script.log") 2>&1

log() { echo "[$(date +%H:%M:%S)] $*"; }
die() {
	log "ERROR: $*"
	exit 1
}

# shellcheck disable=SC2329 # called by the EXIT trap
cleanup() {
	for pid in "${PIDS[@]}"; do
		kill "$pid" 2> /dev/null || true
	done
	for pid in "${PIDS[@]}"; do
		wait "$pid" 2> /dev/null || true
	done
	if ((TMPFS_MOUNTED)); then
		sudo -n umount "$WORK_DIR" || log "ERROR: cannot unmount the tmpfs on $WORK_DIR"
	fi
	if [[ "${KEEP_WORK:-0}" != 1 ]]; then
		rm -rf "$WORK_DIR" || true
	fi
}
trap cleanup EXIT

# meminfo <file>: memory and swap of the runner, in kB.
meminfo() {
	grep -E '^(MemTotal|MemAvailable|SwapTotal|SwapFree):' /proc/meminfo > "$1"
}

if ((WORK_TMPFS_MIB > 0)); then
	avail_mib=$(awk '/^MemAvailable:/ {print int($2 / 1024)}' /proc/meminfo)
	need_mib=$((3 * IMAGE_SIZE_MIB + PROC_MARGIN_MIB))
	log "MemAvailable $avail_mib MiB, need $need_mib MiB (3 x ${IMAGE_SIZE_MIB} MiB image + ${PROC_MARGIN_MIB} MiB for the processes)"
	((avail_mib >= need_mib)) ||
		die "not enough memory for a tmpfs run: MemAvailable $avail_mib MiB < $need_mib MiB; use a smaller IMAGE_SIZE_MIB"
	sudo -n mount -t tmpfs -o "size=${WORK_TMPFS_MIB}m,mode=0700,uid=$(id -u),gid=$(id -g)" \
		tmpfs "$WORK_DIR" || die "cannot mount a tmpfs on $WORK_DIR"
	TMPFS_MOUNTED=1
	log "tmpfs of ${WORK_TMPFS_MIB} MiB mounted on $WORK_DIR"
fi

[[ -x "$EZIO_BIN" ]] || die "ezio binary not found: $EZIO_BIN"
if [[ "$EZIO_PROFILE" == 1 ]]; then
	command -v "$PERF" > /dev/null || die "perf not found: $PERF"
	mkdir -p "$PERF_DIR"
fi

# Image + two targets need 3 x size (2 x with a reused image); keep 256 MiB
# of headroom.
need_kib=$((((3 - REUSE) * IMAGE_SIZE_MIB + 256) * 1024))
free_kib=$(df -Pk "$WORK_DIR" | awk 'NR==2 {print $4}')
log "work dir $WORK_DIR: free $((free_kib / 1024)) MiB, need $((need_kib / 1024)) MiB"
((free_kib >= need_kib)) || die "not enough free space in $WORK_DIR"

# --- Python: gRPC stubs and helpers ---------------------------------------
PYDIR="$WORK_DIR/py"
mkdir -p "$PYDIR"
PY=python3
if ! python3 -c 'import grpc, grpc_tools' 2> /dev/null; then
	log "create venv for grpcio"
	python3 -m venv --system-site-packages "$WORK_DIR/venv"
	PY="$WORK_DIR/venv/bin/python3"
	"$PY" -m pip install --quiet grpcio grpcio-tools protobuf
fi
"$PY" -c 'import libtorrent' || die "python3 libtorrent bindings are missing"
command -v opentracker > /dev/null || die "opentracker is missing"
"$PY" -m grpc_tools.protoc -I "$REPO" --python_out="$PYDIR" \
	--grpc_python_out="$PYDIR" "$REPO/ezio.proto"

ctl() { PYTHONPATH="$PYDIR" "$PY" "$REPO/tests/ci/loopback_ctl.py" "$@"; }

# proc_snapshot <file> <pid>: CPU ticks of each thread of the process.
# Line format: "thread <tid> <comm> <utime+stime ticks>"
proc_snapshot() {
	local out="$1" pid="$2" t comm st
	{
		echo "clk_tck $(getconf CLK_TCK)"
		for t in /proc/"$pid"/task/*; do
			comm=$(tr ' ' '_' < "$t/comm" 2> /dev/null) || continue
			st=$(sed 's/.*) //' "$t/stat" 2> /dev/null) || continue
			# Fields after "(comm) ": utime is 12th, stime is 13th
			echo "thread ${t##*/} $comm $(echo "$st" | awk '{print $12 + $13}')"
		done
	} > "$out"
}

# sched_snapshot <file> <pid>: scheduling and resource counters for the
# profile window. Line formats:
#   "time <epoch seconds>"
#   "proc <key> <value>": syscr, syscw, read_bytes, write_bytes (/proc/<pid>/io),
#     VmHWM, VmRSS in kB (status), minflt, majflt (stat)
#   "thread <tid> <comm> <on-CPU ns> <run-queue wait ns> <timeslices>
#     <voluntary_ctxt_switches> <nonvoluntary_ctxt_switches>"
sched_snapshot() {
	local out="$1" pid="$2" t comm sched vol nonvol
	{
		echo "time $(date +%s.%N)"
		awk '$1 ~ /^(syscr|syscw|read_bytes|write_bytes):$/ {sub(":", "", $1); print "proc", $1, $2}' \
			"/proc/$pid/io" 2> /dev/null || true
		awk '$1 ~ /^(VmHWM|VmRSS):$/ {sub(":", "", $1); print "proc", $1, $2}' \
			"/proc/$pid/status" 2> /dev/null || true
		# Fields after "(comm) ": minflt is 8th, majflt is 10th
		sed 's/.*) //' "/proc/$pid/stat" 2> /dev/null |
			awk '{print "proc minflt", $8; print "proc majflt", $10}' || true
		for t in /proc/"$pid"/task/*; do
			comm=$(tr ' ' '_' < "$t/comm" 2> /dev/null) || continue
			sched=$(cat "$t/schedstat" 2> /dev/null) || continue
			vol=$(awk '/^voluntary_ctxt_switches:/ {print $2}' "$t/status" 2> /dev/null) || continue
			nonvol=$(awk '/^nonvoluntary_ctxt_switches:/ {print $2}' "$t/status" 2> /dev/null) || continue
			echo "thread ${t##*/} $comm $sched $vol $nonvol"
		done
	} > "$out"
}

# probe_annotate <perf.data> <out dir>: perf annotate of the two picker
# functions. The picker runs on the network thread only.
probe_annotate() {
	local data="$1" out="$2" pat sym f
	for pat in request_a_block add_blocks_downloading; do
		f="$out/perf_annotate_leecher0_$pat.txt"
		sym=$("$PERF" report -i "$data" --stdio --no-children -g none --sort sym 2> /dev/null |
			grep -F "$pat" | head -n 1 | sed 's/.*\[\.\] //; s/[[:space:]]*$//') || true
		echo "symbol: ${sym:-not found}" > "$f"
		if [[ -n "$sym" ]]; then
			"$PERF" annotate -i "$data" --stdio -l -s "$sym" >> "$f" 2>&1 || true
		fi
	done
}

# --- Image, torrent, tracker ----------------------------------------------
if ((REUSE)); then
	[[ -s "$IMAGE" && -s "$TORRENT" && -n "$IMAGE_SHA256" ]] ||
		die "IMAGE_FILE, TORRENT_FILE and IMAGE_SHA256 must all be set"
	log "reuse image $IMAGE and torrent $TORRENT"
	ctl info "$TORRENT" | tee "$LOG_DIR/torrent_info.txt"
	IMAGE_SHA="$IMAGE_SHA256"
else
	log "create ${IMAGE_SIZE_MIB} MiB image (AES-256-CTR keystream, random key)"
	# openssl ends with SIGPIPE when head closes the pipe.
	set +o pipefail
	openssl enc -aes-256-ctr -nosalt -pass "pass:$(head -c 32 /dev/urandom | base64)" \
		< /dev/zero 2> /dev/null | head -c "$((IMAGE_SIZE_MIB * 1024 * 1024))" > "$IMAGE"
	set -o pipefail
	[[ $(stat -c %s "$IMAGE") == $((IMAGE_SIZE_MIB * 1024 * 1024)) ]] || die "image size is wrong"

	ctl mktorrent "$IMAGE" "$TORRENT" "$PIECE_SIZE" \
		"http://127.0.0.1:$TRACKER_PORT/announce" | tee "$LOG_DIR/torrent_info.txt"
	IMAGE_SHA=$(sha256sum "$IMAGE" | awk '{print $1}')
fi
INFO_HASH=$(awk -F= '/^info_hash=/ {print $2}' "$LOG_DIR/torrent_info.txt")
log "image sha256 $IMAGE_SHA"

# Whitelist mode: opentracker rejects announces for other info-hashes.
echo "$INFO_HASH" > "$WORK_DIR/whitelist.txt"
opentracker -i 127.0.0.1 -p "$TRACKER_PORT" -w "$WORK_DIR/whitelist.txt" \
	> "$LOG_DIR/tracker.log" 2>&1 &
PIDS+=($!)
log "opentracker on 127.0.0.1:$TRACKER_PORT, whitelist $INFO_HASH"

for t in "${TARGETS[@]:1}"; do
	truncate -s "$((IMAGE_SIZE_MIB * 1024 * 1024))" "$t"
done
# Optional: needs passwordless sudo (skipped in a container).
sync
if ((TMPFS_MOUNTED)); then
	# tmpfs pages cannot be dropped; the image stays in RAM anyway.
	log "page cache not dropped (tmpfs), skipped"
elif echo 3 | sudo -n tee /proc/sys/vm/drop_caches > /dev/null 2>&1; then
	log "page cache dropped"
else
	log "page cache not dropped (no sudo), skipped"
fi

# --- Start the instances ---------------------------------------------------
for i in 0 1 2; do
	tsan_env=()
	if [[ "$EZIO_TSAN" == 1 ]]; then
		# exitcode=0: a report alone does not change the exit status; the
		# classifier decides. A crash still gives a non-zero status.
		tsan_env=("TSAN_OPTIONS=halt_on_error=0 exitcode=0 history_size=4 log_path=$LOG_DIR/tsan_${NAMES[$i]} suppressions=$REPO/tests/ci/tsan.supp")
	fi
	limit=()
	if ((i == 0 && SEEDER_UPLOAD_LIMIT_MIB > 0)); then
		limit=(--upload-rate-limit "$SEEDER_UPLOAD_LIMIT_MIB")
	fi
	# shellcheck disable=SC2086
	env "${tsan_env[@]}" EZIO_STATS_INTERVAL="$STATS_INTERVAL" SPDLOG_LEVEL=info \
		"$EZIO_BIN" --listen "${GRPC[$i]}" --port "${BT[$i]}" \
		--allow-multiple-connections-per-ip "${limit[@]}" $EZIO_EXTRA \
		< /dev/null > "$LOG_DIR/ezio_${NAMES[$i]}.log" 2>&1 &
	EZIO_PIDS+=($!)
	PIDS+=($!)
done
echo "seeder=${EZIO_PIDS[0]} leecher0=${EZIO_PIDS[1]} leecher1=${EZIO_PIDS[2]}" > "$LOG_DIR/pids.txt"

for i in 0 1 2; do
	for _ in $(seq 300); do
		grep -q "Server listening" "$LOG_DIR/ezio_${NAMES[$i]}.log" && break
		sleep 0.2
	done
	grep -q "Server listening" "$LOG_DIR/ezio_${NAMES[$i]}.log" ||
		die "${NAMES[$i]} did not start"
done

# --- Transfer --------------------------------------------------------------
rc=0
ctl add "${GRPC[0]}" "$TORRENT" "${TARGETS[0]}" seed
sleep 1
for i in 0 1 2; do
	proc_snapshot "$LOG_DIR/proc_start_${NAMES[$i]}.txt" "${EZIO_PIDS[$i]}"
done
if [[ "$EZIO_PROFILE" == 1 ]]; then
	# perf attaches to all threads with the events off (-D -1), which can take
	# seconds, so it starts before the transfer. PROFILE_DELAY s after the
	# leechers are added (the "go" file), the "enable" command on the control
	# fifo starts the recording; the /proc start snapshot follows its ack, so
	# perf and /proc cover the same window.
	for i in "${PROFILED[@]}"; do
		(
			name="${NAMES[$i]}"
			pid="${EZIO_PIDS[$i]}"
			ctl_fifo="$PERF_DIR/$name.ctl"
			ack_fifo="$PERF_DIR/$name.ack"
			mkfifo "$ctl_fifo" "$ack_fifo"
			"$PERF" record -e cpu-clock -F "$PROFILE_FREQ" -g -p "$pid" -D -1 \
				--control "fifo:$ctl_fifo,$ack_fifo" -o "$PERF_DIR/$name.data" &
			perf_pid=$!
			echo "$perf_pid" > "$PERF_DIR/$name.pid"
			exec 3> "$ctl_fifo" 4< "$ack_fifo"
			until [[ -e "$PERF_DIR/go" ]]; do sleep 0.1; done
			sleep "$PROFILE_DELAY"
			echo enable >&3
			read -r -t 60 reply <&4 || reply="no ack"
			sched_snapshot "$LOG_DIR/proc_sched_${name}_start.txt" "$pid"
			echo "perf enable: $reply"
			wait "$perf_pid" || true
		) > "$LOG_DIR/perf_record_${NAMES[$i]}.log" 2>&1 &
		PERF_PIDS+=($!)
		PIDS+=($!)
	done
	log "perf started with events off; it records from ${PROFILE_DELAY} s after the leechers are added to the end of the transfer, ${PROFILE_FREQ} Hz"
fi
# Transfer start snapshots for the whole-transfer counters (probe).
for i in 0 1 2; do
	sched_snapshot "$LOG_DIR/proc_sched_${NAMES[$i]}_t0.txt" "${EZIO_PIDS[$i]}"
	ctl bytes "${GRPC[$i]}" > "$LOG_DIR/bytes_${NAMES[$i]}_t0.txt" || true
done
t_start=$(date +%s.%N)
MEM_PID=
if [[ "$EZIO_PROFILE" == 1 ]]; then
	meminfo "$LOG_DIR/meminfo_start.txt"
	# MemAvailable in kB once per second, for the lowest value.
	while :; do
		awk '/^MemAvailable:/ {print $2}' /proc/meminfo
		sleep 1
	done > "$LOG_DIR/memavailable_kb.txt" &
	MEM_PID=$!
	PIDS+=($!)
fi
# The probe starts perf before the adds, so it covers the whole transfer.
[[ "$EZIO_PROFILE" != 1 ]] || touch "$PERF_DIR/go"
ctl add "${GRPC[1]}" "$TORRENT" "${TARGETS[1]}"
ctl add "${GRPC[2]}" "$TORRENT" "${TARGETS[2]}"
log "leechers added, waiting (timeout ${TIMEOUT} s)"
t_wait=$(date +%s.%N)
ctl wait "$TIMEOUT" "${GRPC[1]}" "${GRPC[2]}" | tee "$LOG_DIR/wait.log" || rc=1
t_end=$(date +%s.%N)
if [[ "$EZIO_PROFILE" == 1 ]]; then
	meminfo "$LOG_DIR/meminfo_end.txt"
	kill "$MEM_PID" 2> /dev/null || true
	wait "$MEM_PID" 2> /dev/null || true
fi
# Stop perf before the shutdown so that it records only the transfer; the
# /proc end snapshot comes just before the stop. Each PERF_PIDS entry is the
# subshell that waits for its perf.
for i in "${PROFILED[@]}"; do
	f="$PERF_DIR/${NAMES[$i]}.pid"
	if [[ -s "$f" ]]; then
		sched_snapshot "$LOG_DIR/proc_sched_${NAMES[$i]}_end.txt" "${EZIO_PIDS[$i]}"
		kill -INT "$(cat "$f")" 2> /dev/null || true
	fi
done
for pid in "${PERF_PIDS[@]}"; do
	if ! timeout 60 tail --pid="$pid" -f /dev/null; then
		log "ERROR: perf subshell $pid did not stop in 60 s, kill it"
		pkill -9 -P "$pid" 2> /dev/null || true
		kill -9 "$pid" 2> /dev/null || true
	fi
	# perf can exit with 130 after SIGINT; the data file check below decides.
	wait "$pid" 2> /dev/null || true
done
seeder_up=$(ctl uploaded "${GRPC[0]}") || seeder_up=0
for i in 0 1 2; do
	ctl bytes "${GRPC[$i]}" > "$LOG_DIR/bytes_${NAMES[$i]}_end.txt" || true
done
for i in 0 1 2; do
	proc_snapshot "$LOG_DIR/proc_end_${NAMES[$i]}.txt" "${EZIO_PIDS[$i]}" || true
done
((rc == 0)) || log "ERROR: a leecher did not finish"

# Let one more stats report cover the end of the transfer.
sleep "$((STATS_INTERVAL + 1))"

# --- Shutdown: every instance must exit with status 0 ----------------------
for i in 0 1 2; do
	ctl shutdown "${GRPC[$i]}"
done
: > "$LOG_DIR/exit.txt"
for i in 0 1 2; do
	pid="${EZIO_PIDS[$i]}"
	if ! timeout 120 tail --pid="$pid" -f /dev/null; then
		log "ERROR: ${NAMES[$i]} did not exit in 120 s, kill it"
		kill -9 "$pid" 2> /dev/null || true
	fi
	status=0
	wait "$pid" || status=$?
	echo "${NAMES[$i]}=$status" >> "$LOG_DIR/exit.txt"
	if ((status != 0)); then
		log "ERROR: ${NAMES[$i]} exited with status $status"
		rc=1
	fi
done

# --- Verify ----------------------------------------------------------------
: > "$LOG_DIR/sha.txt"
for i in 1 2; do
	sha=$(sha256sum "${TARGETS[$i]}" | awk '{print $1}')
	if [[ "$sha" == "$IMAGE_SHA" ]]; then
		echo "${NAMES[$i]}=OK" >> "$LOG_DIR/sha.txt"
	else
		echo "${NAMES[$i]}=FAIL" >> "$LOG_DIR/sha.txt"
		log "ERROR: ${NAMES[$i]} sha256 $sha does not match"
		rc=1
	fi
done
log "sha256: $(tr '\n' ' ' < "$LOG_DIR/sha.txt")"

if [[ "$EZIO_TSAN" == 1 ]]; then
	: > "$LOG_DIR/tsan_counts.txt"
	for i in 0 1 2; do
		files=("$LOG_DIR"/tsan_"${NAMES[$i]}".*)
		[[ -e "${files[0]}" ]] || files=()
		read -r n_all n_ezio < <("$PY" "$REPO/tests/ci/tsan_classify.py" "$REPO" "${files[@]}")
		"$PY" "$REPO/tests/ci/tsan_classify.py" -v "$REPO" "${files[@]}" \
			> "$LOG_DIR/tsan_ezio_${NAMES[$i]}.txt"
		echo "${NAMES[$i]} $n_all $n_ezio" >> "$LOG_DIR/tsan_counts.txt"
		log "tsan ${NAMES[$i]}: reports $n_all, with EZIO frames $n_ezio"
		if ((n_ezio != 0)); then
			log "ERROR: ThreadSanitizer report in EZIO code, see tsan_ezio_${NAMES[$i]}.txt"
			rc=1
		fi
	done
fi

if [[ "$EZIO_PROFILE" == 1 ]]; then
	inputs=()
	for i in "${PROFILED[@]}"; do
		name="${NAMES[$i]}"
		data="$PERF_DIR/$name.data"
		if [[ ! -s "$data" ]]; then
			log "ERROR: perf recorded nothing for $name, see perf_record_$name.log"
			rc=1
			continue
		fi
		"$PERF" report -i "$data" --stdio --no-children --no-inline -g none --percent-limit 0.2 \
			--sort comm,dso,sym > "$LOG_DIR/perf_report_$name.txt" 2> /dev/null ||
			log "perf report failed for $name"
		inputs+=("$name=$data")
	done
	if ((TMPFS_MOUNTED)); then
		storage="tmpfs in RAM (${WORK_TMPFS_MIB} MiB); page cache drop skipped, tmpfs pages cannot be dropped"
	else
		storage="a file system on the runner disk; page cache dropped before the transfer if sudo works"
	fi
	if [[ "$PROBE_ANNOTATE" == 1 && -s "$PERF_DIR/leecher0.data" ]]; then
		probe_annotate "$PERF_DIR/leecher0.data" "$LOG_DIR"
	fi
	if ((${#inputs[@]})); then
		log "perf summary for: ${inputs[*]}"
		if ! "$PY" "$REPO/tests/ci/perf_summary.py" --perf "$PERF" --freq "$PROFILE_FREQ" \
			--proc-dir "$LOG_DIR" --folded-dir "$LOG_DIR" --folded-max-mib "${FOLDED_MAX_MIB:-20}" \
				--storage "$storage" "${inputs[@]}" \
			> "$LOG_DIR/perf_summary.md" 2> "$LOG_DIR/perf_summary.log"; then
			log "ERROR: perf summary failed or a network thread has no samples"
			cat "$LOG_DIR/perf_summary.log"
			rc=1
		fi
	fi
fi

awk -v a="$t_start" -v b="$t_end" 'BEGIN { printf "wall=%.1f\n", b - a }' > "$LOG_DIR/meta.txt"
echo "t_start=$t_start t_wait=$t_wait t_end=$t_end piece_size=$PIECE_SIZE" \
	"request_queue=${EZIO_PROBE_MAX_OUT_REQUEST_QUEUE:-default}" >> "$LOG_DIR/meta.txt"
echo "seeder_up_bytes=$seeder_up upload_limit_mib=$SEEDER_UPLOAD_LIMIT_MIB" >> "$LOG_DIR/meta.txt"

# The seeder's payload upload over the whole transfer must follow the limit.
# The two leechers also upload to each other; that traffic is not counted.
if ((SEEDER_UPLOAD_LIMIT_MIB > 0)); then
	ratio=$(awk -v u="$seeder_up" -v a="$t_start" -v b="$t_end" -v l="$SEEDER_UPLOAD_LIMIT_MIB" \
		'BEGIN { printf "%.2f", u / 1048576 / (b - a) / l }')
	log "seeder upload: $seeder_up bytes, $ratio x the limit of $SEEDER_UPLOAD_LIMIT_MIB MiB/s"
	if ! awk -v r="$ratio" 'BEGIN { exit !(r >= 0.7 && r <= 1.3) }'; then
		log "ERROR: seeder upload rate is not within 0.7x to 1.3x of the limit"
		rc=1
	fi
fi
"$PY" "$REPO/tests/ci/loopback_summary.py" "$LOG_DIR" "$IMAGE_SIZE_MIB" "$rc" \
	> "$LOG_DIR/summary.md" || log "summary script failed"
cat "$LOG_DIR/summary.md"

exit "$rc"
