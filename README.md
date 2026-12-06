# fatk

Offload Linux kernel compilation to [Modal](https://modal.com). You edit locally and type `fatk`. The
build runs on a big remote container with a persistent ccache, and the artifacts land back in your tree,
ready for `vng -r .`.

Example output (abridged and illustrative, not a single real run):

```
$ fatk
[fatk] bpf-next @ 653033585181 + local changes, bundle 1 KiB vs 653033585181
[fatk] make -j<nproc> on 4..64 cores, 4..128 GiB ($0.22/h floor, more while bursting)
[fatk] warm container, 50 threads
[fatk] source ready in 2s (same config)
[  10s]    12 built | CC      kernel/bpf/verifier.o
...
[fatk] 3/9 artifacts changed, 160 MiB to download
[fatk] actual cost (Modal billing) ≈ $0.031 so far; ...
```

It can also keep an LLVM/clang checkout on the build machine (your fork or upstream), build it there and
keep it up to date, for `LLVM=1` builds.

## How it works

- **Upload.** fatk sends HEAD plus your uncommitted, staged and untracked (non-ignored) changes, as one
  synthetic git commit in a bundle. The bundle is built against a base commit the build machine already
  has, so it is usually a few KB **[measured]**. The first build of a tree fetches that base on Modal from your branch's
  upstream remote, over https.
- **Remote checkout.** The remote checkout is updated with a one-way `read-tree`: only files whose content
  changed are rewritten. A warm container then builds incrementally. The checkout is verified against the
  shipped tree before every build.
- **Build.** `make O=...` runs with ccache on a Modal Volume, so the cache survives containers.
- **Download.** Only artifacts that changed since your last fatk come back: bzImage, vmlinux, System.map,
  Module.symvers, `modules.*`, kernel.release and debug-stripped `.ko` files, in in-tree layout. Your
  `.config` is never overwritten.
- **Progress and cost.** You get one progress line every 10 s, error context on failure, and after each
  run both a cost estimate and the actual change in Modal billing.

## Install

```sh
uv tool install fatk        # or: pipx install fatk / pip install fatk
fatk --init                 # interactive: Modal login/profile, Volume, optional LLVM; then sets it all up
cd ~/src/linux && fatk      # needs a .config
vng -r .                    # boot it (virtme-ng)
```

`uvx fatk ...` also works without installing anything. You need a Modal account; new accounts get free
monthly credit. `fatk --init` runs `modal setup` for you if you aren't logged in. Run `fatk --init` again
any time: steps that are already done are skipped.

## Kernel tree requirements

Nothing about the kernel is set up on Modal ahead of time. Each tree needs:

1. A git checkout with a `.config` at the top.
2. A branch that tracks a remote branch (`git branch -u origin/<branch>`). Without one, fatk tries
   `<remote>/HEAD`, then `master`/`main`.
3. A remote that can be fetched over **https without credentials**: a public fork, git.kernel.org, etc.
   `git@`/`ssh://` URLs are converted to https automatically.

`fatk --check` verifies all of this for the tree you're in.

## Commands

| | |
|---|---|
| `fatk` | `make -j<nproc>` (default target) |
| `fatk make <args>` | exactly your make args, e.g. `fatk make -j64 W=1 kernel/bpf/` (`O=` is fatk's) |
| `fatk make -C <subdir> <args>` | build a subdirectory (e.g. BPF selftests) against the tree's kernel build; its outputs come back |
| `fatk -v ...` | stream full make output |
| `fatk --no-vmlinux` | skip vmlinux this time (normally it comes as a zstd delta) |
| `fatk --fast` | full/cold rebuild as fast as possible: 64 dedicated cores, stops 1 min after |
| `fatk --get-vmlinux` | fetch the last build's vmlinux (gdb, crash, bpftool, selftests) |
| `fatk -p` / `fatk --profile` | cost profile per phase + what-if core requests / show the last one |
| `fatk --release` | stop the idle warm container now |
| `fatk -n` | dry run: show what would be sent |
| `fatk --init [--yes]` | (re)configure and (re)create everything; idempotent |
| `fatk --check` | check the current kernel tree's setup |
| `fatk --cost` | actual Modal cost: per app today / this hour, month to date |
| `fatk --versions` | gcc, clang, binutils, glibc, libstdc++, pahole, ... on the build machine |
| `fatk --targets` | backends the build machine's clang supports |
| `fatk --update-clang` | fast-forward the LLVM checkout from upstream, rebuild, install |
| `fatk --shell` | interactive shell on a build-machine container; only `/vol` persists |

## Cost model

Claims in this section carry a label:
**[measured]** seen on a real run; **[derived]** computed from a measured profile and Modal's published
rates; **[docs]** stated in Modal's documentation; **[guess]** not measured yet.

The measurements come from one tree: bpf-next, x86-64, a large debug config with KASAN and BTF
(vmlinux 624 MiB, bzImage 41 MiB), gcc 16, December 2026. Smaller configs build faster and cost less.

- **Billing.** CPU is $0.0473 per physical-core-hour and memory $0.008 per GiB-hour. Modal bills
  `max(request, actual use)`, and a container can burst above its request up to its limit when the host
  has room **[docs]**.
- **Idle.** With the default request (4 cores, 4 GiB), a warm idle container costs **$0.22/h**
  **[derived]**. A container stays warm for 30 minutes after a build, so a recompile after reading a
  patch is still incremental. `fatk --release` stops it early.
- **Where a build's time goes.** In one cold build with a 16-core request **[measured]**:
  - the parallel compile ran at about 63 busy threads (it used the burst);
  - linking, BTF and kallsyms ran on about 1 thread;
  - peak memory was 4.2 GiB.

  More cores only speed up the compile phase.
- **`fatk --fast`.** Requests 64 dedicated cores (~$3.1/h while it runs **[derived]**) in its own
  container pool, which stops a minute after the build.
- **Downloads.** Every plan includes 1 TiB of egress per billing cycle, and reads from Modal Volumes don't
  count as egress **[docs]**. So your connection, not cost, is the limit.
  - **vmlinux** is sent as a zstd `--patch-from` delta against the vmlinux fatk put in your tree last
    time, or as a `-19 --long` full copy: 624 → 182 MiB **[measured]** on the config above. Delta sizes
    after small changes are expected to be much smaller **[guess]**.

### Per-build cost

| Build | Cost | Basis |
|---|---|---|
| cold build (fresh container, ccache), default request | ~$0.08–0.10 | **[derived]** from a measured profile; billed $0.148 at a 16-core request **[measured]** |
| `fatk --fast` cold build, plus its 1-minute tail | ~$0.30–0.35 | **[derived]**, assuming the same timeline; it is likely shorter |
| warm rebuild after a small change | ~$0.02–0.03 | **[guess]**: mostly serial link at the 4-core floor, plus vmlinux delta compression |
| warm idle | $0.22/h (default), $0.11/h with a 2-core / 2 GiB request | **[derived]** |
| downloads | $0 within 1 TiB per month | **[docs]** |

### What $30 a month buys

The $30 is the monthly credit on Modal's Starter plan (reported by users; check your plan on
modal.com/pricing). Figures assume a 30-day month and the defaults above **[derived]**, except where a
row relies on the **[guess]** warm-rebuild cost.

| Usage pattern | Per build or day | Builds per month | Per day |
|---|---|---|---|
| **1a.** only cold builds, `fatk --release` after each | ~$0.095 / build | ~315 | ~10 |
| **1b.** only cold builds, container idles out its 30 min each time | ~$0.205 / build | ~145 | ~5 |
| **1c.** only `--fast` cold builds | ~$0.33 / build | ~90 | ~3 |
| **2a.** daily session: 1 cold + 10 warm rebuilds + 3 h of warm idle, then `--release` | ~$1.00 / day | ~330 | ~11 |
| **2b.** same as 2a with a 2-core / 2 GiB request | ~$0.67 / day | ~490 | ~16 |

Rows 2a and 2b depend on the **[guess]** warm-rebuild cost. In both, warm idle is the largest item
(about two thirds of 2a), so a lower request and `fatk --release` stretch the budget most. `fatk --cost`
shows what was actually billed, and `fatk -p` shows where it went.

Tips:
- `W=1` on a config with `CONFIG_WERROR=y` turns upstream warnings into errors. Limit `W=1` to the
  directories you touch, or add `KCFLAGS=-Wno-error`.
- `-jN` larger than the CPUs the container sees only oversubscribes.

## Configuration

`~/.config/fatk/config.toml` is written by `fatk --init` and can be edited by hand:

```toml
[modal]
profile = "myprofile"   # Modal profile (workspace)
app = "fatk"
volume = "fatk"         # holds ccache, kernel objects, LLVM checkout + install

[build]
cpu = 4                 # cores requested (billed floor)
cpu_max = 64            # burst limit
mem_mib = 4096
mem_max_mib = 131072
warm_seconds = 1800
download_vmlinux = true

[llvm]
enabled = true
repo = "https://github.com/<you>/llvm-project.git"
branch = "main"
upstream = "https://github.com/llvm/llvm-project.git"   # "" = pull from repo itself
upstream_branch = "main"
targets = "X86;BPF;AArch64;RISCV"
projects = "clang"

[image]
extra_packages = ""     # extra Arch packages baked into the build image
```

Environment overrides: `FATK_CONFIG`, `FATK_PROFILE`, `FATK_CPU`, `FATK_CPU_MAX`, `FATK_MEM`,
`FATK_MEM_MAX`.

## Limitations

- Boot images are collected for x86 (`bzImage`), riscv and arm64 (`Image`, `Image.gz`). Pass `ARCH=`
  and `CROSS_COMPILE=` yourself. The image has no cross gcc: add e.g. `riscv64-linux-gnu-gcc` to
  `[image] extra_packages`, or use `LLVM=1`.
- `fatk make -C <subdir>` (e.g. `tools/testing/selftests/bpf`) builds against the kernel built in the
  same container. Use the same mode (`--fast` or not) for the kernel and the subdirectory build.
- The build image is Arch Linux (current gcc, binutils, pahole). Its toolchain differs from your local
  one, so local and remote objects aren't interchangeable.
- After the warm window the container's disk is gone. The next build is a full rebuild with ccache hits.
- Downloads are limited by your connection; bzImage alone is tens of MB on large configs.
- Your source code goes to your own Modal account; nothing is shared beyond that.

## License

Apache-2.0
