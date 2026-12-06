"""Shared state and plumbing for the fatk client: configuration, the per-account cache paths, the Modal
profile, and small helpers every command needs (die, debug, the modal CLI)."""
import json
import os
import re
import subprocess
import sys

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    tomllib = None

REMOTE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "remote.py")
CONFIG_PATH = os.path.expanduser(os.environ.get("FATK_CONFIG", "~/.config/fatk/config.toml"))
PROGRESS_Q = "fatk-progress"
CPU_RATE, MEM_RATE, EGRESS_RATE = 0.0473, 0.008, 0.04  # $/core-h, $/GiB-h, $/GiB (modal billing rates)
LLVM_UPSTREAM = "https://github.com/llvm/llvm-project.git"

DEFAULTS = {
    "modal": {"profile": "", "app": "fatk", "volume": "fatk"},
    "build": {"cpu": 4, "cpu_max": 64, "mem_mib": 4096, "mem_max_mib": 131072, "warm_seconds": 600,
              "download_vmlinux": True, "snapshot": True, "linker": "lld"},
    "llvm": {"enabled": False, "repo": LLVM_UPSTREAM, "branch": "main", "upstream": "",
             "upstream_branch": "main", "targets": "X86;BPF;AArch64;RISCV", "projects": "clang"},
    "image": {"extra_packages": "", "overlay": ""},
    "mcp": {"enabled": False, "allow_fast": False},
    "budget": {"monthly_usd": 0.0, "warn_fraction": 0.8},
}


# Runtime state, filled in by setup(): the merged config and this account's cache paths.
CFG = None
CACHE = KNOWN = STAMP = None
DEBUG = os.environ.get("FATK_DEBUG", "") not in ("", "0")


def die(msg, rc=2):
    print(f"fatk: {msg}", file=sys.stderr)
    sys.exit(rc)


def load_config(required=True):
    cfg = json.loads(json.dumps(DEFAULTS))
    if os.path.exists(CONFIG_PATH):
        if tomllib is None:
            die("reading the config needs Python >= 3.11")
        with open(CONFIG_PATH, "rb") as f:
            for sect, vals in tomllib.load(f).items():
                cfg.setdefault(sect, {}).update(vals)
    elif required:
        die(f"no config at {CONFIG_PATH}: run `fatk --init` first")
    return cfg


def save_config(cfg):
    def val(v):
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return str(v)
        return json.dumps(str(v))  # JSON string escaping is valid TOML basic-string escaping
    lines = ["# fatk config: written by `fatk --init`, safe to edit by hand.", ""]
    for sect, vals in cfg.items():
        lines.append(f"[{sect}]")
        lines += [f"{k} = {val(v)}" for k, v in vals.items()]
        lines.append("")
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        f.write("\n".join(lines))


def setup(required=True):
    """Load config, pin the Modal profile, set up the per-account cache dir."""
    global CFG, CACHE, KNOWN, STAMP
    CFG = load_config(required)
    prof = os.environ.get("FATK_PROFILE", CFG["modal"]["profile"])
    if prof:
        os.environ["MODAL_PROFILE"] = prof
        CFG["modal"]["profile"] = prof
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{prof or 'default'}-{CFG['modal']['volume']}")
    CACHE = os.path.join(os.path.expanduser("~/.cache/fatk"), key)
    KNOWN, STAMP = os.path.join(CACHE, "known"), os.path.join(CACHE, "deployed")
    os.makedirs(CACHE, exist_ok=True)


def debug(msg):
    if DEBUG:
        print(f"[fatk debug] {msg}", file=sys.stderr, flush=True)


def modal_cli(*args, **kw):
    """The modal CLI from the same environment as fatk (works under `uv tool install fatk`)."""
    debug(f"$ modal {' '.join(args)}")
    r = subprocess.run([sys.executable, "-m", "modal", *args], **kw)
    if DEBUG and kw.get("capture_output"):
        for stream in (r.stdout, r.stderr):
            text = stream.decode(errors="replace") if isinstance(stream, bytes) else (stream or "")
            for line in text.strip().splitlines()[:40]:
                debug(f"  {line}")
    debug(f"  -> exit {r.returncode}")
    return r


def app_name():
    return CFG["modal"]["app"]


def sizing():
    b = CFG["build"]
    cpu = (float(os.environ.get("FATK_CPU", b["cpu"])), float(os.environ.get("FATK_CPU_MAX", b["cpu_max"])))
    mem = (int(os.environ.get("FATK_MEM", b["mem_mib"])), int(os.environ.get("FATK_MEM_MAX", b["mem_max_mib"])))
    return cpu, mem

