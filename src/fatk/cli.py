"""fatk command-line entry point: parses the top-level switch and dispatches to the command modules.
See usage.py (or `fatk --help`) for the user-facing description."""
import os
import sys

from . import __version__
from . import context as ctx
from .billing import cost_cmd
from .build import build_cmd
from .commands import (forget_cmd, get_build_cmd, get_vmlinux_cmd, init_cmd, log_cmd, mcp_cmd, shell_cmd,
                       tool_cmd)
from .context import setup
from .gitops import KERNEL_TREE_HELP, check_tree, git
from .profiles import profile_cmd
from .remote_ops import release_cmd
from .usage import HELP


def main():
    argv = sys.argv[1:]
    if argv != ["--mcp"]:  # the MCP server's stdout is the protocol: never decorate it
        from . import color
        color.install()
    if "--debug" in argv:
        ctx.DEBUG = True
        argv = [a for a in argv if a != "--debug"]
        os.environ["FATK_DEBUG"] = "1"
    if argv[:1] in (["-h"], ["--help"]):
        print(HELP.strip())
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
