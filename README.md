# fatk

Offload Linux kernel compilation to [Modal](https://modal.com). You edit locally and type `fatk`. The
build runs on a big remote container with a persistent ccache, and the artifacts land back in your tree,
ready for `vng -r .`.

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
  has, so it is usually a few KB. The first build of a tree fetches that base on Modal from your branch's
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
| `fatk make <args>` | exactly your make args, e.g. `fatk make -j64 W=1 kernel/bpf/` (`-C`/`O=` are fatk's) |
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

Containers request a small floor and may burst to a limit; the default is 4..64 cores and 4..128 GiB.
Modal bills `max(request, actual use)`, so serial phases (linking, BTF) and idle time cost only the
floor, about $0.22/h. The burst above the floor is best-effort: on a busy host the parallel compile can
be slower. A container stays warm for 30 minutes after a build (at most ~$0.11 idle) so that a recompile
after reading a patch is still incremental. `fatk --release` stops it early. `fatk --fast` instead requests 64 dedicated cores
(~$3.5/h while running) in its own container pool that stops a minute after the build.

Downloads: Modal includes 1 TiB of egress per billing cycle on every plan, so the limit is your
connection, not cost. vmlinux (hundreds of MB raw) is sent as a zstd `--patch-from` delta against the
vmlinux fatk put in your tree last time, or as a `-19 --long` full copy (about 1/3.4 of raw), decoded
while it downloads and checksum-verified before it replaces the old one.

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

- Artifacts are collected for x86 (`arch/x86/boot/bzImage`). Other architectures build, but their
  boot image isn't brought back yet.
- The build image is Arch Linux (current gcc, binutils, pahole). Its toolchain differs from your local
  one, so local and remote objects aren't interchangeable.
- After the warm window the container's disk is gone. The next build is a full rebuild with ccache hits.
- Downloads are limited by your connection; bzImage alone is tens of MB on large configs.
- Your source code goes to your own Modal account; nothing is shared beyond that.

## License

Apache-2.0
