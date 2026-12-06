"""Build history: saved per-build profiles, the cost-per-phase report (`fatk -p`, `fatk --profile`), and the
duration prediction / live ETA built from that history."""
import json
import os
import re
import time

from . import context as ctx
from .context import CPU_RATE, MEM_RATE, die


def profile_report(prof):
    """Cost per phase from the remote samples, plus what-if costs for other core requests (assuming the
    same speed, i.e. that the burst capacity actually used stays available)."""
    req, mem_req, warm_s = prof["cpu_req"], prof["mem_req_mib"] / 1024, prof["warm_s"]
    samples = [x for x in prof["samples"] if x[1] is not None]
    if not samples:
        print("[profile] no CPU samples (no /proc/stat on the build machine?)")
        return
    rows, order = {}, []
    prev_t = 0.0
    for t, busy, mem, ph in samples:
        dt, prev_t = t - prev_t, t
        cores = busy / 2  # Modal bills physical cores; a core is 2 hardware threads
        r = rows.setdefault(ph, {"s": 0.0, "thr_s": 0.0, "mem": 0.0, "cost": 0.0, "idle": 0.0})
        if ph not in order:
            order.append(ph)
        r["s"] += dt
        r["thr_s"] += busy * dt
        r["mem"] = max(r["mem"], mem)
        r["cost"] += (max(req, cores) * CPU_RATE + max(mem_req, mem) * MEM_RATE) * dt / 3600
        r["idle"] += max(0.0, req - cores) * CPU_RATE * dt / 3600
    tot = {k: sum(r[k] for r in rows.values()) for k in ("s", "thr_s", "cost", "idle")}
    peak_mem = max(r["mem"] for r in rows.values())
    print(f"[profile] request {req:g} cores / {mem_req:.0f} GiB; samples every 2 s; phases from make output (approx.)")
    print(f"  {'phase':15s} {'time':>7s} {'avg thr':>8s} {'peak mem':>9s} {'cost':>8s} {'idle floor':>11s}")
    for ph in order:
        r = rows[ph]
        print(f"  {ph:15s} {r['s']:6.0f}s {r['thr_s'] / max(r['s'], 1):8.1f} {r['mem']:7.1f}Gi "
              f"${r['cost']:7.3f} ${r['idle']:9.3f}")
    print(f"  {'total':15s} {tot['s']:6.0f}s {tot['thr_s'] / max(tot['s'], 1):8.1f} {peak_mem:7.1f}Gi "
          f"${tot['cost']:7.3f} ${tot['idle']:9.3f}")
    print("  'idle floor' = paid-for request cores that sat unused (billing is max(request, use)).")
    print(f"[profile] what-if request (same run, same speed), incl. the {warm_s // 60} min warm window:")
    for r_c in sorted({2, 4, 8, 16, 32, req}):
        c = sum((max(r_c, b / 2) * CPU_RATE + max(mem_req, m) * MEM_RATE) * 2 / 3600 for _, b, m, _ in samples)
        c += (r_c * CPU_RATE + mem_req * MEM_RATE) * warm_s / 3600
        print(f"  {r_c:4g} cores: ${c:.3f}{'   <- current' if r_c == req else ''}")
    print(f"[profile] memory: peak {peak_mem:.1f} GiB vs request {mem_req:.0f} GiB")
    cl = prof.get("client", {})
    if cl:
        print(f"[profile] client side: container start {cl.get('start_s', 0):.0f}s, download "
              f"{cl.get('download_s', 0):.0f}s for {cl.get('download_mib', 0):.0f} MiB (not billed as compute)")


def save_profile(res, cpu, mem, warm_s, client, slot="", make_args=()):
    d = os.path.join(ctx.CACHE, "profiles")
    os.makedirs(d, exist_ok=True)
    prof = {"time": time.time(), "cpu_req": cpu[0], "cpu_max": cpu[1], "mem_req_mib": mem[0], "warm_s": warm_s,
            "wall_s": res.get("wall_s"), "src_s": res.get("src_s"), "build_s": res.get("build_s"),
            "warm": res.get("warm"), "samples": res.get("profile", []), "client": client, "slot": slot,
            "make": list(make_args), "n_obj": res.get("n_obj"), "config_changed": res.get("config_changed"),
            "rc": res.get("rc")}
    with open(os.path.join(d, time.strftime("%Y%m%d-%H%M%S") + ".json"), "w") as f:
        json.dump(prof, f)
    return prof


def history(slot, make_args):
    """Successful past builds of this tree with the same make args, newest last."""
    d = os.path.join(ctx.CACHE, "profiles")
    out = []
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        try:
            p = json.load(open(os.path.join(d, f)))
        except ValueError:
            continue
        if p.get("slot") == slot and p.get("make") == list(make_args) and p.get("rc") == 0 and p.get("wall_s"):
            out.append(p)
    return out


class Eta:
    """Predicts this build's remote duration from history and annotates progress lines with an ETA."""

    def __init__(self, slot, make_args, warm_s):
        hist = history(slot, make_args)
        last_end = hist[-1]["time"] if hist else 0
        self.warm = bool(hist) and time.time() - last_end < warm_s - 20  # container probably still up
        same = [p for p in hist if bool(p.get("warm")) == self.warm][-3:]
        self.expect = sorted(p["wall_s"] for p in same)[len(same) // 2] if same else None
        self.n_total = sorted(p["n_obj"] for p in same if p.get("n_obj"))[-1] if same and not self.warm \
            and any(p.get("n_obj") for p in same) else None
        self.n_hist = len(same)
        self.t0 = None

    def banner(self):
        kind = "warm (incremental)" if self.warm else "cold (fresh container, ccache)"
        if self.expect is None:
            guess = "a few minutes" if self.warm else "roughly 5-15 min"
            return f"[fatk] likely {kind}; no history for this tree + make args yet, expect {guess}"
        return (f"[fatk] likely {kind}: expect ~{self.expect / 60:.1f} min remote "
                f"(median of {self.n_hist} previous), plus container start and download")

    def annotate(self, line):
        if self.t0 is None:
            self.t0 = time.time()
        m = re.match(r"\[\s*(\d+)s\]\s+(\d+) built \|", line)
        if not m or self.expect is None:
            return line
        el = time.time() - self.t0
        if self.n_total:
            frac = min(int(m.group(2)) / self.n_total, 0.99)
            rem = el / max(frac, 0.01) * (1 - frac) if frac > 0.05 else self.expect - el
            return f"{line}  [~{frac * 100:.0f}%, ~{max(rem, 0) / 60:.1f} min left]"
        rem = self.expect - el
        return f"{line}  [{'~%.1f min left' % (rem / 60) if rem > 0 else 'over the usual time'}]"


def profile_cmd(argv):
    d = os.path.join(ctx.CACHE, "profiles")
    files = sorted(os.listdir(d)) if os.path.isdir(d) else []
    n = int(argv[0]) if argv else 1
    if len(files) < n:
        die("no saved profile yet: run a build first")
    print(f"[profile] {files[-n]}")
    profile_report(json.load(open(os.path.join(d, files[-n]))))

