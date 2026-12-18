#!/usr/bin/env python3
"""Metrics of the picker probe runs; Markdown on stdout, runs.json in the dir.

probe_metrics.py [--image-mib N] <out_dir>

<out_dir> has one directory per run (r<round>_<variant>) written by
loopback_test.sh in profile mode, with variant.txt from probe_picker.sh.
"""
import argparse
import collections
import gzip
import json
import os
import re
import sys

ROLES = ("seeder", "leecher0")
GRPC_NAME = {"127.0.0.1:50062": "leecher0", "127.0.0.1:50063": "leecher1"}
GIB = float(1 << 30)
BLOCK = 16384
RE_NET = re.compile(r"network thread \(tid (\d+)")


def kv(path):
    out = {}
    try:
        with open(path) as f:
            for w in f.read().split():
                if "=" in w:
                    k, v = w.split("=", 1)
                    out[k] = v
    except OSError:
        pass
    return out


def net_tids(path):
    """{instance: network thread tid} from perf_summary.md."""
    out, name = {}, None
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("### "):
                    name = line[4:].strip()
                m = RE_NET.search(line)
                if m and name in ROLES and name not in out:
                    out[name] = m.group(1)
    except OSError:
        pass
    return out


def sched(path):
    """{tid: (comm, on-CPU ns, run-queue wait ns, voluntary, nonvoluntary)};
    the snapshot time is under the key "time"."""
    out = {}
    try:
        with open(path) as f:
            for line in f:
                w = line.split()
                if len(w) == 8 and w[0] == "thread":
                    out[w[1]] = (w[2], int(w[3]), int(w[4]), int(w[6]), int(w[7]))
                elif len(w) == 2 and w[0] == "time":
                    out["time"] = float(w[1])
    except OSError:
        return None
    return out


def folded(path):
    """Yield (tid, frames root first, count)."""
    with gzip.open(path, "rt", errors="replace") as f:
        for line in f:
            stack, _, n = line.rstrip("\n").rpartition(" ")
            parts = stack.split(";")
            if len(parts) < 2:
                continue
            yield parts[1][len("tid-"):], parts[2:], int(n)


def is_picker(fr):
    return "piece_picker::" in fr or "request_a_block(" in fr


def perf_metrics(path, net):
    m = collections.Counter()
    if not os.path.exists(path) or not net:
        return m
    for tid, frames, n in folded(path):
        if tid != net or not frames:
            continue
        m["net_samples"] += n
        leaf = frames[-1]
        if any(is_picker(fr) for fr in frames):
            m["picker_incl"] += n
        if "add_blocks_downloading" in leaf:
            m["add_blocks_self"] += n
        if "request_a_block(" in leaf:
            m["rab_self"] += n
        # expand_piece runs only in whole-piece mode (prefer_contiguous_blocks).
        if any("expand_piece" in fr for fr in frames):
            m["expand_piece_incl"] += n
        # Whole-piece mode picks many blocks per call, so pick_pieces runs rarely.
        if any("piece_picker::pick_pieces(" in fr for fr in frames):
            m["pick_pieces_incl"] += n
        if "memmove" in leaf and not leaf.endswith("_[k]"):
            m["memmove_all"] += n
            if len(frames) > 1 and "fill_send_buffer" in frames[-2]:
                m["memmove_fsb_direct"] += n
            if any("fill_send_buffer" in fr for fr in frames):
                m["memmove_fsb_any"] += n
            if len(frames) > 1 and "incoming_piece" in frames[-2]:
                m["memmove_ip_direct"] += n
    return m


def run_metrics(d, image_mib, freq):
    r = {"run": os.path.basename(d)}
    r.update(kv(os.path.join(d, "variant.txt")))
    meta = kv(os.path.join(d, "meta.txt"))
    try:
        offset = float(meta["t_wait"]) - float(meta["t_start"])
    except (KeyError, ValueError):
        offset = None
    try:
        with open(os.path.join(d, "wait.log")) as f:
            for line in f:
                w = line.split()
                if len(w) >= 3 and w[0] == "finished" and w[1] in GRPC_NAME and offset is not None:
                    t = float(w[2]) + offset
                    r["%s_time_s" % GRPC_NAME[w[1]]] = t
                    r["%s_rate_mib_s" % GRPC_NAME[w[1]]] = image_mib / t
    except OSError:
        pass
    for name in ("seeder", "leecher0", "leecher1"):
        try:
            with open(os.path.join(d, "ezio_%s.log" % name)) as f:
                for line in f:
                    m = re.search(r"max_out_request_queue=(\d+) max_allowed_in_request_queue=(\d+)",
                                  line)
                    if m:
                        r["%s_queue" % name] = "%s/%s" % m.groups()
                    m = re.search(r"whole_pieces_threshold=(-?\d+)", line)
                    if m:
                        r["%s_wpt" % name] = m.group(1)
        except OSError:
            pass
    tids = net_tids(os.path.join(d, "perf_summary.md"))
    for role in ROLES:
        a = sched(os.path.join(d, "proc_sched_%s_t0.txt" % role))
        b = sched(os.path.join(d, "proc_sched_%s_end.txt" % role))
        b0 = kv(os.path.join(d, "bytes_%s_t0.txt" % role))
        b1 = kv(os.path.join(d, "bytes_%s_end.txt" % role))
        try:
            down = int(b1["payload_down"]) - int(b0.get("payload_down", 0))
            up = int(b1["payload_up"]) - int(b0.get("payload_up", 0))
        except (KeyError, ValueError):
            down = up = None
        net = tids.get(role)
        if a and b and net in a and net in b:
            r["%s_net_cpu_s" % role] = (b[net][1] - a[net][1]) / 1e9
            r["%s_net_rq_s" % role] = (b[net][2] - a[net][2]) / 1e9
            if "time" in a and "time" in b and b["time"] > a["time"]:
                wall = b["time"] - a["time"]
                # Neither on a CPU nor waiting for one: asleep (blocked).
                asleep = wall - r["%s_net_cpu_s" % role] - r["%s_net_rq_s" % role]
                r["%s_net_asleep_pct" % role] = 100.0 * asleep / wall
                r["%s_net_vcs_per_s" % role] = (b[net][3] - a[net][3]) / wall
        if a and b:
            aio = [t for t in b if t != "time" and t in a and b[t][0].startswith("ezio-aio")]
            r["%s_aio_threads" % role] = len(aio)
            r["%s_aio_cpu_s" % role] = sum(b[t][1] - a[t][1] for t in aio) / 1e9
        if down is not None:
            moved = (down + up) / GIB
            r["%s_down_gib" % role] = down / GIB
            r["%s_up_gib" % role] = up / GIB
            if moved > 0:
                for k in ("net_cpu_s", "aio_cpu_s"):
                    if "%s_%s" % (role, k) in r:
                        r["%s_%s_per_gib" % (role, k[:-2])] = r["%s_%s" % (role, k)] / moved
        pm = perf_metrics(os.path.join(d, "perf_folded_%s.txt.gz" % role), net)
        keys = (("net_samples", "picker_incl", "add_blocks_self", "rab_self",
                 "expand_piece_incl", "pick_pieces_incl") if role == "leecher0"
                else ("net_samples", "memmove_all", "memmove_fsb_direct", "memmove_fsb_any"))
        keys += ("memmove_ip_direct",) if role == "leecher0" else ()
        for k in keys:
            r["%s_perf_%s" % (role, k)] = pm[k]
            if k != "net_samples" and pm["net_samples"]:
                r["%s_perf_%s_pct" % (role, k)] = 100.0 * pm[k] / pm["net_samples"]
        # memmove time per block: samples x nominal sample period / blocks.
        k, nbytes = (("memmove_ip_direct", down) if role == "leecher0"
                     else ("memmove_fsb_direct", up))
        if nbytes:
            r["%s_%s_ns_per_block" % (role, k)] = pm[k] / freq * 1e9 / (nbytes / BLOCK)
        if pm["net_samples"] and r.get("%s_net_cpu_s" % role):
            # Samples against schedstat on-CPU time; below 1 when perf missed time.
            r["%s_perf_coverage" % role] = pm["net_samples"] / freq / r["%s_net_cpu_s" % role]
    return r


# (key, label, format)
METRICS = [
    ("leecher0_time_s", "leecher0 transfer time s", "%.2f"),
    ("leecher1_time_s", "leecher1 transfer time s", "%.2f"),
    ("leecher0_rate_mib_s", "leecher0 rate MiB/s", "%.0f"),
    ("leecher1_rate_mib_s", "leecher1 rate MiB/s", "%.0f"),
    ("seeder_net_cpu_s", "seeder net thread on-CPU s", "%.2f"),
    ("seeder_net_asleep_pct", "seeder net thread asleep % of wall", "%.1f"),
    ("seeder_net_vcs_per_s", "seeder net thread voluntary cs/s", "%.0f"),
    ("seeder_net_rq_s", "seeder net thread run-queue wait s", "%.2f"),
    ("seeder_up_gib", "seeder payload sent GiB", "%.2f"),
    ("seeder_down_gib", "seeder payload received GiB", "%.3f"),
    ("seeder_net_cpu_per_gib", "seeder net thread CPU s/GiB", "%.3f"),
    ("seeder_aio_cpu_per_gib", "seeder aio workers CPU s/GiB", "%.3f"),
    ("leecher0_net_cpu_s", "leecher0 net thread on-CPU s", "%.2f"),
    ("leecher0_net_asleep_pct", "leecher0 net thread asleep % of wall", "%.1f"),
    ("leecher0_net_vcs_per_s", "leecher0 net thread voluntary cs/s", "%.0f"),
    ("leecher0_net_rq_s", "leecher0 net thread run-queue wait s", "%.2f"),
    ("leecher0_down_gib", "leecher0 payload received GiB", "%.2f"),
    ("leecher0_up_gib", "leecher0 payload sent GiB", "%.2f"),
    ("leecher0_net_cpu_per_gib", "leecher0 net thread CPU s/GiB", "%.3f"),
    ("leecher0_aio_cpu_per_gib", "leecher0 aio workers CPU s/GiB", "%.3f"),
    ("leecher0_perf_net_samples", "leecher0 net samples", "%.0f"),
    ("leecher0_perf_picker_incl", "leecher0 picker incl samples", "%.0f"),
    ("leecher0_perf_picker_incl_pct", "leecher0 picker incl %", "%.1f"),
    ("leecher0_perf_add_blocks_self_pct", "leecher0 add_blocks_downloading self %", "%.1f"),
    ("leecher0_perf_rab_self_pct", "leecher0 request_a_block self %", "%.1f"),
    ("leecher0_perf_add_blocks_self", "leecher0 add_blocks_downloading self samples", "%.0f"),
    ("leecher0_perf_expand_piece_incl", "leecher0 expand_piece incl samples", "%.0f"),
    ("leecher0_perf_pick_pieces_incl_pct", "leecher0 pick_pieces incl %", "%.1f"),
    ("seeder_perf_net_samples", "seeder net samples", "%.0f"),
    ("seeder_perf_memmove_fsb_direct", "seeder memmove <- fill_send_buffer samples", "%.0f"),
    ("seeder_perf_memmove_fsb_direct_pct", "seeder memmove <- fill_send_buffer %", "%.1f"),
    ("seeder_perf_memmove_fsb_any_pct", "seeder memmove under fill_send_buffer (any depth) %",
     "%.1f"),
    ("seeder_memmove_fsb_direct_ns_per_block", "seeder memmove <- fill_send_buffer ns/block sent",
     "%.0f"),
    ("leecher0_perf_memmove_ip_direct", "leecher0 memmove <- incoming_piece samples", "%.0f"),
    ("leecher0_perf_memmove_ip_direct_pct", "leecher0 memmove <- incoming_piece %", "%.1f"),
    ("leecher0_memmove_ip_direct_ns_per_block",
     "leecher0 memmove <- incoming_piece ns/block received", "%.0f"),
    ("seeder_perf_coverage", "seeder perf samples / schedstat on-CPU", "%.2f"),
    ("leecher0_perf_coverage", "leecher0 perf samples / schedstat on-CPU", "%.2f"),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image-mib", type=float, default=3072)
    ap.add_argument("--freq", type=float, default=1999, help="perf sample frequency in Hz")
    ap.add_argument("--baseline", default="E")
    ap.add_argument("--order", default="", help="variant order, comma separated")
    ap.add_argument("out_dir")
    args = ap.parse_args()
    runs = []
    for e in sorted(os.listdir(args.out_dir)):
        d = os.path.join(args.out_dir, e)
        if os.path.isdir(d) and os.path.exists(os.path.join(d, "variant.txt")):
            runs.append(run_metrics(d, args.image_mib, args.freq))
    with open(os.path.join(args.out_dir, "runs.json"), "w") as f:
        json.dump(runs, f, indent=1, sort_keys=True)
    by = collections.defaultdict(list)
    order = []
    for r in runs:
        v = r.get("variant", "?")
        if v not in by:
            order.append(v)
        by[v].append(r)
    BASELINE = args.baseline
    if args.order:
        order = [v for v in args.order.split(",") if v in by] + [
            v for v in order if v not in args.order.split(",")]
    elif BASELINE in by:
        order = [BASELINE] + [v for v in order if v != BASELINE]

    p = print
    p("## Picker probe results")
    p()
    try:
        with open(os.path.join(args.out_dir, "cpu.txt")) as f:
            p("Runner CPU: %s; %s" % (f.read().strip(), " ".join(
                "%s=%s" % i for i in kv(os.path.join(args.out_dir, "meta.txt")).items()
                if i[0] == "replica")))
        p()
    except OSError:
        pass
    p("Variants:")
    for v in order:
        r = by[v][0]
        p("- %s: piece %s MiB, queue override %s, whole_pieces_threshold override %s; runs %d; "
          "logged queue (max_out/max_allowed_in) seeder %s, leecher0 %s, leecher1 %s; logged "
          "whole_pieces_threshold %s/%s/%s"
          % (v, r.get("piece_mib"), r.get("queue"), r.get("wpt", "-"), len(by[v]),
             r.get("seeder_queue", "-"), r.get("leecher0_queue", "-"),
             r.get("leecher1_queue", "-"), r.get("seeder_wpt", "-"),
             r.get("leecher0_wpt", "-"), r.get("leecher1_wpt", "-")))
    p()
    p("Mean [min..max] of the runs. diff: mean against %s. sep: yes if the min..max "
      "ranges of the two variants do not overlap." % BASELINE)
    p()
    p("| metric | " + " | ".join(order) + " |")
    p("|---|" + "---|" * len(order))
    for key, label, fmt in METRICS:
        cells = []
        base = [r[key] for r in by.get(BASELINE, []) if key in r]
        for v in order:
            vals = [r[key] for r in by[v] if key in r]
            if not vals:
                cells.append("-")
                continue
            mean = sum(vals) / len(vals)
            c = ("%s [%s..%s]" % (fmt, fmt, fmt)) % (mean, min(vals), max(vals))
            if v != BASELINE and base:
                bm = sum(base) / len(base)
                diff = "%+.1f%%" % (100.0 * (mean - bm) / bm) if bm else "-"
                sep = min(vals) > max(base) or max(vals) < min(base)
                c += "<br>diff %s, sep %s" % (diff, "yes" if sep else "no")
            cells.append(c)
        p("| %s | %s |" % (label, " | ".join(cells)))
    p()
    p("<details><summary>Raw values per run</summary>")
    p()
    p("| run | " + " | ".join(k for k, _, _ in METRICS) + " |")
    p("|---|" + "---|" * len(METRICS))
    for r in runs:
        p("| %s | %s |" % (r["run"], " | ".join(
            (f % r[k]) if k in r else "-" for k, _, f in METRICS)))
    p()
    p("</details>")
    return 0


if __name__ == "__main__":
    sys.exit(main())
