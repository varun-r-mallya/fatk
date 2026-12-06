"""Everything that reads the local kernel tree with git: the working-tree snapshot commit, the bundle sent
to the build machine, the base commits it already has, and the tree-setup checks."""
import hashlib
import os
import re
import subprocess
import tempfile

from . import context as ctx
from .context import die


def git(*a, cwd, env=None, check=True):
    r = subprocess.run(["git", *a], cwd=cwd, env=env, capture_output=True, text=True)
    if check and r.returncode:
        die(f"git {' '.join(a)}: {r.stderr.strip()}")
    return r.stdout.strip()


def https_url(url):
    m = re.match(r"git@([^:]+):(.+)$", url) or re.match(r"ssh://git@([^/]+)/(.+)$", url)
    return f"https://{m.group(1)}/{m.group(2)}" if m else url


def load_known():
    try:
        return [l for l in open(ctx.KNOWN).read().split() if l]
    except FileNotFoundError:
        return []


def save_known(shas):
    os.makedirs(ctx.CACHE, exist_ok=True)
    seen, out = set(), []
    for s in shas:
        if s not in seen:
            seen.add(s)
            out.append(s)
    open(ctx.KNOWN, "w").write("\n".join(out[-64:]) + "\n")


def nearest_known(tree, known):
    """Known commit that is an ancestor of HEAD with the fewest commits in between."""
    best = None
    for s in known:
        if subprocess.run(["git", "merge-base", "--is-ancestor", s, "HEAD"], cwd=tree,
                          capture_output=True).returncode == 0:
            n = int(git("rev-list", "--count", f"{s}..HEAD", cwd=tree))
            if best is None or n < best[1]:
                best = (s, n)
    return best[0] if best else None


def upstream_base(tree, override, soft=False):
    """(base, https url, branch) from @{upstream}, else the first remote with a default branch."""
    cands = [override] if override else []
    up = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}", cwd=tree, check=False)
    if up and not override:
        cands.append(up)
    if not override:
        for r in git("remote", cwd=tree).split():
            h = git("symbolic-ref", "--short", f"refs/remotes/{r}/HEAD", cwd=tree, check=False)
            cands += [h] if h else [f"{r}/{b}" for b in ("master", "main")]
    for c in cands:
        remote, _, branch = c.partition("/")
        if not branch or not git("rev-parse", "-q", "--verify", f"{c}^{{commit}}", cwd=tree, check=False):
            continue
        base = git("merge-base", "HEAD", c, cwd=tree, check=False)
        url = git("remote", "get-url", remote, cwd=tree, check=False)
        if base and url:
            return base, https_url(url), branch
    if soft:
        return None
    die("no upstream to fetch a base from: set one (git branch -u origin/<branch>) or pass --upstream R/B;"
        " see fatk --check")


def ship_commit(tree):
    """Synthetic commit = HEAD + every uncommitted and untracked (non-ignored) change. Deterministic,
    so an unchanged tree produces the same commit."""
    idx = git("rev-parse", "--path-format=absolute", "--git-path", "index", cwd=tree)
    with tempfile.NamedTemporaryFile(prefix="fatk-index-", dir=ctx.CACHE, delete=False) as t:
        tmp = t.name
    try:
        if os.path.exists(idx):
            with open(idx, "rb") as s, open(tmp, "wb") as d:
                d.write(s.read())  # keeps the stat cache: `add -A` only hashes changed files
        env = dict(os.environ, GIT_INDEX_FILE=tmp)
        git("add", "-A", cwd=tree, env=env)
        tr = git("write-tree", cwd=tree, env=env)
    finally:
        os.unlink(tmp)
    if tr == git("rev-parse", "HEAD^{tree}", cwd=tree):
        return git("rev-parse", "HEAD", cwd=tree), False
    env = dict(os.environ, GIT_AUTHOR_NAME="fatk", GIT_AUTHOR_EMAIL="fatk@localhost",
               GIT_COMMITTER_NAME="fatk", GIT_COMMITTER_EMAIL="fatk@localhost",
               GIT_AUTHOR_DATE="@0 +0000", GIT_COMMITTER_DATE="@0 +0000")
    return git("commit-tree", tr, "-p", "HEAD", "-m", "fatk: working tree", cwd=tree, env=env), True


def make_bundle(tree, commit, base):
    if commit == base:
        return b""  # nothing local on top of the base: the remote checks out the base itself
    ref = "refs/fatk/ship"
    git("update-ref", ref, commit, cwd=tree)
    try:
        with tempfile.NamedTemporaryFile(suffix=".bundle", dir=ctx.CACHE) as t:
            r = subprocess.run(["git", "bundle", "create", "-q", t.name, ref, f"^{base}"], cwd=tree,
                               capture_output=True, text=True)
            if r.returncode:
                die(f"git bundle: {r.stderr.strip()}")
            return open(t.name, "rb").read()
    finally:
        git("update-ref", "-d", ref, cwd=tree)


KERNEL_TREE_HELP = """\
How a kernel tree must be set up for fatk (nothing to set up on Modal itself):
  1. A git checkout of a Linux tree, with a .config at the top (make defconfig, vng --kconfig, ...).
  2. Its branch tracks a remote branch:   git branch -u <remote>/<branch>
     If not, fatk falls back to <remote>/HEAD, then <remote>/master or main, for each remote.
  3. That remote can be fetched over https WITHOUT credentials (a public GitHub/GitLab fork,
     git.kernel.org, ...). git@ and ssh:// URLs are converted to https automatically.
     fatk fetches the merge-base from there once, then ships only your local commits + changes.
     A private remote works only if every base you build on was fetched before.
  4. Uncommitted, staged and untracked (non-ignored) files are all included: no need to commit."""


def is_kernel_tree(tree):
    return os.path.exists(os.path.join(tree, "Kbuild")) and os.path.exists(os.path.join(tree, "Makefile"))


def check_tree(tree, override=None):
    ok = True

    def say(good, msg):
        nonlocal ok
        ok &= good
        print(f"  {'ok ' if good else 'BAD'} {msg}")

    print(f"checking {tree}")
    say(is_kernel_tree(tree), "looks like a Linux tree (Kbuild, Makefile)")
    say(os.path.exists(os.path.join(tree, ".config")), ".config present")
    up = upstream_base(tree, override, soft=True)
    if not up:
        say(False, "no upstream: set one with git branch -u <remote>/<branch>")
        return ok
    base, url, branch = up
    say(True, f"base {base[:12]} = merge-base with {branch} at {url}")
    r = subprocess.run(["git", "ls-remote", "--exit-code", url, f"refs/heads/{branch}"],
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"},
                       capture_output=True, text=True, timeout=60)
    say(r.returncode == 0, f"{url} {branch} is fetchable over https without credentials"
        + ("" if r.returncode == 0 else f" ({(r.stderr.strip().splitlines() or ['not found'])[-1]})"))
    n = git("rev-list", "--count", f"{base}..HEAD", cwd=tree, check=False) or "?"
    print(f"  ..  {n} local commit(s) on top of the base go up as a bundle")
    return ok


def slot_for(tree):
    """The build machine's per-tree directory name: readable basename plus a hash of the absolute path."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", os.path.basename(tree)) + "-" + hashlib.sha1(tree.encode()).hexdigest()[:8]


def tree_and_slot():
    tree = git("rev-parse", "--show-toplevel", cwd=os.getcwd())
    return tree, slot_for(tree)

