"""fatk's Modal app: remote Linux kernel (and LLVM) builds. Deployed by the `fatk` client.

Deploy-time settings come from environment variables that the client sets for `modal deploy`. They
are baked into the image env, so the module resolves the same names when imported in a container:
  FATK_APP, FATK_VOLUME, FATK_WARM_SECONDS, FATK_EXTRA_PKGS

Volume layout (mounted at /vol):
  /vol/linux.git    bare repo: upstream bases (shallow) + the synthetic commits fatk ships
  /vol/ccache       compiler cache, persists across containers (CCACHE_DIR)
  /vol/work/llvm-project   LLVM checkout (fatk --init / --update-clang)
  /vol/opt/llvm     clang installed from it, first on PATH
  /vol/out/fatk/    transient artifact tarballs, deleted by the client after download

Per build: make sure the base commit is in /vol/linux.git (fetch from upstream if not), fetch
the client's bundle, then update the checkout in /build/<slot>/src. Only files that changed
are rewritten, so a warm container builds incrementally. Then make O=/build/<slot>/out, and
tar up the artifacts that changed compared with what the client already has.
"""
import hashlib
import re
import resource
import os
import shlex
import shutil
import subprocess
import threading
import time

import modal

VOL = "/vol"
GIT_DIR = f"{VOL}/linux.git"
PROGRESS_Q = "fatk-progress"

APP_NAME = os.environ.get("FATK_APP", "fatk")
VOL_NAME = os.environ.get("FATK_VOLUME", "fatk")
WARM_S = int(os.environ.get("FATK_WARM_SECONDS", "300"))
EXTRA_PKGS = os.environ.get("FATK_EXTRA_PKGS", "").strip()

# Arch Linux: current gcc/binutils/pahole, close to what most kernel developers run. Arch's python is
# enough for Modal's runtime (add_python trips over Arch's /usr/local/sbin symlink).
PKGS = (
    "python base-devel bc cpio flex bison openssl libelf pahole ccache git perl kmod rsync zstd xz lz4 "
    "elfutils cmake ninja clang lld llvm bpf gdb strace htop tmux neovim ripgrep fd b4 man-db"
)
image = modal.Image.from_registry(
    "archlinux:latest",
    setup_dockerfile_commands=[f"RUN pacman -Syu --noconfirm --needed {PKGS} && pacman -Scc --noconfirm"],
)
if EXTRA_PKGS:
    image = image.run_commands(f"pacman -Syu --noconfirm --needed {EXTRA_PKGS} && pacman -Scc --noconfirm")
image = image.env({"FATK_APP": APP_NAME, "FATK_VOLUME": VOL_NAME, "FATK_WARM_SECONDS": str(WARM_S),
                   "FATK_EXTRA_PKGS": EXTRA_PKGS})
vol = modal.Volume.from_name(VOL_NAME, create_if_missing=True, version=2)
app = modal.App(APP_NAME, image=image)

ENV = {
    "PATH": f"{VOL}/opt/llvm/bin:/usr/local/bin:/usr/bin",
    "CCACHE_DIR": f"{VOL}/ccache", "CCACHE_MAXSIZE": "200G", "CCACHE_COMPRESS": "1",
    "CCACHE_COMPILERCHECK": "content", "CCACHE_BASEDIR": "/build", "CCACHE_NOHASHDIR": "1",
    "CCACHE_SLOPPINESS": "time_macros,include_file_mtime,include_file_ctime",
    "KBUILD_BUILD_TIMESTAMP": "1970-01-01", "KBUILD_BUILD_USER": "kbuild", "KBUILD_BUILD_HOST": "fatk",
    "HOME": "/root", "LANG": "C.UTF-8",
}

# In-tree paths (relative to O=) that `vng -r` / gdb / bpftool want after a build.
ARTIFACTS = ["arch/x86/boot/bzImage", "arch/riscv/boot/Image", "arch/riscv/boot/Image.gz",
             "arch/arm64/boot/Image", "arch/arm64/boot/Image.gz", "vmlinux", "System.map", "Module.symvers", "modules.order",
             "modules.builtin", "modules.builtin.modinfo", "include/config/kernel.release"]


class Sampler:
    """Every `every` s: busy CPU threads (from /proc/stat), memory in use, and the current phase.
    The client turns this into a cost-per-phase profile and what-if costs for other requests."""

    # make output lines that move to a later phase (phases only move forward; with -j they overlap,
    # so this is approximate). compile -> link (vmlinux.o, modpost, BTF, kallsyms) -> bzImage.
    MARKERS = [("  LD      vmlinux.o", "link"), ("  MODPOST", "link"), ("  BTF ", "link"), ("  KSYMS", "link"),
               ("  OBJCOPY arch/x86/boot/compressed/vmlinux.bin", "bzImage"), ("  RELOCS  arch/x86/boot", "bzImage")]
    RANK = {"make:compile": 0, "make:link": 1, "make:bzImage": 2}

    def __init__(self, every=2.0):
        self.every, self.phase, self.samples, self.t0 = every, "setup", [], time.time()
        self.hz = os.sysconf("SC_CLK_TCK")
        self.stop = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    @staticmethod
    def _cpu():
        try:
            f = open("/proc/stat").readline().split()
            vals = [int(x) for x in f[1:]]
            return sum(vals) - vals[3] - (vals[4] if len(vals) > 4 else 0)  # minus idle, iowait
        except Exception:
            return None

    @staticmethod
    def _mem_gib():
        try:
            m = dict(l.split(":", 1) for l in open("/proc/meminfo"))
            kb = lambda k: int(m[k].split()[0])
            return (kb("MemTotal") - kb("MemAvailable")) / 2**20
        except Exception:
            return None

    def _loop(self):
        prev, tprev = self._cpu(), time.time()
        while not self.stop.wait(self.every):
            cur, t = self._cpu(), time.time()
            busy = (cur - prev) / self.hz / (t - tprev) if cur is not None and prev is not None else None
            self.samples.append([round(t - self.t0, 1), round(busy, 2) if busy is not None else None,
                                 round(self._mem_gib() or 0, 2), self.phase])
            prev, tprev = cur, t

    def line(self, line):
        if self.phase.startswith("make"):
            for prefix, ph in self.MARKERS:
                if line.startswith(prefix) and self.RANK.get("make:" + ph, 0) > self.RANK.get(self.phase, 0):
                    self.phase = "make:" + ph
                    break

    def done(self):
        self.stop.set()
        return self.samples


class Progress:
    """Phase messages go out immediately; make output is condensed to one line every `every` s.
    The full log stays on the container; its tail is sent on failure (or everything with verbose)."""

    def __init__(self, jid, verbose, every=10, sampler=None):
        self.sampler = sampler
        self.q = modal.Queue.from_name(PROGRESS_Q, create_if_missing=True)
        self.jid, self.verbose, self.every = jid, verbose, every
        self.lines, self.last, self.n_obj, self.t0 = [], "", 0, time.time()
        self.lock = threading.Lock()

    def say(self, msg):
        self.q.put(msg, partition=self.jid)

    def run(self, cmd, cwd=None, quiet=False):
        """Run cmd (bash), keep its output, report a progress line every `every` seconds."""
        p = subprocess.Popen(["bash", "-c", "set -o pipefail; " + cmd], cwd=cwd, env={**os.environ, **ENV}, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=1, errors="replace")
        stop = threading.Event()

        def ticker():
            t = time.time()
            while not stop.wait(self.every):
                with self.lock:
                    last, n = self.last, self.n_obj
                if not quiet and last:
                    self.say(f"[{time.time() - t:4.0f}s] {n:5d} built | {last}")

        th = threading.Thread(target=ticker, daemon=True)
        th.start()
        batch, flushed = [], time.time()
        start = len(self.lines)
        for line in p.stdout:
            line = line.rstrip("\n")
            if self.sampler:
                self.sampler.line(line)
            with self.lock:
                self.lines.append(line)
                if line.strip():
                    self.last = line.strip()[:160]
                if line.startswith(("  CC ", "  AS ", "  LD ")):
                    self.n_obj += 1
            if self.verbose:
                batch.append(line)
                if len(batch) >= 200 or time.time() - flushed > 0.5:
                    self.q.put_many(batch, partition=self.jid)
                    batch, flushed = [], time.time()
        if batch:
            self.q.put_many(batch, partition=self.jid)
        rc = p.wait()
        stop.set()
        if rc and not self.verbose:
            out = self.lines[start:]
            noise = ("Error in reading or end of file",)
            pat = re.compile(r"error[:\]]|\berror\b.*:|undefined reference|\*\*\*|fatal|ld(\.lld)?: ", re.I)
            errs, seen = [], set()
            for l in out:
                if any(n in l for n in noise) or not pat.search(l) or l in seen:
                    continue
                seen.add(l)
                errs.append(l)
            # make's own "*** [...] Error N" lines are the least informative: show real errors first
            errs = [l for l in errs if "***" not in l][:30] + [l for l in errs if "***" in l][:6]
            self.say("---- errors ----" if errs else "---- output tail ----")
            for l in (errs + ["---- tail ----"] + out[-20:]) if errs else out[-60:]:
                self.say(l)
            self.failed_log = out
        return rc

    def close(self):
        self.say(None)


def ccache_stats():
    """Cumulative ccache counters; diff two snapshots to get one build's hits/misses."""
    r = subprocess.run(["ccache", "--print-stats"], env={**os.environ, **ENV}, capture_output=True, text=True)
    st = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition("\t")
        if v.strip().isdigit():
            st[k] = int(v)
    return st


def have(sha):
    return subprocess.run(["git", f"--git-dir={GIT_DIR}", "cat-file", "-e", f"{sha}^{{commit}}"],
                          capture_output=True).returncode == 0


def ensure_base(pr, base, fetch_url, fetch_ref):
    if not os.path.isdir(GIT_DIR):
        subprocess.run(["git", "init", "--bare", "-q", GIT_DIR], check=True)
        subprocess.run(["git", f"--git-dir={GIT_DIR}", "config", "gc.auto", "0"], check=True)
    if have(base):
        return
    if not fetch_url:
        raise LookupError(f"base {base[:12]} is not on the build machine")
    pr.say(f"[fatk] fetching base {base[:12]} from {fetch_url} ({fetch_ref}); one-time per upstream move")
    g = f"git --git-dir={GIT_DIR} fetch -q --no-tags"
    url, ref = shlex.quote(fetch_url), shlex.quote(fetch_ref)
    tries = [f"{g} --depth=1 {url} +{ref}:refs/upstream/{ref}"]
    tries += [f"{g} --deepen={n} {url} +{ref}:refs/upstream/{ref}" for n in (100, 1000, 10000)]
    tries += [f"{g} --depth=1 {url} {base}"]
    for cmd in tries:
        pr.run(cmd, quiet=True)
        if have(base):
            vol.commit()
            return
    raise RuntimeError(f"base {base[:12]} not found at {fetch_url} {fetch_ref}: push it there, or pass --upstream")


SNAP_LOCK = threading.Lock()  # a build waits for this container's background snapshot to finish


def snap_path(slot):
    return f"{VOL}/snap/{slot}.tar.zst"


def save_snapshot(slot):
    """Archive /build/<slot> (checkout, objects, index, bookkeeping) to the Volume, replacing the previous
    one, so a cold container can continue incrementally. Returns (seconds, bytes) or None on failure."""
    t = time.time()
    os.makedirs(f"{VOL}/snap", exist_ok=True)
    tmp = snap_path(slot) + ".tmp"
    ex = " ".join(f"--exclude={slot}/{x}" for x in ("stage", "b.bundle", "list-*", "vmlinux.base"))
    r = subprocess.run(f"tar -C /build {ex} -cf - {slot} | zstd -q -f -T0 -1 -o {tmp}", shell=True,
                       env={**os.environ, **ENV}, capture_output=True)
    if r.returncode:
        subprocess.run(["rm", "-f", tmp])
        return None
    os.replace(tmp, snap_path(slot))
    vol.commit()
    return time.time() - t, os.path.getsize(snap_path(slot))


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def snapshot_after(slot, wanted, sync, pr, res):
    if not wanted:
        return
    if sync:  # short-lived container (--fast): save before returning so the next container can restore
        pr.say("[fatk] saving build snapshot (container stops soon)...")
        r = save_snapshot(slot)
        pr.say(f"[fatk] snapshot saved in {r[0]:.0f}s ({r[1] / 2**30:.1f} GiB)" if r else "[fatk] snapshot failed")
        res["snapshot"] = r
        return

    # Taken here, released by the thread when done: a next build on this container waits instead of racing
    # the archive (threading.Lock may be released from another thread).
    SNAP_LOCK.acquire()

    def bg():
        try:
            save_snapshot(slot)
        finally:
            SNAP_LOCK.release()
    threading.Thread(target=bg, daemon=True).start()


# The client overrides cpu/memory per call with (request, limit) tuples; Modal bills max(request, use).
# The container stays warm for WARM_S so the next edit-compile is incremental against the checkout
# and objects kept on its local disk.
@app.function(volumes={VOL: vol}, cpu=(16, 64), memory=(16384, 131072), timeout=2 * 3600,
              scaledown_window=WARM_S)
def build(slot: str, jid: str, base: str, fetch_url: str, fetch_ref: str, bundle: bytes, commit: str,
          config: bytes, make_args: list, have_hashes: dict, want_vmlinux: bool, verbose: bool,
          vmlinux_base: str = "", label: str = "", subdir: str = "", overlay: str = "",
          snapshot: bool = True, snapshot_sync: bool = False, clean: bool = False, no_ccache: bool = False,
          linker: str = "lld"):
    # Identify each build in the booted kernel: /proc/version shows "(kbuild@fatk-<commit>[+]) ... <time>".
    # Only init/version-timestamp.o depends on these, so ccache and incremental builds are unaffected.
    ENV["KBUILD_BUILD_HOST"] = f"fatk-{label}" if label else "fatk"
    ENV["KBUILD_BUILD_TIMESTAMP"] = time.strftime("%a %b %d %H:%M:%S UTC %Y", time.gmtime())
    # --no-ccache: compile everything for real; fresh results replace the cache entries (CCACHE_RECACHE)
    if no_ccache:
        ENV["CCACHE_RECACHE"] = "1"
    else:
        ENV.pop("CCACHE_RECACHE", None)
    sm = Sampler()
    pr = Progress(jid, verbose, sampler=sm)
    t0 = time.time()
    root = f"/build/{slot}"
    src, obj, index = f"{root}/src", f"{root}/out", f"{root}/index"
    ncpu = os.cpu_count()
    ru0 = resource.getrusage(resource.RUSAGE_CHILDREN)
    res = {"rc": 1}
    if SNAP_LOCK.locked():
        pr.say("[fatk] waiting for this container's snapshot of the previous build to finish")
    with SNAP_LOCK:
        pass
    if clean and os.path.exists(root):
        pr.say("[fatk] --clean: discarding this tree's build directory in this container")
        subprocess.run(["rm", "-rf", root])
    elif os.path.exists(root) and not os.path.exists(index):
        # an earlier build here was interrupted before its first checkout finished: start over
        pr.say("[fatk] discarding a half-finished build directory from an interrupted build")
        subprocess.run(["rm", "-rf", root])
    # One build runs per container at a time, so a lock left in this tree's slot is stale (an interrupted
    # git process from a cancelled build).
    if os.path.exists(f"{index}.lock"):
        os.unlink(f"{index}.lock")
        pr.say("[fatk] removed a stale git lock from an interrupted build")
    warm = os.path.exists(index)
    try:
        pr.say(f"[fatk] {'warm' if warm else 'cold'} container, {ncpu} threads")
        try:
            vol.reload()  # see bases/ccache committed by other containers since this one started
        except Exception as e:
            pr.say(f"[fatk] volume reload skipped: {e}")
        if not warm and snapshot and not clean and os.path.exists(snap_path(slot)):
            # Restore the last build state of this tree: the build continues incrementally instead of cold.
            sm.phase = "restore"
            t = time.time()
            os.makedirs("/build", exist_ok=True)  # a fresh container has no /build yet
            if pr.run(f"zstd -dc {snap_path(slot)} | tar -C /build -xf -", quiet=True) == 0:
                warm = os.path.exists(index)
                pr.say(f"[fatk] restored the last build of this tree from the Volume in {time.time() - t:.0f}s "
                       f"({os.path.getsize(snap_path(slot)) / 2**30:.1f} GiB)")
            else:
                subprocess.run(["rm", "-rf", root])
                pr.say("[fatk] snapshot restore failed; building cold")
        if overlay and not os.path.exists(f"/tmp/overlay-{os.path.basename(overlay)}"):
            # Local files the client asked for (e.g. extra cross-sysroot libraries), unpacked at the same
            # absolute paths in this container before building.
            if pr.run(f"zstd -dc {VOL}/{overlay} | tar -C / -xf -", quiet=True):
                raise RuntimeError(f"unpacking the overlay {overlay} failed")
            open(f"/tmp/overlay-{os.path.basename(overlay)}", "w").close()
            pr.say("[fatk] overlay unpacked")
        sm.phase = "fetch-base"
        ensure_base(pr, base, fetch_url, fetch_ref)
        sm.phase = "checkout"

        os.makedirs(src, exist_ok=True)
        git = f"git -c core.checkStat=minimal -c core.trustctime=false --git-dir={GIT_DIR}"
        if os.path.exists(index):  # refresh stat info (cheap); after a restore it matches by mtime/size
            pr.run(f"GIT_INDEX_FILE={index} {git} --work-tree={src} update-index -q --refresh >/dev/null", quiet=True)
        if bundle:
            open(f"{root}/b.bundle", "wb").write(bundle)
            rc = pr.run(f"{git} fetch -q {root}/b.bundle +refs/fatk/ship:refs/fatk/{slot}", quiet=True)
        else:  # clean tree on its base: nothing to fetch; pin the base so it stays reachable
            rc = pr.run(f"{git} update-ref refs/fatk/{slot} {commit}", quiet=True)
        # One-way read-tree with a private index: rewrites only paths whose content changed (and deletes
        # removed ones), so unchanged files keep their mtimes and make stays incremental. Never touches
        # the bare repo's HEAD, so several slots can share it.
        rc = rc or pr.run(f"GIT_INDEX_FILE={index} {git} --work-tree={src} read-tree -u --reset {commit}",
                          quiet=True)
        if rc:
            raise RuntimeError("checkout failed")
        # Guard: src must equal the shipped tree exactly. read-tree only fixes paths it knows about, so
        # also look for drift (edited files) and strays (files not in the tree, e.g. a tool that wrote
        # into src); repair both. Cheap on a warm checkout: stat-only on local disk.
        g = f"GIT_INDEX_FILE={index} {git} --work-tree={src}"
        # Directories where `fatk make -C <dir>` built (e.g. selftests) keep their untracked outputs, so those
        # builds stay incremental; tracked files there are still verified.
        try:
            keep_dirs = [d for d in open(f"{root}/subdirs").read().split() if d]
        except FileNotFoundError:
            keep_dirs = []
        if subdir and subdir not in keep_dirs:
            keep_dirs.append(subdir)
            open(f"{root}/subdirs", "w").write("\n".join(keep_dirs) + "\n")
        ex = " ".join(f"-x {shlex.quote('/' + d + '/')}" for d in keep_dirs)
        cex = " ".join(f"-e {shlex.quote('/' + d + '/')}" for d in keep_dirs)
        drift = subprocess.run(f"{g} update-index -q --refresh >/dev/null; {g} diff-files --name-only; "
                               f"{g} ls-files -o --directory {ex}", shell=True, capture_output=True,
                               text=True).stdout.split()
        if drift:
            pr.say(f"[fatk] remote checkout drifted ({len(drift)} paths, e.g. {drift[0]}); restoring")
            if pr.run(f"{g} checkout-index -a -f -q && {g} clean -fdxq {cex}", quiet=True):
                raise RuntimeError("could not restore the checkout")
        os.makedirs(obj, exist_ok=True)
        cfg, sent = f"{obj}/.config", f"{root}/config.sent"
        # Compare with what the client sent last time: out/.config is the post-olddefconfig version, which
        # differs from the sent one whenever the local .config isn't olddefconfig-clean.
        changed_cfg = not (os.path.exists(cfg) and os.path.exists(sent) and open(sent, "rb").read() == config)
        if changed_cfg:
            open(cfg, "wb").write(config)
            open(sent, "wb").write(config)
        t_src = time.time()
        pr.say(f"[fatk] source ready in {t_src - t0:.0f}s ({'config changed' if changed_cfg else 'same config'})")

        # Only what remote building needs is added: -C/O= and a ccache'd compiler (unless you chose CC=,
        # or LLVM=1 -> ccache'd clang, which is your /vol/opt/llvm one). Your args go through verbatim,
        # with no -j added; bare `fatk` = make -j<nproc>.
        if any(a.startswith(("CC=", "HOSTCC=")) for a in make_args):
            cc = ""
        elif any(a.startswith("LLVM=") and a != "LLVM=0" for a in make_args):
            cc = 'CC="ccache clang" HOSTCC="ccache clang"'
        else:
            cross = next((a.split("=", 1)[1] for a in make_args if a.startswith("CROSS_COMPILE=")), "")
            cc = f'CC="ccache {cross}gcc" HOSTCC="ccache gcc"'
        # Linker: ld.lld by default (multithreaded; the serial vmlinux links dominate warm builds), unless the
        # user picked one (LD=, or LLVM=1 which already means lld). [build] linker = "bfd" turns this off.
        if (linker == "lld" and not any(a.startswith(("LD=", "LLVM=")) for a in make_args)
                and shutil.which("ld.lld", path=ENV["PATH"])):
            cc += " LD=ld.lld"
        mk = f"make -C {src} O={obj} {cc}"
        # Fail early and clearly if a requested cross compiler isn't in the image (kbuild only says
        # "unknown C compiler" from deep inside olddefconfig).
        cross = next((a.split("=", 1)[1] for a in make_args if a.startswith("CROSS_COMPILE=")), "")
        llvm = any(a.startswith("LLVM=") and a != "LLVM=0" for a in make_args)
        if cross and not llvm and not shutil.which(f"{cross}gcc", path=ENV["PATH"]):
            pkg = os.path.basename(cross).rstrip("-") + "-gcc"
            raise RuntimeError(f"{cross}gcc is not installed on the build image. Add it with "
                               f'[image] extra_packages = "{pkg}" in ~/.config/fatk/config.toml '
                               "(fatk redeploys automatically), or build with LLVM=1")
        # Delta base for vmlinux: the build the client has now. A warm container still holds it in out/
        # (its hash was recorded last time); it is copied away because make replaces it.
        basef = f"{root}/vmlinux.base"
        subprocess.run(["rm", "-f", basef])
        try:
            last = open(f"{root}/vmlinux.sha256").read().strip()
        except FileNotFoundError:
            last = ""
        if want_vmlinux and vmlinux_base and last == vmlinux_base and os.path.exists(f"{obj}/vmlinux"):
            subprocess.run(["cp", f"{obj}/vmlinux", basef])
        cc0 = ccache_stats()
        if changed_cfg:
            # Same variables as the real build (ARCH=, CROSS_COMPILE=, LLVM=, ...): otherwise kconfig evaluates
            # the config for the host arch and the build later stops at interactive prompts.
            sm.phase = "olddefconfig"
            mkvars = " ".join(shlex.quote(a) for a in make_args if "=" in a and not a.startswith("-"))
            rc = pr.run(f"{mk} {mkvars} -j{ncpu} olddefconfig", quiet=True)
        sm.phase = "make:compile"
        user = " ".join(shlex.quote(a) for a in make_args) if make_args else f"-j{ncpu}"
        if subdir:
            # e.g. tools/testing/selftests/bpf: your args verbatim; KBUILD_OUTPUT points at this tree's kernel
            # build so vmlinux (BTF) and test modules resolve. No CC override.
            if not os.path.exists(f"{obj}/vmlinux"):
                pr.say("[fatk] warning: no kernel build in this container (cold, or the kernel was built with/"
                       "without --fast: separate containers); build the kernel first in the same mode")
            pr.say(f"[fatk] make -C {subdir} {user}")
            rc = rc or pr.run(f"KBUILD_OUTPUT={obj} make -C {src}/{shlex.quote(subdir)} {user}")
        else:
            pr.say(f"[fatk] make {user}")
            rc = rc or pr.run(f"{mk} {user}")
        t_build = time.time()
        sm.phase = "artifacts"
        pr.say(f"[fatk] make {'ok' if not rc else f'failed ({rc})'} in {t_build - t_src:.0f}s")
        if rc:
            os.makedirs(f"{VOL}/out/fatk/logs", exist_ok=True)
            open(f"{VOL}/out/fatk/logs/{slot}.log", "w").write("\n".join(pr.lines) + "\n")
            pr.say("[fatk] full log saved: fatk --log")
        cc1 = ccache_stats()
        d = {k: cc1.get(k, 0) - cc0.get(k, 0) for k in ("direct_cache_hit", "preprocessed_cache_hit", "cache_miss")}
        hits, miss = d["direct_cache_hit"] + d["preprocessed_cache_hit"], d["cache_miss"]
        if hits + miss:
            pr.say(f"[fatk] this build: {hits + miss} compiler calls, {hits} from ccache, {miss} compiled "
                   f"({100 * hits / (hits + miss):.0f}% hits)")
        else:
            pr.say("[fatk] this build: no compiler calls (nothing changed for make)")
        res["ccache"] = {"hits": hits, "misses": miss}
        res.update(rc=rc, src_s=t_src - t0, build_s=t_build - t_src, n_obj=pr.n_obj, config_changed=changed_cfg,
                   build_time=ENV["KBUILD_BUILD_TIMESTAMP"])
        if rc:
            return res

        if subdir:
            out = subprocess.run(f"{g} ls-files -o -z -- {shlex.quote(subdir)}", shell=True, capture_output=True).stdout
            made = [f for f in out.decode(errors="replace").split("\0") if f]
            made = [f for f in made if not ((f.endswith(".o") and not f.endswith(".bpf.o")) or f.endswith(".d")
                                            or (os.path.basename(f).startswith(".") and f.endswith(".cmd")))]
            hashes, send = {}, []
            for f in made:
                if os.path.isfile(f"{src}/{f}") and not os.path.islink(f"{src}/{f}"):
                    hashes[f] = sha256(f"{src}/{f}")
                    if have_hashes.get(f) != hashes[f]:
                        send.append(f)
            res["hashes"], res["sent"] = hashes, send
            if send:
                os.makedirs(f"{VOL}/out/fatk", exist_ok=True)
                tarball = f"{VOL}/out/fatk/{jid}.tar.zst"
                open(f"{root}/list-sub", "w").write("\n".join(send) + "\n")
                res["rc"] = pr.run(f"tar -cf - -C {src} -T {root}/list-sub | zstd -q -T0 -3 -o {tarball}", quiet=True)
                res["tarball"] = tarball[len(VOL) + 1:]
                res["tar_bytes"] = os.path.getsize(tarball)
            pr.say(f"[fatk] {len(send)}/{len(hashes)} files from {subdir} changed"
                   + (f", {res.get('tar_bytes', 0) / 2**20:.0f} MiB" if send else ""))
            snapshot_after(slot, snapshot and (pr.n_obj > 0 or bool(send)), snapshot_sync, pr, res)
            return res

        # Artifacts in in-tree layout; .ko from modules.order (debug-stripped copies).
        # vmlinux travels separately from the tarball: as a zstd delta against the client's current
        # vmlinux when possible, else as a full -19 --long copy (~1/3.4 of raw). Either is decoded by
        # the client while it downloads.
        files = [a for a in ARTIFACTS if os.path.exists(f"{obj}/{a}") and a != "vmlinux"]
        if os.path.exists(f"{obj}/vmlinux"):
            vh = sha256(f"{obj}/vmlinux")
            res["vmlinux_hash"] = vh
            keep = f"{VOL}/out/fatk/{slot}"
            os.makedirs(keep, exist_ok=True)
            if not os.path.exists(basef) and want_vmlinux and vmlinux_base:
                # cold container: the stored copy is the client's vmlinux if the hashes match
                try:
                    if open(f"{keep}/vmlinux.sha256").read().strip() == vmlinux_base:
                        subprocess.run(f"zstd -dqf {keep}/vmlinux.zst -o {basef}", shell=True)
                except FileNotFoundError:
                    pass
            if want_vmlinux and vh != vmlinux_base:
                out = f"{VOL}/out/fatk/{jid}.vmlinux.zst"
                lvl = "-19" if ncpu >= 32 else "-12"
                if os.path.exists(basef):
                    rc = pr.run(f"zstd -q -f -T0 {lvl} --long=31 --patch-from={basef} {obj}/vmlinux -o {out}",
                                quiet=True)
                    res["vmlinux_mode"] = "delta"
                else:
                    rc = pr.run(f"zstd -q -f -T0 {lvl} --long=31 {obj}/vmlinux -o {out}", quiet=True)
                    res["vmlinux_mode"] = "full"
                if rc:
                    raise RuntimeError("compressing vmlinux failed")
                res["vmlinux_file"] = out[len(VOL) + 1:]
                res["vmlinux_bytes"] = os.path.getsize(out)
            # Latest vmlinux per tree stays on the Volume: --get-vmlinux, and delta base for cold containers.
            pr.run(f"zstd -q -f -T0 -3 {obj}/vmlinux -o {keep}/vmlinux.zst.tmp && "
                   f"mv {keep}/vmlinux.zst.tmp {keep}/vmlinux.zst && echo {vh} > {keep}/vmlinux.sha256", quiet=True)
            open(f"{root}/vmlinux.sha256", "w").write(vh)
        stage = f"{root}/stage"
        subprocess.run(["rm", "-rf", stage])
        mo = f"{obj}/modules.order"
        if os.path.exists(mo):
            # llvm-strip handles every architecture; host binutils' strip can't read e.g. riscv objects.
            strips = [x for x in (shutil.which("llvm-strip", path=ENV["PATH"]),
                                  shutil.which(f"{cross}strip", path=ENV["PATH"]) if cross else None,
                                  shutil.which("strip", path=ENV["PATH"])) if x]
            unstripped = 0
            for l in open(mo).read().split():
                ko = l[:-2] + ".ko" if l.endswith(".o") else l
                if os.path.exists(f"{obj}/{ko}"):
                    os.makedirs(os.path.dirname(f"{stage}/{ko}"), exist_ok=True)
                    for st in strips:
                        if subprocess.run([st, "--strip-debug", "-o", f"{stage}/{ko}", f"{obj}/{ko}"],
                                          capture_output=True).returncode == 0:
                            break
                    else:  # never lose a finished build over stripping: ship it unstripped
                        shutil.copy2(f"{obj}/{ko}", f"{stage}/{ko}")
                        unstripped += 1
                    files.append(ko)
            if unstripped:
                pr.say(f"[fatk] {unstripped} module(s) could not be stripped; sent unstripped")
        if open(cfg, "rb").read() != config:
            os.makedirs(stage, exist_ok=True)
            subprocess.run(["cp", cfg, f"{stage}/.config.fatk"], check=True)
            files.append(".config.fatk")
        hashes, send = {}, []
        for f in files:
            p = f"{stage}/{f}" if os.path.exists(f"{stage}/{f}") else f"{obj}/{f}"
            hashes[f] = sha256(p)
            if have_hashes.get(f) != hashes[f]:
                send.append(f)
        res["hashes"], res["sent"] = hashes, send
        if send:
            # Prefer the stripped/staged copy of a path; tar both trees, stage last so it wins.
            in_stage = [f for f in send if os.path.exists(f"{stage}/{f}")]
            in_obj = [f for f in send if f not in in_stage]
            os.makedirs(f"{VOL}/out/fatk", exist_ok=True)
            tarball = f"{VOL}/out/fatk/{jid}.tar.zst"
            lists = []
            for d, fl in ((obj, in_obj), (stage, in_stage)):
                if fl:
                    open(f"{root}/list-{len(lists)}", "w").write("\n".join(fl) + "\n")
                    lists.append(f"-C {d} -T {root}/list-{len(lists)}")
            rc = pr.run(f"tar -cf - {' '.join(lists)} | zstd -q -T0 -3 -o {tarball}", quiet=True)
            res["tarball"] = tarball[len(VOL) + 1:]
            res["tar_bytes"] = os.path.getsize(tarball)
            res["rc"] = rc
        vb = res.get("vmlinux_bytes")
        pr.say(f"[fatk] {len(send)}/{len(files)} artifacts changed"
               + (f", {res.get('tar_bytes', 0) / 2**20:.0f} MiB" if send else "")
               + (f"; vmlinux as {res['vmlinux_mode']}: {vb / 2**20:.0f} MiB" if vb else ""))
        snapshot_after(slot, snapshot and (pr.n_obj > 0 or bool(send) or changed_cfg), snapshot_sync, pr, res)
        return res
    except Exception as e:
        pr.say(f"[fatk] error: {e}")
        res.update(rc=1, missing_base=isinstance(e, LookupError))
        return res
    finally:
        sm.phase = "commit"
        vol.commit()  # ccache + any fetched base persist for the next container
        res["profile"] = sm.done()
        res["warm"] = warm
        ru = resource.getrusage(resource.RUSAGE_CHILDREN)
        res["wall_s"] = time.time() - t0
        res["cpu_s"] = (ru.ru_utime + ru.ru_stime) - (ru0.ru_utime + ru0.ru_stime)  # thread-seconds
        res["ncpu"] = ncpu
        pr.say(f"[fatk] remote done in {res['wall_s']:.0f}s, {res['cpu_s'] / max(res['wall_s'], 1):.1f} threads busy on average")
        pr.close()


INFO_CMDS = {
    "versions": r"""
echo "kernel (host, gVisor):  $(uname -r)"; . /etc/os-release; echo "os:                     $PRETTY_NAME (image)"
echo "gcc:                    $(gcc --version | head -1)"
echo "clang:                  $(clang --version | head -1)   [$(command -v clang)]"
echo "binutils ld:            $(ld --version | head -1)"
echo "lld:                    $(ld.lld --version | head -1)"
echo "glibc:                  $(ldd --version | head -1)"
echo "libstdc++ / gcc-libs:   $(pacman -Q gcc-libs)"
echo "libelf / elfutils:      $(pacman -Q libelf)"
echo "zlib / zstd:            $(pacman -Q zlib zstd | tr '\n' ' ')"
echo "pahole:                 $(pahole --version)"
echo "make:                   $(make --version | head -1)"
echo "ccache:                 $(ccache --version | head -1), cache $(du -sh /vol/ccache 2>/dev/null | cut -f1) in /vol/ccache"
echo "python:                 $(python3 --version)"
echo "bpftool:                $(bpftool version 2>/dev/null | head -1)"
echo "container CPUs visible: $(nproc)"
""",
    "targets": r"""
echo "clang: $(clang --version | head -1)"; echo
echo "Backends built in, from llc --version ($(command -v llc)):"
llc --version | sed -n '/Registered Targets:/,$p' | tail -n +2
""",
}


@app.function(volumes={VOL: vol}, cpu=0.25, memory=1024, timeout=120)
def info(what: str) -> str:
    env = {**os.environ, **ENV}
    r = subprocess.run(["bash", "-c", INFO_CMDS[what]], env=env, capture_output=True, text=True)
    return r.stdout + r.stderr


LLVM_SRC = f"{VOL}/work/llvm-project"


@app.function(volumes={VOL: vol}, cpu=(32, 64), memory=(32768, 131072), timeout=4 * 3600)
def llvm_update(jid: str, branch: str = "main", upstream_branch: str = "main", pull: bool = True):
    """Fast-forward the LLVM checkout's `branch` from upstream (remote `upstream` if configured, else
    `origin`) `upstream_branch`, then ninja install into /vol/opt/llvm with the existing build/."""
    pr = Progress(jid, verbose=False)
    t0 = time.time()
    ru0 = resource.getrusage(resource.RUSAGE_CHILDREN)
    res = {"rc": 1}
    try:
        try:
            vol.reload()
        except Exception:
            pass
        g = f"git -C {LLVM_SRC}"
        old = subprocess.run(f"{g} rev-parse --short HEAD", shell=True, capture_output=True, text=True).stdout.strip()
        if pull:
            cur = subprocess.run(f"{g} branch --show-current", shell=True, capture_output=True, text=True).stdout.strip()
            dirty = subprocess.run(f"{g} status --porcelain --untracked-files=no", shell=True,
                                   capture_output=True, text=True).stdout.strip()
            if cur != branch or dirty:
                raise RuntimeError(f"llvm-project is on {cur!r}{' with local changes' if dirty else ''}, "
                                   f"not {branch!r}; not pulling (fix it in fatk --shell)")
            remote = "upstream" if subprocess.run(f"{g} remote get-url upstream", shell=True,
                                                  capture_output=True).returncode == 0 else "origin"
            pr.say(f"[llvm] fetching {remote} {upstream_branch}")
            if pr.run(f"{g} fetch -q {remote} {shlex.quote(upstream_branch)} && {g} merge -q --ff-only FETCH_HEAD",
                      quiet=True):
                raise RuntimeError(f"fast-forward failed: {branch} has diverged from {remote}/{upstream_branch}")
        new = subprocess.run(f"{g} log -1 --format='%h %cs %s'", shell=True, capture_output=True, text=True).stdout.strip()
        n = subprocess.run(f"{g} rev-list --count {old}..HEAD", shell=True, capture_output=True, text=True).stdout.strip()
        pr.say(f"[llvm] {old} -> {new} ({n} new upstream commits)")
        os.environ.update(CCACHE_BASEDIR=LLVM_SRC, CCACHE_SLOPPINESS="time_macros")
        rc = pr.run(f"ninja -C {LLVM_SRC}/build install")
        res.update(rc=rc, head=new)
        pr.say(f"[llvm] {'installed to /vol/opt/llvm' if not rc else f'ninja failed ({rc})'}")
        return res
    except Exception as e:
        pr.say(f"[llvm] error: {e}")
        return res
    finally:
        vol.commit()
        ru = resource.getrusage(resource.RUSAGE_CHILDREN)
        res["wall_s"] = time.time() - t0
        res["cpu_s"] = (ru.ru_utime + ru.ru_stime) - (ru0.ru_utime + ru0.ru_stime)
        pr.say(f"[llvm] done in {res['wall_s']:.0f}s")
        pr.close()


@app.function(volumes={VOL: vol}, cpu=(8, 64), memory=(16384, 131072), timeout=4 * 3600)
def init_remote(jid: str, llvm: dict):  # llvm = {} to skip LLVM
    """Idempotent bootstrap of the Volume: every step checks first and skips what already exists."""
    pr = Progress(jid, verbose=False)
    t0 = time.time()
    ru0 = resource.getrusage(resource.RUSAGE_CHILDREN)
    res = {"rc": 1}

    def step(name, done, cmd=None, fn=None):
        if done:
            pr.say(f"[init] {name}: already there")
            return
        pr.say(f"[init] {name} ...")
        if (pr.run(cmd) if cmd else fn()):
            raise RuntimeError(f"{name} failed")
        vol.commit()

    try:
        try:
            vol.reload()
        except Exception:
            pass
        for d in ("ccache", "work", "opt/llvm", "out/fatk"):
            os.makedirs(f"{VOL}/{d}", exist_ok=True)
        step("kernel object store /vol/linux.git", os.path.isdir(f"{GIT_DIR}/objects"),
             f"git init --bare -q {GIT_DIR} && git --git-dir={GIT_DIR} config gc.auto 0")
        if llvm:
            q = shlex.quote
            clone = (f"git clone --progress -b {q(llvm['branch'])} {q(llvm['repo'])} {LLVM_SRC} 2>&1 | tr '\\r' '\\n'")
            if llvm.get("upstream"):
                clone += f" && git -C {LLVM_SRC} remote add upstream {q(llvm['upstream'])}"
            step(f"clone {llvm['repo']} ({llvm['branch']}) -> /vol/work/llvm-project",
                 os.path.isdir(f"{LLVM_SRC}/.git"), clone)
            bld = f"{LLVM_SRC}/build"
            step("configure llvm build/ (Release+assertions, gcc, lld, ccache)", os.path.exists(f"{bld}/build.ninja"),
                 f"cmake -S {LLVM_SRC}/llvm -B {bld} -G Ninja -DCMAKE_BUILD_TYPE=Release -DLLVM_ENABLE_ASSERTIONS=ON "
                 f"-DLLVM_ENABLE_PROJECTS={q(llvm['projects'])} -DLLVM_TARGETS_TO_BUILD={q(llvm['targets'])} "
                 f"-DLLVM_USE_LINKER=lld -DLLVM_CCACHE_BUILD=ON -DCMAKE_INSTALL_PREFIX={VOL}/opt/llvm "
                 f"-DCMAKE_C_COMPILER=gcc -DCMAKE_CXX_COMPILER=g++ -DLLVM_PARALLEL_LINK_JOBS=16")
            if llvm.get("build", True):
                os.environ.update(CCACHE_BASEDIR=LLVM_SRC, CCACHE_SLOPPINESS="time_macros")
                step("build + install clang -> /vol/opt/llvm", os.path.exists(f"{VOL}/opt/llvm/bin/clang"),
                     f"ninja -C {bld} install")
        else:
            pr.say("[init] LLVM disabled; kernel builds use gcc, LLVM=1 uses the image's Arch clang")
        pr.run(f"(clang --version | head -1; du -sh {VOL}/ccache {GIT_DIR}) 2>/dev/null", quiet=True)
        for l in pr.lines[-3:]:
            pr.say(f"[init] {l}")
        res["rc"] = 0
        pr.say("[init] ready")
        return res
    except Exception as e:
        pr.say(f"[init] error: {e}")
        return res
    finally:
        vol.commit()
        ru = resource.getrusage(resource.RUSAGE_CHILDREN)
        res["wall_s"] = time.time() - t0
        res["cpu_s"] = (ru.ru_utime + ru.ru_stime) - (ru0.ru_utime + ru0.ru_stime)
        pr.close()


SHELL_RC = """
export PATH={path} CCACHE_DIR={ccache} CCACHE_MAXSIZE=200G CCACHE_COMPRESS=1 CCACHE_COMPILERCHECK=content
export LANG=C.UTF-8 TERM=xterm-256color EDITOR=nvim
PS1='\\[\\e[33m\\]fatk-shell\\[\\e[0m\\] \\w \\$ '
echo "fatk shell: $(nproc) CPUs visible. Only /vol persists (work/, opt/llvm, ccache, linux.git)."
echo "Packages you pacman -S vanish on exit: list them in [image] extra_packages in ~/.config/fatk/config.toml."
echo "On exit, fatk commits /vol so other containers see your changes."
cd /vol/work
"""


@app.function(volumes={VOL: vol}, cpu=(1, 64), memory=(2048, 131072), timeout=12 * 3600,
              single_use_containers=True)
def shell_host(jid: str, idle_minutes: int = 10):
    """Holds a container open for `modal container exec`; exits after idle_minutes with no exec'd process."""
    try:
        vol.reload()
    except Exception:
        pass
    open("/root/.bashrc", "w").write(SHELL_RC.format(path=ENV["PATH"], ccache=ENV["CCACHE_DIR"]))
    q = modal.Queue.from_name(PROGRESS_Q, create_if_missing=True)
    q.put(os.environ.get("MODAL_TASK_ID", ""), partition=jid)
    me = {os.getpid(), 1}
    last_busy, t_commit = time.time(), time.time()
    while True:
        time.sleep(15)
        others = []
        for p in os.listdir("/proc"):
            if p.isdigit() and int(p) not in me:
                try:
                    cmd = open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
                except OSError:
                    continue
                if cmd and "modal._container_entrypoint" not in cmd and "dumb-init" not in cmd:
                    others.append(cmd)
        if others:
            last_busy = time.time()
        if time.time() - t_commit > 300:
            try:
                vol.commit()
            except Exception:
                pass
            t_commit = time.time()
        if os.path.exists("/tmp/fatk-exit") or time.time() - last_busy > idle_minutes * 60:
            break
    vol.commit()
