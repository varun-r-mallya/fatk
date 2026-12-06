"""Terminal colours for fatk's output.

fatk prints plain lines; when stdout/stderr is a terminal, this wraps the streams and colours each line by
what it is (error, warning, success, progress, cost, profile). Piped or captured output (scripts, the MCP
server) stays plain. NO_COLOR disables it; FATK_COLOR=always|never overrides the terminal check.
"""
import os
import re
import sys

RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN = (f"\033[{n}m" for n in (31, 32, 33, 34, 35, 36))

TAG = re.compile(r"^(\[(?:fatk|llvm|init|shell|profile|fatk debug)\])")
PROGRESS = re.compile(r"^(\[\s*\d+s\])(\s+\d+ built \|)(.*?)(\s+\[[^\]]*\])?$")


def enabled(stream):
    force = os.environ.get("FATK_COLOR", "").lower()
    if force in ("always", "1", "yes"):
        return True
    if force in ("never", "0", "no") or "NO_COLOR" in os.environ:
        return False
    return hasattr(stream, "isatty") and stream.isatty() and os.environ.get("TERM") != "dumb"


class Colorizer:
    """Line-oriented stream wrapper. Keeps state for multi-line blocks (the remote error summary)."""

    def __init__(self, stream):
        self.stream, self.buf, self.section = stream, "", None

    def colour(self, line):
        s = line
        if s.startswith("---- errors ----"):
            self.section = "errors"
            return f"{BOLD}{RED}{s}{RESET}"
        if s.startswith("---- tail ----") or s.startswith("---- output tail ----"):
            self.section = "tail"
            return f"{BOLD}{s}{RESET}"
        m = PROGRESS.match(s)
        if m:
            self.section = None
            t, n, last, eta = m.groups()
            return f"{CYAN}{t}{RESET}{DIM}{n}{last}{RESET}" + (f"{CYAN}{eta}{RESET}" if eta else "")
        if TAG.match(s) or s.startswith("fatk:"):
            self.section = None
        elif self.section == "errors":
            return f"{RED}{s}{RESET}"
        elif self.section == "tail":
            return f"{DIM}{s}{RESET}"

        low = s.lower()
        if s.startswith("fatk:") or " error" in low[:40] or "failed" in low or "refused" in low or "could not" in low:
            col = RED
        elif "warning" in low or "note:" in low or "waiting" in low or "fall back" in low or "no capacity" in low:
            col = YELLOW
        elif any(k in low for k in ("done in", "make ok", "checksum ok", "all fatk containers stopped", "ready",
                                    "restored the last build", "snapshot saved", "matches your last build")):
            col = GREEN
        elif "cost" in low and s.startswith("[fatk]"):
            col = MAGENTA
        elif s.startswith("[profile]") or s.startswith("  phase ") or re.match(r"^\s{2}\S.*\$\s*\d", s):
            col = BLUE
        elif s.startswith("[fatk debug]"):
            return f"{DIM}{s}{RESET}"
        else:
            col = ""
        m = TAG.match(s)
        if m:
            tag, rest = m.group(1), s[len(m.group(1)):]
            return f"{BOLD}{col or CYAN}{tag}{RESET}{col}{rest}{RESET if col else ''}"
        return f"{col}{s}{RESET}" if col else s

    def write(self, text):
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self.stream.write(self.colour(line) + "\n")
        return len(text)

    def flush(self):
        if self.buf:
            self.stream.write(self.colour(self.buf))
            self.buf = ""
        self.stream.flush()

    def __getattr__(self, name):  # isatty, fileno, encoding, ...
        return getattr(self.stream, name)


def install():
    if enabled(sys.stdout):
        sys.stdout = Colorizer(sys.stdout)
    if enabled(sys.stderr):
        sys.stderr = Colorizer(sys.stderr)
