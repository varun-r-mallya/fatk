"""Moving files between the build machine and the local tree: the artifact manifest, streamed downloads
(tarball and vmlinux delta), the [image] overlay upload, and per-tree markers."""
import hashlib
import json
import os
import subprocess
import time

from . import context as ctx
from .context import die


def manifest_path(slot):
    return os.path.join(ctx.CACHE, "manifest", slot + ".json")


def local_hashes(tree, slot):
    """Hashes of artifacts fatk last put in the tree, still valid if size+mtime are unchanged."""
    try:
        m = json.load(open(manifest_path(slot)))
    except (FileNotFoundError, ValueError):
        return {}
    ok = {}
    for rel, (h, size, mtime) in m.items():
        try:
            st = os.stat(os.path.join(tree, rel))
        except FileNotFoundError:
            continue
        if st.st_size == size and int(st.st_mtime) == mtime:
            ok[rel] = h
    return ok


def save_manifest(tree, slot, old, hashes):
    try:
        m = json.load(open(manifest_path(slot)))  # keep entries from other builds (kernel vs -C subdir)
    except (FileNotFoundError, ValueError):
        m = {}
    for rel, h in hashes.items():
        p = os.path.join(tree, rel)
        if os.path.exists(p):
            st = os.stat(p)
            m[rel] = [h, st.st_size, int(st.st_mtime)]
    os.makedirs(os.path.dirname(manifest_path(slot)), exist_ok=True)
    json.dump(m, open(manifest_path(slot), "w"))


def download(vol, tree, res):
    t = time.time()
    p = subprocess.Popen(f"zstd -dcq | tar -C {tree!r} -xf -", shell=True, stdin=subprocess.PIPE)
    n = 0
    for chunk in vol.read_file(res["tarball"]):
        p.stdin.write(chunk)
        n += len(chunk)
    p.stdin.close()
    if p.wait():
        die("unpacking artifacts failed", 1)
    try:
        vol.remove_file(res["tarball"])
    except Exception:
        pass
    dt = time.time() - t
    download.bytes, download.secs = download.bytes + n, download.secs + dt
    print(f"[fatk] downloaded {n / 2**20:.0f} MiB in {dt:.0f}s ({n / 2**20 / max(dt, 0.1):.1f} MiB/s)")


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def download_vmlinux(vol, tree, res):
    """Stream the vmlinux delta (against the tree's current vmlinux) or full copy through zstd as it
    arrives, verify the checksum, then swap it in. Returns True on success."""
    t, mode = time.time(), res["vmlinux_mode"]
    dst, tmp = os.path.join(tree, "vmlinux"), os.path.join(tree, ".vmlinux.fatk.tmp")
    cmd = ["zstd", "-dqf", "--long=31", "-o", tmp] + (["--patch-from=" + dst] if mode == "delta" else [])
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    n = 0
    try:
        for chunk in vol.read_file(res["vmlinux_file"]):
            p.stdin.write(chunk)
            n += len(chunk)
        p.stdin.close()
    except BrokenPipeError:  # zstd gave up on a corrupt stream
        pass
    ok = p.wait() == 0 and os.path.exists(tmp) and file_sha256(tmp) == res["vmlinux_hash"]
    try:
        vol.remove_file(res["vmlinux_file"])
    except Exception:
        pass
    if not ok:
        if os.path.exists(tmp):
            os.unlink(tmp)
        print("[fatk] vmlinux transfer failed verification; fatk --get-vmlinux fetches the stored copy")
        return False
    os.replace(tmp, dst)
    dt = time.time() - t
    download.bytes, download.secs = download.bytes + n, download.secs + dt
    print(f"[fatk] vmlinux: {mode}, {n / 2**20:.0f} MiB transferred for {os.path.getsize(dst) / 2**20:.0f} MiB "
          f"in {dt:.0f}s, checksum ok")
    return True


def sync_overlay():
    """[image] overlay: space-separated local paths/globs (e.g. hand-installed cross-sysroot libraries).
    Uploaded to the Volume once per content change; the build unpacks them at the same absolute paths.
    Returns the Volume path of the tarball, or ""."""
    import glob
    import io
    import tarfile
    import modal
    pats = ctx.CFG["image"].get("overlay", "").split()
    if not pats:
        return ""
    files = sorted({f for p in pats for f in glob.glob(os.path.expanduser(p), recursive=True)})
    if not files:
        die(f"[image] overlay matches no files: {' '.join(pats)}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for f in files:
            tf.add(f, arcname=os.path.abspath(f).lstrip("/"), recursive=True)  # symlinks stay symlinks
    data = buf.getvalue()
    h = hashlib.sha256(data).hexdigest()[:16]
    remote = f"overlay/{h}.tar.zst"
    stamp = os.path.join(ctx.CACHE, "overlay")
    if not (os.path.exists(stamp) and open(stamp).read().strip() == h):
        z = subprocess.run(["zstd", "-q", "-T0", "-9", "-c"], input=data, capture_output=True, check=True).stdout
        vol = modal.Volume.from_name(ctx.CFG["modal"]["volume"])
        with vol.batch_upload(force=True) as b:
            b.put_file(io.BytesIO(z), "/" + remote)
        open(stamp, "w").write(h)
        print(f"[fatk] uploaded overlay: {len(files)} paths, {len(z) / 2**20:.1f} MiB")
    return remote


def clean_marker(slot):
    return os.path.join(ctx.CACHE, "manifest", slot + ".clean")

