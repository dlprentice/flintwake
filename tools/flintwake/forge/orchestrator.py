"""Multi-agent MCP session orchestrator & playable declarative vertical-slice Forge pipeline.

Hardened coordination guarantees:
  - Reuses `tools/flintwake/agent_cli.py::FlintwakeMcpClient` (19/23 MCP tools untouched).
  - Shares the GPU lock (`/var/tmp/godot-gpu.lock` or `/var/tmp/godot-igpu.lock`, each with a `.gate`) once the card has room;
    `shared_gpu_lock=False` takes it alone, for timings. Pins Intel
    Vulkan ICD when `gpu="intel"`, strips API keys & DISPLAY/WAYLAND_DISPLAY from child env,
    redirects stdout/stderr to bounded files (zero 64 KiB pipe deadlock), drains `--error-fd`
    continuously, and releases EVERY resource idempotently on startup or shutdown failure.
  - Synchronizes `scene_revision` from engine responses (engine starts at 1).
  - Preserves complete provenance & quarantine metadata across contract-keyed dedup clones,
    aborts before scene materialization if strict provenance fails, protects non-empty
    directories via `.flintwake_forge_project`, and builds an animated, interactive,
    audio-playing vertical slice with persistent QA artifacts.
"""
from __future__ import annotations

import fcntl
import fnmatch
import importlib.util
import json
import math
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from .memory import (
    AssetMemoryIndex,
    EmbeddingProvider,
    LocalHashEmbeddingProvider,
    compute_generation_fingerprint,
)
from .provenance import (
    ProvenanceRecord,
    make_asset_id,
    make_content_revision,
    read_provenance,
    sha256_file,
    sidecar_path_for,
    verify_asset_provenance,
    verify_directory_provenance,
    write_provenance,
)
from .providers import (
    AssetValidationError,
    BudgetConfig,
    BudgetLedger,
    ForgeError,
    OfflineOnlyError,
    ProviderResult,
    ProviderUnavailableError,
    asset_lock,
    atomic_write_bytes,
    is_offline_env,
    utc_now_iso,
    validate_asset_extension,
    validate_canonical_rel_path,
    validate_destination_path,
)
from .providers.audio import AudioProvider, ElevenLabsAudioProvider, create_audio_provider
from .providers.pbr import PBRMaterialResult, PBRProvider, TATAMI_EMPIRICAL_SOURCE_Y, create_pbr_provider
from .providers.visual import AstraMaxVisualProvider, NanoBanana3VisualProvider, VisualProvider, create_visual_provider
from .qa_gate import GeminiDecision2Adapter, LocalEvidenceBundle, VisualQARouter

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
TOOLS_DIR = REPO_ROOT / "tools" / "flintwake"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from agent_cli import FlintwakeMcpClient  # noqa: E402
from look import wait_for_room  # noqa: E402

NVIDIA_GPU_LOCK = pathlib.Path("/var/tmp/godot-gpu.lock")
INTEL_GPU_LOCK = pathlib.Path("/var/tmp/godot-igpu.lock")
VK_LAYERS_DIR = pathlib.Path("/var/tmp/flintwake-vk-layers/usr")
FORGE_PROJECT_MARKER = ".flintwake_forge_project"
SCENE_FILES = ("project.godot", "slice_manifest.json", "main.tscn", "main.gd")
MAX_ERROR_FD_LINE_BYTES = 2 * 1024 * 1024

AUDIO_KINDS = frozenset({"audio_voice", "audio_sfx", "audio_music"})
_STRIP_ENGINE_ENV = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN",
    "ANTHROPIC_API_KEY",
    "FLINTWAKE_ELEVENLABS_KEY_FILE",
)


def find_editor_binary(repo_root: pathlib.Path = REPO_ROOT) -> pathlib.Path:
    bins = list((repo_root / "bin").glob("godot.linuxbsd.editor.x86_64*.mono"))
    if not bins:
        raise ForgeError(f"Missing Flintwake editor binary under {repo_root / 'bin'}")
    bins.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return bins[0]


def _headless_engine_env(*, gpu: str = "nvidia", use_vk_layers: bool = False) -> dict[str, str]:
    env = os.environ.copy()
    for key in _STRIP_ENGINE_ENV:
        env.pop(key, None)
    if gpu == "intel":
        for icd in (
            "/usr/share/vulkan/icd.d/intel_icd.x86_64.json",
            "/usr/share/vulkan/icd.d/intel_icd.json",
        ):
            if os.path.isfile(icd):
                env["VK_DRIVER_FILES"] = icd
                env["VK_ICD_FILENAMES"] = icd
                break
    if use_vk_layers and VK_LAYERS_DIR.is_dir():
        env["VK_ADD_LAYER_PATH"] = str(VK_LAYERS_DIR / "share/vulkan/explicit_layer.d")
        env["LD_LIBRARY_PATH"] = os.pathsep.join(
            filter(None, [str(VK_LAYERS_DIR / "lib"), env.get("LD_LIBRARY_PATH")])
        )
    return env


def _wait_for_mcp_socket(
    sock_path: pathlib.Path,
    proc: subprocess.Popen[str],
    stdout_log: pathlib.Path,
    stderr_log: pathlib.Path,
    timeout: float = 25.0,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out = stdout_log.read_text(encoding="utf-8", errors="replace")[-2000:] if stdout_log.is_file() else ""
            err = stderr_log.read_text(encoding="utf-8", errors="replace")[-2000:] if stderr_log.is_file() else ""
            raise ForgeError(
                f"Flintwake exited early (rc={proc.returncode}) before opening {sock_path}\n"
                f"STDOUT:\n{out}\nSTDERR:\n{err}"
            )
        if sock_path.exists():
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.0)
            try:
                s.connect(str(sock_path))
                s.close()
                return
            except OSError:
                s.close()
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for Flintwake MCP socket {sock_path}")


class FlintwakeSession:
    """Managed offscreen Flintwake engine session over Unix-socket MCP with GPU lock & --error-fd drain."""

    def __init__(
        self,
        project_dir: pathlib.Path,
        *,
        editor_bin: pathlib.Path | None = None,
        run_dir: pathlib.Path | None = None,
        resolution: tuple[int, int] = (640, 360),
        fixed_fps: int = 60,
        gpu: str = "nvidia",  # "nvidia" | "intel"
        shared_gpu_lock: bool = True,
        no_write_project: bool = True,
        gpu_sync_validation: bool = False,
        isolated_xdg_dir: pathlib.Path | None = None,
        timeout: float = 20.0,
    ) -> None:
        if gpu not in ("nvidia", "intel"):
            raise ValueError(f"Unsupported gpu selector {gpu!r}; expected 'nvidia' or 'intel'")
        hidden = os.environ.get("VK_LOADER_DRIVERS_DISABLE", "")
        if gpu == "intel" and any(fnmatch.fnmatch("intel_icd.json", pattern.strip()) for pattern in hidden.split(",")):
            raise ForgeError(f"The Intel chip is not available here: its driver is switched off (VK_LOADER_DRIVERS_DISABLE={hidden})")
        self.project_dir = project_dir.resolve()
        self.editor_bin = editor_bin or find_editor_binary()
        self._owns_run_dir = run_dir is None
        self.run_dir = (
            run_dir.resolve()
            if run_dir is not None
            else pathlib.Path(tempfile.mkdtemp(prefix="fw_forge_sess_", dir="/var/tmp"))
        )
        self.resolution = resolution
        self.fixed_fps = fixed_fps
        self.gpu = gpu
        self.shared_gpu_lock = shared_gpu_lock
        self.no_write_project = no_write_project
        self.gpu_sync_validation = gpu_sync_validation
        if isolated_xdg_dir is not None and isolated_xdg_dir.is_symlink():
            raise ValueError(f"Symlink isolated_xdg_dir rejected: {isolated_xdg_dir}")
        self.isolated_xdg_dir = isolated_xdg_dir.resolve() if isolated_xdg_dir is not None else None
        self.timeout = timeout

        self._lock_fh: Any = None
        self._stdout_fh: Any = None
        self._stderr_fh: Any = None
        self._proc: subprocess.Popen[str] | None = None
        self._client: FlintwakeMcpClient | None = None
        self._err_records: list[dict[str, Any]] = []
        self._err_thread: threading.Thread | None = None
        self._err_reader_alive: bool = False
        self._err_lock = threading.Lock()
        self._call_lock = threading.RLock()
        self._scene_revision: int = 1
        self.sock_path = self.run_dir / "mcp.sock"
        self.journal_dir = self.run_dir / "journal"
        self.stdout_log = self.run_dir / "stdout.log"
        self.stderr_log = self.run_dir / "stderr.log"
        self.exit_code: int | None = None

    @property
    def scene_revision(self) -> int:
        return self._scene_revision

    @property
    def error_fd_records(self) -> list[dict[str, Any]]:
        with self._err_lock:
            return list(self._err_records)

    def error_fd_summary(self) -> dict[str, Any]:
        """Return authoritative terminal `run_summary` (or fail-closed missing summary if absent)."""
        recs = self.error_fd_records
        summaries = [r for r in recs if r.get("type") == "run_summary"]
        vk_hazards = [
            r for r in recs
            if r.get("type") == "vk_validation" and (r.get("severity") == "error" or r.get("is_sync_hazard"))
        ]
        if summaries:
            last_summary_idx = max(i for i, r in enumerate(recs) if r.get("type") == "run_summary")
            trailing_errs = [
                r for r in recs[last_summary_idx + 1 :]
                if str(r.get("level", r.get("severity", ""))).lower() == "error"
                or str(r.get("type", "")).lower() in ("error", "script", "shader", "raw_error_fd_truncated")
            ]
            s = dict(summaries[-1])
            s["summary_count"] = len(summaries)
            if len(summaries) > 1:
                # Aggregate worst-case counters so a later clean summary never conceals earlier errors!
                for k in ("errors", "shader_errors", "dropped_errors", "dropped_telemetry"):
                    vals = [
                        int(sm[k]) for sm in summaries
                        if isinstance(sm.get(k), int) and not isinstance(sm.get(k), bool)
                    ]
                    if vals:
                        s[k] = max(vals)
                if any(sm.get("clean_shutdown") is False for sm in summaries):
                    s["clean_shutdown"] = False
                if any(sm.get("render_valid") is False for sm in summaries):
                    s["render_valid"] = False
            s["vk_sync_hazards"] = len(vk_hazards)
            s["trailing_errors"] = len(trailing_errs)
            s["total_records"] = len(recs)
            s["reader_alive"] = self._err_reader_alive
            if "exit_code" not in s and self.exit_code is not None:
                s["exit_code"] = self.exit_code
            return s
        # Fail-closed when terminal run_summary is absent (e.g., SIGKILL / crash / live session).
        engine_errs = [
            r for r in recs
            if str(r.get("level", r.get("severity", ""))).lower() == "error"
            or str(r.get("type", "")).lower() in ("error", "script", "shader")
        ]
        return {
            "type": "missing_run_summary",
            "clean_shutdown": False,
            "exit_code": self.exit_code,
            "errors": len(engine_errs),
            "shader_errors": sum(1 for r in recs if str(r.get("type", "")).lower() == "shader"),
            "dropped_errors": None,
            "dropped_telemetry": None,
            "vk_sync_hazards": len(vk_hazards),
            "render_valid": None,
            "reader_alive": self._err_reader_alive,
            "total_records": len(recs),
        }

    def _drain_error_fd(self, read_fd: int) -> None:
        buf = b""
        try:
            while True:
                chunk = os.read(read_fd, 65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_ERROR_FD_LINE_BYTES and b"\n" not in buf:
                    with self._err_lock:
                        self._err_records.append({"type": "error", "level": "error", "message": "error_fd_line_overflow"})
                    buf = b""
                    continue
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    text = line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        rec = json.loads(text)
                    except json.JSONDecodeError:
                        rec = {"type": "raw_error_fd", "level": "warning", "message": text[:512]}
                    with self._err_lock:
                        self._err_records.append(rec)
            if buf.strip():
                with self._err_lock:
                    self._err_records.append({"type": "raw_error_fd_truncated", "level": "error", "message": buf.decode("utf-8", errors="replace")[:512]})
        finally:
            try:
                os.close(read_fd)
            except OSError:
                pass

    def start(self) -> "FlintwakeSession":
        err_r: int | None = None
        err_w: int | None = None
        try:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.run_dir, 0o700)
            if self.sock_path.exists():
                self.sock_path.unlink()

            lock_path = INTEL_GPU_LOCK if self.gpu == "intel" else NVIDIA_GPU_LOCK
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            if self.shared_gpu_lock and self.gpu == "nvidia":
                wait_for_room()
            self._lock_fh = lock_path.open("a")
            with open(f"{lock_path}.gate", "a") as gate:  # Whoever waits for the card holds the gate, so nobody overtakes.
                fcntl.flock(gate, fcntl.LOCK_EX)
                fcntl.flock(self._lock_fh, fcntl.LOCK_SH if self.shared_gpu_lock else fcntl.LOCK_EX)

            err_r, err_w = os.pipe()
            os.set_inheritable(err_w, True)
            self._err_thread = threading.Thread(target=self._drain_error_fd, args=(err_r,), daemon=True)
            self._err_thread.start()
            err_r = None  # Owned and closed by _drain_error_fd thread.

            self._stdout_fh = self.stdout_log.open("w", encoding="utf-8")
            self._stderr_fh = self.stderr_log.open("w", encoding="utf-8")

            cmd = [
                str(self.editor_bin),
                "--path", str(self.project_dir),
                "--display-driver", "offscreen",
                "--audio-driver", "Dummy",
                "--resolution", f"{self.resolution[0]}x{self.resolution[1]}",
                "--sim-clock",
                "--fixed-fps", str(self.fixed_fps),
                f"--error-fd={err_w}",
                f"--mcp-socket={self.sock_path}",
                "--mcp-paused",
                f"--agent-journal={self.journal_dir}",
            ]
            if self.no_write_project:
                cmd.append("--no-write-project")
            if self.gpu_sync_validation:
                cmd.append("--gpu-validation=sync")
            child_env = _headless_engine_env(gpu=self.gpu, use_vk_layers=self.gpu_sync_validation)
            if self.isolated_xdg_dir is not None:
                if self.isolated_xdg_dir.is_symlink():
                    raise ForgeError(f"Symlink isolated_xdg_dir rejected: {self.isolated_xdg_dir}")
                base_existed = self.isolated_xdg_dir.exists()
                self.isolated_xdg_dir.mkdir(parents=True, exist_ok=True)
                if not base_existed:
                    # Ensure newly created root is 0700 even under umask 0002 (matches godot_linuxbsd & 0022 check).
                    os.chmod(self.isolated_xdg_dir, 0o700)
                for sub in ("config", "data", "cache"):
                    sub_dir = self.isolated_xdg_dir / sub
                    if sub_dir.is_symlink():
                        raise ForgeError(f"Symlink XDG subdir rejected: {sub_dir}")
                    existed = sub_dir.exists()
                    sub_dir.mkdir(parents=True, exist_ok=True)
                    if not existed:
                        os.chmod(sub_dir, 0o700)
                cmd.extend(["--isolated-xdg", str(self.isolated_xdg_dir)])
                child_env["XDG_CONFIG_HOME"] = str(self.isolated_xdg_dir / "config")
                child_env["XDG_DATA_HOME"] = str(self.isolated_xdg_dir / "data")
                child_env["XDG_CACHE_HOME"] = str(self.isolated_xdg_dir / "cache")

            self._proc = subprocess.Popen(
                cmd,
                env=child_env,
                pass_fds=(err_w,),
                stdout=self._stdout_fh,
                stderr=self._stderr_fh,
                text=True,
                start_new_session=True,
            )
            os.close(err_w)
            err_w = None

            _wait_for_mcp_socket(
                self.sock_path, self._proc, self.stdout_log, self.stderr_log, timeout=max(25.0, self.timeout)
            )
            self._client = FlintwakeMcpClient(str(self.sock_path), timeout=self.timeout)
            self._client.connect()
            # Synchronize initial authoritative scene_revision from engine (starts at 1).
            info = self.scene_info()
            if isinstance(info.get("scene_revision"), int):
                self._scene_revision = int(info["scene_revision"])
            return self
        except BaseException:
            if err_w is not None:
                try:
                    os.close(err_w)
                except OSError:
                    pass
            if err_r is not None:
                try:
                    os.close(err_r)
                except OSError:
                    pass
            self.close()
            raise

    def close(self) -> None:
        # Outermost finally guarantees GPU flock is ALWAYS released even if earlier cleanup throws!
        try:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
                finally:
                    self._client = None

            if self._proc is not None:
                try:
                    if self._proc.poll() is None:
                        self._proc.send_signal(signal.SIGTERM)
                        try:
                            self.exit_code = self._proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            try:
                                os.killpg(self._proc.pid, signal.SIGKILL)
                            except OSError:
                                self._proc.kill()
                            self.exit_code = self._proc.wait(timeout=5)
                    else:
                        self.exit_code = self._proc.returncode
                finally:
                    self._proc = None

            for fh_attr in ("_stdout_fh", "_stderr_fh"):
                fh = getattr(self, fh_attr)
                if fh is not None:
                    try:
                        fh.close()
                    except Exception:
                        pass
                    finally:
                        setattr(self, fh_attr, None)

            if self._err_thread is not None:
                try:
                    self._err_thread.join(timeout=5.0)
                    self._err_reader_alive = self._err_thread.is_alive()
                finally:
                    self._err_thread = None
        finally:
            if self._lock_fh is not None:
                try:
                    fcntl.flock(self._lock_fh, fcntl.LOCK_UN)
                except Exception:
                    pass
                finally:
                    try:
                        self._lock_fh.close()
                    except Exception:
                        pass
                    self._lock_fh = None

            if self._owns_run_dir and self.run_dir.exists():
                shutil.rmtree(self.run_dir, ignore_errors=True)

    def __enter__(self) -> "FlintwakeSession":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Thread-safe serialized MCP tool call synchronizing authoritative engine `scene_revision`."""
        with self._call_lock:
            if self._client is None:
                raise ForgeError("FlintwakeSession is not connected")
            if expected_revision is not None and expected_revision != self._scene_revision:
                raise ForgeError(
                    f"Stale proposal rejected: expected scene_revision={expected_revision}, "
                    f"current={self._scene_revision}"
                )
            payload, is_error, _ = self._client.call_tool(name, arguments or {})
            if is_error:
                raise ForgeError(f"MCP tool {name} failed: {payload}")
            if isinstance(payload.get("scene_revision"), int):
                # Never let a stale capture_frame(step=0) roll authoritative scene_revision backward!
                rev = int(payload["scene_revision"])
                if rev > self._scene_revision:
                    self._scene_revision = rev
            elif name in ("node_set", "node_create", "node_delete", "scene_load", "snapshot_restore"):
                self._scene_revision += 1
            return payload

    def scene_info(self) -> dict[str, Any]:
        return self.call_tool("scene_info")

    def scene_tree(self, *, max_depth: int = 6, max_nodes: int = 200, root_path: str | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"max_depth": max_depth, "max_nodes": max_nodes}
        if root_path:
            args["root_path"] = root_path
        return self.call_tool("scene_tree", args)

    def node_inspect(self, path: str, *, include_defaults: bool = False) -> dict[str, Any]:
        return self.call_tool("node_inspect", {"path": path, "include_defaults": include_defaults})

    def node_set(self, path: str, props: dict[str, Any], *, expected_revision: int | None = None) -> dict[str, Any]:
        return self.call_tool("node_set", {"path": path, "set": props}, expected_revision=expected_revision)

    def node_create(
        self,
        *,
        class_name: str | None = None,
        name: str | None = None,
        parent_path: str | None = None,
        scene_path: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {}
        if class_name:
            args["class_name"] = class_name
        if name:
            args["name"] = name
        if parent_path:
            args["parent_path"] = parent_path
        if scene_path:
            args["scene_path"] = scene_path
        return self.call_tool("node_create", args)

    def node_delete(self, path: str) -> dict[str, Any]:
        return self.call_tool("node_delete", {"path": path})

    def snapshot_create(self, label: str = "") -> dict[str, Any]:
        return self.call_tool("snapshot_create", {"label": label} if label else {})

    def snapshot_restore(self, snapshot_id: str) -> dict[str, Any]:
        return self.call_tool("snapshot_restore", {"snapshot_id": snapshot_id})

    def snapshot_list(self) -> dict[str, Any]:
        return self.call_tool("snapshot_list")

    def step_frames(self, count: int = 1) -> dict[str, Any]:
        return self.call_tool("step_frames", {"count": int(count)})

    def input_inject(self, kind: str, **kwargs: Any) -> dict[str, Any]:
        return self.call_tool("input_inject", {"kind": kind, **kwargs})

    def capture_frame(
        self,
        *,
        step: int = 1,
        name: str | None = None,
        save_png: bool = True,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"step": int(step), "save_png": bool(save_png)}
        if name:
            args["name"] = name
        if width is not None:
            args["width"] = int(width)
        if height is not None:
            args["height"] = int(height)
        return self.call_tool("capture_frame", args)

    def visual_diff(
        self,
        ref: str,
        test: str,
        *,
        heatmap: str | None = None,
        overwrite: bool = False,
        ppd: float | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"ref": ref, "test": test, "overwrite": bool(overwrite)}
        if heatmap:
            args["heatmap"] = heatmap
        if ppd is not None:
            args["ppd"] = float(ppd)
        return self.call_tool("visual_diff", args)

    def scene_lint(self, **kwargs: Any) -> dict[str, Any]:
        return self.call_tool("scene_lint", kwargs)

    def diag_viewports(self) -> dict[str, Any]:
        return self.call_tool("diag_viewports")

    def render_pixel_probe(
        self,
        x: int,
        y: int,
        *,
        radius: int = 0,
        step: int = 0,
        max_hits: int = 8,
        viewport: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"x": int(x), "y": int(y), "radius": int(radius), "step": int(step), "max_hits": int(max_hits)}
        if viewport:
            args["viewport"] = viewport
        return self.call_tool("render_pixel_probe", args)

    def errors_tail(self, *, since_seq: int = 0, max_records: int = 64, clear: bool = False) -> dict[str, Any]:
        return self.call_tool("errors_tail", {"since_seq": int(since_seq), "max": int(max_records), "clear": bool(clear)})

    def trace_pixel_to_provenance(
        self,
        x: int,
        y: int,
        memory: AssetMemoryIndex,
        *,
        project_root: pathlib.Path,
        radius: int = 0,
        step: int = 0,
    ) -> dict[str, Any]:
        """Trace rendered pixel -> `flintwake_source` -> exact SQLite rev -> verified `*.provenance.json`."""
        probe = self.render_pixel_probe(x, y, radius=radius, step=step)
        traces: list[dict[str, Any]] = []
        for hit in probe.get("hits", []):
            src = str(hit.get("flintwake_source") or "")
            entry: dict[str, Any] = {
                "node_path": hit.get("node_path"),
                "flintwake_source": src,
                "ndc_depth": hit.get("ndc_depth"),
                "backfacing": hit.get("backfacing"),
                "memory_record": None,
                "provenance_verified": False,
                "provenance_errors": [],
            }
            if src:
                mem_row = memory.lookup_by_source(src, project_root=project_root)
                entry["memory_record"] = mem_row
                if mem_row is not None:
                    asset_file = project_root / mem_row["rel_path"]
                    ok, errs, rec = verify_asset_provenance(asset_file, project_root=project_root)
                    if ok and rec is not None:
                        if rec.flintwake_source != src or rec.sha256 != mem_row["sha256"]:
                            ok = False
                            errs.append(f"Provenance revision/SHA drift against probed URI {src}")
                    entry["provenance_verified"] = ok
                    entry["provenance_errors"] = errs
                    entry["asset_sha256"] = rec.sha256 if rec else None
                    entry["provenance_path"] = mem_row["provenance_path"]
            traces.append(entry)
        return {
            "x": x,
            "y": y,
            "pixel_rgba8": probe.get("pixel_rgba8"),
            "render_valid": probe.get("render_valid"),
            "stale_revision": probe.get("stale_revision"),
            "truncated": probe.get("truncated"),
            "budget_truncated": probe.get("budget_truncated"),
            "hit_count": probe.get("hit_count", 0),
            "traces": traces,
        }


# ---------------------------------------------------------------------------
# Optional google-antigravity Python SDK adapter (explicitly gated)
# ---------------------------------------------------------------------------

class AntigravitySDKAdapter:
    """Optional `google-antigravity` Python SDK orchestration adapter paired with `BudgetConfig`."""

    def __init__(self, budget: BudgetLedger | None = None) -> None:
        self.budget = budget or BudgetLedger(BudgetConfig())

    @staticmethod
    def is_available() -> bool:
        return importlib.util.find_spec("google_antigravity") is not None

    def plan_workflow(self, slice_spec: dict[str, Any]) -> dict[str, Any]:
        """Build a declarative multi-agent Forge execution plan (usable offline or via SDK)."""
        assets = slice_spec.get("assets", [])
        return {
            "sdk_installed": self.is_available(),
            "offline_only": self.budget.config.offline_only or is_offline_env(),
            "budget_max_usd": self.budget.config.max_usd,
            "budget_remaining_usd": round(self.budget.remaining_usd, 4),
            "stages": [
                {"name": "memory_dedup_check", "assets": len(assets)},
                {"name": "tier2_asset_forge", "visual": sum(1 for a in assets if a.get("kind") not in AUDIO_KINDS), "audio": sum(1 for a in assets if a.get("kind") in AUDIO_KINDS)},
                {"name": "provenance_quarantine_verify", "strict": True},
                {"name": "scene_materialize_and_render", "mcp_socket": True},
                {"name": "qa_hard_veto_and_baku_rollback", "local_veto": True},
            ],
        }

    def dispatch(self, slice_spec: dict[str, Any], *, estimated_max_usd: float = 0.05) -> dict[str, Any]:
        """Dispatch through `google-antigravity` SDK if installed & budgeted; fail-closed offline."""
        if self.budget.config.offline_only or is_offline_env():
            raise OfflineOnlyError("AntigravitySDKAdapter.dispatch blocked in offline_only mode")
        if not self.is_available():
            raise ProviderUnavailableError(
                "Optional package 'google_antigravity' is not installed on this host; use ForgeOrchestrator directly."
            )
        res = self.budget.reserve("google_antigravity", "dispatch_workflow", estimated_max_usd, is_paid_api=True)
        dispatched = False
        try:
            sdk = importlib.import_module("google_antigravity")
            runner = getattr(sdk, "run_workflow", None)
            if not callable(runner):
                raise ProviderUnavailableError("Installed 'google_antigravity' package lacks callable run_workflow()")
            dispatched = True
            out = runner(self.plan_workflow(slice_spec))
            self.budget.reconcile(res, actual_usd=estimated_max_usd, failed=False)
            return {"status": "dispatched", "sdk_result": out}
        except BaseException:
            self.budget.reconcile(res, failed=True, uncertain=dispatched)
            raise


# ---------------------------------------------------------------------------
# Declarative Playable Vertical-Slice Forge Orchestrator
# ---------------------------------------------------------------------------

def _escape_godot_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", " ")


class ForgeOrchestrator:
    """End-to-end Phase 3 Forge coordinator: spec -> assets + provenance -> SQLite dedup -> playable render -> QA."""

    def __init__(
        self,
        *,
        offline: bool = True,
        visual_provider: VisualProvider | None = None,
        audio_provider: AudioProvider | None = None,
        pbr_provider: PBRProvider | None = None,
        visual_registry: dict[str, VisualProvider] | None = None,
        embedder: EmbeddingProvider | None = None,
        budget: BudgetLedger | None = None,
        qa_router: VisualQARouter | None = None,
    ) -> None:
        self.offline = offline or is_offline_env()
        self.budget = budget or BudgetLedger(BudgetConfig(offline_only=self.offline))
        self.visual_provider = visual_provider or create_visual_provider("auto", offline=self.offline, budget=self.budget)
        self.audio_provider = audio_provider or create_audio_provider("auto", offline=self.offline, budget=self.budget)
        self.embedder = embedder or LocalHashEmbeddingProvider()
        self.pbr_provider = pbr_provider or create_pbr_provider(
            "auto", offline=self.offline, budget=self.budget, embedder=self.embedder
        )

        if self.offline:
            for label, comp in (
                ("visual_provider", self.visual_provider),
                ("audio_provider", self.audio_provider),
                ("pbr_provider", self.pbr_provider),
                ("embedder", self.embedder),
            ):
                if not getattr(comp, "supports_offline", False):
                    raise OfflineOnlyError(f"Injected online {label} ({type(comp).__name__}) rejected in offline mode")
            if visual_registry:
                for kind_k, vp_k in visual_registry.items():
                    if not getattr(vp_k, "supports_offline", False):
                        raise OfflineOnlyError(
                            f"Injected online visual_registry[{kind_k!r}] ({type(vp_k).__name__}) rejected in offline mode"
                        )
            if qa_router is not None and qa_router.mode != "offline":
                raise OfflineOnlyError(f"Injected online qa_router (mode={qa_router.mode!r}) rejected in offline mode")

        if visual_registry is not None:
            self.visual_registry = dict(visual_registry)
        elif self.offline:
            self.visual_registry = {}
        else:
            # Capability-by-kind registry for online slices (raster -> NanoBanana3, shaders -> AstraMax, etc.).
            self.visual_registry = {
                "shader": create_visual_provider("astra", offline=False, budget=self.budget),
                "ui_spec": create_visual_provider("astra", offline=False, budget=self.budget),
                "mesh": create_visual_provider("gamefactory_3a", offline=False, budget=self.budget),
                "rig": create_visual_provider("unirig", offline=False, budget=self.budget),
                "motion_clip": create_visual_provider("kimodo", offline=False, budget=self.budget),
            }

        if qa_router is not None:
            self.qa_router = qa_router
        elif self.offline:
            self.qa_router = VisualQARouter(mode="offline")
        else:
            self.qa_router = VisualQARouter(
                mode="shadow",
                decision_adapter=GeminiDecision2Adapter(budget=self.budget),
            )

    def _provider_for_kind(self, kind: str) -> VisualProvider:
        return self.visual_registry.get(kind, self.visual_provider)

    def generate_pbr_material(
        self,
        input_image: pathlib.Path,
        output_dir: pathlib.Path,
        *,
        project_root: pathlib.Path,
        stem: str | None = None,
        memory_db_path: pathlib.Path | None = None,
        tile_x: bool = True,
        tile_y: bool = True,
        pack_orm: bool = False,
        normal_source_y: str = TATAMI_EMPIRICAL_SOURCE_Y,
        normal_target_y: str = "up",
        tags: list[str] | None = None,
        dry_run: bool = False,
    ) -> PBRMaterialResult:
        """Generate (or retrieve from SQLite cache) a Comfy-Tatami 5-map PBR set (+ optional ORM)."""
        root = project_root.resolve()
        db_path = memory_db_path or (root / ".forge_memory.sqlite")
        return self.pbr_provider.generate_pbr_set(
            input_image,
            output_dir,
            stem=stem,
            project_root=root,
            memory_db_path=db_path,
            tile_x=tile_x,
            tile_y=tile_y,
            pack_orm=pack_orm,
            normal_source_y=normal_source_y,
            normal_target_y=normal_target_y,
            tags=tags,
            dry_run=dry_run,
        )

    def _guard_output_dir(self, project_dir: pathlib.Path, *, overwrite_project: bool = False) -> pathlib.Path:
        # Check symlink BEFORE .resolve() so symlinked project_dir is always caught!
        if project_dir.is_symlink():
            raise AssetValidationError(f"Refusing symlink project_dir: {project_dir}")
        if project_dir.exists() and not project_dir.is_dir():
            raise AssetValidationError(f"Output path exists and is not a directory: {project_dir}")
        if project_dir.is_dir():
            marker = project_dir / FORGE_PROJECT_MARKER
            if marker.is_symlink():
                raise AssetValidationError(f"Refusing symlink Forge project marker: {marker}")
            valid_marker = False
            if marker.is_file():
                try:
                    mtxt = marker.read_text(encoding="utf-8")
                    valid_marker = mtxt.startswith("flintwake-forge-project\n")
                except OSError:
                    valid_marker = False
            existing = [p for p in project_dir.iterdir() if p.name not in (FORGE_PROJECT_MARKER, ".forge_locks")]
            if existing and not valid_marker and not overwrite_project:
                raise AssetValidationError(
                    f"Refusing to write into non-empty non-Forge directory {project_dir} "
                    f"(missing valid {FORGE_PROJECT_MARKER}; pass overwrite_project=True to override)"
                )
        project_dir.mkdir(parents=True, exist_ok=True)
        resolved = project_dir.resolve()
        marker_file = resolved / FORGE_PROJECT_MARKER
        if marker_file.is_symlink():
            raise AssetValidationError(f"Refusing symlink Forge project marker: {marker_file}")
        if not marker_file.is_file() or not marker_file.read_text(encoding="utf-8", errors="ignore").startswith("flintwake-forge-project\n"):
            atomic_write_bytes(
                marker_file,
                f"flintwake-forge-project\ncreated={utc_now_iso()}\n".encode("utf-8"),
                project_root=resolved,
            )
        return resolved

    @staticmethod
    def _own_files(project_dir: pathlib.Path) -> dict[str, str]:
        """The checksums of the scene files as Forge wrote them."""
        lines = (project_dir / FORGE_PROJECT_MARKER).read_text(encoding="utf-8").splitlines()
        return {name: digest for digest, _, name in (line.partition("  ") for line in lines) if name}

    def _write_own_file(self, project_dir: pathlib.Path, name: str, data: bytes) -> None:
        atomic_write_bytes(project_dir / name, data, project_root=project_dir)
        own = self._own_files(project_dir) | {name: sha256_file(project_dir / name)}
        marker = project_dir / FORGE_PROJECT_MARKER
        head = [line for line in marker.read_text(encoding="utf-8").splitlines() if "  " not in line]
        atomic_write_bytes(marker, "\n".join([*head, *(f"{digest}  {file}" for file, digest in own.items()), ""]).encode("utf-8"), project_root=project_dir)

    def _refuse_to_replace_other_work(self, spec: dict[str, Any], project_dir: pathlib.Path) -> None:
        """Only what Forge made, and nobody has changed since, may be replaced without asking. A placeholder replaces only placeholders."""
        own = self._own_files(project_dir)
        changed = [name for name in SCENE_FILES if (project_dir / name).is_file() and own.get(name) != sha256_file(project_dir / name)]
        for item in spec.get("assets", []):
            path = project_dir / str(item["path"])
            if path.is_symlink() or not path.is_file():
                continue
            made = read_provenance(path) if sidecar_path_for(path).is_file() else None
            provider = self._effective_provider_model(str(item["kind"]), dict(item.get("options") or {}), None, None)[0]
            if made is None or made.sha256 != sha256_file(path) or (provider.startswith("offline_mock") and not made.provider.startswith("offline_mock")):
                changed.append(str(item["path"]))
        if changed:
            raise AssetValidationError(
                f"{', '.join(changed)} in {project_dir}: not made by Forge, changed since, or real work that a placeholder would replace. "
                "Use another folder, or --overwrite-project (overwrite_project=True) to replace them."
            )

    def _effective_provider_model(self, kind: str, opts: dict[str, Any], width: int | None, height: int | None) -> tuple[str, str]:
        if kind in AUDIO_KINDS:
            ap = self.audio_provider
            if isinstance(ap, ElevenLabsAudioProvider):
                if kind == "audio_sfx":
                    return ap.provider_id, ap.sfx_model
                if kind == "audio_music":
                    return ap.provider_id, ap.music_model
            return ap.provider_id, ap.default_model
        vp = self._provider_for_kind(kind)
        if isinstance(vp, NanoBanana3VisualProvider):
            route = vp.select_route(kind, opts, width=int(width or 1024), height=int(height or 1024))
            return vp.provider_id, (vp.default_model if route == "gemini_api" else "agy-builtin-unreported")
        if isinstance(vp, AstraMaxVisualProvider):
            return vp.provider_id, f"{vp.default_model}:{vp.reasoning_effort}"
        return vp.provider_id, vp.default_model

    def build_assets(
        self,
        spec: dict[str, Any],
        project_dir: pathlib.Path,
        *,
        memory_db_path: pathlib.Path | None = None,
        allow_semantic_reuse: bool = False,
        dedup_threshold: float = 0.97,
        overwrite_project: bool = False,
    ) -> dict[str, Any]:
        """Generate or contract-compatible dedup all assets declared in `spec` with verified sidecars."""
        # Guard unresolved project_dir BEFORE .resolve() so symlinked dirs cannot bypass the check!
        project_dir = self._guard_output_dir(project_dir, overwrite_project=overwrite_project)
        db_path = memory_db_path or (project_dir / ".forge_memory.sqlite")
        default_seed = spec.get("seed", 42)
        built: dict[str, dict[str, Any]] = {}
        dedup_hits = 0
        generated_count = 0

        RESERVED_PROJECT_FILES = frozenset({
            "project.godot",
            "main.tscn",
            "main.gd",
            "slice_manifest.json",
            "override.cfg",
            FORGE_PROJECT_MARKER,
        })
        seen_ids: set[str] = set()
        seen_paths: set[str] = set()
        for item in spec.get("assets", []):
            aid = str(item["id"])
            kind = str(item["kind"])
            rel_path = validate_canonical_rel_path(str(item["path"]))
            if aid in seen_ids:
                raise AssetValidationError(f"Duplicate asset id in slice spec: {aid!r}")
            if rel_path in seen_paths:
                raise AssetValidationError(f"Duplicate asset path in slice spec: {rel_path!r}")
            if pathlib.PurePosixPath(rel_path).name in RESERVED_PROJECT_FILES:
                raise AssetValidationError(f"Asset path collides with reserved project file: {rel_path!r}")
            validate_asset_extension(kind, pathlib.Path(rel_path))
            seen_ids.add(aid)
            seen_paths.add(rel_path)
        if not overwrite_project:
            self._refuse_to_replace_other_work(spec, project_dir)

        with AssetMemoryIndex(db_path, embedder=self.embedder) as mem:
            for item in spec.get("assets", []):
                aid = str(item["id"])
                kind = str(item["kind"])
                raw_rel = str(item["path"])
                rel_path = validate_canonical_rel_path(raw_rel)
                target_path = validate_destination_path(project_dir / rel_path, project_root=project_dir)

                prompt = str(item.get("prompt", f"Flintwake forge asset {aid}"))
                seed = item.get("seed", default_seed)
                tags = [str(t) for t in item.get("tags", [])]
                opts = dict(item.get("options") or {})
                if "size" in item:
                    opts["size"] = item["size"]
                RASTER_PIXEL_KINDS = frozenset({"texture", "albedo", "normal_map", "depth_map", "mask"})
                ALPHA_TEXTURE_KINDS = frozenset({"texture", "albedo"})
                expected_min_max_dim: int | None = None
                expected_max_dim: int | None = None
                expected_explicit_dims: tuple[int, int] | None = None
                sem_width: int | None = None
                sem_height: int | None = None
                if kind in RASTER_PIXEL_KINDS:
                    raw_sz = opts.get("image_size")
                    req_sz_str = ""
                    m_sz = None
                    if raw_sz is not None:
                        import re as _re
                        s_raw = str(raw_sz).strip()
                        if s_raw:
                            u_raw = s_raw.upper()
                            m_sz = _re.fullmatch(r"(\d{1,5})X(\d{1,5})", u_raw)
                            if u_raw in ("1K", "2K", "4K", "8K"):
                                req_sz_str = u_raw
                                opts["image_size"] = u_raw
                            elif m_sz:
                                req_sz_str = u_raw
                                opts["image_size"] = f"{int(m_sz.group(1))}x{int(m_sz.group(2))}"
                            else:
                                raise AssetValidationError(f"Invalid options.image_size: {raw_sz!r}")
                        else:
                            opts.pop("image_size", None)
                    elif "image_size" in opts:
                        opts.pop("image_size", None)
                    caller_floor = 0
                    if "_min_max_dim" in opts and opts["_min_max_dim"] is not None:
                        caller_min = opts["_min_max_dim"]
                        if isinstance(caller_min, bool) or not isinstance(caller_min, int) or caller_min <= 0:
                            raise AssetValidationError(f"Invalid options._min_max_dim: {caller_min!r}")
                        caller_floor = int(caller_min)
                    caller_exp_dims: tuple[int, int] | None = None
                    if "expected_dims" in opts:
                        raw_ed = opts["expected_dims"]
                        if raw_ed is None:
                            raise AssetValidationError("options.expected_dims cannot be explicitly null")
                        if not isinstance(raw_ed, (list, tuple)) or len(raw_ed) != 2 or any(isinstance(x, bool) or not isinstance(x, int) or x <= 0 for x in raw_ed):
                            raise AssetValidationError(f"Invalid options.expected_dims: {raw_ed!r}")
                        caller_exp_dims = (int(raw_ed[0]), int(raw_ed[1]))
                    if m_sz:
                        width, height = int(m_sz.group(1)), int(m_sz.group(2))
                        if max(width, height) > 8192 or width <= 0 or height <= 0:
                            raise AssetValidationError(f"Requested image_size={req_sz_str!r} outside valid 1..8192px range")
                        if caller_exp_dims is not None and caller_exp_dims != (width, height):
                            raise AssetValidationError(
                                f"Contradictory image_size={req_sz_str!r} and expected_dims={caller_exp_dims!r}"
                            )
                        sem_width, sem_height = width, height
                        expected_explicit_dims = (width, height)
                    elif req_sz_str in ("1K", "2K", "4K", "8K"):
                        _tier_nom = {"1K": 1024, "2K": 2048, "4K": 4096, "8K": 8192}[req_sz_str]
                        _tier_floor = {"1K": 1024, "2K": 1536, "4K": 3072, "8K": 6144}[req_sz_str]
                        _tier_max = {"1K": 1408, "2K": 2816, "4K": 5632, "8K": 8192}[req_sz_str]
                        if caller_floor > _tier_max:
                            raise AssetValidationError(
                                f"Impossible image_size={req_sz_str!r} (max {_tier_max}px) and _min_max_dim={caller_floor}"
                            )
                        expected_min_max_dim = max(caller_floor, _tier_floor)
                        expected_max_dim = _tier_max
                        if caller_exp_dims is not None and (max(caller_exp_dims) < expected_min_max_dim or max(caller_exp_dims) > _tier_max):
                            raise AssetValidationError(
                                f"Contradictory image_size={req_sz_str!r} (range {expected_min_max_dim}..{_tier_max}px) and expected_dims={caller_exp_dims!r}"
                            )
                        width = int(item.get("width", _tier_nom))
                        height = int(item.get("height", _tier_nom))
                        sem_width = int(item["width"]) if "width" in item else None
                        sem_height = int(item["height"]) if "height" in item else None
                        if caller_exp_dims is not None:
                            expected_explicit_dims = caller_exp_dims
                    else:
                        width = int(item.get("width", 128))
                        height = int(item.get("height", 128))
                        sem_width, sem_height = width, height
                        # Mirror NanoBanana3VisualProvider (>1344 enforces exact WxH!) so cached 32x32 cannot satisfy 2048x2048!
                        if max(width, height) > 1344:
                            if max(width, height) > 8192:
                                raise AssetValidationError(f"Requested dimensions {(width, height)!r} exceed decoder ceiling 8192px")
                            if caller_exp_dims is not None and caller_exp_dims != (width, height):
                                raise AssetValidationError(
                                    f"Contradictory dimensions {(width, height)!r} and expected_dims={caller_exp_dims!r}"
                                )
                            expected_explicit_dims = (width, height)
                        elif caller_exp_dims is not None:
                            if max(caller_exp_dims) > 1344:
                                raise AssetValidationError(
                                    f"Impossible 1K-class dimensions {(width, height)!r} without image_size and expected_dims={caller_exp_dims!r}"
                                )
                            expected_explicit_dims = caller_exp_dims
                    if caller_floor > 0:
                        if caller_floor > 8192:
                            raise AssetValidationError(f"Requested _min_max_dim={caller_floor} exceeds decoder ceiling 8192px")
                        expected_min_max_dim = max(expected_min_max_dim or 0, caller_floor)
                        if expected_explicit_dims is not None and max(expected_explicit_dims) < expected_min_max_dim:
                            raise AssetValidationError(
                                f"Contradictory _min_max_dim={expected_min_max_dim} and expected_dims={expected_explicit_dims!r}"
                            )
                elif kind == "svg":
                    width = int(item.get("width", 128))
                    height = int(item.get("height", 128))
                else:
                    width = int(item["width"]) if "width" in item else None
                    height = int(item["height"]) if "height" in item else None
                if kind == "audio_voice":
                    duration_sec = float(item["duration_sec"]) if "duration_sec" in item else None
                elif kind == "audio_sfx":
                    duration_sec = float(item.get("duration_sec", 0.6))
                elif kind == "audio_music":
                    duration_sec = float(item.get("duration_sec", 1.5))
                else:
                    duration_sec = None

                # Resolve effective voice identity (.strip() BEFORE fallback so whitespace-only voice_id doesn't skip default!)
                effective_voice_id: str | None = None
                if kind == "audio_voice":
                    for cand_v in (opts.get("voice"), opts.get("voice_id"), getattr(self.audio_provider, "default_voice_id", None)):
                        if isinstance(cand_v, str) and cand_v.strip():
                            effective_voice_id = cand_v.strip()
                            break

                prov_id, model_id = self._effective_provider_model(kind, opts, width, height)
                input_hashes: list[str] = []
                for ref_k in ("mask", "height_map_path", "input_mesh", "output_schema"):
                    if opts.get(ref_k):
                        rp = (project_dir / str(opts[ref_k])).resolve()
                        if rp.is_file():  # Also outside the project. Only the content goes into the fingerprint, not the path.
                            input_hashes.append(f"{ref_k}:{sha256_file(rp)}")
                for list_k in ("inputs", "images"):
                    for idx_r, ref_in in enumerate(opts.get(list_k, [])):
                        rp = (project_dir / str(ref_in)).resolve()
                        if rp.is_file():  # Also outside the project. Only the content goes into the fingerprint, not the path.
                            input_hashes.append(f"{list_k}[{idx_r}]:{sha256_file(rp)}")

                coord_contract: dict[str, Any] = {}
                if kind == "normal_map":
                    coord_contract = {
                        "space": str(opts.get("space", "tangent")),
                        "y": str(opts.get("y_convention", "up")),
                    }
                elif kind == "depth_map":
                    coord_contract = {
                        "near": float(opts.get("near", 0.1)),
                        "far": float(opts.get("far", 100.0)),
                        "encoding": str(opts.get("encoding", "linear")),
                        "near_is_white": bool(opts.get("near_is_white", True)),
                        "units": str(opts.get("units", "meters")),
                    }

                fp_opts = dict(opts)
                if effective_voice_id:
                    fp_opts["effective_voice_id"] = effective_voice_id

                fingerprint = compute_generation_fingerprint(
                    asset_kind=kind,
                    provider=prov_id,
                    model=model_id,
                    prompt=prompt,
                    seed=seed,
                    width=width,
                    height=height,
                    duration_sec=duration_sec,
                    output_ext=target_path.suffix.lower(),
                    input_hashes=input_hashes,
                    options=fp_opts,
                    coordinate_contract=coord_contract,
                )

                from .provenance import sha256_bytes
                expected_prompt_sha = sha256_bytes(prompt.encode("utf-8"))

                # Scope alpha/cutout contract checks strictly to PNG texture destinations validated by `validate_png_texture()`!
                is_png_alpha_target = (kind in ALPHA_TEXTURE_KINDS) and (target_path.suffix.lower() == ".png")
                req_cutout = is_png_alpha_target and bool(
                    opts.get("require_cutout", False) or opts.get("background") == "transparent"
                )
                req_alpha = is_png_alpha_target and bool(opts.get("require_alpha", False) or req_cutout)
                hit = mem.find_dedup_hit(
                    prompt,
                    kind,
                    generation_fingerprint=fingerprint,
                    provider=prov_id,
                    model=model_id,
                    tags=tags,
                    project_root=project_dir,
                    min_similarity=dedup_threshold,
                    allow_semantic_reuse=allow_semantic_reuse,
                    verify_on_disk=True,
                    expected_ext=target_path.suffix.lower(),
                    expected_width=sem_width,
                    expected_height=sem_height,
                    expected_explicit_dims=expected_explicit_dims,
                    expected_min_max_dim=expected_min_max_dim,
                    expected_max_dim=expected_max_dim,
                    expected_duration_sec=duration_sec,
                    expected_seed=seed,
                    expected_require_alpha=req_alpha,
                    expected_require_cutout=req_cutout,
                    expected_coordinate_contract=coord_contract or None,
                    expected_voice_id=effective_voice_id,
                    expected_prompt_sha256=expected_prompt_sha,
                )
                if hit is not None:
                    hit_path = validate_destination_path(project_dir / hit.rel_path, project_root=project_dir)
                    if target_path != hit_path:
                        if hit_path.suffix.lower() != target_path.suffix.lower():
                            raise AssetValidationError(
                                f"Dedup extension mismatch: {hit_path.suffix} != {target_path.suffix}"
                            )
                        # Lock source under asset_lock while verifying SHA, fingerprint, AND full live contract metadata
                        # so concurrent same-bytes metadata replacement (e.g. depth range/seed) can NEVER slip through!
                        from .memory import record_matches_contract
                        with asset_lock(hit_path, project_root=project_dir):
                            ok_src, src_errs, src_rec = verify_asset_provenance(hit_path, project_root=project_dir)
                            if (
                                not ok_src
                                or src_rec is None
                                or src_rec.sha256 != hit.sha256
                                or (hit.match_type == "exact_fingerprint" and src_rec.generation_fingerprint != fingerprint)
                                or not record_matches_contract(
                                    src_rec,
                                    asset_kind=kind,
                                    provider=prov_id,
                                    model=model_id,
                                    exact_match=(hit.match_type == "exact_fingerprint"),
                                    expected_width=sem_width,
                                    expected_height=sem_height,
                                    expected_explicit_dims=expected_explicit_dims,
                                    expected_min_max_dim=expected_min_max_dim,
                                    expected_max_dim=expected_max_dim,
                                    expected_duration_sec=duration_sec,
                                    expected_seed=seed,
                                    expected_require_alpha=req_alpha,
                                    expected_require_cutout=req_cutout,
                                    expected_coordinate_contract=coord_contract or None,
                                    expected_voice_id=effective_voice_id,
                                    expected_prompt_sha256=expected_prompt_sha,
                                    asset_path=hit_path,
                                )
                            ):
                                hit = None
                            else:
                                src_bytes = hit_path.read_bytes()
                                new_sha = sha256_file(hit_path)
                        if hit is not None and src_rec is not None:
                            dedup_hits += 1
                            new_rel = target_path.relative_to(project_dir).as_posix()
                            cloned = ProvenanceRecord(
                                asset_path=new_rel,
                                asset_kind=src_rec.asset_kind,
                                asset_id=make_asset_id(new_rel, src_rec.asset_kind),
                                revision=make_content_revision(new_sha),
                                sha256=new_sha,
                                size_bytes=len(src_bytes),
                                tier=src_rec.tier,
                                license=src_rec.license,
                                output_rights=src_rec.output_rights,
                                attribution=src_rec.attribution,
                                weights_license=src_rec.weights_license,
                                provider=src_rec.provider,
                                model=src_rec.model,
                                prompt=src_rec.prompt,
                                prompt_redacted=src_rec.prompt_redacted,
                                prompt_sha256=src_rec.prompt_sha256,
                                seed=src_rec.seed,
                                dims=dict(src_rec.dims),
                                coordinate_contract=dict(src_rec.coordinate_contract),
                                validation_metrics=dict(src_rec.validation_metrics),
                                source_inputs=list(src_rec.source_inputs) + [
                                    {
                                        "rel_path": src_rec.asset_path,
                                        "asset_id": src_rec.asset_id,
                                        "revision": src_rec.revision,
                                        "sha256": src_rec.sha256,
                                        "reuse_match_type": hit.match_type,
                                    }
                                ],
                                tags=sorted(set(src_rec.tags) | set(tags)),
                                parameters=dict(src_rec.parameters),
                                process_boundary=dict(src_rec.process_boundary) if src_rec.process_boundary is not None else None,
                                # Preserve source fingerprint on semantic reuse (never mislabel semantic clone as exact match!).
                                generation_fingerprint=fingerprint if hit.match_type == "exact_fingerprint" else src_rec.generation_fingerprint,
                            )
                            from .provenance import publish_asset_and_sidecar
                            with tempfile.TemporaryDirectory(prefix="fw_clone_") as ctmp:
                                staged_clone = pathlib.Path(ctmp) / target_path.name
                                staged_clone.write_bytes(src_bytes)
                                sidecar = publish_asset_and_sidecar(
                                    staged_clone, src_bytes, target_path, cloned, project_root=project_dir
                                )
                            mem.index_asset(target_path, cloned, provenance_path=sidecar, project_root=project_dir)
                            built[aid] = {
                                "id": aid,
                                "asset_id": cloned.asset_id,
                                "revision": cloned.revision,
                                "flintwake_source": cloned.flintwake_source,
                                "rel_path": cloned.asset_path,
                                "sha256": cloned.sha256,
                                "kind": kind,
                                "coordinate_contract": cloned.coordinate_contract,
                                "reused_from_memory": True,
                                "dedup_match": hit.to_dict(),
                                "provenance_path": str(sidecar),
                            }
                            continue
                    else:
                        # Lock & re-verify same-path reuse under asset_lock (SHA, fingerprint, AND full live contract!)
                        # so concurrent replacement with identical bytes / changed seed or depth range cannot pass!
                        from .memory import record_matches_contract
                        with asset_lock(hit_path, project_root=project_dir):
                            ok_same, _same_errs, src_rec = verify_asset_provenance(hit_path, project_root=project_dir)
                            if (
                                not ok_same
                                or src_rec is None
                                or src_rec.sha256 != hit.sha256
                                or (hit.match_type == "exact_fingerprint" and src_rec.generation_fingerprint != fingerprint)
                                or not record_matches_contract(
                                    src_rec,
                                    asset_kind=kind,
                                    provider=prov_id,
                                    model=model_id,
                                    exact_match=(hit.match_type == "exact_fingerprint"),
                                    expected_width=sem_width,
                                    expected_height=sem_height,
                                    expected_explicit_dims=expected_explicit_dims,
                                    expected_min_max_dim=expected_min_max_dim,
                                    expected_max_dim=expected_max_dim,
                                    expected_duration_sec=duration_sec,
                                    expected_seed=seed,
                                    expected_require_alpha=req_alpha,
                                    expected_require_cutout=req_cutout,
                                    expected_coordinate_contract=coord_contract or None,
                                    expected_voice_id=effective_voice_id,
                                    expected_prompt_sha256=expected_prompt_sha,
                                    asset_path=hit_path,
                                )
                            ):
                                hit = None
                        if hit is not None and src_rec is not None:
                            dedup_hits += 1
                            built[aid] = {
                                "id": aid,
                                "asset_id": src_rec.asset_id,
                                "revision": src_rec.revision,
                                "flintwake_source": src_rec.flintwake_source,
                                "rel_path": src_rec.asset_path,
                                "sha256": src_rec.sha256,
                                "kind": kind,
                                "coordinate_contract": src_rec.coordinate_contract,
                                "reused_from_memory": True,
                                "dedup_match": hit.to_dict(),
                                "provenance_path": hit.provenance_path,
                            }
                            continue

                generated_count += 1
                result: ProviderResult
                if kind == "audio_voice":
                    result = self.audio_provider.generate_voice(
                        prompt,
                        target_path,
                        project_root=project_dir,
                        voice=effective_voice_id,
                        style=str(opts["style"]) if opts.get("style") else None,
                        seed=seed,
                        tags=tags,
                        generation_fingerprint=fingerprint,
                    )
                elif kind == "audio_sfx":
                    result = self.audio_provider.generate_sfx(
                        prompt,
                        target_path,
                        project_root=project_dir,
                        duration_sec=float(duration_sec or 0.6),
                        seed=seed,
                        tags=tags,
                        generation_fingerprint=fingerprint,
                    )
                elif kind == "audio_music":
                    result = self.audio_provider.generate_music(
                        prompt,
                        target_path,
                        project_root=project_dir,
                        duration_sec=float(duration_sec or 1.5),
                        seed=seed,
                        tags=tags,
                        generation_fingerprint=fingerprint,
                    )
                else:
                    vp = self._provider_for_kind(kind)
                    gen_opts = dict(opts)
                    # Forward computed raster dimension bounds & explicit dims so staging rejects out-of-range outputs BEFORE replacing live files!
                    if expected_min_max_dim is not None:
                        prev_fl = gen_opts.get("_min_max_dim")
                        prev_i = int(prev_fl) if isinstance(prev_fl, int) and not isinstance(prev_fl, bool) else 0
                        gen_opts["_min_max_dim"] = max(prev_i, expected_min_max_dim)
                    if expected_max_dim is not None:
                        prev_mx = gen_opts.get("_max_max_dim")
                        prev_m = int(prev_mx) if isinstance(prev_mx, int) and not isinstance(prev_mx, bool) and prev_mx > 0 else 0
                        gen_opts["_max_max_dim"] = min(prev_m, expected_max_dim) if prev_m > 0 else expected_max_dim
                    if expected_explicit_dims is not None and "expected_dims" not in gen_opts:
                        gen_opts["expected_dims"] = list(expected_explicit_dims)
                    result = vp.generate(
                        kind,
                        prompt,
                        target_path,
                        project_root=project_dir,
                        width=int(width or 128),
                        height=int(height or 128),
                        seed=seed,
                        tags=tags,
                        options=gen_opts,
                        generation_fingerprint=fingerprint,
                    )

                from .memory import record_matches_contract
                from .provenance import sha256_bytes
                expected_prompt_sha = sha256_bytes(prompt.encode("utf-8"))
                with asset_lock(result.asset_path, project_root=project_dir):
                    ok_pub, pub_errs, rec = verify_asset_provenance(result.asset_path, project_root=project_dir)
                    if (
                        not ok_pub
                        or rec is None
                        or rec.sha256 != result.sha256
                        or rec.asset_kind != kind
                        or rec.provider != result.provider
                        or rec.model != result.model
                        or rec.prompt_sha256 != expected_prompt_sha
                        or (not rec.prompt_redacted and rec.prompt is not None and rec.prompt != prompt)
                        or (rec.generation_fingerprint and rec.generation_fingerprint != fingerprint)
                        or not record_matches_contract(
                            rec,
                            asset_kind=kind,
                            provider=result.provider,
                            model=result.model,
                            exact_match=True,
                            expected_explicit_dims=expected_explicit_dims,
                            expected_min_max_dim=expected_min_max_dim,
                            expected_max_dim=expected_max_dim,
                            expected_seed=seed,
                            expected_require_alpha=req_alpha,
                            expected_require_cutout=req_cutout,
                            expected_coordinate_contract=coord_contract or None,
                            expected_voice_id=effective_voice_id,
                            asset_path=result.asset_path,
                        )
                    ):
                        raise AssetValidationError(
                            f"Concurrent replacement or contract mismatch detected after generation of {result.asset_path.name}: {pub_errs}"
                        )
                    # Only backfill fingerprint when a custom third-party provider omitted it AND the verified record matches our request!
                    if not rec.generation_fingerprint:
                        rec.generation_fingerprint = fingerprint
                        write_provenance(result.asset_path, rec, project_root=project_dir)
                mem.index_asset(result.asset_path, rec, provenance_path=result.provenance_path, project_root=project_dir)
                built[aid] = {
                    "id": aid,
                    "asset_id": rec.asset_id,
                    "revision": rec.revision,
                    "flintwake_source": rec.flintwake_source,
                    "rel_path": rec.asset_path,
                    "sha256": result.sha256,
                    "kind": kind,
                    "coordinate_contract": rec.coordinate_contract,
                    "reused_from_memory": False,
                    "dedup_match": None,
                    "provenance_path": str(result.provenance_path),
                    "dims": result.dims,
                }

            mem_stats = mem.stats()

        prov_check = verify_directory_provenance(project_dir, project_root=project_dir, strict_missing=True)
        return {
            "project_dir": str(project_dir),
            "memory_db_path": str(db_path),
            "generated_count": generated_count,
            "dedup_hits": dedup_hits,
            "assets": built,
            "provenance_report": prov_check,
            "memory_stats": mem_stats,
        }

    def materialize_scene(
        self,
        spec: dict[str, Any],
        project_dir: pathlib.Path,
        built_assets: dict[str, dict[str, Any]],
        *,
        overwrite_project: bool = False,
    ) -> pathlib.Path:
        """Emit a playable, animated, audio-playing Godot 4.8 vertical slice from verified assets."""
        project_dir = self._guard_output_dir(project_dir, overwrite_project=overwrite_project)
        if not overwrite_project:
            self._refuse_to_replace_other_work({}, project_dir)

        # Refuse binding camera-space or Y-down normal maps directly into Godot tangent-space Y+ slots!
        for obj in (spec.get("scene") or {}).get("objects", []):
            na_id = obj.get("normal_asset")
            if na_id and na_id in built_assets:
                cc = built_assets[na_id].get("coordinate_contract") or {}
                if cc.get("space", "tangent") != "tangent" or cc.get("y", "up") != "up":
                    raise AssetValidationError(
                        f"Refusing to bind non-tangent/non-Y-up normal map {na_id!r} ({cc}) directly into Godot material"
                    )

        name = _escape_godot_string(str(spec.get("name", "FlintwakeForgeSlice")))
        res = spec.get("resolution", [640, 360])
        w, h = int(res[0]), int(res[1])

        self._write_own_file(
            project_dir,
            "project.godot",
            (
                "config_version=5\n\n"
                "[application]\n"
                f'config/name="{name}"\n'
                'run/main_scene="res://main.tscn"\n'
                'config/features=PackedStringArray("4.8", "Forward Plus")\n\n'
                "[display]\n"
                f"window/size/viewport_width={w}\n"
                f"window/size/viewport_height={h}\n"
                'window/stretch/mode="disabled"\n\n'
                "[rendering]\n"
                'renderer/rendering_method="forward_plus"\n'
                "environment/defaults/default_clear_color=Color(0.08, 0.11, 0.16, 1.0)\n"
            ).encode("utf-8"),
        )

        scene_cfg = dict(spec.get("scene") or {})
        manifest = {
            "name": name,
            "camera": scene_cfg.get("camera", {"position": [0.0, 1.8, 5.2], "look_at": [0.0, 0.85, 0.0], "fov": 55.0}),
            "light": scene_cfg.get("light", {"rotation_deg": [-42.0, 28.0, 0.0], "energy": 1.3}),
            "objects": scene_cfg.get("objects", []),
            "audio_asset": scene_cfg.get("audio_asset"),
            "motion_asset": scene_cfg.get("motion_asset"),
            "ui_svg_asset": scene_cfg.get("ui_svg_asset"),
            "interactive_node": scene_cfg.get("interactive_node", "HeroMonolith"),
            "assets": {
                aid: {
                    "rel_path": info["rel_path"],
                    "kind": info["kind"],
                    "flintwake_source": info["flintwake_source"],
                    "sha256": info["sha256"],
                }
                for aid, info in built_assets.items()
            },
        }
        self._write_own_file(
            project_dir,
            "slice_manifest.json",
            (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )

        self._write_own_file(
            project_dir,
            "main.tscn",
            (
                '[gd_scene load_steps=2 format=3]\n\n'
                '[ext_resource type="Script" path="res://main.gd" id="1"]\n\n'
                '[node name="ForgeSliceRoot" type="Node3D"]\n'
                'script = ExtResource("1")\n'
            ).encode("utf-8"),
        )

        self._write_own_file(
            project_dir,
            "main.gd",
            (
            "extends Node3D\n\n"
            "@export var interact_count: int = 0\n"
            "@export var anim_frame_index: int = 0\n"
            "@export var audio_playing: bool = false\n"
            "@export var svg_hud_loaded: bool = false\n"
            "@export var motion_loaded: bool = false\n"
            "var _motion_tracks: Array = []\n"
            "var _interactive_name: String = 'HeroMonolith'\n"
            "var _base_beacon_y: float = 2.15\n\n"
            "func _load_tex(rel_path: String) -> ImageTexture:\n"
            "\tvar abs_path := ProjectSettings.globalize_path('res://' + rel_path)\n"
            "\tvar img := Image.load_from_file(abs_path)\n"
            "\tif img == null:\n"
            "\t\tpush_error('FORGE_TEX_LOAD_FAILED: ' + abs_path)\n"
            "\t\treturn null\n"
            "\treturn ImageTexture.create_from_image(img)\n\n"
            "func _load_svg_tex(rel_path: String) -> ImageTexture:\n"
            "\tvar abs_path := ProjectSettings.globalize_path('res://' + rel_path)\n"
            "\tvar svg_text := FileAccess.get_file_as_string(abs_path)\n"
            "\tvar img := Image.new()\n"
            "\tvar err := img.load_svg_from_string(svg_text, 1.0)\n"
            "\tif err != OK:\n"
            "\t\tpush_error('FORGE_SVG_LOAD_FAILED: ' + abs_path + ' err=' + str(err))\n"
            "\t\treturn null\n"
            "\treturn ImageTexture.create_from_image(img)\n\n"
            "func _extract_first_mesh(node: Node) -> Mesh:\n"
            "\tif node is MeshInstance3D and node.mesh != null:\n"
            "\t\treturn node.mesh\n"
            "\tfor c in node.get_children():\n"
            "\t\tvar found := _extract_first_mesh(c)\n"
            "\t\tif found != null:\n"
            "\t\t\treturn found\n"
            "\treturn null\n\n"
            "func _load_glb_mesh(rel_path: String) -> Mesh:\n"
            "\tvar abs_path := ProjectSettings.globalize_path('res://' + rel_path)\n"
            "\tvar doc := GLTFDocument.new()\n"
            "\tvar state := GLTFState.new()\n"
            "\tvar err := doc.append_from_file(abs_path, state)\n"
            "\tif err != OK:\n"
            "\t\tpush_error('FORGE_GLB_LOAD_FAILED: ' + abs_path + ' err=' + str(err))\n"
            "\t\treturn null\n"
            "\tvar root := doc.generate_scene(state)\n"
            "\tif root == null:\n"
            "\t\tpush_error('FORGE_GLB_GEN_FAILED: ' + abs_path)\n"
            "\t\treturn null\n"
            "\tvar mesh := _extract_first_mesh(root)\n"
            "\troot.free()\n"
            "\treturn mesh\n\n"
            "func _v3(arr: Array, fallback: Vector3 = Vector3.ZERO) -> Vector3:\n"
            "\tif arr.size() >= 3:\n"
            "\t\treturn Vector3(float(arr[0]), float(arr[1]), float(arr[2]))\n"
            "\treturn fallback\n\n"
            "func _load_motion_manifest() -> void:\n"
            "\tvar mf_path := ProjectSettings.globalize_path('res://slice_manifest.json')\n"
            "\tvar parsed = JSON.parse_string(FileAccess.get_file_as_string(mf_path))\n"
            "\tif typeof(parsed) != TYPE_DICTIONARY:\n"
            "\t\treturn\n"
            "\t_interactive_name = str(parsed.get('interactive_node', 'HeroMonolith'))\n"
            "\tvar assets: Dictionary = parsed.get('assets', {})\n"
            "\tvar mot_id = parsed.get('motion_asset', null)\n"
            "\tif mot_id != null and assets.has(mot_id):\n"
            "\t\tvar mpath := ProjectSettings.globalize_path('res://' + str(assets[mot_id]['rel_path']))\n"
            "\t\tvar mdoc = JSON.parse_string(FileAccess.get_file_as_string(mpath))\n"
            "\t\tif typeof(mdoc) == TYPE_DICTIONARY and mdoc.has('tracks'):\n"
            "\t\t\tvar tracks: Dictionary = mdoc['tracks']\n"
            "\t\t\tif tracks.has('Beacon'):\n"
            "\t\t\t\t_motion_tracks = tracks['Beacon']\n"
            "\t\t\t\tmotion_loaded = _motion_tracks.size() > 0\n\n"
            "func _ready() -> void:\n"
            "\t_load_motion_manifest()\n"
            "\tif has_node('MainCamera'):\n"
            "\t\tif has_node('ForgeAudioPlayer'):\n"
            "\t\t\tvar ap := get_node('ForgeAudioPlayer') as AudioStreamPlayer\n"
            "\t\t\tif ap != null and ap.stream != null:\n"
            "\t\t\t\tap.play()\n"
            "\t\t\t\taudio_playing = ap.playing\n"
            "\t\treturn\n"
            "\tvar mf_path := ProjectSettings.globalize_path('res://slice_manifest.json')\n"
            "\tvar parsed: Dictionary = JSON.parse_string(FileAccess.get_file_as_string(mf_path))\n"
            "\tvar assets: Dictionary = parsed.get('assets', {})\n\n"
            "\tvar env_node := WorldEnvironment.new()\n"
            "\tenv_node.name = 'WorldEnv'\n"
            "\tvar env := Environment.new()\n"
            "\tenv.background_mode = Environment.BG_COLOR\n"
            "\tenv.background_color = Color(0.11, 0.14, 0.19, 1.0)\n"
            "\tenv.ambient_light_source = Environment.AMBIENT_SOURCE_COLOR\n"
            "\tenv.ambient_light_color = Color(0.32, 0.36, 0.42, 1.0)\n"
            "\tenv.ambient_light_energy = 0.7\n"
            "\tenv_node.environment = env\n"
            "\tadd_child(env_node)\n"
            "\tenv_node.owner = self\n\n"
            "\tvar cam_cfg: Dictionary = parsed.get('camera', {})\n"
            "\tvar cam := Camera3D.new()\n"
            "\tcam.name = 'MainCamera'\n"
            "\tcam.fov = float(cam_cfg.get('fov', 55.0))\n"
            "\tcam.current = true\n"
            "\tadd_child(cam)\n"
            "\tcam.owner = self\n"
            "\tcam.look_at_from_position(_v3(cam_cfg.get('position', [0, 1.8, 5.2])), _v3(cam_cfg.get('look_at', [0, 0.85, 0])))\n\n"
            "\tvar light_cfg: Dictionary = parsed.get('light', {})\n"
            "\tvar sun := DirectionalLight3D.new()\n"
            "\tsun.name = 'SunLight'\n"
            "\tsun.rotation_degrees = _v3(light_cfg.get('rotation_deg', [-42.0, 28.0, 0.0]))\n"
            "\tsun.light_energy = float(light_cfg.get('energy', 1.3))\n"
            "\tsun.shadow_enabled = true\n"
            "\tadd_child(sun)\n"
            "\tsun.owner = self\n\n"
            "\tfor obj in parsed.get('objects', []):\n"
            "\t\tvar mi := MeshInstance3D.new()\n"
            "\t\tmi.name = str(obj.get('name', 'ForgeObject'))\n"
            "\t\tvar source_uri := ''\n"
            "\t\tif obj.has('mesh_asset') and assets.has(obj['mesh_asset']):\n"
            "\t\t\tvar ma: Dictionary = assets[obj['mesh_asset']]\n"
            "\t\t\tmi.mesh = _load_glb_mesh(str(ma['rel_path']))\n"
            "\t\t\tsource_uri = str(ma['flintwake_source'])\n"
            "\t\telif str(obj.get('primitive', '')) == 'plane':\n"
            "\t\t\tvar pm := PlaneMesh.new()\n"
            "\t\t\tvar sz: Array = obj.get('size', [12.0, 12.0])\n"
            "\t\t\tpm.size = Vector2(float(sz[0]), float(sz[1]))\n"
            "\t\t\tmi.mesh = pm\n"
            "\t\telse:\n"
            "\t\t\tvar bm := BoxMesh.new()\n"
            "\t\t\tbm.size = _v3(obj.get('size', [1.0, 1.0, 1.0]), Vector3.ONE)\n"
            "\t\t\tmi.mesh = bm\n\n"
            "\t\tvar mat := StandardMaterial3D.new()\n"
            "\t\tmat.roughness = float(obj.get('roughness', 0.65))\n"
            "\t\tif obj.has('albedo_asset') and assets.has(obj['albedo_asset']):\n"
            "\t\t\tvar aa: Dictionary = assets[obj['albedo_asset']]\n"
            "\t\t\tmat.albedo_texture = _load_tex(str(aa['rel_path']))\n"
            "\t\t\tif source_uri == '':\n"
            "\t\t\t\tsource_uri = str(aa['flintwake_source'])\n"
            "\t\t\tmat.set_meta(&'flintwake_source', str(aa['flintwake_source']))\n"
            "\t\tif obj.has('normal_asset') and assets.has(obj['normal_asset']):\n"
            "\t\t\tvar na: Dictionary = assets[obj['normal_asset']]\n"
            "\t\t\tmat.normal_enabled = true\n"
            "\t\t\tmat.normal_texture = _load_tex(str(na['rel_path']))\n"
            "\t\tmi.material_override = mat\n"
            "\t\tif source_uri != '':\n"
            "\t\t\tmi.set_meta(&'flintwake_source', source_uri)\n"
            "\t\tmi.position = _v3(obj.get('position', [0, 0, 0]))\n"
            "\t\tmi.rotation_degrees = _v3(obj.get('rotation_deg', [0, 0, 0]))\n"
            "\t\tmi.scale = _v3(obj.get('scale', [1, 1, 1]), Vector3.ONE)\n"
            "\t\tadd_child(mi)\n"
            "\t\tmi.owner = self\n\n"
            "\t# Animated floating beacon prop driven by generated .motion.json clip.\n"
            "\tif motion_loaded:\n"
            "\t\tvar beacon := MeshInstance3D.new()\n"
            "\t\tbeacon.name = 'AnimatedBeacon'\n"
            "\t\tvar sp := BoxMesh.new()\n"
            "\t\tsp.size = Vector3(0.32, 0.32, 0.32)\n"
            "\t\tbeacon.mesh = sp\n"
            "\t\tvar bmat := StandardMaterial3D.new()\n"
            "\t\tbmat.albedo_color = Color(0.95, 0.72, 0.25, 1.0)\n"
            "\t\tbmat.emission_enabled = true\n"
            "\t\tbmat.emission = Color(0.65, 0.42, 0.12, 1.0)\n"
            "\t\tbeacon.material_override = bmat\n"
            "\t\tbeacon.position = Vector3(0.0, _base_beacon_y, 0.0)\n"
            "\t\tadd_child(beacon)\n"
            "\t\tbeacon.owner = self\n\n"
            "\t# Optional generated SVG HUD emblem overlay.\n"
            "\tvar svg_id = parsed.get('ui_svg_asset', null)\n"
            "\tif svg_id != null and assets.has(svg_id):\n"
            "\t\tvar stex := _load_svg_tex(str(assets[svg_id]['rel_path']))\n"
            "\t\tif stex != null:\n"
            "\t\t\tvar cl := CanvasLayer.new()\n"
            "\t\t\tcl.name = 'ForgeHUD'\n"
            "\t\t\tadd_child(cl)\n"
            "\t\t\tcl.owner = self\n"
            "\t\t\tvar tr := TextureRect.new()\n"
            "\t\t\ttr.name = 'EmblemIcon'\n"
            "\t\t\ttr.texture = stex\n"
            "\t\t\ttr.position = Vector2(12, 12)\n"
            "\t\t\ttr.size = Vector2(40, 40)\n"
            "\t\t\ttr.expand_mode = TextureRect.EXPAND_IGNORE_SIZE\n"
            "\t\t\ttr.set_meta(&'flintwake_source', str(assets[svg_id]['flintwake_source']))\n"
            "\t\t\tcl.add_child(tr)\n"
            "\t\t\ttr.owner = self\n"
            "\t\t\tsvg_hud_loaded = true\n\n"
            "\t# Active WAV/MP3 audio playback.\n"
            "\tvar aud_id = parsed.get('audio_asset', null)\n"
            "\tif aud_id != null and assets.has(aud_id):\n"
            "\t\tvar au: Dictionary = assets[aud_id]\n"
            "\t\tvar aud_rel := str(au['rel_path'])\n"
            "\t\tvar aud_abs := ProjectSettings.globalize_path('res://' + aud_rel)\n"
            "\t\tvar stream: AudioStream = null\n"
            "\t\tif aud_rel.to_lower().ends_with('.mp3'):\n"
            "\t\t\tstream = AudioStreamMP3.load_from_file(aud_abs)\n"
            "\t\telse:\n"
            "\t\t\tstream = AudioStreamWAV.load_from_file(aud_abs)\n"
            "\t\tif stream == null:\n"
            "\t\t\tpush_error('FORGE_AUDIO_LOAD_FAILED: ' + aud_abs)\n"
            "\t\telse:\n"
            "\t\t\tvar player := AudioStreamPlayer.new()\n"
            "\t\t\tplayer.name = 'ForgeAudioPlayer'\n"
            "\t\t\tplayer.stream = stream\n"
            "\t\t\tplayer.set_meta(&'flintwake_source', str(au['flintwake_source']))\n"
            "\t\t\tadd_child(player)\n"
            "\t\t\tplayer.owner = self\n"
            "\t\t\tplayer.play()\n"
            "\t\t\taudio_playing = player.playing\n\n"
            "func _physics_process(_delta: float) -> void:\n"
            "\tif _motion_tracks.size() > 0 and has_node('AnimatedBeacon'):\n"
            "\t\tvar pose: Dictionary = _motion_tracks[anim_frame_index % _motion_tracks.size()]\n"
            "\t\tvar beacon := get_node('AnimatedBeacon') as Node3D\n"
            "\t\tif pose.has('pos_xyz'):\n"
            "\t\t\tvar p: Array = pose['pos_xyz']\n"
            "\t\t\tbeacon.position = Vector3(float(p[0]), _base_beacon_y + float(p[1]), float(p[2]))\n"
            "\t\tif pose.has('rot_xyzw'):\n"
            "\t\t\tvar q: Array = pose['rot_xyzw']\n"
            "\t\t\tbeacon.quaternion = Quaternion(float(q[0]), float(q[1]), float(q[2]), float(q[3])).normalized()\n"
            "\t\tanim_frame_index += 1\n\n"
            "func _unhandled_input(event: InputEvent) -> void:\n"
            "\tif event is InputEventKey and event.pressed and not event.echo and event.keycode == KEY_SPACE:\n"
            "\t\tinteract_count += 1\n"
            "\t\tif has_node(_interactive_name):\n"
            "\t\t\tvar n := get_node(_interactive_name) as Node3D\n"
            "\t\t\tn.position.x += 0.65\n"
            "\t\t\tn.rotation_degrees.y += 25.0\n"
            ).encode("utf-8"),
        )
        return project_dir / "main.tscn"

    def run_vertical_slice(
        self,
        spec: dict[str, Any],
        project_dir: pathlib.Path,
        *,
        live_render: bool = True,
        verify_rollback: bool = True,
        verify_interaction: bool = True,
        memory_db_path: pathlib.Path | None = None,
        editor_bin: pathlib.Path | None = None,
        gpu_sync_validation: bool = False,
        overwrite_project: bool = False,
    ) -> dict[str, Any]:
        """Run the full Phase 3 vertical slice: assets -> strict provenance -> playable RTX render -> QA -> rollback."""
        build_info = self.build_assets(
            spec,
            project_dir,
            memory_db_path=memory_db_path,
            overwrite_project=overwrite_project,
        )
        # Fail closed immediately if strict provenance/quarantine failed (never materialize or render bad assets!).
        if not build_info["provenance_report"]["ok"]:
            return {
                "timestamp_utc": utc_now_iso(),
                "offline": self.offline,
                "scene_path": None,
                "build": build_info,
                "live_render": None,
                "aborted_reason": "provenance_quarantine_failed",
            }

        scene_path = self.materialize_scene(
            spec,
            project_dir,
            build_info["assets"],
            overwrite_project=overwrite_project,
        )
        result: dict[str, Any] = {
            "timestamp_utc": utc_now_iso(),
            "offline": self.offline,
            "scene_path": str(scene_path),
            "build": build_info,
            "live_render": None,
        }
        if not live_render:
            return result

        res = spec.get("resolution", [640, 360])
        mem_path = pathlib.Path(build_info["memory_db_path"])
        artifacts_dir = project_dir.resolve() / ".forge_artifacts"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        run_dir = pathlib.Path(tempfile.mkdtemp(prefix="fw_slice_run_", dir="/var/tmp"))
        retained_baseline: pathlib.Path | None = None

        try:
            with FlintwakeSession(
                project_dir,
                editor_bin=editor_bin,
                run_dir=run_dir,
                resolution=(int(res[0]), int(res[1])),
                gpu_sync_validation=gpu_sync_validation,
            ) as sess:
                sess.step_frames(3)
                info = sess.scene_info()
                diag = sess.diag_viewports()
                lint = sess.scene_lint()
                root_state_before = sess.node_inspect(".")
                snap = sess.snapshot_create("slice_baseline")
                cap_a = sess.capture_frame(step=0, name="baseline_a.png", save_png=True)
                # Atomically persist baseline capture into `.forge_artifacts/` without following symlinks!
                if cap_a.get("path") and pathlib.Path(cap_a["path"]).is_file():
                    retained_baseline = artifacts_dir / "baseline_a.png"
                    atomic_write_bytes(
                        retained_baseline,
                        pathlib.Path(cap_a["path"]).read_bytes(),
                        project_root=project_dir,
                    )
                err_tail = sess.errors_tail(since_seq=0)

                probe_traces = []
                with AssetMemoryIndex(mem_path, embedder=self.embedder) as mem:
                    for p in spec.get("probes", []):
                        tr = sess.trace_pixel_to_provenance(
                            int(p["x"]),
                            int(p["y"]),
                            mem,
                            project_root=project_dir,
                            radius=int(p.get("radius", 0)),
                            step=0,
                        )
                        tr["probe_name"] = p.get("name", "probe")
                        probe_traces.append(tr)

                # Playable interaction & animation progression check via input_inject(KEY_SPACE) + step_frames!
                interaction_info = None
                if verify_interaction:
                    sess.input_inject("key", key="Space", pressed=True)
                    sess.step_frames(2)
                    sess.input_inject("key", key="Space", pressed=False)
                    cap_play = sess.capture_frame(step=1, name="after_play.png", save_png=True)
                    play_diff = sess.visual_diff(cap_a["artifact_id"], cap_play["artifact_id"])
                    root_state_after = sess.node_inspect(".")
                    interaction_info = {
                        "root_before": root_state_before,
                        "root_after": root_state_after,
                        "play_capture": cap_play,
                        "play_diff": play_diff,
                    }
                    # Restore clean baseline before rollback benchmark.
                    sess.snapshot_restore(snap["snapshot_id"])

                rollback_info = None
                if verify_rollback:
                    edit_cfg = spec.get("rollback_test") or {}
                    target_node = str(edit_cfg.get("node", "HeroMonolith"))
                    edit_props = dict(edit_cfg.get("set", {"position": [1.25, 0.9, 0.0]}))
                    sess.node_set(target_node, edit_props)
                    cap_b = sess.capture_frame(step=1, name="edited_b.png", save_png=True)
                    diff_ab = sess.visual_diff(cap_a["artifact_id"], cap_b["artifact_id"])
                    sess.snapshot_restore(snap["snapshot_id"])
                    cap_a2 = sess.capture_frame(step=0, name="restored_a.png", save_png=True)
                    diff_rollback = sess.visual_diff(cap_a["artifact_id"], cap_a2["artifact_id"])
                    rollback_info = {
                        "snapshot_id": snap["snapshot_id"],
                        "edit_target": target_node,
                        "edit_diff": diff_ab,
                        "rollback_diff": diff_rollback,
                    }

            err_summary = sess.error_fd_summary()
            # Never substitute fake self-FLIP as rollback proof! If verify_rollback is False,
            # pass flip_diff=None so VisualQARouter routes honestly to HUMAN_REVIEW_QUEUE!
            def _probe_entry_ok(t: dict[str, Any]) -> bool:
                if t.get("render_valid") is not True or t.get("stale_revision") is True:
                    return False
                if t.get("truncated") is True or t.get("budget_truncated") is True:
                    return False
                traces_list = t.get("traces", [])
                if t.get("hit_count", 0) < 1 or not traces_list or len(traces_list) != int(t.get("hit_count", 0)):
                    return False
                verified_any = any(tr.get("provenance_verified") is True for tr in traces_list)
                # EVERY sourced hit in the probe MUST pass provenance verification!
                all_sourced_ok = all((not tr.get("flintwake_source")) or (tr.get("provenance_verified") is True) for tr in traces_list)
                return verified_any and all_sourced_ok

            expected_probes = spec.get("probes") or []
            probe_all_ok = (
                len(probe_traces) == len(expected_probes) and all(_probe_entry_ok(t) for t in probe_traces)
                if expected_probes
                else True
            )

            def _is_valid_flip_change(diff_obj: Any) -> bool:
                if not isinstance(diff_obj, dict) or diff_obj.get("identical") is not False:
                    return False
                mf = diff_obj.get("mean_flip")
                xf = diff_obj.get("max_flip", mf)
                if isinstance(mf, bool) or not isinstance(mf, (int, float)) or not math.isfinite(float(mf)):
                    return False
                if isinstance(xf, bool) or not isinstance(xf, (int, float)) or not math.isfinite(float(xf)):
                    return False
                return float(mf) > 0.0 and float(xf) >= 0.0

            rollback_edit_observed = True
            captures_fresh = cap_a.get("render_valid") is True and cap_a.get("stale_revision") is not True
            if rollback_info is not None:
                ed = rollback_info["edit_diff"]
                rollback_edit_observed = (
                    _is_valid_flip_change(ed)
                    and cap_b.get("render_valid") is True
                    and cap_b.get("stale_revision") is not True
                    and cap_a2.get("render_valid") is True
                    and cap_a2.get("stale_revision") is not True
                )
            runtime_gate_ok = captures_fresh and probe_all_ok and rollback_edit_observed
            if interaction_info is not None:
                pb = interaction_info["root_before"].get("properties", {})
                pa = interaction_info["root_after"].get("properties", {})
                pc = interaction_info.get("play_capture") or {}
                scene_cfg = spec.get("scene") or {}
                if pc.get("render_valid") is not True or pc.get("stale_revision") is True:
                    runtime_gate_ok = False
                if scene_cfg.get("audio_asset") and pb.get("audio_playing") is not True:
                    runtime_gate_ok = False
                if scene_cfg.get("ui_svg_asset") and pb.get("svg_hud_loaded") is not True:
                    runtime_gate_ok = False
                if scene_cfg.get("motion_asset") and (
                    pb.get("motion_loaded") is not True
                    or int(pa.get("anim_frame_index", 0)) <= int(pb.get("anim_frame_index", 0))
                ):
                    runtime_gate_ok = False
                if int(pa.get("interact_count", 0)) < 1 or not _is_valid_flip_change(interaction_info.get("play_diff")):
                    runtime_gate_ok = False

            baseline_evidence = LocalEvidenceBundle(
                capture_path=retained_baseline,
                flip_diff=rollback_info["rollback_diff"] if rollback_info else None,
                is_rollback_check=bool(rollback_info),
                scene_lint=lint,
                error_fd_summary=err_summary,
                errors_tail=err_tail,
                provenance_report=build_info["provenance_report"],
                pixel_probe={"render_valid": runtime_gate_ok},
                process_exit_code=sess.exit_code,
            )
            qa_verdict = self.qa_router.evaluate(baseline_evidence, brief=str(spec.get("name", "")))
            cap_a_reported = dict(cap_a)
            if retained_baseline is not None:
                cap_a_reported["retained_path"] = str(retained_baseline)
            result["live_render"] = {
                "scene_info": info,
                "diag_viewports": diag,
                "scene_lint": lint,
                "baseline_capture": cap_a_reported,
                "probe_traces": probe_traces,
                "interaction": interaction_info,
                "errors_tail": err_tail,
                "error_fd_summary": err_summary,
                "exit_code": sess.exit_code,
                "rollback": rollback_info,
                "qa_verdict": qa_verdict,
            }
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)
        return result
