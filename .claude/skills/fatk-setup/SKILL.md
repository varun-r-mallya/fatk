---
name: fatk-setup
description: Set up, verify, troubleshoot and cost-tune fatk (remote Linux kernel builds on Modal). Use when someone wants to install or configure fatk, prepare a kernel tree for it, build cross-arch kernels or BPF selftests with it, understand a fatk error, reduce Modal spend, or enable the fatk MCP server.
---

# fatk setup and troubleshooting

fatk sends a local kernel tree's changes to a Modal container, builds there with a persistent ccache,
and copies the artifacts back into the tree. Before relying on any rule below, read README.md for the
current commands and cost model.

## Ground rules (learned the hard way)

- **Every remote build costs money.** Before any action that starts a container (a build, `--init`
  with LLVM, `--update-clang`, `--shell`), state the expected cost and get the user's go-ahead.
  Prefer free checks: `fatk -n`, `fatk --check`, `fatk --cost`, `modal container list`. One session
  burned about $9 of credit on repeated test builds and orphaned 64-core containers.
- **Never overlap test builds,** and confirm nothing is left running afterwards:
  `modal container list`. `fatk --release` stops idle fatk containers.
- **Never type a "y" into a paid confirmation prompt on the user's behalf.** Let the user answer.
- **Measure, don't assume.** Use `fatk -p` profiles before changing core or memory requests, and label
  any estimate you give as measured, derived or a guess.

## Setup checklist

1. **Install.** `uv tool install fatk` (or `uv tool install 'fatk[mcp]'` for agents). fatk invokes
   Modal as `python -m modal` from its own environment, so no separate `modal` install is needed.
2. **Modal account.**
   - Check the profiles with `python -m modal profile list`.
   - If the user has several workspaces, ask which one should pay. Its name goes in
     `[modal] profile`; `FATK_PROFILE` overrides it.
   - Billing: `fatk --cost`, or `modal billing report --for today --show-resources`.
3. **Run `fatk --init`.** It is interactive and idempotent, so rerun it whenever the remote side breaks
   or the account changes. LLVM is optional: answer no unless the user needs their own clang for
   `LLVM=1`, because a cold LLVM build takes tens of minutes.
4. **Check each kernel tree with `fatk --check`.** It must:
   - have a `.config`;
   - be on a branch that tracks a remote (`git branch -u origin/<branch>`);
   - have that remote fetchable over **https without credentials**. Private remotes fail on the first
     build.
5. **First build:** `fatk -p`. Then boot with `vng -r .` and confirm that `/proc/version` in the guest
   shows `kbuild@fatk-<commit>` and today's time.

## Daily workflow to recommend

```sh
fatk                 # first build of the session is cold (served from ccache)
vng -r .
# edit / b4 shazam / read: within warm_seconds (default 10 min) stays warm; later builds restore the snapshot
fatk                 # warm rebuild
fatk --release       # end of session: idle time is the biggest cost
```

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `no config at ~/.config/fatk/config.toml` | not initialised | `fatk --init` |
| `no upstream to fetch a base from` | branch tracks nothing | `git branch -u <remote>/<branch>`, or `--upstream R/B` |
| `base ... not found at <url>` | private remote, or base not pushed | make the remote public, or push the base there |
| `.config.fatk` appears / "olddefconfig changed your config" | local `.config` not olddefconfig-clean | `cp .config.fatk .config` (or `make olddefconfig`) once |
| W=1 build fails in files the user didn't touch | `CONFIG_WERROR=y` turns W=1 warnings into errors | `fatk make W=1 kernel/bpf/` on touched dirs, or add `KCFLAGS=-Wno-error` |
| `<cross>gcc is not installed on the build image` | no cross gcc in the image | `[image] extra_packages = "riscv64-linux-gnu-gcc riscv64-linux-gnu-glibc"` (redeploys automatically), or `LLVM=1` |
| cross selftests fail to link (`-lelf`, `-lz`, `-lcap` not found) | libraries hand-installed in the local sysroot aren't on the image | list them in `[image] overlay` (paths/globs); unpacked at the same paths remotely |
| riscv/arm64 tree built as x86, config rewritten | `ARCH=` not passed | always pass `ARCH=` and `CROSS_COMPILE=` (or `LLVM=1`) in `fatk make ...` |
| selftests: "Cannot find a vmlinux" / testmod build fails | kernel built in a different container | build kernel and `-C tools/testing/selftests/bpf` in the same mode: both `--fast` or neither, within the warm window |
| "Refusing to create empty bundle" | fatk < 0.2.0 on a clean tree | `uv tool upgrade fatk` |
| Booted kernel "looks old" | fatk < 0.2.0 stamped every build identically | upgrade; check `/proc/version`; `vng --dry-run -r .` shows which image QEMU gets |
| Download very slow | user's own bandwidth (Modal egress is free up to 1 TiB/month) | normal: vmlinux comes as a delta; `--no-vmlinux` when only booting |
| Build much slower than usual | ccache invalidated: `.config`, flags or compiler changed (a new image can bring a new gcc) | expected once; the per-build ccache hit line confirms it |
| Build behaves strangely, stale objects suspected | leftover warm or snapshot state | `fatk --clean` (fresh build dir, ccache kept); `fatk --forget` drops the tree's remote state |
| Wrong code suspected from the compiler cache | a bad ccache entry | `fatk --no-ccache` recompiles everything and refreshes the cache |
| `fatk --mcp` says the server is off | off by default | install `fatk[mcp]`, set `[mcp] enabled = true` (and `allow_fast` if wanted) |

## Cost tuning

- **Billing:** Modal bills `max(request, actual use)`. `cpu = N` buys N physical cores, which Modal
  counts as 2N vCPUs. Containers can burst above the request up to `cpu_max` when the host has room.
  Inside the container, `os.cpu_count()` shows the visible CPUs, not the allocation.
- **Where time goes** in a measured large-config build:
  - the parallel compile saturated about 63 threads;
  - link, BTF and kallsyms ran on about 1 thread;
  - peak memory was about 4.2 GiB.

  So keep the request small, the limit high, and memory at 2–4 GiB.
- **Idle dominates daily cost.** Lower the request (`cpu = 2`, `mem_mib = 2048`) only if the
  profile's compile phase still shows a strong burst. Read the what-if table in `fatk -p` before
  changing anything.
- **`--fast`** (64 dedicated cores) is for cold or full rebuilds only. It runs in its own container
  pool, so the next normal build starts cold.

## Maintainer notes (Modal quirks hit while building fatk)

- **Images:**
  - `add_python` fails on Arch (the `/usr/local/sbin` symlink); use Arch's own python.
  - `ephemeral_disk` has a 512 GiB minimum.
  - Deploy-time settings are baked into the image env so the container imports the same names.
- **Containers and inputs:**
  - `modal container exec` needs `--` before a command that has dash options.
  - `modal container stop` on a busy container makes its input retry. Stop idle containers only, or
    cancel the function call.
  - `with_options(...)` creates a separate container pool per option set. `scaledown_window` can be
    overridden there.
  - Use `single_use_containers=True` where state must not leak between calls.
- **Volumes:**
  - `vol.reload()` fails while any process has open files on the Volume.
  - Commit before returning: a cancelled container can lose uncommitted writes.
- **Measurement and billing:**
  - gVisor's `/proc/stat` does report per-container CPU use, which the profiler relies on.
  - The billing API returns hourly buckets, and the current hour is visible while it accrues. fatk's
    "actual cost" line is the difference across a run.
- **Dependencies:** mcp 2.x renamed `FastMCP` to `MCPServer` (`mcp.server.mcpserver`). Pin
  `mcp>=2.3,<3`.
