"""Help text shown by `fatk --help`."""

HELP = """fatk: compile the Linux kernel tree you're in on Modal; the artifacts come back into the tree.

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
