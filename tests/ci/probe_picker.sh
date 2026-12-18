#!/usr/bin/env bash
# Probe: piece size and request queue depth against network thread CPU.
# One image in a tmpfs, one torrent per piece size, ROUNDS rounds of the
# variants in interleaved order; each run is loopback_test.sh in profile
# mode with the reused image.
#
# Environment:
#   EZIO_BIN, PERF   as for loopback_test.sh
#   OUT_DIR          one log directory per run, results.md (required)
#   BASE_DIR         tmpfs mount point for the image and the targets (required)
#   SCRATCH_DIR      perf data, on the runner disk (required)
#   IMAGE_SIZE_MIB   default 3072
#   TMPFS_MIB        default 9728
#   ROUNDS           default 4
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
: "${OUT_DIR:?}" "${BASE_DIR:?}" "${SCRATCH_DIR:?}"
IMAGE_SIZE_MIB="${IMAGE_SIZE_MIB:-3072}"
TMPFS_MIB="${TMPFS_MIB:-9728}"
ROUNDS="${ROUNDS:-4}"
# name:piece size MiB:request queue depth:whole_pieces_threshold
# (0 and "-": no override)
VARIANTS=(c2000:16:0:- c1000:16:1000:- c500:16:500:- c250:16:250:- c125:16:125:-
	c64:16:64:- c16:16:16:-)
BASELINE=c500
PROC_MARGIN_MIB=3072

log() { echo "[$(date +%H:%M:%S)] $*"; }

mkdir -p "$OUT_DIR" "$BASE_DIR" "$SCRATCH_DIR"
lscpu | sed -n 's/^Model name:[[:space:]]*//p' > "$OUT_DIR/cpu.txt"
echo "replica=${REPLICA:-0} cpu=$(tr ' ' '_' < "$OUT_DIR/cpu.txt")" > "$OUT_DIR/meta.txt"
log "CPU: $(cat "$OUT_DIR/cpu.txt")"
avail_mib=$(awk '/^MemAvailable:/ {print int($2 / 1024)}' /proc/meminfo)
need_mib=$((3 * IMAGE_SIZE_MIB + PROC_MARGIN_MIB))
log "MemAvailable $avail_mib MiB, need $need_mib MiB"
((avail_mib >= need_mib)) || {
	log "ERROR: not enough memory"
	exit 1
}
sudo -n mount -t tmpfs -o "size=${TMPFS_MIB}m,mode=0700,uid=$(id -u),gid=$(id -g)" tmpfs "$BASE_DIR"
# shellcheck disable=SC2329 # called by the EXIT trap
cleanup() { sudo -n umount "$BASE_DIR" || true; }
trap cleanup EXIT

PYDIR="$SCRATCH_DIR/py"
mkdir -p "$PYDIR"
python3 -m grpc_tools.protoc -I "$REPO" --python_out="$PYDIR" --grpc_python_out="$PYDIR" \
	"$REPO/ezio.proto"
ctl() { PYTHONPATH="$PYDIR" python3 "$REPO/tests/ci/loopback_ctl.py" "$@"; }

IMAGE="$BASE_DIR/image/0000000000000000"
mkdir -p "$BASE_DIR/image"
log "create ${IMAGE_SIZE_MIB} MiB image"
set +o pipefail
openssl enc -aes-256-ctr -nosalt -pass "pass:$(head -c 32 /dev/urandom | base64)" \
	< /dev/zero 2> /dev/null | head -c "$((IMAGE_SIZE_MIB * 1024 * 1024))" > "$IMAGE"
set -o pipefail
SHA=$(sha256sum "$IMAGE" | awk '{print $1}')
for mib in $(printf '%s\n' "${VARIANTS[@]}" | cut -d: -f2 | sort -un); do
	ctl mktorrent "$IMAGE" "$BASE_DIR/image/p$mib.torrent" "$((mib * 1024 * 1024))" \
		"http://127.0.0.1:6979/announce" | tee "$OUT_DIR/torrent_p$mib.txt"
done

failed=0
for round in $(seq "$ROUNDS"); do
	for v in "${VARIANTS[@]}"; do
		IFS=: read -r name piece queue wpt <<< "$v"
		run="r${round}_$name"
		log "run $run: piece ${piece} MiB, queue ${queue}, whole_pieces_threshold ${wpt}"
		qenv=()
		((queue == 0)) || qenv+=("EZIO_PROBE_MAX_OUT_REQUEST_QUEUE=$queue")
		[[ "$wpt" == - ]] || qenv+=("EZIO_PROBE_WHOLE_PIECES_THRESHOLD=$wpt")
		annotate=0
		[[ "$round$name" != "1$BASELINE" ]] || annotate=1
		rm -rf "$SCRATCH_DIR/perf"
		if ! env "${qenv[@]}" IMAGE_FILE="$IMAGE" TORRENT_FILE="$BASE_DIR/image/p$piece.torrent" \
			IMAGE_SHA256="$SHA" PIECE_SIZE_MIB="$piece" IMAGE_SIZE_MIB="$IMAGE_SIZE_MIB" \
			WORK_DIR="$BASE_DIR/run" LOG_DIR="$OUT_DIR/$run" PERF_DIR="$SCRATCH_DIR/perf" \
			FOLDED_MAX_MIB=200 EZIO_PROFILE=1 PROFILE_DELAY=0 PROFILE_FREQ=1999 STATS_INTERVAL=5 TIMEOUT=600 \
			PROBE_ANNOTATE="$annotate" "$REPO/tests/ci/loopback_test.sh" > /dev/null; then
			log "ERROR: run $run failed, see $run/script.log"
			failed=1
		fi
		mkdir -p "$OUT_DIR/$run"
		echo "variant=$name piece_mib=$piece queue=$queue wpt=$wpt round=$round" > "$OUT_DIR/$run/variant.txt"
		# The targets and perf data of a run must not stay in memory.
		rm -rf "$BASE_DIR/run" "$SCRATCH_DIR/perf"
		df -m "$BASE_DIR" | tail -n 1
	done
done

order=$(printf '%s\n' "${VARIANTS[@]}" | cut -d: -f1 | paste -sd,)
python3 "$REPO/tests/ci/probe_metrics.py" --baseline "$BASELINE" --order "$order" "$OUT_DIR" \
	> "$OUT_DIR/results.md"
exit "$failed"
