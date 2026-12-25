"""Optional Director Mode sidecar protocol (`gemini-live-duplex-1` / `gemini-live-1`).

Strictly lives OUTSIDE Flintwake's C++ runtime and connects exclusively over Phase 1's
Unix-socket MCP bridge (`--mcp-socket`).

Hardened safety invariants:
  - Defaults to READ-ONLY (`DirectorPolicy.read_only = True`); read-only explicitly blocks
    `errors_tail(clear=True)`, `render_pixel_probe(step > 0)`, `capture_frame(step > 0)`,
    and all mutations.
  - Enforces bounded defaults on `scene_tree` (`max_depth`, `max_nodes`) so engine defaults
    (200 nodes) never bypass `policy.max_tree_nodes`.
  - Establishes an **IMMUTABLE** session baseline checkpoint (`_baseline_snapshot_id` +
    persisted named PNG `director_baseline.png` immune to the 16-capture in-memory LRU!).
    Manual `snapshot_create` calls NEVER replace the baseline or reset mutation caps.
  - Atomic multi-limiter checks with exact `>= 1.0` second expiry.
  - `run_session(rollback_on_exit=True)` executes disconnect rollback in a `finally` block
    (handling normal EOF AND transport exceptions!) and explicitly distinguishes
    `restore_attempted` from `verified_exact_rollback` (`identical && mean==0 && max==0`).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
from dataclasses import asdict, dataclass, field
import hashlib
import importlib.util
import json
import pathlib
import time
from typing import Any

from .orchestrator import FlintwakeSession
from .providers import (
    BudgetConfig,
    BudgetLedger,
    OfflineOnlyError,
    ProviderUnavailableError,
    is_offline_env,
    redact_secrets,
    utc_now_iso,
)

DIRECTOR_PROTOCOL_VERSION = "flintwake.director.v1"
SUPPORTED_LIVE_MODELS = ("gemini-live-duplex-1", "gemini-live-1")

DIRECTOR_READ_TOOLS = frozenset({
    "scene_info",
    "scene_tree",
    "node_inspect",
    "render_pixel_probe",
    "diag_viewports",
    "scene_lint",
    "errors_tail",
    "snapshot_list",
})

DIRECTOR_MUTATION_TOOLS = frozenset({
    "node_set",
    "step_frames",
    "capture_frame",
    "visual_diff",
    "snapshot_create",
    "snapshot_restore",
})

DIRECTOR_HARD_DENIED_TOOLS = frozenset({
    "scene_save",
    "scene_load",
    "node_delete",
    "node_create",
    "input_inject",
})

DIRECTOR_ALLOWED_NODE_SET_PROPS = frozenset({
    "position",
    "rotation_degrees",
    "rotation",
    "scale",
    "visible",
    "fov",
    "light_energy",
    "light_color",
    "shadow_enabled",
})


@dataclass(frozen=True)
class DirectorPolicy:
    """Rate limits, allowlists, and immutable Baku auto-checkpoint policy for Director Mode."""

    read_only: bool = True
    auto_checkpoint: bool = True
    max_reads_per_sec: float = 5.0
    max_mutations_per_sec: float = 2.0
    max_captures_per_sec: float = 1.0
    max_mutations_per_session: int = 20
    max_step_frames: int = 30
    max_tree_depth: int = 6
    max_tree_nodes: int = 100
    enforce_rate_limits: bool = True


@dataclass
class DirectorIntent:
    """Structured Director turn request arriving from a live duplex or scripted transport."""

    intent_id: str
    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    expected_revision: int | None = None
    rationale: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DirectorIntent":
        return cls(
            intent_id=str(data.get("intent_id", f"intent-{int(time.time() * 1000)}")),
            tool=str(data["tool"]),
            arguments=dict(data.get("arguments") or {}),
            expected_revision=data.get("expected_revision"),
            rationale=str(data.get("rationale", "")),
        )


@dataclass
class DirectorStatePacket:
    """Outbound live state frame emitted by the Director sidecar after each turn."""

    protocol: str
    timestamp_utc: str
    intent_id: str
    tool: str
    accepted: bool
    scene_revision: int
    checkpoint_snapshot_id: str | None = None
    result: dict[str, Any] | None = None
    denial_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class DirectorTransport(ABC):
    """Bidirectional transport abstraction for Director Mode (online live duplex or offline script)."""

    transport_id: str = "base"

    @abstractmethod
    def receive_intent(self) -> DirectorIntent | None:
        """Return the next DirectorIntent or None when the session ends."""

    @abstractmethod
    def send_state(self, packet: DirectorStatePacket) -> None:
        """Deliver an outbound DirectorStatePacket back to the Director model/controller."""


class OfflineScriptedDirectorTransport(DirectorTransport):
    """Deterministic zero-API-key Director transport replaying a list or JSONL file of intents."""

    transport_id = "offline_scripted"

    def __init__(self, intents: list[DirectorIntent]) -> None:
        self._queue: deque[DirectorIntent] = deque(intents)
        self.sent_packets: list[DirectorStatePacket] = []

    @classmethod
    def from_jsonl(cls, path: pathlib.Path) -> "OfflineScriptedDirectorTransport":
        intents: list[DirectorIntent] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            intents.append(DirectorIntent.from_dict(json.loads(line)))
        return cls(intents)

    def receive_intent(self) -> DirectorIntent | None:
        if not self._queue:
            return None
        return self._queue.popleft()

    def send_state(self, packet: DirectorStatePacket) -> None:
        self.sent_packets.append(packet)


class GeminiLiveDuplexTransport(DirectorTransport):
    """Optional `gemini-live-duplex-1` / `gemini-live-1` live protocol adapter (explicitly gated).

    Strictly outside C++ runtime, gated by `BudgetConfig.allow_paid_api`, and requires an
    optional async WebSocket runtime (`websockets`) not installed in minimal offline CI.
    """

    transport_id = "gemini_live_duplex"
    live_streaming_implemented = False

    def __init__(
        self,
        *,
        model: str = "gemini-live-duplex-1",
        budget: BudgetLedger | None = None,
        endpoint: str = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
    ) -> None:
        if model not in SUPPORTED_LIVE_MODELS:
            raise ValueError(f"Unsupported live Director model {model!r}; expected one of {SUPPORTED_LIVE_MODELS}")
        self.model = model
        self.budget = budget or BudgetLedger(BudgetConfig())
        self.endpoint = endpoint

    def build_setup_frame(self, policy: DirectorPolicy) -> dict[str, Any]:
        """Build the initial BidiGenerateContent setup payload advertising allowlisted Director tools."""
        allowed = sorted(DIRECTOR_READ_TOOLS | (set() if policy.read_only else DIRECTOR_MUTATION_TOOLS))
        return {
            "setup": {
                "model": f"models/{self.model}",
                "generationConfig": {"responseModalities": ["TEXT"]},
                "systemInstruction": {
                    "parts": [
                        {
                            "text": (
                                "You are Flintwake Director Mode operating over a policy-gated MCP sidecar. "
                                f"Allowed tools: {', '.join(allowed)}. Never request scene_save, node_delete, "
                                "scene_load, or shell execution."
                            )
                        }
                    ]
                },
            }
        }

    def connect(self) -> None:
        if self.budget.config.offline_only or is_offline_env():
            raise OfflineOnlyError(f"GeminiLiveDuplexTransport ({self.model}) blocked in offline_only mode")
        if not self.budget.config.allow_paid_api:
            raise OfflineOnlyError("GeminiLiveDuplexTransport requires BudgetConfig.allow_paid_api=True")
        if importlib.util.find_spec("websockets") is None:
            raise ProviderUnavailableError(
                "Optional package 'websockets' is not installed; live duplex streaming is unavailable on this host."
            )
        raise ProviderUnavailableError(
            "GeminiLiveDuplexTransport live WebSocket loop is not active in synchronous CLI mode; "
            "use OfflineScriptedDirectorTransport or provide an async WebSocket driver."
        )

    def receive_intent(self) -> DirectorIntent | None:
        self.connect()
        return None

    def send_state(self, packet: DirectorStatePacket) -> None:
        self.connect()


class _SlidingRateLimiter:
    def __init__(self, max_per_sec: float) -> None:
        self.max_per_sec = max_per_sec
        self._times: deque[float] = deque()

    def _prune(self, now: float) -> None:
        while self._times and (now - self._times[0]) >= 1.0:
            self._times.popleft()

    def can_allow(self, now: float) -> bool:
        self._prune(now)
        return len(self._times) < self.max_per_sec

    def record(self, now: float) -> None:
        self._prune(now)
        self._times.append(now)


class DirectorSidecar:
    """Policy-enforcing Director Mode coordinator bridging a DirectorTransport to Flintwake `--mcp-socket`."""

    def __init__(
        self,
        session: FlintwakeSession,
        transport: DirectorTransport,
        *,
        policy: DirectorPolicy | None = None,
    ) -> None:
        self.session = session
        self.transport = transport
        self.policy = policy or DirectorPolicy()
        self._read_limiter = _SlidingRateLimiter(self.policy.max_reads_per_sec)
        self._mut_limiter = _SlidingRateLimiter(self.policy.max_mutations_per_sec)
        self._cap_limiter = _SlidingRateLimiter(self.policy.max_captures_per_sec)
        # Immutable session baseline (NEVER overwritten by manual snapshot_create!).
        self._baseline_snapshot_id: str | None = None
        self._baseline_capture_png: str | None = None
        self._baseline_pixel_sha256: str | None = None
        self._user_snapshots: list[str] = []
        self._mutations_executed: int = 0
        self._baseline_capture_seq: int = 0

    @property
    def checkpoint_snapshot_id(self) -> str | None:
        return self._baseline_snapshot_id

    @property
    def user_snapshots(self) -> list[str]:
        return list(self._user_snapshots)

    def _is_state_mutating(self, tool: str, args: dict[str, Any]) -> bool:
        if tool in ("node_set", "step_frames", "snapshot_restore"):
            return True
        if tool == "errors_tail" and bool(args.get("clear", False)):
            return True
        if tool == "capture_frame" and (int(args.get("step", 0)) > 0 or "width" in args or "height" in args):
            return True
        if tool == "render_pixel_probe" and int(args.get("step", 0)) > 0:
            return True
        return False

    def _validate_and_normalize(self, intent: DirectorIntent) -> tuple[dict[str, Any] | None, str | None]:
        tool = intent.tool
        args = dict(intent.arguments)

        if tool in DIRECTOR_HARD_DENIED_TOOLS:
            return None, f"hard_denied_tool:{tool}"

        is_read = tool in DIRECTOR_READ_TOOLS
        is_mut = tool in DIRECTOR_MUTATION_TOOLS
        if not is_read and not is_mut:
            return None, f"unknown_or_disallowed_tool:{tool}"

        # Parameter-level validation & normalization BEFORE rate limiting or execution.
        try:
            if tool == "errors_tail":
                if bool(args.get("clear", False)) and self.policy.read_only:
                    return None, "read_only_mode_blocks_errors_tail_clear"
            elif tool == "scene_tree":
                depth = int(args.get("max_depth", self.policy.max_tree_depth))
                nodes = int(args.get("max_nodes", self.policy.max_tree_nodes))
                if depth < 1 or depth > self.policy.max_tree_depth:
                    return None, f"scene_tree_max_depth_exceeded:{depth}>{self.policy.max_tree_depth}"
                if nodes < 1 or nodes > self.policy.max_tree_nodes:
                    return None, f"scene_tree_max_nodes_exceeded:{nodes}>{self.policy.max_tree_nodes}"
                args["max_depth"] = depth
                args["max_nodes"] = nodes
            elif tool == "render_pixel_probe":
                step = int(args.get("step", 0))
                if step < 0 or step > self.policy.max_step_frames:
                    return None, f"render_pixel_probe_step_out_of_bounds:{step}"
                if step != 0 and self.policy.read_only:
                    return None, "read_only_probe_requires_step_0"
                args["step"] = step
            elif tool == "capture_frame":
                step = int(args.get("step", 0))
                if step < 0 or step > self.policy.max_step_frames:
                    return None, f"capture_frame_step_out_of_bounds:{step}"
                if self.policy.read_only and (step != 0 or "width" in args or "height" in args):
                    return None, "read_only_capture_forbids_step_or_resize"
                cname = str(args.get("name", "")).strip()
                if cname.startswith("director_baseline"):
                    return None, f"capture_frame_reserved_baseline_name:{cname!r}"
                if "name" in args:
                    args["name"] = cname
                args["step"] = step
            elif tool == "visual_diff":
                hm = str(args.get("heatmap", "")).strip()
                if hm.startswith("director_baseline"):
                    return None, f"visual_diff_reserved_baseline_heatmap:{hm!r}"
                if "heatmap" in args:
                    args["heatmap"] = hm
            elif tool == "step_frames":
                cnt = int(args.get("count", 1))
                if cnt < 1 or cnt > self.policy.max_step_frames:
                    return None, f"step_frames_out_of_bounds:{cnt}"
                args["count"] = cnt
            elif tool == "node_set":
                node_path = str(args.get("path", ""))
                if not node_path or node_path.startswith("/") or ".." in node_path:
                    return None, f"node_set_invalid_path:{node_path!r}"
                props = args.get("set")
                if not isinstance(props, dict) or not props:
                    return None, "node_set_requires_non_empty_set_dict"
                for pk, pv in props.items():
                    if pk not in DIRECTOR_ALLOWED_NODE_SET_PROPS:
                        return None, f"node_set_property_disallowed:{pk}"
                    if isinstance(pv, str) and (pv.startswith("res://") or pv.startswith("user://") or ".." in pv):
                        return None, f"node_set_resource_path_denied:{pk}"
        except (TypeError, ValueError) as exc:
            return None, f"invalid_argument_type:{exc}"

        state_mutating = self._is_state_mutating(tool, args)
        if self.policy.read_only and (state_mutating or (is_mut and tool != "capture_frame")):  # A plain picture changes nothing.
            return None, f"read_only_mode_blocks_mutation:{tool}"

        if state_mutating and self._mutations_executed >= self.policy.max_mutations_per_session:
            return None, f"session_mutation_budget_exceeded:{self._mutations_executed}/{self.policy.max_mutations_per_session}"

        # Atomic multi-limiter pre-check (never consumes one bucket if another fails!).
        if self.policy.enforce_rate_limits:
            now = time.monotonic()
            limiters: list[tuple[str, _SlidingRateLimiter]] = []
            if tool == "capture_frame":
                limiters.append(("capture", self._cap_limiter))
            if is_mut or state_mutating:
                limiters.append(("mutation", self._mut_limiter))
            elif is_read:
                limiters.append(("read", self._read_limiter))
            for lname, lim in limiters:
                if not lim.can_allow(now):
                    return None, f"rate_limit_exceeded:{lname}"
            for _lname, lim in limiters:
                lim.record(now)

        return args, None

    def _ensure_baseline_checkpoint(self) -> None:
        """Atomically establish the immutable session baseline `(snapshot_id, persistent_png, sha256)`."""
        if not self.policy.auto_checkpoint or self._baseline_snapshot_id is not None:
            return
        snap = self.session.snapshot_create("director_immutable_baseline")
        snap_id = str(snap["snapshot_id"])
        self._baseline_capture_seq += 1
        png_name = f"director_baseline_{self._baseline_capture_seq}.png"
        # Persist baseline to named PNG in journal captures/ AND require engine raw pixel_sha256!
        # Never fall back to hashing encoded PNG bytes (raw pixel SHA != PNG container SHA!).
        cap = self.session.capture_frame(step=0, name=png_name, save_png=True)
        if cap.get("render_valid") is not True or cap.get("stale_revision") is True:
            raise RuntimeError(f"Baseline capture invalid/stale: {cap}")
        pin_sha = cap.get("pixel_sha256")
        if not isinstance(pin_sha, str) or not pin_sha.strip():
            raise RuntimeError("Baseline capture missing required raw pixel_sha256 pin from engine")
        self._baseline_snapshot_id = snap_id
        self._baseline_capture_png = png_name
        self._baseline_pixel_sha256 = pin_sha.strip()

    def execute_intent(self, intent: DirectorIntent) -> DirectorStatePacket:
        """Validate and execute a single DirectorIntent against the live MCP session."""
        norm_args, denial = self._validate_and_normalize(intent)
        if denial is not None or norm_args is None:
            pkt = DirectorStatePacket(
                protocol=DIRECTOR_PROTOCOL_VERSION,
                timestamp_utc=utc_now_iso(),
                intent_id=intent.intent_id,
                tool=intent.tool,
                accepted=False,
                scene_revision=self.session.scene_revision,
                checkpoint_snapshot_id=self._baseline_snapshot_id,
                denial_reason=denial,
            )
            self.transport.send_state(pkt)
            return pkt

        # Pre-check expected_revision BEFORE creating a baseline checkpoint so rejected stale mutations never checkpoint!
        if intent.expected_revision is not None and intent.expected_revision != self.session.scene_revision:
            pkt = DirectorStatePacket(
                protocol=DIRECTOR_PROTOCOL_VERSION,
                timestamp_utc=utc_now_iso(),
                intent_id=intent.intent_id,
                tool=intent.tool,
                accepted=False,
                scene_revision=self.session.scene_revision,
                checkpoint_snapshot_id=self._baseline_snapshot_id,
                denial_reason=f"stale_scene_revision:expected={intent.expected_revision},actual={self.session.scene_revision}",
            )
            self.transport.send_state(pkt)
            return pkt

        state_mutating = self._is_state_mutating(intent.tool, norm_args)
        if state_mutating:
            self._ensure_baseline_checkpoint()

        try:
            res = self.session.call_tool(
                intent.tool,
                norm_args,
                expected_revision=intent.expected_revision,
            )
            if state_mutating:
                self._mutations_executed += 1
            if intent.tool == "snapshot_create" and res.get("snapshot_id"):
                # Track user snapshot separately; NEVER replace immutable baseline or reset mutation cap!
                self._user_snapshots.append(str(res["snapshot_id"]))
            pkt = DirectorStatePacket(
                protocol=DIRECTOR_PROTOCOL_VERSION,
                timestamp_utc=utc_now_iso(),
                intent_id=intent.intent_id,
                tool=intent.tool,
                accepted=True,
                scene_revision=self.session.scene_revision,
                checkpoint_snapshot_id=self._baseline_snapshot_id,
                result=res,
            )
        except Exception as exc:
            # Keep baseline checkpoint intact on ANY post-dispatch execution/timeout error (outcome on engine
            # may be unknown — `finally: rollback_on_disconnect()` MUST restore the baseline cleanly!).
            pkt = DirectorStatePacket(
                protocol=DIRECTOR_PROTOCOL_VERSION,
                timestamp_utc=utc_now_iso(),
                intent_id=intent.intent_id,
                tool=intent.tool,
                accepted=False,
                scene_revision=self.session.scene_revision,
                checkpoint_snapshot_id=self._baseline_snapshot_id,
                denial_reason=f"execution_error:{redact_secrets(str(exc))}",
            )
        self.transport.send_state(pkt)
        return pkt

    def run_until_eof(self) -> list[DirectorStatePacket]:
        """Process incoming intents until EOF without triggering automatic rollback."""
        packets: list[DirectorStatePacket] = []
        while True:
            intent = self.transport.receive_intent()
            if intent is None:
                break
            packets.append(self.execute_intent(intent))
        return packets

    def run_session(self, *, rollback_on_exit: bool = True) -> dict[str, Any]:
        """Run Director loop with guaranteed `finally` disconnect rollback on EOF or transport error."""
        packets: list[DirectorStatePacket] = []
        transport_error: str | None = None
        rollback_report: dict[str, Any] | None = None
        try:
            while True:
                intent = self.transport.receive_intent()
                if intent is None:
                    break
                packets.append(self.execute_intent(intent))
        except Exception as exc:
            transport_error = f"{type(exc).__name__}: {exc}"
        finally:
            if rollback_on_exit and self._baseline_snapshot_id is not None:
                rollback_report = self.rollback_on_disconnect()
        return {
            "packets": packets,
            "transport_error": transport_error,
            "rollback": rollback_report,
        }

    def rollback_on_disconnect(self) -> dict[str, Any]:
        """Restore immutable baseline Baku snapshot and verify exact FLIP == 0.0 (mean & max)."""
        if self._baseline_snapshot_id is None:
            return {
                "restore_attempted": False,
                "rolled_back": False,
                "verified_exact_rollback": False,
                "exact_flip_zero": False,
                "reason": "no_checkpoint_created",
            }
        try:
            self.session.snapshot_restore(self._baseline_snapshot_id)
            diff: dict[str, Any] | None = None
            verified = False
            if self._baseline_capture_png is not None:
                cap_after = self.session.capture_frame(step=0, save_png=False)
                if cap_after.get("render_valid") is not True or cap_after.get("stale_revision") is True:
                    verified = False
                else:
                    diff = self.session.visual_diff(self._baseline_capture_png, cap_after["artifact_id"])
                    after_sha = cap_after.get("pixel_sha256")
                    sha_ok = (
                        isinstance(self._baseline_pixel_sha256, str)
                        and bool(self._baseline_pixel_sha256)
                        and isinstance(after_sha, str)
                        and bool(after_sha)
                        and after_sha == self._baseline_pixel_sha256
                    )
                    verified = (
                        sha_ok
                        and diff.get("identical") is True
                        and float(diff.get("mean_flip", 1.0)) == 0.0
                        and float(diff.get("max_flip", 1.0)) == 0.0
                    )
            return {
                "restore_attempted": True,
                "rolled_back": verified,
                "verified_exact_rollback": verified,
                "exact_flip_zero": verified,
                "snapshot_id": self._baseline_snapshot_id,
                "baseline_png": self._baseline_capture_png,
                "scene_revision": self.session.scene_revision,
                "rollback_diff": diff,
            }
        except Exception as exc:
            return {
                "restore_attempted": True,
                "rolled_back": False,
                "verified_exact_rollback": False,
                "exact_flip_zero": False,
                "snapshot_id": self._baseline_snapshot_id,
                "error": f"{type(exc).__name__}: {exc}",
            }
