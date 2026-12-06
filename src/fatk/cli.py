"""fatk: compile the Linux kernel tree you're in on Modal; the artifacts come back into the tree.

  fatk                          make -j<nproc> (default target: vmlinux, bzImage, modules)
  fatk make -j80 W=1 vmlinux    exactly your make args, nothing added (no -j either)
  fatk -v make ...              stream the full make output instead of a line every 10 s
  fatk --no-vmlinux             don't download vmlinux this time (it comes as a zstd delta otherwise)
  fatk --fast                   as fast as possible: 64 dedicated cores, for full/cold rebuilds; its
                                container stops 1 min after (~$3.5/h while it runs)
  fatk --get-vmlinux            fetch the last build's vmlinux now (for gdb, crash, bpftool, selftests)
  fatk -n                       show what would be sent; starts nothing
  fatk --over-budget ...        run even though [budget] monthly_usd is reached
  fatk --clean ...              build from an empty build dir (no warm state, no snapshot); ccache still used
  fatk --no-ccache ...          compile every file for real; fresh results replace the ccache entries
  fatk --get-build [DIR] [-y]   download the last successful build's whole build dir (all .o, unstripped
                                .ko, generated headers) into DIR (default: ../<tree>-fatk-build)
  fatk --log [N]                full log of this tree's last failed build (last N lines; default all)
  fatk --forget                 drop this tree's remote state (snapshot, stored vmlinux, artifact records);
                                the next build starts clean
  fatk -p ...                   print a cost profile after the build: time, CPU use and cost per
                                phase, and what other core requests would have cost
  fatk --profile [N]            show the profile of the last (or N-th last) build again
  fatk --init [--yes]           interactive setup: Modal account, Volume, optional LLVM fork; then
                                creates everything remotely. Idempotent: rerun it when things break.
  fatk --check                  check that this kernel tree is set up so fatk can build it
  fatk --cost                   what Modal actually billed: per app today/this hour, workspace month
  fatk --versions               gcc/clang/binutils/glibc/libstdc++/pahole/... on the build machine
  fatk --targets                backends the build machine's clang can compile for
  fatk --update-clang           fast-forward the LLVM checkout from upstream, rebuild + install clang
  fatk --release                stop the idle warm build container now (don't use during a build)
  fatk --shell                  shell on a build-machine container (Volume at /vol); 1-core floor,
                                bursts, stops when you exit. Only /vol survives.
  fatk --mcp                    run the MCP server (stdio) for agents; off unless [mcp] enabled = true
                                and installed with the extra: uv tool install 'fatk[mcp]'
  fatk --version
  --debug (or FATK_DEBUG=1)     with any command: print every modal command fatk runs and its output
  Colours on a terminal; NO_COLOR or FATK_COLOR=never turns them off, FATK_COLOR=always forces them.
Then in the tree: vng -r .

What is sent: HEAD plus uncommitted and untracked (non-ignored) changes, as one synthetic commit in a
git bundle against a base the build machine already has. The first build of a tree fetches that base
on Modal from the branch's upstream remote over https. Built with gcc (or clang with LLVM=1), with
ccache on the Volume. Back into the tree: bzImage, vmlinux, System.map, Module.symvers, modules.*,
kernel.release and .ko files; only the files that changed since the last fatk are downloaded. vmlinux
comes as a zstd delta against the one fatk put in your tree last time (else a -19 --long full copy),
decoded while it downloads and checksum-verified. With --no-vmlinux (or [build] download_vmlinux =
false) a stale local vmlinux that fatk put there is removed so gdb/bpftool never read one that doesn't
match the kernel you boot; fatk --get-vmlinux fetches it later. Your .config is never
overwritten; if olddefconfig changed it remotely, the result lands in .config.fatk.

Build state (checkout + objects) is snapshotted to the Volume after each build ([build] snapshot), so a
cold container restores it and builds incrementally instead of from scratch.

Kernel builds link with ld.lld (multithreaded) unless you pass LD= or LLVM=, or set [build] linker = "bfd".
Switching linkers changes kernel config symbols, so the first build after a switch recompiles everything.

Container: a (request, limit) of cores/memory from the config (default 4..64 cores, 4..128 GiB) that
stays warm 10 min after a build (longer gaps restore the build snapshot instead). Modal
bills max(request, actual use): idle and serial phases cost only the small request (~$0.22/h).

Config: ~/.config/fatk/config.toml (written by fatk --init; FATK_CONFIG overrides the path).
Env overrides: FATK_PROFILE, FATK_CPU, FATK_CPU_MAX, FATK_MEM, FATK_MEM_MAX.
"""
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    tomllib = None

from . import __version__

REMOTE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "remote.py")
CONFIG_PATH = os.path.expanduser(os.environ.get("FATK_CONFIG", "~/.config/fatk/config.toml"))
PROGRESS_Q = "fatk-progress"
CPU_RATE, MEM_RATE, EGRESS_RATE = 0.0473, 0.008, 0.04  # $/core-h, $/GiB-h, $/GiB (modal billing rates)
LLVM_UPSTREAM = "https://github.com/llvm/llvm-project.git"

DEFAULTS = {
    "modal": {"profile": "", "app": "fatk", "volume": "fatk"},
    "build": {"cpu": 4, "cpu_max": 64, "mem_mib": 4096, "mem_max_mib": 131072, "warm_seconds": 600,
              "download_vmlinux": True, "snapshot": True, "linker": "lld"},
    "llvm": {"enabled": False, "repo": LLVM_UPSTREAM, "branch": "main", "upstream": "",
             "upstream_branch": "main", "targets": "X86;BPF;AArch64;RISCV", "projects": "clang"},
    "image": {"extra_packages": "", "overlay": ""},
    "mcp": {"enabled": False, "allow_fast": False},
    "budget": {"monthly_usd": 0.0, "warn_fraction": 0.8},
}

CFG = None      # merged config
CACHE = KNOWN = STAMP = None


def die(msg, rc=2):
    print(f"fatk: {msg}", file=sys.stderr)
    sys.exit(rc)


# ---------------------------------------------------------------- config

def load_config(required=True):
    cfg = json.loads(json.dumps(DEFAULTS))
    if os.path.exists(CONFIG_PATH):
        if tomllib is None:
            die("reading the config needs Python >= 3.11")
        with open(CONFIG_PATH, "rb") as f:
            for sect, vals in tomllib.load(f).items():
                cfg.setdefault(sect, {}).update(vals)
    elif required:
        die(f"no config at {CONFIG_PATH}: run `fatk --init` first")
    return cfg


def save_config(cfg):
    def val(v):
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return str(v)
        return json.dumps(str(v))  # JSON string escaping is valid TOML basic-string escaping
    lines = ["# fatk config: written by `fatk --init`, safe to edit by hand.", ""]
    for sect, vals in cfg.items():
        lines.append(f"[{sect}]")
        lines += [f"{k} = {val(v)}" for k, v in vals.items()]
        lines.append("")
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        f.write("\n".join(lines))


def setup(required=True):
    """Load config, pin the Modal profile, set up the per-account cache dir."""
    global CFG, CACHE, KNOWN, STAMP
    CFG = load_config(required)
    prof = os.environ.get("FATK_PROFILE", CFG["modal"]["profile"])
    if prof:
        os.environ["MODAL_PROFILE"] = prof
        CFG["modal"]["profile"] = prof
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{prof or 'default'}-{CFG['modal']['volume']}")
    CACHE = os.path.join(os.path.expanduser("~/.cache/fatk"), key)
    KNOWN, STAMP = os.path.join(CACHE, "known"), os.path.join(CACHE, "deployed")
    os.makedirs(CACHE, exist_ok=True)


DEBUG = os.environ.get("FATK_DEBUG", "") not in ("", "0")


def debug(msg):
    if DEBUG:
        print(f"[fatk debug] {msg}", file=sys.stderr, flush=True)


def modal_cli(*args, **kw):
    """The modal CLI from the same environment as fatk (works under `uv tool install fatk`)."""
    debug(f"$ modal {' '.join(args)}")
    r = subprocess.run([sys.executable, "-m", "modal", *args], **kw)
    if DEBUG and kw.get("capture_output"):
        for stream in (r.stdout, r.stderr):
            text = stream.decode(errors="replace") if isinstance(stream, bytes) else (stream or "")
            for line in text.strip().splitlines()[:40]:
                debug(f"  {line}")
    debug(f"  -> exit {r.returncode}")
    return r


def app_name():
    return CFG["modal"]["app"]


def sizing():
    b = CFG["build"]
    cpu = (float(os.environ.get("FATK_CPU", b["cpu"])), float(os.environ.get("FATK_CPU_MAX", b["cpu_max"])))
    mem = (int(os.environ.get("FATK_MEM", b["mem_mib"])), int(os.environ.get("FATK_MEM_MAX", b["mem_max_mib"])))
    return cpu, mem


def sync_overlay():
    """[image] overlay: space-separated local paths/globs (e.g. hand-installed cross-sysroot libraries).
    Uploaded to the Volume once per content change; the build unpacks them at the same absolute paths.
    Returns the Volume path of the tarball, or ""."""
    import glob
    import io
    import tarfile
    import modal
    pats = CFG["image"].get("overlay", "").split()
    if not pats:
        return ""
    files = sorted({f for p in pats for f in glob.glob(os.path.expanduser(p), recursive=True)})
    if not files:
        die(f"[image] overlay matches no files: {' '.join(pats)}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for f in files:
            tf.add(f, arcname=os.path.abspath(f).lstrip("/"), recursive=True)  # symlinks stay symlinks
    data = buf.getvalue()
    h = hashlib.sha256(data).hexdigest()[:16]
    remote = f"overlay/{h}.tar.zst"
    stamp = os.path.join(CACHE, "overlay")
    if not (os.path.exists(stamp) and open(stamp).read().strip() == h):
        z = subprocess.run(["zstd", "-q", "-T0", "-9", "-c"], input=data, capture_output=True, check=True).stdout
        vol = modal.Volume.from_name(CFG["modal"]["volume"])
        with vol.batch_upload(force=True) as b:
            b.put_file(io.BytesIO(z), "/" + remote)
        open(stamp, "w").write(h)
        print(f"[fatk] uploaded overlay: {len(files)} paths, {len(z) / 2**20:.1f} MiB")
    return remote


def deploy_env():
    return {"FATK_APP": app_name(), "FATK_VOLUME": CFG["modal"]["volume"],
            "FATK_WARM_SECONDS": str(int(CFG["build"]["warm_seconds"])),
            "FATK_EXTRA_PKGS": CFG["image"]["extra_packages"]}


def deploy_if_needed(force=False):
    import modal
    env = deploy_env()
    h = hashlib.sha256(open(REMOTE_FILE, "rb").read() + json.dumps(env, sort_keys=True).encode()).hexdigest()
    try:
        stamp = open(STAMP).read().strip()
    except FileNotFoundError:
        stamp = ""
    if stamp == h and not force:
        try:
            modal.Function.from_name(app_name(), "build").hydrate()
            return
        except modal.exception.NotFoundError:
            pass
    print(f"fatk: deploying the Modal app '{app_name()}' (first run, or after an update/config change)...",
          file=sys.stderr)
    debug(f"deploy env: {env}")
    r = modal_cli("deploy", REMOTE_FILE, env={**os.environ, **env}, capture_output=True, text=True)
    if r.returncode:
        die(f"modal deploy failed:\n{r.stdout}{r.stderr}")
    open(STAMP, "w").write(h)
    # Warm containers of the previous version keep receiving calls and run the OLD code: stop them.
    # (This also stops a build running from another terminal at this moment.)
    release_cmd(quiet=True)


def fn(name):
    import modal
    return modal.Function.from_name(app_name(), name)


def progress_queue():
    import modal
    return modal.Queue.from_name(PROGRESS_Q, create_if_missing=True)


# ---------------------------------------------------------------- cost

def billed_app(since):
    """Modal-billed cost of the fatk app from the hour containing `since` until now (hourly buckets;
    the current hour is included as it accrues). None if the billing API is unavailable."""
    import datetime as dt
    import modal
    try:
        start = dt.datetime.fromtimestamp(since, dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
        end = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)
        items = modal.Workspace.from_context().billing.report(start=start, end=end, resolution="h")
        return float(sum(i.cost for i in items if i.description == app_name()))
    except Exception:
        return None


class Billed:
    """Actual cost of one run = change in the app's billed total across the run."""

    def __init__(self, tag="fatk"):
        self.tag, self.t0 = tag, time.time()
        self.c0 = billed_app(self.t0)

    def line(self, settle=20):
        if self.c0 is None:
            return f"[{self.tag}] actual cost: billing API unavailable"
        time.sleep(settle)  # let the last seconds of usage reach billing
        c1 = billed_app(self.t0)
        if c1 is None:
            return f"[{self.tag}] actual cost: billing API unavailable"
        return (f"[{self.tag}] actual cost (Modal billing) ≈ ${c1 - self.c0:.3f} so far; a warm container "
                f"still accrues, and other use of the app meanwhile is counted too. fatk --cost for totals")


def budget_check(force=False):
    """[budget] monthly_usd: refuse paid commands once the workspace's metered usage this month (before
    credits) reaches it; warn from warn_fraction on. 0 disables. Modal's own Workspace budget / spend limit
    (Usage & Billing page) is the server-side hard cap; this is fatk's early stop."""
    b = CFG.get("budget", {})
    limit = float(b.get("monthly_usd") or 0)
    if limit <= 0:
        return
    import modal
    try:
        used = float(modal.Workspace.from_context().billing.summary().metered_cost)
    except Exception as e:
        print(f"[fatk] budget check skipped (billing API: {e})", file=sys.stderr)
        return
    if used >= limit and not force:
        die(f"monthly budget reached: ${used:.2f} metered of ${limit:.2f} ([budget] monthly_usd). "
            "Raise it in the config or pass --over-budget for this run.")
    if used >= limit * float(b.get("warn_fraction", 0.8)):
        print(f"[fatk] warning: ${used:.2f} of your ${limit:.2f} monthly budget used", file=sys.stderr)


def cost_line(res, cpu_req, mem_req_mib, egress_bytes=0, warm_s=0, tag="fatk"):
    """Estimate: billed CPU = max(request, use). Process time is in threads; Modal's core = 2 threads.
    Memory is counted at the request (use above it is not measured), so this is a lower bound."""
    wall, cpu_s = res.get("wall_s", 0), res.get("cpu_s", 0)
    core_h = max(cpu_req * wall, cpu_s / 2) / 3600
    c = core_h * CPU_RATE + mem_req_mib / 1024 * wall / 3600 * MEM_RATE + egress_bytes / 2**30 * EGRESS_RATE
    tail = (cpu_req * CPU_RATE + mem_req_mib / 1024 * MEM_RATE) * warm_s / 3600
    s = (f"[{tag}] cost estimate ≈ ${c:.3f} ({wall:.0f}s, avg {cpu_s / max(wall, 1):.0f} threads busy"
         + (f", {egress_bytes / 2**20:.0f} MiB egress" if egress_bytes else "") + ")")
    if tail:
        s += f" + ${tail:.3f} if the warm container idles out its {warm_s // 60} min"
    return s


def cost_cmd():
    import datetime as dt
    import modal
    now = dt.datetime.now(dt.timezone.utc)
    hour = now.replace(minute=0, second=0, microsecond=0)
    ws = modal.Workspace.from_context()
    items = ws.billing.report(start=hour.replace(hour=0), end=hour + dt.timedelta(hours=1), resolution="h")
    by_app = {}
    for i in items:
        d = by_app.setdefault(i.description, [0.0, 0.0])
        d[0] += float(i.cost)
        if i.interval_start >= hour:
            d[1] += float(i.cost)
    print(f"Modal profile {CFG['modal']['profile'] or '(active)'}: cost today (UTC) / this hour")
    for app, (t, h) in sorted(by_app.items(), key=lambda x: -x[1][0]):
        print(f"  {app:16s} ${t:8.3f}   ${h:7.3f}")
    try:
        sm = ws.billing.summary()
        print(f"this month: metered ${float(sm.metered_cost):.2f}, billed ${float(sm.billed_cost):.2f} "
              "(billed = after credits)")
        lim = float(CFG.get("budget", {}).get("monthly_usd") or 0)
        print(f"fatk budget: ${lim:.2f}/month ({float(sm.metered_cost) / lim * 100:.0f}% used)" if lim else
              "fatk budget: off ([budget] monthly_usd)")
    except Exception as e:
        print(f"monthly summary unavailable: {e}")


# ---------------------------------------------------------------- git / transfer helpers

def git(*a, cwd, env=None, check=True):
    r = subprocess.run(["git", *a], cwd=cwd, env=env, capture_output=True, text=True)
    if check and r.returncode:
        die(f"git {' '.join(a)}: {r.stderr.strip()}")
    return r.stdout.strip()


def https_url(url):
    m = re.match(r"git@([^:]+):(.+)$", url) or re.match(r"ssh://git@([^/]+)/(.+)$", url)
    return f"https://{m.group(1)}/{m.group(2)}" if m else url


def load_known():
    try:
        return [l for l in open(KNOWN).read().split() if l]
    except FileNotFoundError:
        return []


def save_known(shas):
    os.makedirs(CACHE, exist_ok=True)
    seen, out = set(), []
    for s in shas:
        if s not in seen:
            seen.add(s)
            out.append(s)
    open(KNOWN, "w").write("\n".join(out[-64:]) + "\n")


def nearest_known(tree, known):
    """Known commit that is an ancestor of HEAD with the fewest commits in between."""
    best = None
    for s in known:
        if subprocess.run(["git", "merge-base", "--is-ancestor", s, "HEAD"], cwd=tree,
                          capture_output=True).returncode == 0:
            n = int(git("rev-list", "--count", f"{s}..HEAD", cwd=tree))
            if best is None or n < best[1]:
                best = (s, n)
    return best[0] if best else None


def upstream_base(tree, override, soft=False):
    """(base, https url, branch) from @{upstream}, else the first remote with a default branch."""
    cands = [override] if override else []
    up = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}", cwd=tree, check=False)
    if up and not override:
        cands.append(up)
    if not override:
        for r in git("remote", cwd=tree).split():
            h = git("symbolic-ref", "--short", f"refs/remotes/{r}/HEAD", cwd=tree, check=False)
            cands += [h] if h else [f"{r}/{b}" for b in ("master", "main")]
    for c in cands:
        remote, _, branch = c.partition("/")
        if not branch or not git("rev-parse", "-q", "--verify", f"{c}^{{commit}}", cwd=tree, check=False):
            continue
        base = git("merge-base", "HEAD", c, cwd=tree, check=False)
        url = git("remote", "get-url", remote, cwd=tree, check=False)
        if base and url:
            return base, https_url(url), branch
    if soft:
        return None
    die("no upstream to fetch a base from: set one (git branch -u origin/<branch>) or pass --upstream R/B;"
        " see fatk --check")


def ship_commit(tree):
    """Synthetic commit = HEAD + every uncommitted and untracked (non-ignored) change. Deterministic,
    so an unchanged tree produces the same commit."""
    idx = git("rev-parse", "--path-format=absolute", "--git-path", "index", cwd=tree)
    with tempfile.NamedTemporaryFile(prefix="fatk-index-", dir=CACHE, delete=False) as t:
        tmp = t.name
    try:
        if os.path.exists(idx):
            with open(idx, "rb") as s, open(tmp, "wb") as d:
                d.write(s.read())  # keeps the stat cache: `add -A` only hashes changed files
        env = dict(os.environ, GIT_INDEX_FILE=tmp)
        git("add", "-A", cwd=tree, env=env)
        tr = git("write-tree", cwd=tree, env=env)
    finally:
        os.unlink(tmp)
    if tr == git("rev-parse", "HEAD^{tree}", cwd=tree):
        return git("rev-parse", "HEAD", cwd=tree), False
    env = dict(os.environ, GIT_AUTHOR_NAME="fatk", GIT_AUTHOR_EMAIL="fatk@localhost",
               GIT_COMMITTER_NAME="fatk", GIT_COMMITTER_EMAIL="fatk@localhost",
               GIT_AUTHOR_DATE="@0 +0000", GIT_COMMITTER_DATE="@0 +0000")
    return git("commit-tree", tr, "-p", "HEAD", "-m", "fatk: working tree", cwd=tree, env=env), True


def make_bundle(tree, commit, base):
    if commit == base:
        return b""  # nothing local on top of the base: the remote checks out the base itself
    ref = "refs/fatk/ship"
    git("update-ref", ref, commit, cwd=tree)
    try:
        with tempfile.NamedTemporaryFile(suffix=".bundle", dir=CACHE) as t:
            r = subprocess.run(["git", "bundle", "create", "-q", t.name, ref, f"^{base}"], cwd=tree,
                               capture_output=True, text=True)
            if r.returncode:
                die(f"git bundle: {r.stderr.strip()}")
            return open(t.name, "rb").read()
    finally:
        git("update-ref", "-d", ref, cwd=tree)


def manifest_path(slot):
    return os.path.join(CACHE, "manifest", slot + ".json")


def local_hashes(tree, slot):
    """Hashes of artifacts fatk last put in the tree, still valid if size+mtime are unchanged."""
    try:
        m = json.load(open(manifest_path(slot)))
    except (FileNotFoundError, ValueError):
        return {}
    ok = {}
    for rel, (h, size, mtime) in m.items():
        try:
            st = os.stat(os.path.join(tree, rel))
        except FileNotFoundError:
            continue
        if st.st_size == size and int(st.st_mtime) == mtime:
            ok[rel] = h
    return ok


def save_manifest(tree, slot, old, hashes):
    try:
        m = json.load(open(manifest_path(slot)))  # keep entries from other builds (kernel vs -C subdir)
    except (FileNotFoundError, ValueError):
        m = {}
    for rel, h in hashes.items():
        p = os.path.join(tree, rel)
        if os.path.exists(p):
            st = os.stat(p)
            m[rel] = [h, st.st_size, int(st.st_mtime)]
    os.makedirs(os.path.dirname(manifest_path(slot)), exist_ok=True)
    json.dump(m, open(manifest_path(slot), "w"))


def run_build(fn, q, kw, verbose, eta=None, start_timeout=None, cpu=None):
    """Spawn the remote call and stream its progress. With start_timeout, give up (cancel, return
    {"not_started": True}) if no container has started by then, e.g. when Modal lacks capacity."""
    import modal
    run_build.t_first = None
    t_spawn = time.time()
    call = fn.spawn(**kw)
    done = False
    next_note = 20

    def cancel(*_):
        print("\nfatk: cancelling remote build...", file=sys.stderr)
        call.cancel()
        sys.exit(130)

    old = signal.signal(signal.SIGINT, cancel)
    try:
        while not done:
            try:
                items = q.get_many(500, block=True, timeout=5, partition=kw["jid"])
            except queue.Empty:
                items = []
            if items and not getattr(run_build, "t_first", None):
                run_build.t_first = time.time()
            if not run_build.t_first:
                waited = time.time() - t_spawn
                if start_timeout and waited > start_timeout:
                    call.cancel()
                    return {"not_started": True}
                if waited > next_note:
                    print(f"[fatk] waiting {waited:.0f}s for Modal to start a container"
                          + (f" ({cpu:g} cores requested)" if cpu else "")
                          + "; not billed while waiting, Ctrl-C cancels", flush=True)
                    next_note += 60
            for it in items:
                if it is None:
                    done = True
                    break
                print(eta.annotate(it) if eta and isinstance(it, str) else it, flush=True)
            if not items:
                try:
                    res = call.get(timeout=0)
                    return res  # finished without a sentinel (should not happen)
                except (TimeoutError, modal.exception.OutputExpiredError):
                    pass
                except Exception as e:  # container crash, cancel, ...
                    die(f"remote build failed: {e}", 1)
        return call.get(timeout=120)
    finally:
        signal.signal(signal.SIGINT, old)


def download(vol, tree, res):
    t = time.time()
    p = subprocess.Popen(f"zstd -dcq | tar -C {tree!r} -xf -", shell=True, stdin=subprocess.PIPE)
    n = 0
    for chunk in vol.read_file(res["tarball"]):
        p.stdin.write(chunk)
        n += len(chunk)
    p.stdin.close()
    if p.wait():
        die("unpacking artifacts failed", 1)
    try:
        vol.remove_file(res["tarball"])
    except Exception:
        pass
    dt = time.time() - t
    download.bytes, download.secs = download.bytes + n, download.secs + dt
    print(f"[fatk] downloaded {n / 2**20:.0f} MiB in {dt:.0f}s ({n / 2**20 / max(dt, 0.1):.1f} MiB/s)")


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def download_vmlinux(vol, tree, res):
    """Stream the vmlinux delta (against the tree's current vmlinux) or full copy through zstd as it
    arrives, verify the checksum, then swap it in. Returns True on success."""
    t, mode = time.time(), res["vmlinux_mode"]
    dst, tmp = os.path.join(tree, "vmlinux"), os.path.join(tree, ".vmlinux.fatk.tmp")
    cmd = ["zstd", "-dqf", "--long=31", "-o", tmp] + (["--patch-from=" + dst] if mode == "delta" else [])
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    n = 0
    try:
        for chunk in vol.read_file(res["vmlinux_file"]):
            p.stdin.write(chunk)
            n += len(chunk)
        p.stdin.close()
    except BrokenPipeError:  # zstd gave up on a corrupt stream
        pass
    ok = p.wait() == 0 and os.path.exists(tmp) and file_sha256(tmp) == res["vmlinux_hash"]
    try:
        vol.remove_file(res["vmlinux_file"])
    except Exception:
        pass
    if not ok:
        if os.path.exists(tmp):
            os.unlink(tmp)
        print("[fatk] vmlinux transfer failed verification; fatk --get-vmlinux fetches the stored copy")
        return False
    os.replace(tmp, dst)
    dt = time.time() - t
    download.bytes, download.secs = download.bytes + n, download.secs + dt
    print(f"[fatk] vmlinux: {mode}, {n / 2**20:.0f} MiB transferred for {os.path.getsize(dst) / 2**20:.0f} MiB "
          f"in {dt:.0f}s, checksum ok")
    return True




# ---------------------------------------------------------------- tree checks

KERNEL_TREE_HELP = """\
How a kernel tree must be set up for fatk (nothing to set up on Modal itself):
  1. A git checkout of a Linux tree, with a .config at the top (make defconfig, vng --kconfig, ...).
  2. Its branch tracks a remote branch:   git branch -u <remote>/<branch>
     If not, fatk falls back to <remote>/HEAD, then <remote>/master or main, for each remote.
  3. That remote can be fetched over https WITHOUT credentials (a public GitHub/GitLab fork,
     git.kernel.org, ...). git@ and ssh:// URLs are converted to https automatically.
     fatk fetches the merge-base from there once, then ships only your local commits + changes.
     A private remote works only if every base you build on was fetched before.
  4. Uncommitted, staged and untracked (non-ignored) files are all included: no need to commit."""


def is_kernel_tree(tree):
    return os.path.exists(os.path.join(tree, "Kbuild")) and os.path.exists(os.path.join(tree, "Makefile"))


def check_tree(tree, override=None):
    ok = True

    def say(good, msg):
        nonlocal ok
        ok &= good
        print(f"  {'ok ' if good else 'BAD'} {msg}")

    print(f"checking {tree}")
    say(is_kernel_tree(tree), "looks like a Linux tree (Kbuild, Makefile)")
    say(os.path.exists(os.path.join(tree, ".config")), ".config present")
    up = upstream_base(tree, override, soft=True)
    if not up:
        say(False, "no upstream: set one with git branch -u <remote>/<branch>")
        return ok
    base, url, branch = up
    say(True, f"base {base[:12]} = merge-base with {branch} at {url}")
    r = subprocess.run(["git", "ls-remote", "--exit-code", url, f"refs/heads/{branch}"],
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"},
                       capture_output=True, text=True, timeout=60)
    say(r.returncode == 0, f"{url} {branch} is fetchable over https without credentials"
        + ("" if r.returncode == 0 else f" ({(r.stderr.strip().splitlines() or ['not found'])[-1]})"))
    n = git("rev-list", "--count", f"{base}..HEAD", cwd=tree, check=False) or "?"
    print(f"  ..  {n} local commit(s) on top of the base go up as a bundle")
    return ok


# ---------------------------------------------------------------- init

def ask(prompt, default, yes):
    if yes:
        return default
    shown = "y/N" if default is False else "Y/n" if default is True else default
    try:
        a = input(f"  {prompt} [{shown}]: ").strip()
    except EOFError:
        a = ""
    if isinstance(default, bool):
        return default if not a else a.lower().startswith("y")
    if isinstance(default, int) and not isinstance(default, bool):
        return int(a) if a else default
    return a or default


def modal_profiles():
    env = {k: v for k, v in os.environ.items() if k != "MODAL_PROFILE"}
    r = modal_cli("profile", "list", "--json", env=env, capture_output=True, text=True)
    try:
        return json.loads(r.stdout)
    except ValueError:
        return []


def init_cmd(argv):
    yes = "--yes" in argv or "-y" in argv
    cfg = load_config(required=False)
    print(f"fatk {__version__} setup. Config: {CONFIG_PATH}"
          + (" (exists: its values are the defaults)" if os.path.exists(CONFIG_PATH) else ""))

    print("\n[1/4] Modal account")
    profiles = modal_profiles()
    if not profiles:
        print("  No Modal credentials found. Sign up at https://modal.com (free monthly credit), then log in.")
        if yes or not ask("run `modal setup` now (opens a browser)?", True, False):
            die("log in with: python -m modal setup   (or: modal token new --profile <name>), then rerun")
        modal_cli("setup")
        profiles = modal_profiles()
        if not profiles:
            die("still no Modal profile; run `modal setup` and rerun fatk --init")
    for p in profiles:
        print(f"    {'*' if p.get('active') else ' '} {p['name']:24s} workspace {p.get('workspace', '')}")
    active = next((p["name"] for p in profiles if p.get("active")), profiles[0]["name"])
    prof = ask("Modal profile to use", cfg["modal"]["profile"] or active, yes)
    if prof not in [p["name"] for p in profiles]:
        die(f"no profile {prof!r}; create it with: modal token new --profile {prof}")
    cfg["modal"]["profile"] = prof
    cfg["modal"]["volume"] = ask("Volume name (holds ccache, kernel objects, LLVM)", cfg["modal"]["volume"], yes)

    print("\n[2/4] Kernel trees")
    print("\n".join("  " + l for l in KERNEL_TREE_HELP.splitlines()[1:]))
    try:
        here = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    except FileNotFoundError:
        die("git is required")
    if here and is_kernel_tree(here):
        print()
        check_tree(here)

    print("\n[3/4] LLVM / clang on the build machine (optional: kernel builds use gcc by default;")
    print("      LLVM=1 then uses your clang instead of the image's Arch clang)")
    lv = cfg["llvm"]
    lv["enabled"] = ask("build your own LLVM/clang on Modal?", bool(lv["enabled"]), yes)
    build_now = False
    if lv["enabled"]:
        lv["repo"] = ask("LLVM repo to clone (your fork, or upstream)", lv["repo"], yes)
        lv["branch"] = ask("branch to build", lv["branch"], yes)
        dflt_up = lv["upstream"] or ("" if lv["repo"].rstrip("/").removesuffix(".git") ==
                                     LLVM_UPSTREAM.removesuffix(".git") else LLVM_UPSTREAM)
        lv["upstream"] = ask("upstream to pull updates from (empty: pull from the repo itself)", dflt_up, yes)
        lv["upstream_branch"] = ask("upstream branch", lv["upstream_branch"], yes)
        lv["targets"] = ask("LLVM_TARGETS_TO_BUILD", lv["targets"], yes)
        lv["projects"] = ask("LLVM_ENABLE_PROJECTS", lv["projects"], yes)
        build_now = ask("build + install clang now? (cold: roughly 20-40 min, ~$0.5-2)", True, yes)

    print("\n[4/4] Containers")
    b = cfg["build"]
    print(f"  build: request {b['cpu']} cores / {b['mem_mib'] // 1024} GiB, limit {b['cpu_max']} cores / "
          f"{b['mem_max_mib'] // 1024} GiB, warm {b['warm_seconds']} s after a build, "
          f"linker {b.get('linker', 'lld')}")
    if not ask("keep these?", True, yes):
        b["cpu"] = ask("cores requested (billed minimum)", b["cpu"], yes)
        b["cpu_max"] = ask("cores limit (burst ceiling)", b["cpu_max"], yes)
        b["mem_mib"] = ask("memory requested, MiB", b["mem_mib"], yes)
        b["mem_max_mib"] = ask("memory limit, MiB (OOM above)", b["mem_max_mib"], yes)
        b["warm_seconds"] = ask("seconds to stay warm after a build", b["warm_seconds"], yes)
        b["linker"] = ask("kernel linker: lld (multithreaded) or bfd (GNU ld)", b.get("linker", "lld"), yes)
    cfg["image"]["extra_packages"] = ask("extra Arch packages for the image (space separated)",
                                         cfg["image"]["extra_packages"], yes)
    save_config(cfg)
    print(f"\nwrote {CONFIG_PATH}")

    print(f"\nSetting up Modal (profile {prof}): deploy app '{cfg['modal']['app']}', Volume "
          f"'{cfg['modal']['volume']}', object store, ccache"
          + (", LLVM clone + configure" if lv["enabled"] else "") + (" + clang build" if build_now else "")
          + ". Steps already done are skipped.")
    if not yes and not ask("go?", True, False):
        print("config saved; rerun fatk --init (or just fatk) later")
        return
    setup()
    budget_check()
    for d in ("known", "deployed", "manifest"):  # describe the old remote state
        p = os.path.join(CACHE, d)
        shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else (os.path.exists(p) and os.unlink(p))
    deploy_if_needed(force=True)
    llvm = {}
    if lv["enabled"]:
        llvm = {k: lv[k] for k in ("repo", "branch", "upstream", "targets", "projects")}
        llvm["build"] = build_now
    billed = Billed("init")
    res = run_build(fn("init_remote"), progress_queue(), {"jid": f"i{time.time_ns()}", "llvm": llvm}, False)
    print(cost_line(res, 8, 16384, tag="init"))
    print(billed.line())
    if res.get("rc"):
        die("init failed; fix the error above and rerun fatk --init (finished steps are skipped)", 1)
    print("\nready. In a kernel tree with a .config:  fatk   (then: vng -r .)")


# ---------------------------------------------------------------- other commands

def tool_cmd(arg):
    if arg == "--update-clang":
        budget_check()
    deploy_if_needed()
    if arg in ("--versions", "--targets"):
        print(fn("info").remote(arg[2:]), end="")
        return
    lv = CFG["llvm"]
    if not lv["enabled"]:
        die("LLVM is not enabled: run fatk --init and answer yes to building LLVM")
    src = lv["upstream"] or lv["repo"]
    print(f"[llvm] fast-forward {lv['branch']} from {src} {lv['upstream_branch']}, then ninja install ->\n"
          "       /vol/opt/llvm on 32..64 cores. Usually 5-40 min depending on how much changed;\n"
          "       ~$1.5-3.5/h while compiling. Your fork itself is not pushed.")
    if input("[llvm] go? [y/N] ").strip().lower() != "y":
        return
    billed = Billed("llvm")
    res = run_build(fn("llvm_update"), progress_queue(),
                    {"jid": f"l{time.time_ns()}", "branch": lv["branch"], "upstream_branch": lv["upstream_branch"]},
                    False)
    print(cost_line(res, 32, 32768, tag="llvm"))
    print(billed.line())
    sys.exit(1 if res.get("rc") else 0)


def shell_cmd():
    budget_check()
    deploy_if_needed()
    q = progress_queue()
    jid = f"s{time.time_ns()}"
    call = fn("shell_host").spawn(jid=jid)
    print("[shell] starting container (1 core floor, bursts to 64; ~$0.06/h idle)...", file=sys.stderr)
    try:
        tid = q.get(timeout=180, partition=jid)
    except queue.Empty:
        call.cancel()
        die("container did not start within 3 min", 1)
    rc = modal_cli("container", "exec", "--pty", tid, "--", "bash", "-i").returncode
    print("[shell] committing /vol and stopping the container...", file=sys.stderr)
    modal_cli("container", "exec", "--no-pty", tid, "--", "touch", "/tmp/fatk-exit", capture_output=True)
    try:
        call.get(timeout=90)  # shell_host commits the Volume, then returns
        print("[shell] stopped; /vol committed", file=sys.stderr)
    except Exception as e:
        call.cancel()
        print(f"[shell] forced stop ({e}); changes since the last 5-min autocommit may be lost", file=sys.stderr)
    sys.exit(rc)


# ---------------------------------------------------------------- build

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
    d = os.path.join(CACHE, "profiles")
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
    d = os.path.join(CACHE, "profiles")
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


def tree_and_slot():
    tree = git("rev-parse", "--show-toplevel", cwd=os.getcwd())
    return tree, re.sub(r"[^A-Za-z0-9_.-]", "_", os.path.basename(tree)) + "-" + hashlib.sha1(tree.encode()).hexdigest()[:8]


def clean_marker(slot):
    return os.path.join(CACHE, "manifest", slot + ".clean")


def get_build_cmd(argv):
    """Unpack the tree's build directory (O=) from its latest snapshot into a local directory."""
    import modal
    yes = "-y" in argv or "--yes" in argv
    args = [a for a in argv if a not in ("-y", "--yes")]
    tree, slot = tree_and_slot()
    dest = os.path.abspath(os.path.expanduser(args[0])) if args else \
        os.path.join(os.path.dirname(tree), os.path.basename(tree) + "-fatk-build")
    vol = modal.Volume.from_name(CFG["modal"]["volume"])
    try:
        entry = next(e for e in vol.listdir("snap") if os.path.basename(e.path) == f"{slot}.tar.zst")
    except (StopIteration, Exception):
        die("no snapshot for this tree: build once with [build] snapshot = true (the default)")
    size = entry.size
    print(f"[fatk] snapshot of {os.path.basename(tree)}: {size / 2**30:.1f} GiB compressed, saved "
          f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(entry.mtime))}; the whole archive is downloaded, "
          f"only the build dir is kept -> {dest}")
    if not yes and input("[fatk] download? [y/N] ").strip().lower() != "y":
        return
    os.makedirs(dest, exist_ok=True)
    t = time.time()
    p = subprocess.Popen(["bash", "-c", f"zstd -dcq | tar -C {shlex_quote(dest)} -xf - --strip-components=2 "
                         f"{shlex_quote(slot + '/out')}"], stdin=subprocess.PIPE)
    n, last = 0, 0.0
    try:
        for chunk in vol.read_file(f"snap/{slot}.tar.zst"):
            p.stdin.write(chunk)
            n += len(chunk)
            if time.time() - last > 10:
                last = time.time()
                print(f"[fatk] {n / 2**20:.0f} / {size / 2**20:.0f} MiB ({n / 2**20 / max(last - t, 1):.1f} MiB/s)",
                      flush=True)
        p.stdin.close()
    except BrokenPipeError:
        pass
    if p.wait():
        die("unpacking the build dir failed", 1)
    try:
        want = open(os.path.join(CACHE, "manifest", slot + ".vmlinux")).read().strip()
    except FileNotFoundError:
        want = ""
    vml = os.path.join(dest, "vmlinux")
    if want and os.path.exists(vml) and file_sha256(vml) != want:
        print("[fatk] note: this build dir is not from your latest build (its snapshot may still have been "
              "saving, or the latest build failed); it is from the previous successful one")
    print(f"[fatk] build dir in {dest} ({time.time() - t:.0f}s). In gdb:\n"
          f"  set substitute-path /build/{slot}/src {tree}")


def shlex_quote(x):
    import shlex
    return shlex.quote(x)


def log_cmd(argv):
    import modal
    _, slot = tree_and_slot()
    vol = modal.Volume.from_name(CFG["modal"]["volume"])
    try:
        text = b"".join(vol.read_file(f"out/fatk/logs/{slot}.log")).decode(errors="replace")
    except Exception:
        die("no saved log for this tree (only failed builds keep one)")
    lines = text.splitlines()
    n = int(argv[0]) if argv else len(lines)
    print("\n".join(lines[-n:]))


def forget_cmd():
    """Drop this tree's remote state; the next build starts from an empty build dir (ccache stays)."""
    import modal
    tree, slot = tree_and_slot()
    vol = modal.Volume.from_name(CFG["modal"]["volume"])
    gone = []
    for path in (f"snap/{slot}.tar.zst", f"out/fatk/{slot}"):
        try:
            vol.remove_file(path, recursive=True)
            gone.append(path)
        except Exception:
            pass  # not there
    for f in (manifest_path(slot), os.path.join(CACHE, "manifest", slot + ".vmlinux")):
        if os.path.exists(f):
            os.unlink(f)
    os.makedirs(os.path.dirname(clean_marker(slot)), exist_ok=True)
    open(clean_marker(slot), "w").close()  # a warm container may still hold the tree: next build discards it
    print(f"[fatk] forgot {os.path.basename(tree)}: removed {', '.join(gone) or 'nothing stored remotely'}; "
          "the next build starts from an empty build dir (ccache is kept; --no-ccache bypasses it)")


def get_vmlinux_cmd():
    import modal
    tree, slot = tree_and_slot()
    vol = modal.Volume.from_name(CFG["modal"]["volume"])
    try:
        want = open(os.path.join(CACHE, "manifest", slot + ".vmlinux")).read().strip()
    except FileNotFoundError:
        want = None
    try:
        remote_h = b"".join(vol.read_file(f"out/fatk/{slot}/vmlinux.sha256")).decode().strip()
    except Exception:
        die("no stored vmlinux for this tree: build once (or fatk --vmlinux)")
    if want and remote_h != want:
        die("the stored vmlinux is from a different build than your last fatk; rebuild with fatk --vmlinux")
    t, tmp = time.time(), os.path.join(tree, ".vmlinux.fatk.tmp")
    p = subprocess.Popen(["zstd", "-dqf", "-o", tmp], stdin=subprocess.PIPE)
    n = 0
    for chunk in vol.read_file(f"out/fatk/{slot}/vmlinux.zst"):
        p.stdin.write(chunk)
        n += len(chunk)
    p.stdin.close()
    if p.wait():
        die("decompressing vmlinux failed", 1)
    h = hashlib.sha256()
    with open(tmp, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    if h.hexdigest() != remote_h:
        os.unlink(tmp)
        die("vmlinux checksum mismatch; try again", 1)
    os.replace(tmp, os.path.join(tree, "vmlinux"))
    m = json.load(open(manifest_path(slot))) if os.path.exists(manifest_path(slot)) else {}
    st = os.stat(os.path.join(tree, "vmlinux"))
    m["vmlinux"] = [remote_h, st.st_size, int(st.st_mtime)]
    json.dump(m, open(manifest_path(slot), "w"))
    dt = time.time() - t
    print(f"[fatk] vmlinux ({st.st_size / 2**20:.0f} MiB, {n / 2**20:.0f} MiB transferred) in {dt:.0f}s; "
          f"matches your last build")


def release_cmd(quiet=False):
    r = modal_cli("container", "list", "--json", capture_output=True, text=True)
    try:
        cs = [c for c in json.loads(r.stdout) if c.get("app_name") == app_name()]
    except ValueError:
        if quiet:
            return
        die(f"could not list containers: {r.stderr.strip()}")
    if not cs:
        if not quiet:
            print("[fatk] no fatk containers running")
        return
    for c in cs:
        # newer modal CLIs ask for confirmation and abort without a TTY unless --yes is given
        r = modal_cli("container", "stop", "--yes", c["container_id"], capture_output=True, text=True)
        if r.returncode:
            print(f"[fatk] could not stop {c['container_id']}: {(r.stderr or r.stdout).strip().splitlines()[-1:]}",
                  file=sys.stderr)
            continue
        print(f"[fatk] stopping {c['container_id']} (started {c.get('start_time', '?')})"
              + (" - it ran the previous version" if quiet else ""))
    # confirm: stopping is asynchronous
    for _ in range(15):
        r = modal_cli("container", "list", "--json", capture_output=True, text=True)
        try:
            left = [c for c in json.loads(r.stdout) if c.get("app_name") == app_name()]
        except ValueError:
            break
        if not left:
            print("[fatk] all fatk containers stopped")
            return
        time.sleep(2)
    print(f"[fatk] {len(left)} container(s) still shutting down; check with: modal container list")


def mcp_cmd():
    m = CFG.get("mcp", {})
    if not m.get("enabled"):
        die(f"the MCP server is off. Enable it with\n\n  [mcp]\n  enabled = true\n\nin {CONFIG_PATH}"
            " (allow_fast = true also permits --fast builds), then register `fatk --mcp` in your agent.")
    try:
        from . import mcp_server
    except ImportError:
        die("the MCP server needs the extra: uv tool install 'fatk[mcp]'  (or: pip install 'fatk[mcp]')")
    mcp_server.main(allow_fast=bool(m.get("allow_fast")))


def profile_cmd(argv):
    d = os.path.join(CACHE, "profiles")
    files = sorted(os.listdir(d)) if os.path.isdir(d) else []
    n = int(argv[0]) if argv else 1
    if len(files) < n:
        die("no saved profile yet: run a build first")
    print(f"[profile] {files[-n]}")
    profile_report(json.load(open(os.path.join(d, files[-n]))))


def parse_args(argv):
    o = {"verbose": False, "vmlinux": bool(CFG["build"].get("download_vmlinux", True)), "dry": False,
         "upstream": None, "make": [], "profile": False, "fast": False, "clean": False, "no_ccache": False,
         "over_budget": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            print(__doc__.strip())
            sys.exit(0)
        elif a == "-v":
            o["verbose"] = True
        elif a == "-n":
            o["dry"] = True
        elif a == "-p":
            o["profile"] = True
        elif a == "--fast":
            o["fast"] = True
        elif a == "--clean":
            o["clean"] = True
        elif a == "--over-budget":
            o["over_budget"] = True
        elif a == "--no-ccache":
            o["no_ccache"] = True
        elif a == "--no-vmlinux":
            o["vmlinux"] = False
        elif a == "--vmlinux":
            o["vmlinux"] = True
        elif a == "--upstream":
            o["upstream"] = argv[i + 1]
            i += 1
        elif a == "make":
            o["make"] = argv[i + 1:]
            break
        else:
            die(f"unknown argument {a!r} (make args go after 'make'; see fatk --help)")
        i += 1
    # -C: the tree root is a no-op; a subdirectory (e.g. tools/testing/selftests/bpf) is built there remotely.
    args, i, o["cdir"] = [], 0, None
    m = o["make"]
    while i < len(m):
        a = m[i]
        if a in ("-C", "--directory") and i + 1 < len(m):
            o["cdir"], i = m[i + 1], i + 2
            continue
        if a.startswith("--directory="):
            o["cdir"] = a.split("=", 1)[1]
        elif a.startswith("-C") and len(a) > 2:
            o["cdir"] = a[2:]
        elif a.startswith("O="):
            die("O= is set by fatk (the remote build dir)")
        else:
            args.append(a)
        i += 1
    o["make"] = args
    return o


def build_cmd(argv):
    o = parse_args(argv)
    tree = git("rev-parse", "--show-toplevel", cwd=os.getcwd())
    subdir = ""
    if o["cdir"]:
        d = os.path.realpath(o["cdir"])
        rt = os.path.realpath(tree)
        if d != rt:
            if not d.startswith(rt + os.sep):
                die(f"-C {o['cdir']} is outside the tree {tree}")
            subdir = os.path.relpath(d, rt)
    if not is_kernel_tree(tree):
        die(f"{tree} doesn't look like a kernel tree")
    cfg_path = os.path.join(tree, ".config")
    if not os.path.exists(cfg_path):
        die(f"no {cfg_path}: configure locally first (e.g. make defconfig / vng --kconfig)")
    slot = re.sub(r"[^A-Za-z0-9_.-]", "_", os.path.basename(tree)) + "-" + hashlib.sha1(tree.encode()).hexdigest()[:8]

    commit, dirty = ship_commit(tree)
    head = git("rev-parse", "HEAD", cwd=tree)
    known = load_known()
    base = nearest_known(tree, known)
    fetch_url = fetch_ref = ""
    if base is None:
        base, fetch_url, fetch_ref = upstream_base(tree, o["upstream"])
    bundle = make_bundle(tree, commit, base)
    cpu, mem = sizing()
    warm_s = int(CFG["build"]["warm_seconds"])
    if o["fast"]:  # dedicated cores for a full rebuild; own container pool that stops 1 min after
        cpu, mem, warm_s = (64.0, 80.0), (8192, 131072), 60  # profiles peak ~4 GiB; pay for RAM only if used
    print(f"[fatk] {os.path.basename(tree)} @ {head[:12]}{' + local changes' if dirty else ''}, "
          f"bundle {len(bundle) / 1024:.0f} KiB vs {base[:12]}"
          f"{f' (fetched on Modal from {fetch_url} {fetch_ref})' if fetch_url else ''}")
    lnk = CFG["build"].get("linker", "lld")
    if not subdir and lnk == "lld" and not any(a.startswith(("LD=", "LLVM=")) for a in o["make"]):
        print("[fatk] linking with ld.lld ([build] linker = \"bfd\" for GNU ld)")
    print(f"[fatk] make {('-C ' + subdir + ' ') if subdir else ''}{' '.join(o['make']) or '-j<nproc>'} on {cpu[0]:g}..{cpu[1]:g} cores, "
          f"{mem[0] // 1024}..{mem[1] // 1024} GiB (${cpu[0] * CPU_RATE + mem[0] / 1024 * MEM_RATE:.2f}/h floor, "
          "more while bursting)")
    if len(bundle) > 100 << 20:
        die("bundle over 100 MiB: large untracked files? add them to .gitignore")
    key = (["-C", subdir] if subdir else []) + o["make"]
    eta = Eta(slot, key, warm_s)
    print(eta.banner())
    if o["dry"]:
        return

    import modal
    budget_check(o["over_budget"])
    deploy_if_needed()
    overlay = sync_overlay()
    f = fn("build").with_options(cpu=cpu, memory=mem, **({"scaledown_window": warm_s} if o["fast"] else {}))
    q = progress_queue()
    vol = modal.Volume.from_name(CFG["modal"]["volume"])
    old = local_hashes(tree, slot)
    kw = dict(slot=slot, base=base, fetch_url=fetch_url, fetch_ref=fetch_ref, bundle=bundle, commit=commit,
              config=open(cfg_path, "rb").read(), make_args=o["make"], have_hashes=old,
              want_vmlinux=o["vmlinux"], verbose=o["verbose"], jid=f"j{time.time_ns()}",
              vmlinux_base=old.get("vmlinux", "") if os.path.exists(os.path.join(tree, "vmlinux")) else "",
              label=head[:12] + ("+" if dirty else ""), subdir=subdir, overlay=overlay,
              snapshot=bool(CFG["build"].get("snapshot", True)), snapshot_sync=o["fast"],
              clean=o["clean"] or os.path.exists(clean_marker(slot)), no_ccache=o["no_ccache"],
              linker=str(CFG["build"].get("linker", "lld")))
    t0 = time.time()
    billed = Billed()
    res = run_build(f, q, kw, o["verbose"], eta, start_timeout=120 if o["fast"] else None, cpu=cpu[0])
    if res.get("not_started"):
        # --fast reserves 64 cores; when Modal can't place that quickly, fall back to the normal request
        cpu, mem = sizing()
        warm_s = int(CFG["build"]["warm_seconds"])
        print(f"[fatk] no capacity for 64 dedicated cores after 2 min; building with the normal request "
              f"({cpu[0]:g}..{cpu[1]:g} cores) instead", flush=True)
        f = fn("build").with_options(cpu=cpu, memory=mem)
        kw.update(jid=f"j{time.time_ns()}", snapshot_sync=False)
        res = run_build(f, q, kw, o["verbose"], eta, cpu=cpu[0])
    if res.get("missing_base") and not fetch_url:
        print("[fatk] build machine lost that base (new Volume/account?); retrying from upstream")
        save_known([])
        base, fetch_url, fetch_ref = upstream_base(tree, o["upstream"])
        kw.update(base=base, fetch_url=fetch_url, fetch_ref=fetch_ref, bundle=make_bundle(tree, commit, base),
                  jid=f"j{time.time_ns()}")
        res = run_build(f, q, kw, o["verbose"], eta)
    if not res.get("missing_base"):
        save_known(known + [base, head])  # both are now in the remote object store
    if res.get("rc") == 0 and os.path.exists(clean_marker(slot)):
        os.unlink(clean_marker(slot))
    if res.get("rc"):
        prof = save_profile(res, cpu, mem, warm_s, {"start_s": (run_build.t_first or t0) - t0}, slot, key)
        print(cost_line(res, cpu[0], mem[0], warm_s=warm_s))
        print(billed.line())
        if o["profile"]:
            profile_report(prof)
        die(f"build failed after {time.time() - t0:.0f}s", 1)
    download.bytes, download.secs = 0, 0.0
    t_start = (run_build.t_first or t0) - t0
    if res.get("tarball"):
        download(vol, tree, res)
    hashes = dict(res.get("hashes", {}))
    vh = res.get("vmlinux_hash")
    if vh and o["vmlinux"]:
        if res.get("vmlinux_file"):
            if download_vmlinux(vol, tree, res):
                hashes["vmlinux"] = vh
        elif old.get("vmlinux") == vh:
            hashes["vmlinux"] = vh  # unchanged
    res["hashes"] = hashes
    prof = save_profile(res, cpu, mem, warm_s, {"start_s": t_start, "download_s": download.secs,
                                                "download_mib": download.bytes / 2**20}, slot, key)
    save_manifest(tree, slot, old, res.get("hashes", {}))
    vh = res.get("vmlinux_hash")
    if vh:
        open(os.path.join(CACHE, "manifest", slot + ".vmlinux"), "w").write(vh)
        lv = os.path.join(tree, "vmlinux")
        if "vmlinux" not in hashes and os.path.exists(lv):
            if "vmlinux" in old:   # fatk put it there and it is unmodified: it no longer matches bzImage
                os.unlink(lv)
                print("[fatk] removed the old vmlinux (stale vs. this build); fatk --get-vmlinux fetches the new one")
            else:
                print("[fatk] warning: the tree's vmlinux is not from this build (gdb/bpftool would use the wrong "
                      "one); fatk --get-vmlinux replaces it")
    if ".config.fatk" in res.get("sent", []):
        print("[fatk] note: olddefconfig changed your config remotely; see .config.fatk (your .config untouched)")
    print(cost_line(res, cpu[0], mem[0], download.bytes, warm_s=warm_s))
    print(billed.line(settle=10))
    if o["profile"]:
        profile_report(prof)
    print(f"[fatk] done in {time.time() - t0:.0f}s (src {res.get('src_s', 0):.0f}s, "
          f"make {res.get('build_s', 0):.0f}s). Boot: vng -r .")
    print(f"[fatk] in the guest, /proc/version shows kbuild@fatk-{head[:12]}{'+' if dirty else ''} and the build time "
          f"{res.get('build_time', '')}".rstrip())


def main():
    global DEBUG
    argv = sys.argv[1:]
    if argv != ["--mcp"]:  # the MCP server's stdout is the protocol: never decorate it
        from . import color
        color.install()
    if "--debug" in argv:
        DEBUG = True
        argv = [a for a in argv if a != "--debug"]
        os.environ["FATK_DEBUG"] = "1"
    if argv[:1] in (["-h"], ["--help"]):
        print(__doc__.strip())
        return
    if argv == ["--version"]:
        print(f"fatk {__version__}")
        return
    if argv[:1] == ["--init"]:
        return init_cmd(argv[1:])
    if argv[:1] == ["--check"]:
        setup(required=False)
        tree = git("rev-parse", "--show-toplevel", cwd=os.getcwd())
        print(KERNEL_TREE_HELP + "\n")
        sys.exit(0 if check_tree(tree, argv[1] if len(argv) > 1 else None) else 1)
    setup()
    if argv == ["--mcp"]:
        return mcp_cmd()
    if argv == ["--cost"]:
        return cost_cmd()
    if argv in (["--versions"], ["--targets"], ["--update-clang"]):
        return tool_cmd(argv[0])
    if argv == ["--shell"]:
        return shell_cmd()
    if argv[:1] == ["--profile"]:
        return profile_cmd(argv[1:])
    if argv == ["--get-vmlinux"]:
        return get_vmlinux_cmd()
    if argv == ["--forget"]:
        return forget_cmd()
    if argv[:1] == ["--log"]:
        return log_cmd(argv[1:])
    if argv[:1] == ["--get-build"]:
        return get_build_cmd(argv[1:])
    if argv == ["--release"]:
        return release_cmd()
    return build_cmd(argv)


if __name__ == "__main__":
    main()
