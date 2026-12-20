"""Flintwake Engine Phase 3 — Offline Forge & Dual-Council Workflow.

MIT clean-room modular asset pipeline, provenance ledger, SQLite multimodal
memory index, calibrated QA gate, MCP session orchestrator, and optional
Director Mode sidecar. Zero engine build prerequisite; 100% zero-API-key
offline CI passable.
"""
from __future__ import annotations

__version__ = "0.1.0"

from .provenance import (
    PROVENANCE_SCHEMA_VERSION,
    ProvenanceError,
    ProvenanceRecord,
    QuarantineViolationError,
    get_tier3_markers,
    read_provenance,
    sidecar_path_for,
    validate_provenance_record,
    verify_asset_provenance,
    verify_directory_provenance,
    write_provenance,
)
from .providers import (
    AssetValidationError,
    BudgetConfig,
    BudgetExceededError,
    BudgetLedger,
    OfflineOnlyError,
    ProviderResult,
    ProviderUnavailableError,
    ValidationFinding,
    ValidationReport,
    redact_secrets,
)
from .providers.pbr import (
    ComfyTatamiPBRProvider,
    OfflineMockPBRProvider,
    PBRMaterialResult,
    PBRProvider,
    create_pbr_provider,
)

__all__ = [
    "__version__",
    "PROVENANCE_SCHEMA_VERSION",
    "ProvenanceError",
    "ProvenanceRecord",
    "QuarantineViolationError",
    "get_tier3_markers",
    "read_provenance",
    "sidecar_path_for",
    "validate_provenance_record",
    "verify_asset_provenance",
    "verify_directory_provenance",
    "write_provenance",
    "AssetValidationError",
    "BudgetConfig",
    "BudgetExceededError",
    "BudgetLedger",
    "OfflineOnlyError",
    "ProviderResult",
    "ProviderUnavailableError",
    "ValidationFinding",
    "ValidationReport",
    "redact_secrets",
    "ComfyTatamiPBRProvider",
    "OfflineMockPBRProvider",
    "PBRMaterialResult",
    "PBRProvider",
    "create_pbr_provider",
]
