# fatk

[![PyPI](https://img.shields.io/pypi/v/fatk)](https://pypi.org/project/fatk/)
[![CI](https://github.com/varun-r-mallya/fatk/actions/workflows/ci.yml/badge.svg)](https://github.com/varun-r-mallya/fatk/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

## Install

```sh
uv tool install fatk      # or: pipx install fatk  /  pip install fatk
fatk --init               # one-time setup: Modal login and profile, Volume, optional LLVM
cd ~/src/linux && fatk    # build the tree you're in (needs a .config)
vng -r .                  # boot the result
```

`uvx fatk` runs it without installing. You need a [Modal](https://modal.com) account; `fatk --init`
runs `modal setup` if you aren't logged in.

---

**fatk** offloads Linux kernel builds to [Modal](https://modal.com). You keep editing in your local tree.
`fatk` sends your changes to a remote build container with a persistent compiler cache, runs `make`
there, and puts the resulting artifacts back into your tree, ready for `vng -r .`.

It can also maintain an LLVM/clang build on the same infrastructure (your fork or upstream) for
`LLVM=1` builds.

## Features

- **Uploads only your changes.** HEAD plus uncommitted, staged and untracked files travel as a small git
  bundle. You never need to commit before building.
- **Incremental remote builds.** A warm container keeps the checkout and object files between builds.
  A cold container rebuilds from a shared ccache on a persistent Volume.
- **Unmodified `make`.** `fatk make <args>` passes your arguments through as-is, including `ARCH=`,
  `CROSS_COMPILE=`, `LLVM=1`, `W=1`, targets and `-C <subdir>` (e.g. BPF selftests).
- **Efficient downloads.** Only artifacts that changed come back. vmlinux is sent as a zstd delta against
  your previous copy, decoded while streaming and checksum-verified.
- **Cost visibility.** Every build reports an estimate and the cost Modal actually billed. `fatk -p`
  breaks a build down by phase and simulates other container sizes.
- **Builds you can identify.** `/proc/version` in the guest names the commit and build time.

## Requirements

- Linux with `git` (2.31 or newer), `tar` and `zstd`; Python 3.11 or newer.
- A [Modal](https://modal.com) account.
- A kernel tree that is a git checkout with a `.config`, on a branch that tracks a remote fetchable over
  https without credentials. `fatk --check` verifies this.

`fatk --init` is idempotent: rerun it at any time to repair or reconfigure the remote side.

## Usage

A typical session:

```sh
cd ~/src/linux
fatk --check              # verify the tree's setup (once per tree)
fatk                      # first build of the session: cold container, served from ccache
vng -r .
b4 shazam <message-id>    # apply a series, edit, read; within 10 min stays warm, later restores the snapshot
fatk                      # incremental rebuild
vng -r .
fatk --release            # stop the idle container at the end of the session
```

## Commands

| Command | Description |
|---|---|
| `fatk` | `make -j<nproc>` (default target) |
| `fatk make <args>` | your make arguments, unchanged (`O=` is reserved) |
| `fatk make -C <subdir> <args>` | build a subdirectory, e.g. `tools/testing/selftests/bpf`, against the tree's kernel build |
| `fatk --fast ...` | 64 dedicated cores for cold or full rebuilds; the container stops one minute after |
| `fatk -v ...` | stream the full make output |
| `fatk -p ...` | print a cost and time profile after the build |
| `fatk --no-vmlinux` | skip the vmlinux download for this build |
| `fatk -n` | dry run: show what would be sent |
| `fatk --clean ...` | build from an empty build directory (no warm state, no snapshot); ccache still used |
| `fatk --no-ccache ...` | compile every file for real; fresh results replace the ccache entries |
| `fatk --forget` | drop this tree's remote state (snapshot, stored vmlinux, artifact records) |
| `fatk --get-vmlinux` | download the last build's vmlinux |
| `fatk --get-build [DIR]` | download the last successful build's whole build directory (all `.o`, unstripped `.ko`, generated headers) |
| `fatk --profile [N]` | show a saved profile |
| `fatk --cost` | billed cost per app (today, this hour) and month to date |
| `fatk --release` | stop the idle build container |
| `fatk --check` | check the current tree's setup |
| `fatk --init [--yes]` | configure and (re)create the remote side |
| `fatk --versions` | toolchain versions on the build image |
| `fatk --targets` | LLVM backends available on the build image |
| `fatk --update-clang` | fast-forward the LLVM checkout from upstream and rebuild it |
| `fatk --shell` | interactive shell on a build container (only `/vol` persists) |
| `fatk --mcp` | MCP server for agents (stdio); off unless enabled, see below |

## Use from agents (MCP)

`fatk` includes an optional [MCP](https://modelcontextprotocol.io) server, so coding agents can build
and test kernels. It is off by default: install the extra and enable it explicitly.

```sh
uv tool install 'fatk[mcp]'
```

```toml
# ~/.config/fatk/config.toml
[mcp]
enabled = true
allow_fast = false        # true lets agents request 64-core --fast builds
```

Then register the stdio server with your agent, for example `claude mcp add fatk -- fatk --mcp`.

The server exposes these tools:
- `build`: make arguments, `dry_run`, `profile`, `vmlinux`, `fast`
- `check`
- `get_vmlinux`
- `cost`
- `last_profile`
- `versions`
- `release`

Each call runs the CLI and returns its output. Interactive commands (`--shell`, `--init`,
`--update-clang`) are not exposed. Builds cost money; the tool descriptions say so, and `fast` builds
are refused unless `allow_fast` is set.

## How it works

1. **Snapshot.** `fatk` writes your working tree, minus ignored files, as a synthetic commit on top of
   HEAD, using a temporary index. Your real index and HEAD are untouched.
2. **Transfer.** It bundles that commit against a base commit the remote already has. The first build of
   a tree fetches its base on Modal from the branch's upstream remote.
3. **Checkout.** The remote updates its checkout with a one-way `read-tree`, so only files whose content
   changed are rewritten. It then verifies the checkout against the snapshot and repairs any drift.
4. **Build.** It runs `make O=<build dir>` with ccache on a Modal Volume, linking with `ld.lld` unless you
   pass `LD=` or `LLVM=`, or set `[build] linker = "bfd"`. A linker switch changes kernel config symbols,
   so the first build after one recompiles everything. `.config` is sent on every
   build, and `olddefconfig` runs only when it changed.
5. **Snapshot of the build state.** After a build, the checkout and object files are archived to the Volume,
   in the background for normal builds and before returning for `--fast` builds. A cold container
   restores the archive and continues incrementally. Disable it with `[build] snapshot = false`.
6. **Return.** Artifacts are hashed. Only those that differ from what your tree has are downloaded, in
   in-tree layout. A failed build transfers nothing.

## Cost

Claims in this section are labeled:
**[measured]** observed on a real run; **[derived]** computed from a measured profile and Modal's
published rates; **[docs]** from Modal's documentation; **[guess]** not yet measured.

Reference workload: bpf-next, x86-64, a large debug configuration with KASAN and BTF (vmlinux 624 MiB,
bzImage 41 MiB), gcc 16. Smaller configurations cost less.

### Billing model

- CPU costs $0.0473 per physical-core-hour and memory $0.008 per GiB-hour. Modal bills
  `max(request, actual use)`, and containers may burst above the request up to a limit when the host has
  capacity **[docs]**.
- `fatk` requests a small floor (4 cores, 4 GiB) with a high limit (64 cores, 128 GiB). Serial phases
  and idle time cost only the floor, **$0.22/h** **[derived]**. Burst capacity is best-effort.
- In a cold build **[measured]**:
  - the parallel compile ran at about 63 busy threads;
  - link, BTF and kallsyms ran on about one thread;
  - peak memory was 4.2 GiB.
- Every plan includes 1 TiB of egress per billing cycle, and Volume reads don't count as egress
  **[docs]**. Downloads are limited by your connection, not by cost.
- A full vmlinux compresses from 624 MiB to 182 MiB with `zstd -19 --long` **[measured]**. A delta
  after a small change should be much smaller **[guess]**.

### Per-build cost

| Build | Cost | Basis |
|---|---|---|
| Cold build, default request | $0.08–0.10 | **[derived]**; $0.148 billed at a 16-core request **[measured]** |
| `--fast` cold build, including its one-minute tail | $0.30–0.35 | **[derived]**, same timeline assumed |
| Warm rebuild after a small change | $0.02–0.03 | **[guess]** |
| Idle warm container | $0.22/h (4 cores, 4 GiB); $0.11/h (2 cores, 2 GiB) | **[derived]** |
| Downloads | $0 within 1 TiB per month | **[docs]** |

### Monthly budget

The figures below assume Modal's Starter plan, which includes $30 of compute per month, 1 TiB of egress
and 1 TiB of Volume storage **[docs]**, and a 30-day month.

| Usage pattern | Unit cost | Builds/month | Builds/day |
|---|---|---|---|
| Cold builds only, `--release` after each | $0.095 per build | ~315 | ~10 |
| Cold builds only, 10 min idle after each | $0.13 per build | ~225 | ~7 |
| `--fast` cold builds only | $0.33 per build | ~90 | ~3 |
| Daily session: 1 cold + 10 warm + 3 h idle | $1.00 per day | ~330 | ~11 |
| Same, with a 2-core / 2 GiB request | $0.67 per day | ~490 | ~16 |

The last two rows depend on the warm-rebuild **[guess]**. Idle time is the largest component, about
two thirds of the daily session. A lower request and `fatk --release` stretch the budget most.

### Spending limits

Usage beyond the Starter credit is charged to your card; it does not stop by itself **[docs]**.

- **Hard caps, enforced by Modal.** Set a **Workspace budget** (cap on all usage) or a **spend limit**
  (cap on out-of-pocket charges after credits) on Modal's Usage & Billing page. When the spend limit is
  reached, Modal stops workloads that would cost money **[docs]**.
- **fatk's own guard.** With `[budget] monthly_usd`, paid fatk commands refuse to start once the
  workspace's metered usage this month reaches that amount, and warn from 80%. Pass `--over-budget` to
  override for one run. MCP clients can't override it. `fatk --cost` shows the current usage against the
  budget.

## Configuration

`fatk --init` writes `~/.config/fatk/config.toml`; you can also edit it by hand:

```toml
[modal]
profile = "myprofile"     # Modal profile (workspace)
app = "fatk"
volume = "fatk"           # ccache, kernel objects, LLVM checkout and install

[build]
cpu = 4                   # cores requested (billed floor)
cpu_max = 64              # burst limit
mem_mib = 4096
mem_max_mib = 131072
warm_seconds = 600        # how long a container stays warm after a build
download_vmlinux = true
snapshot = true           # archive build state to the Volume so cold builds stay incremental
linker = "lld"            # kernel builds link with ld.lld; "bfd" keeps GNU ld

[llvm]
enabled = true
repo = "https://github.com/<you>/llvm-project.git"
branch = "main"
upstream = "https://github.com/llvm/llvm-project.git"   # empty: pull from repo itself
upstream_branch = "main"
targets = "X86;BPF;AArch64;RISCV"
projects = "clang"

[budget]
monthly_usd = 30.0        # 0 = off; paid commands stop once this month's metered usage reaches it

[image]
extra_packages = ""       # extra Arch Linux packages, e.g. "riscv64-linux-gnu-gcc"
overlay = ""              # local files/globs copied to the same paths on the build container
```

Environment overrides: `FATK_CONFIG`, `FATK_PROFILE`, `FATK_CPU`, `FATK_CPU_MAX`, `FATK_MEM`,
`FATK_MEM_MAX`.

## Cross-architecture builds

Pass `ARCH=` and `CROSS_COMPILE=` as you would locally. The build image has no cross gcc by default: add
it to `[image] extra_packages` (for example `riscv64-linux-gnu-gcc`), or build with `LLVM=1`. If the
compiler is missing, `fatk` stops before building and says which package to add.

For files that no package provides, such as cross libraries you installed by hand into a sysroot, list
them in `[image] overlay` (space-separated paths or globs). `fatk` uploads them to the Volume when they
change, and unpacks them at the same absolute paths in the build container before each build, so
`--sysroot=` flags in your scripts keep working. Boot images are
collected for x86 (`bzImage`), riscv and arm64 (`Image`, `Image.gz`).

## Limitations

- The build image is Arch Linux (current gcc, binutils, pahole). Remote and local object files are not
  interchangeable.
- When the warm window ends, the container's disk is discarded. The next build restores the latest
  snapshot of the tree's build state, or, if there is none, rebuilds from ccache. Snapshots take several
  GB of Volume space per tree for large debug configurations.
- `fatk make -C <subdir>` relies on the tree's kernel build, either in the same container or restored
  from its snapshot.
- `uname -r` has no git suffix, because the remote checkout has no `.git`. `/proc/version` carries the
  commit instead.
- Your source code is uploaded to your own Modal workspace.

## Claude Code skill

The repository ships a [Claude Code](https://claude.com/claude-code) skill,
`.claude/skills/fatk-setup`. It guides an agent through installation, tree checks, troubleshooting and
cost tuning. It loads automatically when Claude Code runs inside this repository. To use it elsewhere,
copy the directory into `~/.claude/skills/`.

## Development

```sh
git clone https://github.com/varun-r-mallya/fatk && cd fatk
uv tool install --editable .
uvx ruff check src
```

Code layout (`src/fatk/`):

| Module | Role |
|---|---|
| `cli.py` | entry point; dispatches the top-level switch |
| `usage.py` | `--help` text |
| `context.py` | config, per-account cache paths, `die`/`debug`, the `modal` CLI wrapper |
| `build.py` | the build command: snapshot, send, build remotely, bring artifacts back |
| `gitops.py` | working-tree snapshot commit, bundle, known bases, tree checks |
| `remote_ops.py` | deploy, remote calls with streamed progress, container stop |
| `artifacts.py` | artifact manifest, streamed downloads (tarball, vmlinux delta), overlay upload |
| `billing.py` | cost estimates, billed cost, budget guard, `--cost` |
| `profiles.py` | saved profiles, `--profile` report, ETA |
| `commands.py` | `--init`, `--shell`, `--get-build`, `--log`, `--forget`, `--get-vmlinux`, `--mcp` |
| `mcp_server.py` | optional MCP server |
| `color.py` | terminal colours |
| `remote.py` | the Modal app (runs on the build machine) |

Releases are published to PyPI by GitHub Actions with trusted publishing. Bump `__version__` in
`src/fatk/__init__.py`, then push a matching `vX.Y.Z` tag.

## License

Apache-2.0
