"""MCP server exposing fatk to agents (stdio). Off by default.

Enable with `[mcp] enabled = true` in ~/.config/fatk/config.toml and install the extra
(`uv tool install 'fatk[mcp]'`), then register `fatk --mcp` as a stdio MCP server in your agent.

Each tool runs the fatk CLI in a subprocess and returns its output: stdout belongs to the MCP protocol,
so the CLI's own output must not reach it. Interactive commands (--shell, --update-clang, --init) are not
exposed. `fast=True` builds need `[mcp] allow_fast = true`, because they request 64 dedicated cores.
"""
import os
import re
import subprocess
import sys

from mcp.server.mcpserver import MCPServer

from . import __version__

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
BUILD_TIMEOUT_S = 3 * 3600


def _run(args, cwd=None, timeout=600, head=20, tail=200):
    """Run `fatk <args>`; return exit code and output (ANSI stripped, middle elided if long)."""
    try:
        r = subprocess.run([sys.executable, "-m", "fatk", *args], cwd=cwd, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout, errors="replace")
        out, rc = ANSI.sub("", r.stdout + r.stderr), r.returncode
    except subprocess.TimeoutExpired as e:
        out = ANSI.sub("", (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes)
                       else (e.stdout or ""))
        out += f"\n[fatk-mcp] timed out after {timeout}s"
        rc = 124
    lines = out.splitlines()
    if len(lines) > head + tail:
        lines = lines[:head] + [f"... ({len(lines) - head - tail} lines elided) ..."] + lines[-tail:]
    return f"exit code {rc}\n" + "\n".join(lines)


def _tree(path):
    p = os.path.realpath(os.path.expanduser(path))
    if not os.path.isdir(p):
        raise ValueError(f"not a directory: {path}")
    return p


def make_server(allow_fast=False):
    server = MCPServer(
        name="fatk", version=__version__,
        instructions=(
            "fatk builds Linux kernel trees on Modal (remote containers billed per second) and copies the "
            "artifacts back into the local tree. Every build costs money: prefer warm incremental rebuilds, "
            "use dry_run to inspect, and call release when done. A failed build transfers nothing. "
            "`tree` is the absolute path of a local kernel git checkout with a .config."),
    )

    @server.tool(description="Check that a kernel tree is set up for fatk (.config, upstream remote "
                             "fetchable over https). Free; starts nothing remote.")
    def check(tree: str) -> str:
        return _run(["--check"], cwd=_tree(tree), timeout=120)

    @server.tool(description=(
        "Build a kernel tree remotely and copy the artifacts back into it (bzImage/Image, vmlinux, "
        "System.map, modules). make_args are passed to make unchanged, e.g. ['-j64', 'W=1', 'kernel/bpf/'] "
        "or ['-C', 'tools/testing/selftests/bpf', 'test_progs']; empty means make -j<nproc>. COSTS MONEY "
        "(typically $0.02-0.10 per build). dry_run=true shows what would be sent and starts nothing. "
        "Can take several minutes."))
    def build(tree: str, make_args: list[str] | None = None, fast: bool = False, vmlinux: bool = True,
              profile: bool = False, dry_run: bool = False, clean: bool = False) -> str:
        if fast and not allow_fast:
            return "refused: fast builds need [mcp] allow_fast = true in ~/.config/fatk/config.toml"
        args = (["--fast"] if fast else []) + (["-p"] if profile else []) + ([] if vmlinux else ["--no-vmlinux"])
        args += ["--clean"] if clean else []
        args += ["-n"] if dry_run else []
        if make_args:
            args += ["make", *make_args]
        return _run(args, cwd=_tree(tree), timeout=BUILD_TIMEOUT_S)

    @server.tool(description="Download the last build's vmlinux into the tree (for gdb, bpftool, "
                             "selftests). No compute cost.")
    def get_vmlinux(tree: str) -> str:
        return _run(["--get-vmlinux"], cwd=_tree(tree), timeout=1800)

    @server.tool(description="Cost Modal actually billed: per app today and this hour, and month to date. Free.")
    def cost() -> str:
        return _run(["--cost"], timeout=120)

    @server.tool(description="Cost/time profile of the Nth most recent build (1 = last): per phase, idle "
                             "floor, what-if container sizes. Free.")
    def last_profile(n: int = 1) -> str:
        return _run(["--profile", str(max(1, n))], timeout=60)

    @server.tool(description="Toolchain versions on the build image (gcc, clang, binutils, glibc, pahole, "
                             "...). Starts a tiny container (fractions of a cent).")
    def versions() -> str:
        return _run(["--versions"], timeout=300)

    @server.tool(description="Stop the idle warm build container to stop paying for it. Also stops any "
                             "build or shell running in the fatk app: don't call during a build.")
    def release() -> str:
        return _run(["--release"], timeout=120)

    return server


def main(allow_fast=False):
    make_server(allow_fast).run("stdio")
