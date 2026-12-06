"""Talking to the deployed Modal app: deploying it when the remote code or settings change, looking up its
functions, running a remote call while streaming its progress, and stopping its containers."""
import hashlib
import json
import os
import queue
import signal
import sys
import time

from . import context as ctx
from .context import PROGRESS_Q, REMOTE_FILE, app_name, debug, die, modal_cli


def deploy_env():
    return {"FATK_APP": app_name(), "FATK_VOLUME": ctx.CFG["modal"]["volume"],
            "FATK_WARM_SECONDS": str(int(ctx.CFG["build"]["warm_seconds"])),
            "FATK_EXTRA_PKGS": ctx.CFG["image"]["extra_packages"]}


def deploy_if_needed(force=False):
    import modal
    env = deploy_env()
    h = hashlib.sha256(open(REMOTE_FILE, "rb").read() + json.dumps(env, sort_keys=True).encode()).hexdigest()
    try:
        stamp = open(ctx.STAMP).read().strip()
    except FileNotFoundError:
        stamp = ""
    if stamp == h and not force:
        try:
            modal.Function.from_name(app_name(), "build").hydrate()
            return
        except modal.exception.NotFoundError:
            pass
    print(f"fatk: deploying the Modal app '{app_name()}' (first run, or after an update/config change)...",
          file=sys.stderr)
    debug(f"deploy env: {env}")
    r = modal_cli("deploy", REMOTE_FILE, env={**os.environ, **env}, capture_output=True, text=True)
    if r.returncode:
        die(f"modal deploy failed:\n{r.stdout}{r.stderr}")
    open(ctx.STAMP, "w").write(h)
    # Warm containers of the previous version keep receiving calls and run the OLD code: stop them.
    # (This also stops a build running from another terminal at this moment.)
    release_cmd(quiet=True)


def fn(name):
    import modal
    return modal.Function.from_name(app_name(), name)


def progress_queue():
    import modal
    return modal.Queue.from_name(PROGRESS_Q, create_if_missing=True)


def run_build(fn, q, kw, eta=None, start_timeout=None, cpu=None):
    """Spawn the remote call and stream its progress lines (annotated by `eta`). Returns the remote result
    dict plus "client_t_first": when the first progress line arrived (None if none did). With
    start_timeout, gives up (cancels, returns {"not_started": True}) if no container has started by then,
    e.g. when Modal lacks capacity."""
    import modal
    t_first = None
    t_spawn = time.time()

    def result(res):
        res["client_t_first"] = t_first
        return res

    call = fn.spawn(**kw)
    done = False
    next_note = 20

    def cancel(*_):
        print("\nfatk: cancelling remote build...", file=sys.stderr)
        call.cancel()
        sys.exit(130)

    old = signal.signal(signal.SIGINT, cancel)
    try:
        while not done:
            try:
                items = q.get_many(500, block=True, timeout=5, partition=kw["jid"])
            except queue.Empty:
                items = []
            if items and not t_first:
                t_first = time.time()
            if not t_first:
                waited = time.time() - t_spawn
                if start_timeout and waited > start_timeout:
                    call.cancel()
                    return result({"not_started": True})
                if waited > next_note:
                    print(f"[fatk] waiting {waited:.0f}s for Modal to start a container"
                          + (f" ({cpu:g} cores requested)" if cpu else "")
                          + "; not billed while waiting, Ctrl-C cancels", flush=True)
                    next_note += 60
            for it in items:
                if it is None:
                    done = True
                    break
                print(eta.annotate(it) if eta and isinstance(it, str) else it, flush=True)
            if not items:
                try:
                    return result(call.get(timeout=0))  # finished without a sentinel (should not happen)
                except (TimeoutError, modal.exception.OutputExpiredError):
                    pass
                except Exception as e:  # container crash, cancel, ...
                    die(f"remote build failed: {e}", 1)
        return result(call.get(timeout=120))
    finally:
        signal.signal(signal.SIGINT, old)


def release_cmd(quiet=False):
    r = modal_cli("container", "list", "--json", capture_output=True, text=True)
    try:
        cs = [c for c in json.loads(r.stdout) if c.get("app_name") == app_name()]
    except ValueError:
        if quiet:
            return
        die(f"could not list containers: {r.stderr.strip()}")
    if not cs:
        if not quiet:
            print("[fatk] no fatk containers running")
        return
    for c in cs:
        # newer modal CLIs ask for confirmation and abort without a TTY unless --yes is given
        r = modal_cli("container", "stop", "--yes", c["container_id"], capture_output=True, text=True)
        if r.returncode:
            print(f"[fatk] could not stop {c['container_id']}: {(r.stderr or r.stdout).strip().splitlines()[-1:]}",
                  file=sys.stderr)
            continue
        print(f"[fatk] stopping {c['container_id']} (started {c.get('start_time', '?')})"
              + (" - it ran the previous version" if quiet else ""))
    # confirm: stopping is asynchronous
    for _ in range(15):
        r = modal_cli("container", "list", "--json", capture_output=True, text=True)
        try:
            left = [c for c in json.loads(r.stdout) if c.get("app_name") == app_name()]
        except ValueError:
            break
        if not left:
            print("[fatk] all fatk containers stopped")
            return
        time.sleep(2)
    print(f"[fatk] {len(left)} container(s) still shutting down; check with: modal container list")

