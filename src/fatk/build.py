"""`fatk [make ...]`: snapshot the tree, send it, build remotely, bring the artifacts back."""
import hashlib
import os
import re
import sys
import time

from . import context as ctx
from .artifacts import clean_marker, download, download_vmlinux, local_hashes, save_manifest, sync_overlay
from .billing import Billed, budget_check, cost_line
from .context import CPU_RATE, MEM_RATE, die, sizing
from .gitops import is_kernel_tree, load_known, make_bundle, nearest_known, save_known, ship_commit, upstream_base, git
from .profiles import Eta, profile_report, save_profile
from .remote_ops import deploy_if_needed, fn, progress_queue, run_build
from .usage import HELP


def parse_args(argv):
    o = {"verbose": False, "vmlinux": bool(ctx.CFG["build"].get("download_vmlinux", True)), "dry": False,
         "upstream": None, "make": [], "profile": False, "fast": False, "clean": False, "no_ccache": False,
         "over_budget": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            print(HELP.strip())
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
    warm_s = int(ctx.CFG["build"]["warm_seconds"])
    if o["fast"]:  # dedicated cores for a full rebuild; own container pool that stops 1 min after
        cpu, mem, warm_s = (64.0, 80.0), (8192, 131072), 60  # profiles peak ~4 GiB; pay for RAM only if used
    print(f"[fatk] {os.path.basename(tree)} @ {head[:12]}{' + local changes' if dirty else ''}, "
          f"bundle {len(bundle) / 1024:.0f} KiB vs {base[:12]}"
          f"{f' (fetched on Modal from {fetch_url} {fetch_ref})' if fetch_url else ''}")
    lnk = ctx.CFG["build"].get("linker", "lld")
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
    vol = modal.Volume.from_name(ctx.CFG["modal"]["volume"])
    old = local_hashes(tree, slot)
    kw = dict(slot=slot, base=base, fetch_url=fetch_url, fetch_ref=fetch_ref, bundle=bundle, commit=commit,
              config=open(cfg_path, "rb").read(), make_args=o["make"], have_hashes=old,
              want_vmlinux=o["vmlinux"], verbose=o["verbose"], jid=f"j{time.time_ns()}",
              vmlinux_base=old.get("vmlinux", "") if os.path.exists(os.path.join(tree, "vmlinux")) else "",
              label=head[:12] + ("+" if dirty else ""), subdir=subdir, overlay=overlay,
              snapshot=bool(ctx.CFG["build"].get("snapshot", True)), snapshot_sync=o["fast"],
              clean=o["clean"] or os.path.exists(clean_marker(slot)), no_ccache=o["no_ccache"],
              linker=str(ctx.CFG["build"].get("linker", "lld")))
    t0 = time.time()
    billed = Billed()
    res = run_build(f, q, kw, o["verbose"], eta, start_timeout=120 if o["fast"] else None, cpu=cpu[0])
    if res.get("not_started"):
        # --fast reserves 64 cores; when Modal can't place that quickly, fall back to the normal request
        cpu, mem = sizing()
        warm_s = int(ctx.CFG["build"]["warm_seconds"])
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
        open(os.path.join(ctx.CACHE, "manifest", slot + ".vmlinux"), "w").write(vh)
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

