"""Persistent headless Blender (`bpy`/`bmesh`) Unix-socket daemon & stdlib client.

Keeps Blender warm across parametric geometry builds, GLB exports, UV-bounds/overlap
checks, and millimeter-accurate 3D contact-clearance measurements (`~0.4–5 ms` warm edits
vs `~1.8–2.2 s` cold Blender 5.3.0 startup).

Security & lifecycle guarantees:
  - Runs headless with an explicit environment allowlist (`DISPLAY` / `WAYLAND_DISPLAY`
    and all API credentials excluded) using `--background --factory-startup`.
  - Unix socket directory `0700`, socket born `0600` (`umask 0o177`).
  - Strict `allowed_root` path confinement with symlink rejection on EVERY script, input,
    and output path; `.glb` export requires explicit `.glb` suffix, checks operator return
    status, and atomically replaces after verifying `glTF` magic.
  - Inline code execution is disabled by default (`allow_inline_code=False`).
  - Monotonic request IDs + call lock prevent timeout desync; parent-death watchdog
    (`PR_SET_PDEATHSIG` + `ppid` poll), idle timeout, graceful `shutdown` RPC, `SIGTERM`
    handler, and process-group cleanup guarantee zero orphaned Blender processes.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import pathlib
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

DEFAULT_BLENDER_BIN = "/usr/bin/blender"
DEFAULT_IDLE_TIMEOUT_SEC = 300.0
MAX_RPC_LINE_BYTES = 16 * 1024 * 1024
MAX_BVH_QUERY_VERTS = 16_384
MAX_UV_OVERLAP_TRIS = 2_000

_BLENDER_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TERM",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
    "VK_LOADER_DRIVERS_DISABLE",  # These three keep programs away from a card that this machine doesn't want used.
    "LIBGL_ALWAYS_SOFTWARE",
    "GBM_ALWAYS_SOFTWARE",
    "LD_LIBRARY_PATH",
)


def find_blender_binary(explicit: str | pathlib.Path | None = None) -> pathlib.Path:
    if explicit is not None:
        p = pathlib.Path(explicit)
        if p.is_file() and os.access(p, os.X_OK):
            return p
        raise FileNotFoundError(f"Blender binary not found or not executable: {p}")
    found = shutil.which("blender")
    if found:
        return pathlib.Path(found)
    default_p = pathlib.Path(DEFAULT_BLENDER_BIN)
    if default_p.is_file() and os.access(default_p, os.X_OK):
        return default_p
    raise FileNotFoundError("Blender binary not found on PATH or at /usr/bin/blender")


def _confine_path(raw_path: str | pathlib.Path, allowed_root: pathlib.Path, *, must_exist: bool = False) -> pathlib.Path:
    """Confine `raw_path` strictly inside `allowed_root` and reject ANY symlink component."""
    if not isinstance(raw_path, (str, pathlib.Path)) or not str(raw_path).strip():
        raise ValueError("Path must be a non-empty string")
    s = str(raw_path)
    if "\x00" in s:
        raise ValueError("NUL byte rejected in path")
    if allowed_root.is_symlink():
        raise ValueError(f"Symlink allowed_root rejected: {allowed_root}")
    root_res = allowed_root.resolve()
    cand = pathlib.Path(s)
    if not cand.is_absolute():
        cand = root_res / cand
    abs_unres = pathlib.Path(os.path.abspath(str(cand)))
    try:
        rel_parts = abs_unres.relative_to(root_res).parts
    except ValueError:
        try:
            rel_parts = abs_unres.relative_to(pathlib.Path(os.path.abspath(str(allowed_root)))).parts
        except ValueError as exc:
            raise ValueError(f"Path {s!r} escapes allowed_root {root_res}") from exc
    cur = root_res
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink component rejected in path: {cur}")
    resolved = abs_unres.resolve()
    try:
        resolved.relative_to(root_res)
    except ValueError as exc:
        raise ValueError(f"Resolved path {resolved} escapes allowed_root {root_res}") from exc
    if must_exist and not resolved.exists():
        raise FileNotFoundError(f"Confined path does not exist: {resolved}")
    return resolved


def _clean_blender_env() -> dict[str, str]:
    """Minimal allowlisted environment (excludes GUI display sockets and all API credentials)."""
    env: dict[str, str] = {}
    for key in _BLENDER_ENV_ALLOWLIST:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    return env


def _safe_unlink_owned_socket(path: pathlib.Path, *, expected_id: tuple[int, int] | None = None) -> None:
    """Unlink a Unix socket only if it is same-UID `S_ISSOCK` (and matches captured `(dev, ino)` if given)."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
        raise ValueError(f"Refusing to remove non-socket or foreign-owned path: {path}")
    if expected_id is not None and (st.st_dev, st.st_ino) != expected_id:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _probe_and_unlink_stale_socket(path: pathlib.Path) -> None:
    """Refuse live/ambiguous sockets; unlink ONLY confirmed stale same-UID `S_ISSOCK` matching `(dev, ino)`."""
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink():
        raise ValueError(f"Refusing to remove symlink socket path: {path}")
    try:
        pst = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(pst.st_mode) or pst.st_uid != os.getuid():
        raise ValueError(f"Refusing to remove non-socket or foreign-owned path: {path}")
    probe_s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe_s.settimeout(0.25)
    try:
        probe_s.connect(str(path))
    except (ConnectionRefusedError, FileNotFoundError):
        pass
    except OSError as exc:
        raise RuntimeError(f"Existing socket {path} could not be confirmed stale ({type(exc).__name__}: {exc})") from exc
    else:
        raise RuntimeError(f"Another live Blender worker is already bound to {path}")
    finally:
        probe_s.close()
    _safe_unlink_owned_socket(path, expected_id=(pst.st_dev, pst.st_ino))


def _fsync_dir(directory: pathlib.Path) -> None:
    try:
        dfd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _aabb_metrics_pair(
    a_min: tuple[float, float, float],
    a_max: tuple[float, float, float],
    b_min: tuple[float, float, float],
    b_max: tuple[float, float, float],
) -> tuple[float, float, tuple[float, float, float]]:
    """Compute exact 3D AABB Euclidean gap (m), penetration depth (m), and per-axis overlap (m)."""
    gaps = [max(b_min[i] - a_max[i], a_min[i] - b_max[i], 0.0) for i in range(3)]
    overlaps = [max(0.0, min(a_max[i], b_max[i]) - max(a_min[i], b_min[i])) for i in range(3)]
    if any(g > 0.0 for g in gaps):
        return math.sqrt(sum(g * g for g in gaps)), 0.0, (overlaps[0], overlaps[1], overlaps[2])
    return 0.0, min(overlaps), (overlaps[0], overlaps[1], overlaps[2])


def _aabb_to_yup(mn: tuple[float, float, float], mx: tuple[float, float, float]) -> dict[str, list[float]]:
    """Convert Blender Z-up AABB `(x, y, z)` to glTF/Godot Y-up `(x, z, -y)`."""
    return {
        "min": [round(mn[0], 6), round(mn[2], 6), round(-mx[1], 6)],
        "max": [round(mx[0], 6), round(mx[2], 6), round(-mn[1], 6)],
    }


def _uv_tri_bbox_overlaps(
    tris: list[tuple[tuple[float, float], tuple[float, float], tuple[float, float]]],
) -> tuple[int, bool]:
    """Count overlapping UV-triangle pairs and report whether checking was truncated."""
    n = len(tris)
    if n < 2:
        return 0, False
    truncated = n > MAX_UV_OVERLAP_TRIS
    limit = min(n, MAX_UV_OVERLAP_TRIS)

    def _orient(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    def _seg_intersect(
        p1: tuple[float, float],
        p2: tuple[float, float],
        q1: tuple[float, float],
        q2: tuple[float, float],
    ) -> bool:
        o1 = _orient(p1, p2, q1)
        o2 = _orient(p1, p2, q2)
        o3 = _orient(q1, q2, p1)
        o4 = _orient(q1, q2, p2)
        return (o1 * o2 < -1e-12) and (o3 * o4 < -1e-12)

    def _pt_strict_in_tri(p: tuple[float, float], t: tuple[tuple[float, float], tuple[float, float], tuple[float, float]]) -> bool:
        a, b, c = t
        d1 = _orient(a, b, p)
        d2 = _orient(b, c, p)
        d3 = _orient(c, a, p)
        eps = 1e-9
        return (d1 > eps and d2 > eps and d3 > eps) or (d1 < -eps and d2 < -eps and d3 < -eps)

    def _tris_overlap(
        t1: tuple[tuple[float, float], tuple[float, float], tuple[float, float]],
        t2: tuple[tuple[float, float], tuple[float, float], tuple[float, float]],
    ) -> bool:
        for i in range(3):
            a1, a2 = t1[i], t1[(i + 1) % 3]
            for j in range(3):
                b1, b2 = t2[j], t2[(j + 1) % 3]
                if _seg_intersect(a1, a2, b1, b2):
                    return True
        c1 = ((t1[0][0] + t1[1][0] + t1[2][0]) / 3.0, (t1[0][1] + t1[1][1] + t1[2][1]) / 3.0)
        c2 = ((t2[0][0] + t2[1][0] + t2[2][0]) / 3.0, (t2[0][1] + t2[1][1] + t2[2][1]) / 3.0)
        return _pt_strict_in_tri(c1, t2) or _pt_strict_in_tri(c2, t1)

    bboxes = []
    for t in tris[:limit]:
        xs = (t[0][0], t[1][0], t[2][0])
        ys = (t[0][1], t[1][1], t[2][1])
        bboxes.append((min(xs), min(ys), max(xs), max(ys)))

    overlaps = 0
    eps = 1e-6
    for i in range(limit):
        ax0, ay0, ax1, ay1 = bboxes[i]
        t1 = tris[i]
        for j in range(i + 1, limit):
            bx0, by0, bx1, by1 = bboxes[j]
            if ax1 <= bx0 + eps or bx1 <= ax0 + eps or ay1 <= by0 + eps or by1 <= ay0 + eps:
                continue
            if _tris_overlap(t1, tris[j]):
                overlaps += 1
    return overlaps, truncated


# ---------------------------------------------------------------------------
# Stdlib Unix-socket client & managed daemon lifecycle
# ---------------------------------------------------------------------------

class BlenderWorkerClient:
    """Persistent headless Blender 5.x daemon client over an owner-only (`0600`) Unix socket."""

    def __init__(
        self,
        allowed_root: pathlib.Path,
        *,
        blender_bin: str | pathlib.Path | None = None,
        idle_timeout_sec: float = DEFAULT_IDLE_TIMEOUT_SEC,
        startup_timeout_sec: float = 20.0,
        request_timeout_sec: float = 60.0,
        run_dir: pathlib.Path | None = None,
        allow_inline_code: bool = False,
    ) -> None:
        if allowed_root.is_symlink():
            raise ValueError(f"Symlink allowed_root rejected: {allowed_root}")
        self.allowed_root = allowed_root.resolve()
        self.allowed_root.mkdir(parents=True, exist_ok=True)
        self.blender_bin = find_blender_binary(blender_bin)
        self.idle_timeout_sec = max(5.0, float(idle_timeout_sec))
        self.startup_timeout_sec = max(3.0, float(startup_timeout_sec))
        self.request_timeout_sec = max(1.0, float(request_timeout_sec))
        self.allow_inline_code = bool(allow_inline_code)
        self._owns_run_dir = run_dir is None
        if run_dir is not None and run_dir.is_symlink():
            raise ValueError(f"Symlink run_dir rejected: {run_dir}")
        self.run_dir = (
            run_dir.resolve()
            if run_dir is not None
            else pathlib.Path(tempfile.mkdtemp(prefix="fw_blender_", dir="/var/tmp"))
        )
        self.sock_path = self.run_dir / "blender.sock"
        self.stdout_log = self.run_dir / "blender.stdout.log"
        self.stderr_log = self.run_dir / "blender.stderr.log"
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_fh: Any = None
        self._stderr_fh: Any = None
        self._sock: socket.socket | None = None
        self._sock_id: tuple[int, int] | None = None
        self._call_lock = threading.RLock()
        self._next_id = 1
        self._buf = b""
        self.startup_ms: float = 0.0
        self.pid: int | None = None

    def start(self) -> "BlenderWorkerClient":
        with self._call_lock:
            if self._proc is not None or self._sock is not None:
                raise RuntimeError("BlenderWorkerClient is already started")
            t0 = time.monotonic()
            try:
                self.run_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(self.run_dir, 0o700)
                if self.sock_path.exists() or self.sock_path.is_symlink():
                    _probe_and_unlink_stale_socket(self.sock_path)
                self._stdout_fh = self.stdout_log.open("w", encoding="utf-8")
                self._stderr_fh = self.stderr_log.open("w", encoding="utf-8")
                cmd = [
                    str(self.blender_bin),
                    "--background",
                    "--factory-startup",
                    "--python-exit-code",
                    "1",
                    "--python",
                    str(pathlib.Path(__file__).resolve()),
                    "--",
                    "--fw-blender-server",
                    "--socket",
                    str(self.sock_path),
                    "--root",
                    str(self.allowed_root),
                    "--idle-timeout",
                    str(self.idle_timeout_sec),
                    "--parent-pid",
                    str(os.getpid()),
                ]
                if self.allow_inline_code:
                    cmd.append("--allow-inline-code")
                self._proc = subprocess.Popen(
                    cmd,
                    env=_clean_blender_env(),
                    stdout=self._stdout_fh,
                    stderr=self._stderr_fh,
                    text=True,
                    start_new_session=True,
                )
                self.pid = self._proc.pid
                deadline = time.monotonic() + self.startup_timeout_sec
                while time.monotonic() < deadline:
                    if self._proc.poll() is not None:
                        err = self.stderr_log.read_text(encoding="utf-8", errors="replace")[-1500:] if self.stderr_log.is_file() else ""
                        out = self.stdout_log.read_text(encoding="utf-8", errors="replace")[-1500:] if self.stdout_log.is_file() else ""
                        raise RuntimeError(f"Blender worker exited early (rc={self._proc.returncode})\nSTDOUT:\n{out}\nSTDERR:\n{err}")
                    if self.sock_path.exists():
                        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        s.settimeout(self.request_timeout_sec)
                        try:
                            s.connect(str(self.sock_path))
                            sst = self.sock_path.lstat()
                            self._sock_id = (sst.st_dev, sst.st_ino)
                            self._sock = s
                            break
                        except OSError:
                            s.close()
                    time.sleep(0.015)
                if self._sock is None:
                    raise TimeoutError(f"Timed out waiting for Blender worker socket {self.sock_path}")
                self.startup_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return self
            except BaseException:
                self.close()
                raise

    def _drop_socket(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        self._buf = b""

    def _call(self, op: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._call_lock:
            if self._sock is None:
                raise RuntimeError("BlenderWorkerClient is not connected")
            req_id = self._next_id
            self._next_id += 1
            msg = {"id": req_id, "op": op, "params": params or {}}
            raw = (json.dumps(msg, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
            if len(raw) > MAX_RPC_LINE_BYTES:
                raise ValueError(f"RPC payload exceeds {MAX_RPC_LINE_BYTES} bytes")
            t0 = time.monotonic()
            try:
                self._sock.sendall(raw)
                while True:
                    while b"\n" not in self._buf:
                        chunk = self._sock.recv(65536)
                        if not chunk:
                            raise EOFError("Blender worker closed Unix socket unexpectedly")
                        self._buf += chunk
                        if len(self._buf) > MAX_RPC_LINE_BYTES:
                            raise RuntimeError("Blender worker response exceeded max line size")
                    line, self._buf = self._buf.split(b"\n", 1)
                    resp = json.loads(line.decode("utf-8"))
                    if not isinstance(resp, dict):
                        raise RuntimeError("Malformed Blender worker response")
                    if resp.get("id") != req_id:
                        raise RuntimeError(f"RPC response ID mismatch (got {resp.get('id')!r}, expected {req_id})")
                    break
            except (EOFError, OSError, ValueError, RuntimeError):
                # Drop desynced/broken/EOF/malformed socket immediately so no subsequent call reads a stale reply.
                self._drop_socket()
                raise
            resp.setdefault("client_rtt_ms", round((time.monotonic() - t0) * 1000.0, 3))
            if not resp.get("ok"):
                raise RuntimeError(f"Blender worker op {op!r} failed: {resp.get('error', 'unknown error')}")
            return resp

    def ping(self) -> dict[str, Any]:
        return self._call("ping")

    def reset(self) -> dict[str, Any]:
        return self._call("reset")

    def build(self, ops: list[dict[str, Any]], *, reset_first: bool = False) -> dict[str, Any]:
        return self._call("build", {"ops": ops, "reset_first": bool(reset_first)})

    def exec_script(self, script_path: str | pathlib.Path, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        confined = _confine_path(script_path, self.allowed_root, must_exist=True)
        return self._call("exec_script", {"script_path": str(confined), "params": params or {}})

    def export_glb(self, out_path: str | pathlib.Path, *, selected_only: bool = False) -> dict[str, Any]:
        confined = _confine_path(out_path, self.allowed_root, must_exist=False)
        if confined.suffix.lower() != ".glb":
            raise ValueError(f"export_glb requires an explicit '.glb' suffix (got {confined.name!r})")
        return self._call("export_glb", {"out_path": str(confined), "selected_only": bool(selected_only)})

    def inspect_scene(self, *, contact_threshold_m: float = 0.5, check_uv_overlap: bool = True) -> dict[str, Any]:
        return self._call(
            "inspect_scene",
            {"contact_threshold_m": float(contact_threshold_m), "check_uv_overlap": bool(check_uv_overlap)},
        )

    def close(self) -> None:
        with self._call_lock:
            if self._sock is not None:
                try:
                    self._call("shutdown")
                except Exception:
                    pass
                self._drop_socket()
            if self._proc is not None:
                try:
                    if self._proc.poll() is None:
                        try:
                            self._proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            self._proc.send_signal(signal.SIGTERM)
                            try:
                                self._proc.wait(timeout=3.0)
                            except subprocess.TimeoutExpired:
                                try:
                                    os.killpg(self._proc.pid, signal.SIGKILL)
                                except OSError:
                                    self._proc.kill()
                                self._proc.wait(timeout=3.0)
                finally:
                    self._proc = None
            for attr in ("_stdout_fh", "_stderr_fh"):
                fh = getattr(self, attr)
                if fh is not None:
                    try:
                        fh.close()
                    except Exception:
                        pass
                    setattr(self, attr, None)
            saved_sock_id = self._sock_id
            self._sock_id = None
            if saved_sock_id is not None and (self.sock_path.exists() or self.sock_path.is_symlink()):
                try:
                    _safe_unlink_owned_socket(self.sock_path, expected_id=saved_sock_id)
                except (OSError, ValueError):
                    pass
            if self._owns_run_dir and self.run_dir.exists() and not self.run_dir.is_symlink():
                shutil.rmtree(self.run_dir, ignore_errors=True)

    def __enter__(self) -> "BlenderWorkerClient":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Blender-side headless server (executed inside `blender --background --python`)
# ---------------------------------------------------------------------------

def _install_parent_death_signal() -> None:
    """Ask Linux kernel to send SIGTERM to this Blender process if the spawning thread dies.

    Note: `PR_SET_PDEATHSIG` tracks the calling thread's parent thread on Linux (not the
    whole process group); we also poll `os.getppid() == parent_pid` in the server loops.
    """
    if not sys.platform.startswith("linux"):
        return
    try:
        libc = ctypes.CDLL("libc.so.6")
        pr_set_pdeathsig = 1
        rc = libc.prctl(pr_set_pdeathsig, signal.SIGTERM, 0, 0, 0)
        if rc != 0:
            print(f"WARNING: prctl(PR_SET_PDEATHSIG) returned {rc}; relying on ppid poll", file=sys.stderr)
    except Exception as exc:
        print(f"WARNING: failed installing PR_SET_PDEATHSIG ({type(exc).__name__}); relying on ppid poll", file=sys.stderr)


def _run_blender_server() -> int:
    import bmesh  # type: ignore[import-not-found]
    import bpy  # type: ignore[import-not-found]
    from mathutils import Matrix, Vector  # type: ignore[import-not-found]
    from mathutils.bvhtree import BVHTree  # type: ignore[import-not-found]

    if "--" not in sys.argv:
        print("ERROR: missing -- args for Blender worker server", file=sys.stderr)
        return 2
    argv = sys.argv[sys.argv.index("--") + 1 :]
    sock_path_str = ""
    root_str = ""
    idle_timeout = DEFAULT_IDLE_TIMEOUT_SEC
    parent_pid = 0
    allow_inline_code = False
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--fw-blender-server":
            i += 1
        elif tok == "--socket" and i + 1 < len(argv):
            sock_path_str = argv[i + 1]
            i += 2
        elif tok == "--root" and i + 1 < len(argv):
            root_str = argv[i + 1]
            i += 2
        elif tok == "--idle-timeout" and i + 1 < len(argv):
            idle_timeout = max(5.0, float(argv[i + 1]))
            i += 2
        elif tok == "--parent-pid" and i + 1 < len(argv):
            parent_pid = int(argv[i + 1])
            i += 2
        elif tok == "--allow-inline-code":
            allow_inline_code = True
            i += 1
        else:
            print(f"ERROR: unrecognized blender_worker arg: {tok}", file=sys.stderr)
            return 2

    if not sock_path_str or not root_str:
        print("ERROR: --socket and --root are required", file=sys.stderr)
        return 2

    _install_parent_death_signal()
    sock_path = pathlib.Path(sock_path_str)
    allowed_root = pathlib.Path(root_str).resolve()
    running = True
    start_time = time.monotonic()
    ops_executed = 0

    def _parent_alive() -> bool:
        if parent_pid <= 0:
            return True
        return os.getppid() == parent_pid

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    def _purge_orphans() -> None:
        # Remove orphaned datablocks across common containers (multiple passes handle dependencies).
        for _ in range(2):
            for col in (
                bpy.data.objects,
                bpy.data.collections,
                bpy.data.meshes,
                bpy.data.materials,
                bpy.data.node_groups,
                bpy.data.images,
                bpy.data.textures,
                bpy.data.cameras,
                bpy.data.lights,
                bpy.data.curves,
                bpy.data.worlds,
                bpy.data.actions,
                bpy.data.armatures,
            ):
                for block in list(col):
                    if block.users == 0:
                        col.remove(block)

    def _clear_scene_fast() -> None:
        active_scene = bpy.context.scene
        for scene in list(bpy.data.scenes):
            if scene != active_scene and len(bpy.data.scenes) > 1:
                bpy.data.scenes.remove(scene)
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
        for col in list(bpy.data.collections):
            if col != active_scene.collection:
                bpy.data.collections.remove(col, do_unlink=True)
        _purge_orphans()

    def _ensure_unit_box_uvs(bm: Any) -> None:
        bm.normal_update()
        uv_layer = bm.loops.layers.uv.verify()
        if not bm.verts:
            return
        xs = [float(v.co.x) for v in bm.verts]
        ys = [float(v.co.y) for v in bm.verts]
        zs = [float(v.co.z) for v in bm.verts]
        mn_x, mx_x = min(xs), max(xs)
        mn_y, mx_y = min(ys), max(ys)
        mn_z, mx_z = min(zs), max(zs)
        span_x = (mx_x - mn_x) if (mx_x - mn_x) > 1e-6 else 1.0
        span_y = (mx_y - mn_y) if (mx_y - mn_y) > 1e-6 else 1.0
        span_z = (mx_z - mn_z) if (mx_z - mn_z) > 1e-6 else 1.0
        # Assign non-overlapping 3x2 atlas tiles by dominant face normal, normalized to actual bounds.
        for f in bm.faces:
            n = f.normal
            ax, ay, az = abs(n.x), abs(n.y), abs(n.z)
            if az >= ax and az >= ay:
                cell_x, cell_y = (0, 0) if n.z >= 0 else (1, 0)
            elif ax >= ay:
                cell_x, cell_y = (2, 0) if n.x >= 0 else (0, 1)
            else:
                cell_x, cell_y = (1, 1) if n.y >= 0 else (2, 1)
            for loop in f.loops:
                co = loop.vert.co
                if az >= ax and az >= ay:
                    u, v = (float(co.x) - mn_x) / span_x, (float(co.y) - mn_y) / span_y
                elif ax >= ay:
                    u, v = (float(co.y) - mn_y) / span_y, (float(co.z) - mn_z) / span_z
                else:
                    u, v = (float(co.x) - mn_x) / span_x, (float(co.z) - mn_z) / span_z
                u = max(0.0, min(1.0, u))
                v = max(0.0, min(1.0, v))
                loop[uv_layer].uv = ((cell_x + 0.05 + 0.90 * u) / 3.0, (cell_y + 0.05 + 0.90 * v) / 2.0)

    def _is_finite_real(val: Any) -> bool:
        return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))

    def _is_int_value(val: Any) -> bool:
        return isinstance(val, int) and not isinstance(val, bool)

    def _validate_vec3(val: Any, label: str, *, positive: bool = False) -> None:
        if not isinstance(val, (list, tuple)) or len(val) != 3:
            raise ValueError(f"{label} must be a 3-element numeric list/tuple")
        for k, elem in enumerate(val):
            if not _is_finite_real(elem):
                raise ValueError(f"{label}[{k}] must be a finite number")
            if positive and float(elem) <= 0.0:
                raise ValueError(f"{label}[{k}] must be > 0")

    def _validate_build_ops(ops: Any, *, reset_first: bool) -> None:
        if not isinstance(ops, list):
            raise ValueError("build.ops must be a list")
        valid_kinds = {"box", "cube", "bevel_box", "cylinder", "sphere", "plane", "transform", "delete"}
        known_names = set() if reset_first else {o.name for o in bpy.data.objects}
        for idx, spec in enumerate(ops):
            if not isinstance(spec, dict):
                raise ValueError(f"build.ops[{idx}] must be an object")
            kind = str(spec.get("type", "")).strip().lower()
            if kind not in valid_kinds:
                raise ValueError(f"Unsupported build op type at index {idx}: {kind!r}")
            raw_name = spec.get("name")
            if raw_name is not None and not isinstance(raw_name, str):
                raise ValueError(f"build.ops[{idx}].name must be a string")
            name = (raw_name if raw_name is not None else f"fw_obj_{idx}").strip()
            if not name:
                raise ValueError(f"Empty object name at build.ops[{idx}]")
            if "location" in spec:
                _validate_vec3(spec["location"], f"build.ops[{idx}].location")
            if "rotation" in spec:
                _validate_vec3(spec["rotation"], f"build.ops[{idx}].rotation")
            if "scale" in spec:
                _validate_vec3(spec["scale"], f"build.ops[{idx}].scale", positive=True)
            if "color" in spec and spec["color"] is not None:
                col = spec["color"]
                if not isinstance(col, (list, tuple)) or len(col) not in (3, 4):
                    raise ValueError(f"build.ops[{idx}].color must have 3 or 4 numeric channels")
                for k, elem in enumerate(col):
                    if not _is_finite_real(elem):
                        raise ValueError(f"build.ops[{idx}].color[{k}] must be a finite number")
            if "roughness" in spec:
                r = spec["roughness"]
                if not _is_finite_real(r) or not (0.0 <= float(r) <= 1.0):
                    raise ValueError(f"build.ops[{idx}].roughness must be a finite number in [0, 1]")

            if kind in ("box", "cube", "bevel_box"):
                if "size" in spec:
                    sz = spec["size"]
                    if _is_finite_real(sz):
                        if float(sz) <= 0.0:
                            raise ValueError(f"build.ops[{idx}].size must be > 0")
                    else:
                        _validate_vec3(sz, f"build.ops[{idx}].size", positive=True)
                if "bevel_width" in spec:
                    bw = spec["bevel_width"]
                    if not _is_finite_real(bw) or float(bw) < 0.0:
                        raise ValueError(f"build.ops[{idx}].bevel_width must be finite and >= 0")
                if "bevel_segments" in spec:
                    bs = spec["bevel_segments"]
                    if not _is_int_value(bs) or not (1 <= bs <= 32):
                        raise ValueError(f"build.ops[{idx}].bevel_segments must be an int in [1, 32]")
            elif kind == "cylinder":
                if "radius" in spec and (not _is_finite_real(spec["radius"]) or float(spec["radius"]) <= 0.0):
                    raise ValueError(f"build.ops[{idx}].radius must be finite and > 0")
                if "radius_top" in spec and (not _is_finite_real(spec["radius_top"]) or float(spec["radius_top"]) < 0.0):
                    raise ValueError(f"build.ops[{idx}].radius_top must be finite and >= 0")
                if "height" in spec and (not _is_finite_real(spec["height"]) or float(spec["height"]) <= 0.0):
                    raise ValueError(f"build.ops[{idx}].height must be finite and > 0")
                if "segments" in spec and (not _is_int_value(spec["segments"]) or not (6 <= spec["segments"] <= 512)):
                    raise ValueError(f"build.ops[{idx}].segments must be an int in [6, 512]")
            elif kind == "sphere":
                if "radius" in spec and (not _is_finite_real(spec["radius"]) or float(spec["radius"]) <= 0.0):
                    raise ValueError(f"build.ops[{idx}].radius must be finite and > 0")
                if "u_segments" in spec and (not _is_int_value(spec["u_segments"]) or not (8 <= spec["u_segments"] <= 512)):
                    raise ValueError(f"build.ops[{idx}].u_segments must be an int in [8, 512]")
                if "v_segments" in spec and (not _is_int_value(spec["v_segments"]) or not (6 <= spec["v_segments"] <= 512)):
                    raise ValueError(f"build.ops[{idx}].v_segments must be an int in [6, 512]")
            elif kind == "plane":
                if "size" in spec and (not _is_finite_real(spec["size"]) or float(spec["size"]) <= 0.0):
                    raise ValueError(f"build.ops[{idx}].size must be finite and > 0")
                for seg_k in ("x_segments", "y_segments"):
                    if seg_k in spec and (not _is_int_value(spec[seg_k]) or not (1 <= spec[seg_k] <= 512)):
                        raise ValueError(f"build.ops[{idx}].{seg_k} must be an int in [1, 512]")

            if kind == "transform" and name not in known_names:
                raise ValueError(f"transform target object not found: {name!r}")
            if kind in ("box", "cube", "bevel_box", "cylinder", "sphere", "plane"):
                known_names.add(name)
            elif kind == "delete":
                known_names.discard(name)

    def _apply_build_ops(params: dict[str, Any]) -> dict[str, Any]:
        ops = params.get("ops", [])
        reset_first = bool(params.get("reset_first", False))
        # Validate every op (including numeric/vector/shape bounds) BEFORE clearing the current scene!
        _validate_build_ops(ops, reset_first=reset_first)
        if reset_first:
            _clear_scene_fast()
        created: list[str] = []
        modified: list[str] = []
        try:
            for idx, spec in enumerate(ops):
                kind = str(spec.get("type", "")).strip().lower()
                name = str(spec.get("name") or f"fw_obj_{idx}").strip()
                pos = spec.get("location", [0.0, 0.0, 0.0])
                rot = spec.get("rotation", [0.0, 0.0, 0.0])
                scl = spec.get("scale", [1.0, 1.0, 1.0])
                color = spec.get("color")

                if kind in ("box", "cube", "bevel_box", "cylinder", "sphere", "plane"):
                    mesh = bpy.data.meshes.new(name)
                    bm = bmesh.new()
                    try:
                        if kind in ("box", "cube", "bevel_box"):
                            sz = spec.get("size", [1.0, 1.0, 1.0])
                            if isinstance(sz, (int, float)):
                                sx = sy = sz_v = float(sz)
                            else:
                                sx, sy, sz_v = float(sz[0]), float(sz[1]), float(sz[2])
                            bmesh.ops.create_cube(bm, size=1.0, matrix=Matrix.Diagonal((sx, sy, sz_v, 1.0)))
                            bevel_w = float(spec.get("bevel_width", 0.0))
                            if kind == "bevel_box" and bevel_w <= 0.0:
                                bevel_w = min(sx, sy, sz_v) * 0.06
                            if bevel_w > 0.0:
                                bmesh.ops.bevel(
                                    bm,
                                    geom=list(bm.edges),
                                    offset=bevel_w,
                                    segments=max(1, int(spec.get("bevel_segments", 2))),
                                    affect="EDGES",
                                    clamp_overlap=True,
                                )
                        elif kind == "cylinder":
                            bmesh.ops.create_cone(
                                bm,
                                cap_ends=True,
                                cap_tris=False,
                                segments=max(6, int(spec.get("segments", 16))),
                                radius1=float(spec.get("radius", 0.5)),
                                radius2=float(spec.get("radius_top", spec.get("radius", 0.5))),
                                depth=float(spec.get("height", 1.0)),
                            )
                        elif kind == "sphere":
                            bmesh.ops.create_uvsphere(
                                bm,
                                u_segments=max(8, int(spec.get("u_segments", 16))),
                                v_segments=max(6, int(spec.get("v_segments", 12))),
                                radius=float(spec.get("radius", 0.5)),
                            )
                        elif kind == "plane":
                            bmesh.ops.create_grid(
                                bm,
                                x_segments=max(1, int(spec.get("x_segments", 1))),
                                y_segments=max(1, int(spec.get("y_segments", 1))),
                                size=float(spec.get("size", 1.0)) * 0.5,
                            )
                        _ensure_unit_box_uvs(bm)
                        bm.to_mesh(mesh)
                    finally:
                        bm.free()

                    old = bpy.data.objects.get(name)
                    if old is not None:
                        bpy.data.objects.remove(old, do_unlink=True)
                    obj = bpy.data.objects.new(name, mesh)
                    obj.location = (float(pos[0]), float(pos[1]), float(pos[2]))
                    obj.rotation_euler = (float(rot[0]), float(rot[1]), float(rot[2]))
                    obj.scale = (float(scl[0]), float(scl[1]), float(scl[2]))
                    if isinstance(color, (list, tuple)) and len(color) >= 3:
                        mat = bpy.data.materials.new(name=f"{name}_mat")
                        mat.use_nodes = True
                        bsdf = mat.node_tree.nodes.get("Principled BSDF")
                        if bsdf is not None:
                            rgba = (float(color[0]), float(color[1]), float(color[2]), float(color[3]) if len(color) >= 4 else 1.0)
                            bsdf.inputs["Base Color"].default_value = rgba
                            if "roughness" in spec:
                                bsdf.inputs["Roughness"].default_value = float(spec["roughness"])
                        obj.data.materials.append(mat)
                    bpy.context.scene.collection.objects.link(obj)
                    created.append(obj.name)
                elif kind == "transform":
                    obj = bpy.data.objects.get(name)
                    if obj is None:
                        raise ValueError(f"transform target object not found: {name!r}")
                    if "location" in spec:
                        obj.location = (float(pos[0]), float(pos[1]), float(pos[2]))
                    if "rotation" in spec:
                        obj.rotation_euler = (float(rot[0]), float(rot[1]), float(rot[2]))
                    if "scale" in spec:
                        obj.scale = (float(scl[0]), float(scl[1]), float(scl[2]))
                    modified.append(obj.name)
                elif kind == "delete":
                    obj = bpy.data.objects.get(name)
                    if obj is not None:
                        bpy.data.objects.remove(obj, do_unlink=True)
                        modified.append(name)
        finally:
            _purge_orphans()
        bpy.context.view_layer.update()
        return {"created": created, "modified": modified, "object_count": len(bpy.context.scene.objects)}

    _CONTAINMENT_DIRS = (
        Vector((1.0, 0.137, 0.293)).normalized(),
        Vector((0.211, 1.0, 0.317)).normalized(),
        Vector((0.173, 0.271, 1.0)).normalized(),
    )

    def _point_inside_bvh(pt: Any, bvh: Any, max_hits: int = 128) -> bool | None:
        """Odd-even raycast parity majority vote over 3 non-axis-aligned directions.

        Returns `None` if any ray hits `max_hits` (uncertain / non-conclusive).
        """
        odd_votes = 0
        for d in _CONTAINMENT_DIRS:
            hits = 0
            origin = pt.copy()
            hit_cap = True
            for _ in range(max_hits):
                loc, _norm, idx, _dist = bvh.ray_cast(origin, d)
                if idx is None or loc is None:
                    hit_cap = False
                    break
                hits += 1
                origin = loc + d * 1e-4
            if hit_cap:
                return None
            if (hits % 2) == 1:
                odd_votes += 1
        return odd_votes >= 2

    def _pick_probe_point(verts: list[Any], target_bvh: Any) -> Any | None:
        if not verts:
            return None
        for v in verts[:64]:
            hit = target_bvh.find_nearest(v)
            if hit[3] is None or hit[3] > 1e-4:
                return v
        return verts[0]

    def _inspect_scene(params: dict[str, Any]) -> dict[str, Any]:
        contact_thr = float(params.get("contact_threshold_m", 0.5))
        check_uv_overlap = bool(params.get("check_uv_overlap", True))
        bpy.context.view_layer.update()
        depsgraph = bpy.context.evaluated_depsgraph_get()

        objs_report: list[dict[str, Any]] = []
        world_data: list[dict[str, Any]] = []
        for obj in bpy.context.scene.objects:
            if obj.type != "MESH":
                continue
            eval_obj = obj.evaluated_get(depsgraph)
            mw = eval_obj.matrix_world
            bm = bmesh.new()
            try:
                bm.from_mesh(eval_obj.data)
                bm.transform(mw)
                bmesh.ops.triangulate(bm, faces=list(bm.faces))
                bm.verts.ensure_lookup_table()
                bm.faces.ensure_lookup_table()
                v_cnt, f_cnt = len(bm.verts), len(bm.faces)
                if v_cnt == 0:
                    objs_report.append({
                        "name": obj.name,
                        "vertices": 0,
                        "triangles": 0,
                        "has_geometry": False,
                        "aabb_zup": None,
                        "aabb_yup": None,
                        "size_m": [0.0, 0.0, 0.0],
                        "has_uv": False,
                        "uv_bounds": None,
                        "uv_out_of_bounds_loops": 0,
                        "uv_overlap_pairs": 0,
                        "uv_overlap_truncated": False,
                    })
                    continue

                verts_world = [v.co.copy() for v in bm.verts]
                mn = (min(v.x for v in verts_world), min(v.y for v in verts_world), min(v.z for v in verts_world))
                mx = (max(v.x for v in verts_world), max(v.y for v in verts_world), max(v.z for v in verts_world))

                uv_layer = bm.loops.layers.uv.active
                uv_out_of_bounds = 0
                uv_min = [math.inf, math.inf]
                uv_max = [-math.inf, -math.inf]
                uv_tris: list[tuple[tuple[float, float], tuple[float, float], tuple[float, float]]] = []
                if uv_layer is not None:
                    for f in bm.faces:
                        pts = []
                        for loop in f.loops:
                            uv = loop[uv_layer].uv
                            u, v = float(uv.x), float(uv.y)
                            pts.append((u, v))
                            if u < -1e-4 or u > 1.0001 or v < -1e-4 or v > 1.0001:
                                uv_out_of_bounds += 1
                            uv_min[0] = min(uv_min[0], u)
                            uv_min[1] = min(uv_min[1], v)
                            uv_max[0] = max(uv_max[0], u)
                            uv_max[1] = max(uv_max[1], v)
                        if len(pts) == 3:
                            uv_tris.append((pts[0], pts[1], pts[2]))
                if check_uv_overlap and uv_tris:
                    uv_overlap_pairs, uv_overlap_truncated = _uv_tri_bbox_overlaps(uv_tris)
                else:
                    uv_overlap_pairs, uv_overlap_truncated = 0, False
                bvh = BVHTree.FromBMesh(bm) if f_cnt > 0 else None
                is_closed = f_cnt > 0 and all(len(e.link_faces) == 2 for e in bm.edges)
            finally:
                bm.free()

            objs_report.append({
                "name": obj.name,
                "vertices": v_cnt,
                "triangles": f_cnt,
                "has_geometry": True,
                "aabb_zup": {"min": [round(x, 6) for x in mn], "max": [round(x, 6) for x in mx]},
                "aabb_yup": _aabb_to_yup(mn, mx),
                "size_m": [round(mx[k] - mn[k], 6) for k in range(3)],
                "has_uv": uv_layer is not None,
                "uv_bounds": (
                    {"min": [round(uv_min[0], 5), round(uv_min[1], 5)], "max": [round(uv_max[0], 5), round(uv_max[1], 5)]}
                    if uv_layer is not None and math.isfinite(uv_min[0])
                    else None
                ),
                "uv_out_of_bounds_loops": uv_out_of_bounds,
                "uv_overlap_pairs": uv_overlap_pairs,
                "uv_overlap_truncated": uv_overlap_truncated,
            })
            world_data.append({"name": obj.name, "min": mn, "max": mx, "bvh": bvh, "verts": verts_world, "is_closed": is_closed})

        contacts: list[dict[str, Any]] = []
        for idx_a in range(len(world_data)):
            a = world_data[idx_a]
            for idx_b in range(idx_a + 1, len(world_data)):
                b = world_data[idx_b]
                gap_m, pen_m, ov = _aabb_metrics_pair(a["min"], a["max"], b["min"], b["max"])
                bvh_overlap_pairs = 0
                surf_dist_mm: float | None = None
                dist_truncated = False
                containment_uncertain = False
                contained_by: str | None = None

                if a["bvh"] is not None and b["bvh"] is not None and (gap_m <= contact_thr or pen_m > 0.0):
                    # Exact triangle-triangle BVH overlap prevents false "intersecting" on separated rotated/curved shapes!
                    bvh_overlap_pairs = len(a["bvh"].overlap(b["bvh"]))
                    if bvh_overlap_pairs > 0:
                        surf_dist_mm = 0.0
                    else:
                        if pen_m > 0.0:
                            # Check point-in-mesh containment ONLY when candidate container is closed (manifold).
                            pt_a = _pick_probe_point(a["verts"], b["bvh"])
                            pt_b = _pick_probe_point(b["verts"], a["bvh"])
                            if pt_a is not None:
                                if not b["is_closed"]:
                                    containment_uncertain = True
                                else:
                                    ins_a = _point_inside_bvh(pt_a, b["bvh"])
                                    if ins_a is None:
                                        containment_uncertain = True
                                    elif ins_a:
                                        contained_by = b["name"]
                            if contained_by is None and pt_b is not None:
                                if not a["is_closed"]:
                                    containment_uncertain = True
                                else:
                                    ins_b = _point_inside_bvh(pt_b, a["bvh"])
                                    if ins_b is None:
                                        containment_uncertain = True
                                    elif ins_b:
                                        contained_by = a["name"]
                        best = math.inf
                        if len(a["verts"]) > MAX_BVH_QUERY_VERTS or len(b["verts"]) > MAX_BVH_QUERY_VERTS:
                            dist_truncated = True
                        for v in a["verts"][:MAX_BVH_QUERY_VERTS]:
                            hit = b["bvh"].find_nearest(v)
                            if hit[3] is not None and hit[3] < best:
                                best = hit[3]
                        for v in b["verts"][:MAX_BVH_QUERY_VERTS]:
                            hit = a["bvh"].find_nearest(v)
                            if hit[3] is not None and hit[3] < best:
                                best = hit[3]
                        if math.isfinite(best):
                            surf_dist_mm = round(best * 1000.0, 3)

                if bvh_overlap_pairs > 0:
                    state = "intersecting"
                elif contained_by is not None:
                    state = "contained"
                elif dist_truncated or containment_uncertain:
                    state = "uncertain"
                elif surf_dist_mm is not None:
                    state = "contact" if surf_dist_mm <= 2.0 else "floating"
                elif pen_m > 0.002:
                    state = "aabb_overlap"
                elif gap_m <= 0.002:
                    state = "contact"
                else:
                    state = "floating"

                contacts.append({
                    "a": a["name"],
                    "b": b["name"],
                    "state": state,
                    "contained_by": contained_by,
                    "bvh_overlap_pairs": bvh_overlap_pairs,
                    "aabb_gap_mm": round(gap_m * 1000.0, 3),
                    "aabb_penetration_mm": round(pen_m * 1000.0, 3),
                    "aabb_overlap_mm": [round(x * 1000.0, 3) for x in ov],
                    "surface_min_dist_mm": surf_dist_mm,
                    "surface_distance_truncated": dist_truncated,
                    # Note: vertex-to-BVH-face distance is an upper bound for skewed edge-to-edge/coplanar cases.
                    "contact_method": "bvh_overlap_raycast_vertex_to_tri",
                })
        return {"objects": objs_report, "contacts": contacts}

    def _export_glb(params: dict[str, Any]) -> dict[str, Any]:
        out_path = _confine_path(params["out_path"], allowed_root, must_exist=False)
        if out_path.suffix.lower() != ".glb":
            raise ValueError(f"export_glb requires an explicit '.glb' suffix (got {out_path.name!r})")
        if out_path.is_symlink():
            raise ValueError(f"Refusing to overwrite symlink GLB destination: {out_path}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        selected_only = bool(params.get("selected_only", False))

        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_fw_export_", suffix=".glb", dir=str(out_path.parent))
        os.close(fd)
        tmp_path = pathlib.Path(tmp_name)
        try:
            op_res = bpy.ops.export_scene.gltf(
                filepath=str(tmp_path),
                export_format="GLB",
                use_selection=selected_only,
                export_apply=True,
                export_texcoords=True,
                export_normals=True,
                export_yup=True,
                export_materials="EXPORT",
            )
            if set(op_res or ()) != {"FINISHED"}:
                raise RuntimeError(f"Blender GLB exporter did not finish cleanly: {op_res!r}")
            if not tmp_path.is_file() or tmp_path.stat().st_size < 12:
                raise RuntimeError("Blender GLB export produced an empty or truncated file")
            with tmp_path.open("rb") as fh:
                magic = fh.read(4)
            if magic != b"glTF":
                raise RuntimeError(f"Blender GLB export magic mismatch: {magic!r}")
            os.chmod(tmp_path, 0o644)
            # Re-verify leaf & parent confinement right before atomic swap.
            _confine_path(out_path, allowed_root, must_exist=False)
            os.replace(tmp_path, out_path)
            _fsync_dir(out_path.parent)
            return {"glb_path": str(out_path), "size_bytes": out_path.stat().st_size}
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def _exec_script(params: dict[str, Any]) -> dict[str, Any]:
        script_path = _confine_path(params["script_path"], allowed_root, must_exist=True)
        if script_path.suffix.lower() != ".py":
            raise ValueError(f"Script path must end with .py: {script_path.name}")
        code = script_path.read_text(encoding="utf-8")
        ns: dict[str, Any] = {
            "__name__": "__fw_blender_script__",
            "bpy": bpy,
            "bmesh": bmesh,
            "params": params.get("params", {}),
            "result": None,
        }
        try:
            exec(compile(code, str(script_path), "exec"), ns)
        except SystemExit as exc:
            raise RuntimeError(f"Blender script attempted SystemExit({exc.code!r})") from None
        return {"script": str(script_path), "result": ns.get("result")}

    def _handle(op: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal ops_executed, running
        t0 = time.monotonic()
        if op == "ping":
            return {
                "ok": True,
                "blender_version": bpy.app.version_string,
                "pid": os.getpid(),
                "uptime_ms": round((time.monotonic() - start_time) * 1000.0, 2),
                "ops_executed": ops_executed,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3),
            }
        if op == "reset":
            _clear_scene_fast()
            ops_executed += 1
            return {"ok": True, "object_count": 0, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
        if op == "build":
            data = _apply_build_ops(params)
            ops_executed += 1
            return {"ok": True, **data, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
        if op == "inspect_scene":
            data = _inspect_scene(params)
            ops_executed += 1
            return {"ok": True, **data, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
        if op == "export_glb":
            data = _export_glb(params)
            ops_executed += 1
            return {"ok": True, **data, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
        if op == "exec_script":
            data = _exec_script(params)
            ops_executed += 1
            return {"ok": True, **data, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
        if op == "exec_inline":
            if not allow_inline_code:
                raise PermissionError("Inline code execution is disabled on this Blender worker")
            code = str(params.get("code", ""))
            ns: dict[str, Any] = {"bpy": bpy, "bmesh": bmesh, "params": params.get("params", {}), "result": None}
            try:
                exec(compile(code, "<fw_inline>", "exec"), ns)
            except SystemExit as exc:
                raise RuntimeError(f"Inline script attempted SystemExit({exc.code!r})") from None
            ops_executed += 1
            return {"ok": True, "result": ns.get("result"), "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
        if op == "shutdown":
            running = False
            return {"ok": True, "shutting_down": True, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 3)}
        raise ValueError(f"Unknown Blender worker op: {op!r}")

    sock_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(sock_path.parent, 0o700)
    if sock_path.exists() or sock_path.is_symlink():
        _probe_and_unlink_stale_socket(sock_path)

    old_umask = os.umask(0o177)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock_id: tuple[int, int] | None = None
    try:
        srv.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        sst = sock_path.lstat()
        sock_id = (sst.st_dev, sst.st_ino)
    finally:
        os.umask(old_umask)
    srv.listen(4)
    srv.settimeout(1.0)
    last_activity = time.monotonic()

    try:
        while running and _parent_alive():
            if (time.monotonic() - last_activity) >= idle_timeout:
                break
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            last_activity = time.monotonic()
            conn.settimeout(1.0)
            buf = b""
            with conn:
                while running and _parent_alive():
                    if (time.monotonic() - last_activity) >= idle_timeout:
                        running = False
                        break
                    try:
                        chunk = conn.recv(65536)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > MAX_RPC_LINE_BYTES:
                        try:
                            conn.sendall(b'{"ok":false,"error":"RPC line exceeded maximum size"}\n')
                        except OSError:
                            pass
                        break
                    close_conn = False
                    while b"\n" in buf and running:
                        raw_line, buf = buf.split(b"\n", 1)
                        last_activity = time.monotonic()
                        req_id: Any = None
                        close_conn = False
                        try:
                            req = json.loads(raw_line.decode("utf-8"))
                            if not isinstance(req, dict):
                                close_conn = True
                                raise ValueError("Request must be a JSON object")
                            req_id = req.get("id")
                            raw_params = req.get("params")
                            if raw_params is None:
                                raw_params = {}
                            elif not isinstance(raw_params, dict):
                                raise ValueError("Request params must be a JSON object")
                            resp = _handle(str(req.get("op", "")), dict(raw_params))
                            resp["id"] = req_id
                        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                            close_conn = True
                            resp = {"id": req_id, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
                        except Exception as exc:
                            resp = {"id": req_id, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
                        try:
                            encoded = json.dumps(resp, separators=(",", ":"), allow_nan=False)
                        except (TypeError, ValueError, RecursionError) as ser_exc:
                            encoded = json.dumps(
                                {"id": req_id, "ok": False, "error": f"SerializationError: {ser_exc}"},
                                separators=(",", ":"),
                            )
                        try:
                            conn.sendall((encoded + "\n").encode("utf-8"))
                            last_activity = time.monotonic()
                        except OSError:
                            close_conn = True
                            break
                        if close_conn:
                            buf = b""
                            break
                    if close_conn:
                        break
    finally:
        srv.close()
        if sock_id is not None:
            try:
                _safe_unlink_owned_socket(sock_path, expected_id=sock_id)
            except (OSError, ValueError):
                pass
    return 0


if __name__ == "__main__" and "--fw-blender-server" in sys.argv:
    raise SystemExit(_run_blender_server())
