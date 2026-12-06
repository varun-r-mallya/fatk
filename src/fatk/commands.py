"""The non-build commands: --init, --versions/--targets/--update-clang, --shell, --get-build, --log,
--forget, --get-vmlinux and --mcp."""
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import time

from . import __version__
from . import context as ctx
from .artifacts import clean_marker, file_sha256, manifest_path
from .billing import Billed, budget_check, cost_line
from .context import CONFIG_PATH, LLVM_UPSTREAM, die, load_config, modal_cli, save_config, setup
from .gitops import KERNEL_TREE_HELP, check_tree, is_kernel_tree, tree_and_slot
from .remote_ops import deploy_if_needed, fn, progress_queue, run_build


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
        p = os.path.join(ctx.CACHE, d)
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


def tool_cmd(arg):
    if arg == "--update-clang":
        budget_check()
    deploy_if_needed()
    if arg in ("--versions", "--targets"):
        print(fn("info").remote(arg[2:]), end="")
        return
    lv = ctx.CFG["llvm"]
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


def get_build_cmd(argv):
    """Unpack the tree's build directory (O=) from its latest snapshot into a local directory."""
    import modal
    yes = "-y" in argv or "--yes" in argv
    args = [a for a in argv if a not in ("-y", "--yes")]
    tree, slot = tree_and_slot()
    dest = os.path.abspath(os.path.expanduser(args[0])) if args else \
        os.path.join(os.path.dirname(tree), os.path.basename(tree) + "-fatk-build")
    vol = modal.Volume.from_name(ctx.CFG["modal"]["volume"])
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
        want = open(os.path.join(ctx.CACHE, "manifest", slot + ".vmlinux")).read().strip()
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
    vol = modal.Volume.from_name(ctx.CFG["modal"]["volume"])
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
    vol = modal.Volume.from_name(ctx.CFG["modal"]["volume"])
    gone = []
    for path in (f"snap/{slot}.tar.zst", f"out/fatk/{slot}"):
        try:
            vol.remove_file(path, recursive=True)
            gone.append(path)
        except Exception:
            pass  # not there
    for f in (manifest_path(slot), os.path.join(ctx.CACHE, "manifest", slot + ".vmlinux")):
        if os.path.exists(f):
            os.unlink(f)
    os.makedirs(os.path.dirname(clean_marker(slot)), exist_ok=True)
    open(clean_marker(slot), "w").close()  # a warm container may still hold the tree: next build discards it
    print(f"[fatk] forgot {os.path.basename(tree)}: removed {', '.join(gone) or 'nothing stored remotely'}; "
          "the next build starts from an empty build dir (ccache is kept; --no-ccache bypasses it)")


def get_vmlinux_cmd():
    import modal
    tree, slot = tree_and_slot()
    vol = modal.Volume.from_name(ctx.CFG["modal"]["volume"])
    try:
        want = open(os.path.join(ctx.CACHE, "manifest", slot + ".vmlinux")).read().strip()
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


def mcp_cmd():
    m = ctx.CFG.get("mcp", {})
    if not m.get("enabled"):
        die(f"the MCP server is off. Enable it with\n\n  [mcp]\n  enabled = true\n\nin {CONFIG_PATH}"
            " (allow_fast = true also permits --fast builds), then register `fatk --mcp` in your agent.")
    try:
        from . import mcp_server
    except ImportError:
        die("the MCP server needs the extra: uv tool install 'fatk[mcp]'  (or: pip install 'fatk[mcp]')")
    mcp_server.main(allow_fast=bool(m.get("allow_fast")))

