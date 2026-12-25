"""CLI entrypoint for `python3 -m tools.flintwake.forge`."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
from typing import Any

from . import __version__
from .director import DirectorPolicy, DirectorSidecar, OfflineScriptedDirectorTransport
from .memory import AssetMemoryIndex, LocalHashEmbeddingProvider
from .orchestrator import AUDIO_KINDS, ForgeOrchestrator, REPO_ROOT
from .provenance import read_provenance, sha256_file, sidecar_path_for, verify_asset_provenance, verify_directory_provenance
from .providers import BudgetConfig, BudgetLedger, ForgeError, OfflineOnlyError, is_offline_env, redact_secrets, sanitize_structured
from .providers.audio import create_audio_provider
from .providers.pbr import MATERIAL_ROUGHNESS_PRESETS, PBR_CORE_MAPS, TATAMI_EMPIRICAL_SOURCE_Y, create_pbr_provider
from .providers.visual import create_visual_provider
from .qa_gate import DEFAULT_ACCEPT_MAX_RISK, DEFAULT_DIFF_TRIGGER_LINES, GeminiDecision2Adapter, SemanticDiffLinter


def _emit(payload: dict[str, Any], as_json: bool, summary: str = "") -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        if summary:
            print(summary)
        else:
            for k, v in payload.items():
                if isinstance(v, (dict, list)):
                    print(f"{k}: {json.dumps(v, sort_keys=True)}")
                else:
                    print(f"{k}: {v}")


def _parse_kv_options(raw_opts: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for entry in raw_opts:
        if "=" not in entry:
            raise ValueError(f"--option must be key=value, got {entry!r}")
        k, v = entry.split("=", 1)
        k = k.strip()
        vs = v.strip()
        if vs.lower() == "true":
            out[k] = True
        elif vs.lower() == "false":
            out[k] = False
        else:
            try:
                out[k] = json.loads(vs)
            except Exception:
                out[k] = vs
    return out


def _cmd_provenance_check(args: argparse.Namespace) -> int:
    target = pathlib.Path(args.path)
    root = pathlib.Path(args.project_root) if args.project_root else target
    report = verify_directory_provenance(target, project_root=root, strict_missing=args.strict)
    summary = (
        f"provenance check: {'OK' if report['ok'] else 'FAIL'} "
        f"(checked={report['checked_count']}, missing={report['missing_sidecar_count']}, errors={len(report['errors'])})"
    )
    _emit(report, args.json, summary=summary)
    return 0 if report["ok"] else 1


def _cmd_provenance_inspect(args: argparse.Namespace) -> int:
    target = pathlib.Path(args.path)
    if target.name.endswith(".provenance.json"):
        asset_path = target.with_name(target.name[: -len(".provenance.json")])
        ok, errs, rec = verify_asset_provenance(asset_path)
    else:
        ok, errs, rec = verify_asset_provenance(target)
    # Never print raw leaked secrets from an invalid sidecar (including inside error messages)!
    safe_record = None if not ok or rec is None else sanitize_structured(rec.to_dict())
    safe_errs = [redact_secrets(str(e)) for e in errs]
    payload = {"ok": ok, "errors": safe_errs, "record": safe_record}
    summary = f"provenance inspect {target.name}: {'OK' if ok else 'FAIL'} ({len(safe_errs)} errors)"
    _emit(payload, args.json, summary=summary)
    return 0 if ok else 1


def _cmd_semantic_lint(args: argparse.Namespace) -> int:
    git_diff_base = [
        "git",
        "-C",
        str(args.repo_root),
        "-c",
        "diff.mnemonicPrefix=false",
        "-c",
        "diff.noprefix=false",
        "-c",
        "core.quotePath=false",
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--src-prefix=a/",
        "--dst-prefix=b/",
    ]
    if args.diff_file:
        # Read raw bytes so lone CR (`\r`) cannot be translated into LF and desync hunk line counts!
        diff_text = pathlib.Path(args.diff_file).read_bytes().decode("utf-8", errors="surrogateescape")
    elif args.stdin:
        diff_text = sys.stdin.buffer.read().decode("utf-8", errors="surrogateescape")
    elif args.git_range:
        res = subprocess.run(
            [*git_diff_base, "--end-of-options", args.git_range],
            capture_output=True,
            check=True,
        )
        diff_text = res.stdout.decode("utf-8", errors="surrogateescape")
    elif args.staged:
        res = subprocess.run(
            [*git_diff_base, "--cached"],
            capture_output=True,
            check=True,
        )
        diff_text = res.stdout.decode("utf-8", errors="surrogateescape")
    else:
        res = subprocess.run(
            [*git_diff_base, "HEAD"],
            capture_output=True,
            check=True,
        )
        diff_text = res.stdout.decode("utf-8", errors="surrogateescape")
        # Git's diff doesn't know files that were never added. A name with "/" at the end is another repository.
        others = subprocess.run(["git", "-C", str(args.repo_root), "ls-files", "--others", "--exclude-standard", "-z"], capture_output=True, check=True)
        for name in (os.fsdecode(n) for n in others.stdout.split(b"\0") if n and not n.endswith(b"/")):
            res = subprocess.run([*git_diff_base, "--no-index", "--", os.devnull, name], capture_output=True)
            if res.returncode > 1:  # 1 only says that the two differ.
                res.check_returncode()
            diff_text += res.stdout.decode("utf-8", errors="surrogateescape")

    adapter = None
    if not args.offline:
        budget = BudgetLedger(
            BudgetConfig(
                max_usd=args.max_usd,
                max_requests=5,
                allow_paid_api=args.allow_paid,
                offline_only=False,
                ledger_path=args.ledger,
            )
        )
        adapter = GeminiDecision2Adapter(budget=budget)
    linter = SemanticDiffLinter(
        min_changed_lines=args.min_lines,
        decision_adapter=adapter,
        offline=args.offline,
    )
    report = linter.lint_diff(diff_text)
    summary = (
        f"semantic-lint: {'OK' if report['ok'] else 'FAIL'} "
        f"(lines={report['substantive_changed_lines']}, triggered={report['triggered_semantic_pass']}, "
        f"errors={report['error_count']}, warnings={report['warning_count']})"
    )
    _emit(report, args.json, summary=summary)
    return 0 if report["ok"] else 1


def _cmd_memory_index(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.directory).resolve()
    db_path = pathlib.Path(args.db) if args.db else (root / ".forge_memory.sqlite")
    with AssetMemoryIndex(db_path, embedder=LocalHashEmbeddingProvider()) as mem:
        res = mem.sync_from_provenance(root, verify_hashes=not args.no_verify)
        res["stats"] = mem.stats()
    summary = f"memory index: indexed={res['indexed']} pruned={res['pruned_count']} skipped={res['skipped_count']}"
    _emit(res, args.json, summary=summary)
    return 0 if res["skipped_count"] == 0 else 1


def _cmd_memory_query(args: argparse.Namespace) -> int:
    db_path = pathlib.Path(args.db)
    with AssetMemoryIndex(db_path, embedder=LocalHashEmbeddingProvider()) as mem:
        matches = mem.search_similar(
            args.query,
            asset_kind=args.kind,
            tags=args.tag or None,
            min_similarity=args.min_sim,
            top_k=args.top_k,
        )
    payload = {"query": args.query, "count": len(matches), "matches": [m.to_dict() for m in matches]}
    summary = f"memory query ({args.query!r}): {len(matches)} matches"
    _emit(payload, args.json, summary=summary)
    return 0


def _cmd_memory_stats(args: argparse.Namespace) -> int:
    db_path = pathlib.Path(args.db)
    with AssetMemoryIndex(db_path, embedder=LocalHashEmbeddingProvider()) as mem:
        payload = mem.stats()
    summary = f"memory stats: {payload['total_assets']} assets across {len(payload['embedding_spaces'])} embedding spaces"
    _emit(payload, args.json, summary=summary)
    return 0


def _names_no_real_provider(args: argparse.Namespace) -> bool:
    return args.provider.strip().lower().startswith(("auto", "default", "offline", "mock"))


def _refuse_a_placeholder(args: argparse.Namespace) -> None:
    """Offline runs only make placeholders. Whoever names a real provider must not get one with exit code 0."""
    if not _names_no_real_provider(args) and not args.dry_run and (args.offline or is_offline_env()):
        missing = "FLINTWAKE_FORGE_OFFLINE to be unset" if is_offline_env() else "--online"
        raise OfflineOnlyError(f"--provider {args.provider} needs {missing}. For a placeholder, use --provider offline.")


def _refuse_to_replace_other_work(args: argparse.Namespace, out_path: pathlib.Path) -> None:
    """Only a placeholder that Forge made, and that nobody has changed since, may be replaced without asking. What a real provider made can't be made the same again."""
    if args.dry_run or args.overwrite or out_path.is_symlink() or not out_path.is_file():
        return
    height_map = out_path.with_suffix(".png")  # It keeps the checksum of the EXR file beside it.
    record = height_map if out_path.suffix == ".exr" else out_path
    made = read_provenance(record) if sidecar_path_for(record).is_file() else None
    if made is None or (made.sha256 if record == out_path else made.parameters.get("height_exr_sha256")) != sha256_file(out_path):
        raise FileExistsError(f"{out_path} exists and wasn't made by Forge, or was changed since. Use --overwrite to replace it.")
    if not made.provider.startswith("offline_mock"):
        raise FileExistsError(f"{out_path} was made by {made.provider}, and a second run wouldn't make the same again. Use another name, or --overwrite to replace it.")


def _cmd_forge_asset(args: argparse.Namespace) -> int:
    # Preserve unresolved path for symlink checking inside provider validation!
    out_path = pathlib.Path(args.out)
    _refuse_a_placeholder(args)
    _refuse_to_replace_other_work(args, out_path)
    proj_root = pathlib.Path(args.project_root) if args.project_root else None
    opts = _parse_kv_options(args.option or [])
    budget = BudgetLedger(
        BudgetConfig(
            max_usd=args.max_usd,
            max_requests=5,
            allow_paid_api=(not args.offline) and args.allow_paid,
            allow_subscription_cli=(not args.offline) and args.allow_subscription,
            allow_external_cli=(not args.offline) and args.allow_external,
            offline_only=args.offline,
            ledger_path=args.ledger,
        )
    )
    if args.kind in AUDIO_KINDS:
        prov = create_audio_provider(
            args.provider,
            offline=args.offline,
            budget=budget,
            preserve_explicit=args.dry_run,
        )
        if args.kind == "audio_voice":
            v_arg = next(
                (c.strip() for c in (opts.get("voice"), opts.get("voice_id")) if isinstance(c, str) and c.strip()),
                None,
            )
            st_arg = str(opts["style"]).strip() if isinstance(opts.get("style"), str) and opts["style"].strip() else None
            res = prov.generate_voice(
                args.prompt,
                out_path,
                project_root=proj_root,
                voice=v_arg,
                style=st_arg,
                seed=args.seed,
                tags=args.tag,
                dry_run=args.dry_run,
            )
        elif args.kind == "audio_sfx":
            res = prov.generate_sfx(
                args.prompt,
                out_path,
                project_root=proj_root,
                duration_sec=args.duration,
                seed=args.seed,
                tags=args.tag,
                dry_run=args.dry_run,
            )
        else:
            res = prov.generate_music(
                args.prompt,
                out_path,
                project_root=proj_root,
                duration_sec=args.duration,
                seed=args.seed,
                tags=args.tag,
                dry_run=args.dry_run,
            )
    else:
        prov = create_visual_provider(
            args.provider,
            offline=args.offline,
            budget=budget,
            preserve_explicit=args.dry_run,
        )
        res = prov.generate(
            args.kind,
            args.prompt,
            out_path,
            project_root=proj_root,
            width=args.width,
            height=args.height,
            seed=args.seed,
            tags=args.tag,
            options=opts,
            dry_run=args.dry_run,
        )
    summary = f"forge asset ({res.asset_kind}): {res.asset_path} sha256={res.sha256[:12]} provider={res.provider}"
    _emit(res.to_dict(), args.json, summary=summary)
    return 0


def _cmd_forge_pbr(args: argparse.Namespace) -> int:
    in_path = pathlib.Path(args.input)
    out_dir = pathlib.Path(args.out_dir)
    stem = (args.stem or in_path.stem).strip()
    for name in (*(f"{role}.png" for role in PBR_CORE_MAPS), "height.exr", *(["orm.png"] if args.pack_orm else [])):
        _refuse_to_replace_other_work(args, out_dir / f"{stem}_{name}")
    proj_root = pathlib.Path(args.project_root) if args.project_root else None
    db_path = pathlib.Path(args.db) if args.db else None
    colab_cfg = pathlib.Path(args.colab_config) if args.colab_config else None
    budget = BudgetLedger(
        BudgetConfig(
            max_usd=args.max_usd,
            max_requests=5,
            allow_paid_api=(not args.offline) and args.allow_paid,
            allow_subscription_cli=(not args.offline) and args.allow_subscription,
            allow_external_cli=(not args.offline) and args.allow_external,
            offline_only=args.offline,
            ledger_path=args.ledger,
        )
    )
    prov = create_pbr_provider(
        args.provider,
        offline=args.offline,
        endpoint=args.endpoint,
        backend=args.backend,
        colab_gpu=args.colab_gpu,
        colab_config=colab_cfg,
        budget=budget,
        preserve_explicit=args.dry_run,
    )
    res = prov.generate_pbr_set(
        in_path,
        out_dir,
        stem=args.stem,
        project_root=proj_root,
        memory_db_path=db_path,
        tile_x=args.tile_x,
        tile_y=args.tile_y,
        pack_orm=args.pack_orm,
        normal_source_y=args.normal_source_y,
        normal_target_y=args.target_y,
        material_class=args.material_class,
        detrend_edges=False if args.keep_edges else None,
        supersample_to_1k=args.supersample,
        tags=args.tag,
        timeout_sec=args.timeout_sec,
        dry_run=args.dry_run,
    )
    summary = (
        f"forge pbr ({res.stem}): {len(res.maps)} maps "
        f"provider={res.provider} backend={res.backend} cache_hit={res.cache_hit} flipped_y={res.normal_green_flipped}"
    )
    _emit(res.to_dict() | {"machine_left_running": prov.machine_left_running}, args.json, summary=summary)
    return 1 if prov.machine_left_running else 0


def _cmd_forge_slice(args: argparse.Namespace) -> int:
    spec = json.loads(pathlib.Path(args.spec).read_text(encoding="utf-8"))
    out_dir = pathlib.Path(args.out_dir)
    budget = BudgetLedger(
        BudgetConfig(
            max_usd=args.max_usd,
            max_requests=args.max_requests,
            allow_paid_api=(not args.offline) and args.allow_paid,
            allow_subscription_cli=(not args.offline) and args.allow_subscription,
            allow_external_cli=(not args.offline) and args.allow_external,
            offline_only=args.offline,
            ledger_path=args.ledger,
        )
    )
    orch = ForgeOrchestrator(offline=args.offline, budget=budget)
    report = orch.run_vertical_slice(
        spec,
        out_dir,
        live_render=args.live_render,
        verify_rollback=args.verify_rollback,
        overwrite_project=args.overwrite_project,
    )
    ok = report["build"]["provenance_report"]["ok"]
    if args.live_render:
        lr = report.get("live_render")
        ok = ok and lr is not None and (lr["qa_verdict"]["route"] == "AUTO_ACCEPT")
    summary = f"forge slice: {'OK' if ok else 'FAIL'} (generated={report['build']['generated_count']}, dedup={report['build']['dedup_hits']})"
    _emit(report, args.json, summary=summary)
    return 0 if ok else 1


def _cmd_trace_pixel(args: argparse.Namespace) -> int:
    from .orchestrator import FlintwakeMcpClient

    x_str, y_str = args.pixel.split(",", 1)
    x, y = int(x_str.strip()), int(y_str.strip())
    proj_root = pathlib.Path(args.project_root).resolve()
    cli = FlintwakeMcpClient(args.socket)
    try:
        cli.connect()
        probe, is_err, _ = cli.call_tool("render_pixel_probe", {"x": x, "y": y, "radius": args.radius, "step": 0})
        if is_err:
            _emit({"ok": False, "error": probe}, args.json)
            return 1
        traces = []
        with AssetMemoryIndex(pathlib.Path(args.db), embedder=LocalHashEmbeddingProvider()) as mem:
            for hit in probe.get("hits", []):
                src = str(hit.get("flintwake_source") or "")
                mem_row = mem.lookup_by_source(src, project_root=proj_root) if src else None
                prov_ok, prov_errs = False, []
                if mem_row is not None:
                    prov_ok, prov_errs, rec = verify_asset_provenance(proj_root / mem_row["rel_path"], project_root=proj_root)
                    if prov_ok and rec is not None and (rec.flintwake_source != src or rec.sha256 != mem_row["sha256"]):
                        prov_ok = False
                        prov_errs.append("revision_or_sha_mismatch")
                traces.append(
                    {
                        "node_path": hit.get("node_path"),
                        "flintwake_source": src,
                        "memory_record": mem_row,
                        "provenance_verified": prov_ok,
                        "provenance_errors": prov_errs,
                    }
                )
        verified_any = any(t["provenance_verified"] for t in traces)
        all_sourced_ok = all((not t["flintwake_source"]) or t["provenance_verified"] for t in traces)
        probe_fresh = (
            probe.get("render_valid") is True
            and probe.get("stale_revision") is not True
            and probe.get("truncated") is not True
            and probe.get("budget_truncated") is not True
        )
        ok = probe_fresh and verified_any and all_sourced_ok
        payload = {"ok": ok, "x": x, "y": y, "pixel_rgba8": probe.get("pixel_rgba8"), "traces": traces}
        summary = f"trace ({x},{y}): {'OK' if ok else 'FAIL'} ({len(traces)} hits, verified={sum(1 for t in traces if t['provenance_verified'])})"
        _emit(payload, args.json, summary=summary)
        return 0 if ok else 1
    finally:
        cli.close()


def _cmd_new_game(args: argparse.Namespace) -> int:
    from .scaffold import scaffold_new_game

    editor = pathlib.Path(args.editor_bin) if args.editor_bin else None
    feed = pathlib.Path(args.nuget_feed) if args.nuget_feed else None
    res = scaffold_new_game(
        args.slug,
        pathlib.Path(args.dir),
        nuget_feed=feed,
        editor_bin=editor,
        overwrite=args.overwrite,
        build_check=args.build_check,
    )
    summary = (
        f"new-game ({res['slug']}): {'OK' if res['ok'] else 'FAIL'} "
        f"-> {res['project_dir']} ({res['elapsed_ms']:.0f}ms)"
    )
    _emit(res, args.json, summary=summary)
    return 0 if res["ok"] else 1


def _cmd_hunt_defects(args: argparse.Namespace) -> int:
    from .defect_hunter import hunt_defects

    orbit_args = json.loads(args.orbit_args) if args.orbit_args else None
    adapter = None
    owns_adapter = False
    try:
        if not args.offline and not args.dry_run:
            budget = BudgetLedger(
                BudgetConfig(
                    max_usd=args.max_usd,
                    max_requests=20,
                    allow_paid_api=args.allow_paid,
                    offline_only=False,
                    ledger_path=args.ledger,
                )
            )
            adapter = GeminiDecision2Adapter(budget=budget)
            owns_adapter = True
        elif args.offline and not args.dry_run:
            raise ForgeError("hunt-defects requires --online --allow-paid or --dry-run (or Python API with mock adapter)")

        res = hunt_defects(
            sweep_dir=pathlib.Path(args.sweep_dir) if args.sweep_dir else None,
            socket_path=args.socket,
            orbit_args=orbit_args,
            out_dir=pathlib.Path(args.out_dir) if args.out_dir else None,
            adapter=adapter,
            flag_risk_threshold=args.risk_threshold,
            flag_score_max=args.score_max,
            image_resolution=args.resolution,
            dry_run=args.dry_run,
        )
    finally:
        if owns_adapter and adapter is not None:
            adapter.close()
    summary = (
        f"hunt-defects: {'OK' if res['ok'] else 'FAIL'} "
        f"(views={res['views_inspected']}, flagged={res['views_flagged']}, cost=${res['total_cost_usd']:.6f})"
    )
    _emit(res, args.json, summary=summary)
    if not res["ok"]:
        return 1
    if getattr(args, "fail_on_flagged", False) and res.get("promotion_blocked"):
        return 2
    return 0


def _cmd_material_bench(args: argparse.Namespace) -> int:
    from .material_bench import run_material_bench

    maps = {
        "albedo": args.albedo,
        "normal": args.normal,
        "roughness": args.roughness,
        "ao": args.ao,
        "height": args.height,
    }
    res = run_material_bench(
        maps,
        pathlib.Path(args.out_dir),
        material_name=args.name,
        tile_x=not args.no_tile_x,
        tile_y=not args.no_tile_y,
        expected_normal_y=args.normal_y,
        live_render=args.live_render,
        editor_bin=pathlib.Path(args.editor_bin) if args.editor_bin else None,
        gpu=args.gpu,
    )
    summary = (
        f"material-bench ({res['material_name']}): {'OK' if res['ok'] else 'FAIL'} "
        f"(channels_ok={res['channels_ok']})"
    )
    _emit(res, args.json, summary=summary)
    return 0 if res["ok"] else 1


def _cmd_director_replay(args: argparse.Namespace) -> int:
    from .orchestrator import FlintwakeMcpClient

    class _DirectSessionProxy:
        """Minimal session adapter over an already-running `--mcp-socket` for CLI replay."""

        def __init__(self, sock: str) -> None:
            self._cli = FlintwakeMcpClient(sock)
            self._cli.connect()
            info, is_err, _ = self._cli.call_tool("scene_info", {})
            self.scene_revision = int(info.get("scene_revision", 1)) if not is_err else 1

        def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *, expected_revision: int | None = None) -> dict[str, Any]:
            if expected_revision is not None and expected_revision != self.scene_revision:
                raise RuntimeError(f"stale revision: expected {expected_revision} != {self.scene_revision}")
            payload, is_err, _ = self._cli.call_tool(name, arguments or {})
            if is_err:
                raise RuntimeError(str(payload))
            if isinstance(payload.get("scene_revision"), int) and not isinstance(payload.get("scene_revision"), bool):
                # Enforce monotonic scene_revision so stale captures never roll cached revision backward!
                rev = int(payload["scene_revision"])
                if rev > self.scene_revision:
                    self.scene_revision = rev
            elif name in ("node_set", "node_create", "node_delete", "scene_load", "snapshot_restore"):
                self.scene_revision += 1
            return payload

        def snapshot_create(self, label: str = "") -> dict[str, Any]:
            return self.call_tool("snapshot_create", {"label": label} if label else {})

        def snapshot_restore(self, snapshot_id: str) -> dict[str, Any]:
            return self.call_tool("snapshot_restore", {"snapshot_id": snapshot_id})

        def capture_frame(self, *, step: int = 0, name: str | None = None, save_png: bool = False) -> dict[str, Any]:
            a: dict[str, Any] = {"step": step, "save_png": save_png}
            if name:
                a["name"] = name
            return self.call_tool("capture_frame", a)

        def visual_diff(self, ref: str, test: str) -> dict[str, Any]:
            return self.call_tool("visual_diff", {"ref": ref, "test": test})

        def close(self) -> None:
            self._cli.close()

    proxy = _DirectSessionProxy(args.socket)
    try:
        transport = OfflineScriptedDirectorTransport.from_jsonl(pathlib.Path(args.script))
        # A script arrives all at once and it ends. The rate limits and the budget hold back a live model, and would drop calls here.
        policy = DirectorPolicy(read_only=not args.allow_mutations, enforce_rate_limits=False, max_mutations_per_session=sys.maxsize)
        sidecar = DirectorSidecar(proxy, transport, policy=policy)  # type: ignore[arg-type]
        run_res = sidecar.run_session(rollback_on_exit=not args.no_rollback_on_exit)
        packets = run_res["packets"]
        rb = run_res["rollback"]
        reasons = [p.denial_reason for p in packets if not p.accepted]
        denied = len(reasons)
        rollback_ok = True if rb is None else bool(rb.get("verified_exact_rollback", False))
        ok = run_res["transport_error"] is None and denied == 0 and rollback_ok
        payload = {
            "ok": ok,
            "turns": len(packets),
            "accepted": sum(1 for p in packets if p.accepted),
            "denied": denied,
            "transport_error": run_res["transport_error"],
            "packets": [p.to_dict() for p in packets],
            "rollback": rb,
        }
        summary = f"director replay: {'OK' if ok else 'FAIL'} (turns={len(packets)}, denied={denied}, rollback_ok={rollback_ok})" + (f", first denial: {reasons[0]}" if reasons else "")
        _emit(payload, args.json, summary=summary)
        return 0 if ok else 1
    finally:
        proxy.close()


class _RedactingArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass that redacts credential/secret patterns from stderr error messages."""

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {redact_secrets(message)}\n")


def build_parser() -> argparse.ArgumentParser:
    p = _RedactingArgumentParser(
        prog="python3 -m tools.flintwake.forge",
        description=f"Flintwake Offline Forge & Dual-Council CLI (v{__version__})",
    )
    p.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    sub = p.add_subparsers(dest="group", required=True)

    # provenance
    prov_p = sub.add_parser("provenance", help="Validate or inspect *.provenance.json sidecars")
    prov_sub = prov_p.add_subparsers(dest="subcmd", required=True)
    pc = prov_sub.add_parser("check", help="Verify all sidecars and quarantine rules in a directory")
    pc.add_argument("path", help="Directory to scan")
    pc.add_argument("--project-root", help="Optional project root for relative asset_path checks")
    pc.add_argument("--strict", action="store_true", help="Fail if any asset file lacks a sidecar")
    pc.set_defaults(func=_cmd_provenance_check)

    pi = prov_sub.add_parser("inspect", help="Inspect and verify a single asset or sidecar")
    pi.add_argument("path", help="Asset or *.provenance.json path")
    pi.set_defaults(func=_cmd_provenance_inspect)

    # semantic-lint
    sl = sub.add_parser("semantic-lint", help="Run Flintwake semantic diff linter (>15-line trigger)")
    sl.add_argument("--diff-file", help="Unified diff file to lint")
    sl.add_argument("--stdin", action="store_true", help="Read unified diff explicitly from stdin")
    sl.add_argument("--staged", action="store_true", help="Lint staged git index diff (--cached)")
    sl.add_argument("--git-range", help="Git diff range (e.g. upstream-4.8-stable..HEAD)")
    sl.add_argument("--repo-root", default=str(REPO_ROOT), help="Git repository root")
    sl.add_argument("--min-lines", type=int, default=DEFAULT_DIFF_TRIGGER_LINES, help="Substantive line threshold (default 15)")
    sl.add_argument("--offline", action="store_true", default=True, help="Run offline deterministic checks only (default)")
    sl.add_argument("--online", dest="offline", action="store_false", help="Also run calibrated gemini-decision-2 checks")
    sl.add_argument("--allow-paid", action="store_true", help="Authorize paid API calls when --online is set")
    sl.add_argument("--max-usd", type=float, default=0.05, help="Max USD budget for online decision-2 checks")
    sl.add_argument("--ledger", help="Persistent budget ledger file path")
    sl.set_defaults(func=_cmd_semantic_lint)

    # memory
    mem_p = sub.add_parser("memory", help="Query or rebuild SQLite multimodal asset memory index")
    mem_sub = mem_p.add_subparsers(dest="subcmd", required=True)
    mi = mem_sub.add_parser("index", help="Sync SQLite index from *.provenance.json sidecars")
    mi.add_argument("directory", help="Project directory containing assets + sidecars")
    mi.add_argument("--db", help="SQLite DB path (default: <directory>/.forge_memory.sqlite)")
    mi.add_argument("--no-verify", action="store_true", help="Skip disk SHA-256 verification (still enforces quarantine)")
    mi.set_defaults(func=_cmd_memory_index)

    mq = mem_sub.add_parser("query", help="Search similar assets by cosine similarity")
    mq.add_argument("query", help="Search prompt or asset description")
    mq.add_argument("--db", required=True, help="Path to SQLite memory DB")
    mq.add_argument("--kind", help="Optional asset_kind filter")
    mq.add_argument("--tag", action="append", default=[], help="Optional tag hint")
    mq.add_argument("--min-sim", type=float, default=0.5, help="Minimum cosine similarity")
    mq.add_argument("--top-k", type=int, default=5, help="Maximum matches to return")
    mq.set_defaults(func=_cmd_memory_query)

    ms = mem_sub.add_parser("stats", help="Show SQLite memory index statistics")
    ms.add_argument("--db", required=True, help="Path to SQLite memory DB")
    ms.set_defaults(func=_cmd_memory_stats)

    # forge
    fg_p = sub.add_parser("forge", help="Generate individual assets or full declarative vertical slices")
    fg_sub = fg_p.add_subparsers(dest="subcmd", required=True)
    fa = fg_sub.add_parser("asset", help="Generate a single asset + verified *.provenance.json")
    fa.add_argument("--kind", required=True, help="texture|normal_map|depth_map|mask|svg|mesh|motion_clip|shader|ui_spec|audio_voice|audio_sfx|audio_music")
    fa.add_argument("--prompt", required=True, help="Asset prompt")
    fa.add_argument("--out", required=True, help="Output file path")
    fa.add_argument("--project-root", help="Optional project root")
    fa.add_argument("--provider", default="auto", help="Provider adapter name")
    fa.add_argument("--overwrite", action="store_true", help="Also replace a file that a real provider made, that Forge didn't make, or that was changed since. Without it only placeholders are replaced")
    fa.add_argument("--width", type=int, default=128)
    fa.add_argument("--height", type=int, default=128)
    fa.add_argument("--duration", type=float, default=1.0)
    fa.add_argument("--seed", type=int, default=42)
    fa.add_argument("--tag", action="append", default=[])
    fa.add_argument("--option", action="append", default=[], help="Provider option key=value (repeatable)")
    fa.add_argument("--offline", action="store_true", default=True)
    fa.add_argument("--online", dest="offline", action="store_false")
    fa.add_argument("--allow-paid", action="store_true")
    fa.add_argument("--allow-subscription", action="store_true")
    fa.add_argument("--allow-external", action="store_true")
    fa.add_argument("--dry-run", action="store_true")
    fa.add_argument("--max-usd", type=float, default=0.15)
    fa.add_argument("--ledger", help="Persistent budget ledger file path")
    fa.set_defaults(func=_cmd_forge_asset)

    fpbr = fg_sub.add_parser("pbr", help="Generate 5-map PBR (+ optional Godot ORM) via Comfy Tatami")
    fpbr.add_argument("--input", required=True, help="Flat top-down input albedo/texture image (.png/.jpg/.webp)")
    fpbr.add_argument("--out-dir", required=True, help="Output directory for PBR maps + *.provenance.json")
    fpbr.add_argument("--stem", help="Optional output filename stem (defaults to input stem)")
    fpbr.add_argument("--project-root", help="Optional project root for path confinement & relative provenance")
    fpbr.add_argument("--db", help="Optional SQLite asset memory DB path for SHA-256/tiling dedup")
    fpbr.add_argument("--provider", default="auto", help="PBR provider adapter (auto|comfy_tatami|offline)")
    fpbr.add_argument("--overwrite", action="store_true", help="Also replace maps that a real provider made, that Forge didn't make, or that were changed since. Without it only placeholders are replaced")
    fpbr.add_argument("--endpoint", help="ComfyUI HTTP endpoint URL (e.g. http://127.0.0.1:8188)")
    fpbr.add_argument("--backend", default="auto", choices=("auto", "http", "colab"), help="Dispatch backend")
    fpbr.add_argument("--colab-gpu", default="L4", help="Colab GPU variant when using --backend colab (L4|A100|H100|G4|T4)")
    fpbr.add_argument("--colab-config", help="Optional isolated colab-cli session config JSON path")
    fpbr.add_argument("--tile-x", dest="tile_x", action="store_true", default=True, help="Enable X seamless tiling (default on)")
    fpbr.add_argument("--no-tile-x", dest="tile_x", action="store_false")
    fpbr.add_argument("--tile-y", dest="tile_y", action="store_true", default=True, help="Enable Y seamless tiling (default on)")
    fpbr.add_argument("--no-tile-y", dest="tile_y", action="store_false")
    fpbr.add_argument("--keep-edges", action="store_true", help="Don't even out the colour and height near the border. Needed when a groove, a seam or trim lies there")
    fpbr.add_argument("--material-class", default="raw", choices=sorted(MATERIAL_ROUGHNESS_PRESETS), help="Spread the roughness over the range of this material (default raw: as the model gives it)")
    fpbr.add_argument("--supersample", action="store_true", help="Work at 2048 pixels and scale the maps down to 1024")
    fpbr.add_argument("--pack-orm", action="store_true", help="Also emit Godot ORM RGB PNG (R=AO, G=Roughness, B=0)")
    fpbr.add_argument("--normal-source-y", default=TATAMI_EMPIRICAL_SOURCE_Y, choices=("up", "down"))
    fpbr.add_argument("--target-y", default="up", choices=("up", "down"))
    fpbr.add_argument("--tag", action="append", default=[])
    fpbr.add_argument("--timeout-sec", type=float, default=900.0)
    fpbr.add_argument("--offline", action="store_true", default=True)
    fpbr.add_argument("--online", dest="offline", action="store_false")
    fpbr.add_argument("--allow-paid", action="store_true")
    fpbr.add_argument("--allow-subscription", action="store_true")
    fpbr.add_argument("--allow-external", action="store_true")
    fpbr.add_argument("--dry-run", action="store_true")
    fpbr.add_argument("--max-usd", type=float, default=0.15)
    fpbr.add_argument("--ledger", help="Persistent budget ledger file path")
    fpbr.set_defaults(func=_cmd_forge_pbr)

    fs = fg_sub.add_parser("slice", help="Build (and optionally live-render) a declarative vertical-slice spec")
    fs.add_argument("spec", help="Path to declarative slice JSON spec")
    fs.add_argument("--out-dir", required=True, help="Output project directory")
    fs.add_argument("--offline", action="store_true", default=True)
    fs.add_argument("--online", dest="offline", action="store_false")
    fs.add_argument("--allow-paid", action="store_true")
    fs.add_argument("--allow-subscription", action="store_true")
    fs.add_argument("--allow-external", action="store_true")
    fs.add_argument("--max-usd", type=float, default=0.50)
    fs.add_argument("--max-requests", type=int, default=20)
    fs.add_argument("--ledger", help="Persistent budget ledger file path")
    fs.add_argument("--overwrite-project", action="store_true", help="Also write into a folder that Forge didn't make, and replace files that were changed since")
    fs.add_argument("--live-render", action="store_true", help="Launch offscreen Flintwake GPU render & QA checks")
    fs.add_argument("--verify-rollback", dest="verify_rollback", action="store_true", default=True, help="Verify edit -> visual_diff -> Baku rollback FLIP 0.0 (default on)")
    fs.add_argument("--no-verify-rollback", dest="verify_rollback", action="store_false", help="Skip rollback check (routes QA to HUMAN_REVIEW_QUEUE)")
    fs.set_defaults(func=_cmd_forge_slice)

    # trace
    tr_p = sub.add_parser("trace", help="Trace a rendered pixel back to SQLite memory & *.provenance.json")
    tr_p.add_argument("--pixel", required=True, help="Pixel coordinates as X,Y (e.g. 320,180)")
    tr_p.add_argument("--socket", required=True, help="Path to Flintwake --mcp-socket")
    tr_p.add_argument("--db", required=True, help="Path to SQLite asset memory DB")
    tr_p.add_argument("--project-root", required=True, help="Project directory root")
    tr_p.add_argument("--radius", type=int, default=0, help="Optional pixel probe radius")
    tr_p.set_defaults(func=_cmd_trace_pixel)

    # new-game
    ng = sub.add_parser("new-game", help="Scaffold a ready-to-verify Flintwake C# Forward+ game")
    ng.add_argument("slug", help="Lowercase game slug (e.g. pine-ridge)")
    ng.add_argument("--dir", required=True, help="Target project directory")
    ng.add_argument("--nuget-feed", help="Optional explicit path to local Flintwake nupkgs feed")
    ng.add_argument("--editor-bin", help="Optional explicit path to Flintwake editor binary")
    ng.add_argument("--overwrite", action="store_true", help="Overwrite an existing scaffolded directory")
    ng.add_argument("--build-check", action="store_true", help="Run dotnet build after scaffolding")
    ng.set_defaults(func=_cmd_new_game)

    # hunt-defects
    hd = sub.add_parser("hunt-defects", help="360-degree contact-sheet defect hunter emitting repair tickets")
    hd.add_argument("--sweep-dir", help="Pre-captured orbit_sweep directory with contact_sheet.png + manifest.json")
    hd.add_argument("--socket", help="Running Flintwake --mcp-socket path")
    hd.add_argument("--orbit-args", help="Optional JSON arguments object passed to orbit_sweep")
    hd.add_argument("--out-dir", help="Output directory for cropped PNGs and repair_tickets.json")
    hd.add_argument("--risk-threshold", type=float, default=DEFAULT_ACCEPT_MAX_RISK)
    hd.add_argument("--score-max", type=float, default=2.0)
    hd.add_argument("--resolution", default="ultra_high", choices=("low", "medium", "high", "ultra_high"))
    hd.add_argument("--offline", action="store_true", default=True)
    hd.add_argument("--online", dest="offline", action="store_false")
    hd.add_argument("--allow-paid", action="store_true")
    hd.add_argument("--dry-run", action="store_true")
    hd.add_argument("--max-usd", type=float, default=0.05)
    hd.add_argument("--ledger", help="Persistent budget ledger file path")
    hd.add_argument("--fail-on-flagged", action="store_true", help="Exit 2 when any tile is flagged")
    hd.set_defaults(func=_cmd_hunt_defects)

    # material-bench
    mb = sub.add_parser("material-bench", help="Build and validate a closed-loop PBR MaterialBench project")
    mb.add_argument("--name", default="bench_mat")
    mb.add_argument("--out-dir", required=True)
    mb.add_argument("--albedo", required=True)
    mb.add_argument("--normal", required=True)
    mb.add_argument("--roughness", required=True)
    mb.add_argument("--ao", required=True)
    mb.add_argument("--height", required=True)
    mb.add_argument("--no-tile-x", action="store_true")
    mb.add_argument("--no-tile-y", action="store_true")
    mb.add_argument("--normal-y", default="up", choices=("up", "down"))
    mb.add_argument("--live-render", action="store_true")
    mb.add_argument("--editor-bin")
    mb.add_argument("--gpu", default="nvidia", choices=("nvidia", "intel"))
    mb.set_defaults(func=_cmd_material_bench)

    # director
    dir_p = sub.add_parser("director", help="Run Director Mode sidecar over --mcp-socket")
    dir_sub = dir_p.add_subparsers(dest="subcmd", required=True)
    dr = dir_sub.add_parser("replay", help="Replay a JSONL Director intent script against a live MCP socket")
    dr.add_argument("script", help="Path to JSONL intents file")
    dr.add_argument("--socket", required=True, help="Path to Flintwake --mcp-socket")
    dr.add_argument("--allow-mutations", action="store_true", help="Enable scoped transform/light mutations (default read-only)")
    dr.add_argument("--no-rollback-on-exit", action="store_true", help="Keep mutations instead of rolling back on exit")
    dr.add_argument("--strict", action="store_true", help="No effect: a denied intent always exits nonzero")
    dr.set_defaults(func=_cmd_director_replay)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ForgeError, ValueError, FileNotFoundError, FileExistsError, RuntimeError) as exc:
        safe_err = redact_secrets(str(exc))
        err_payload = {"ok": False, "error_type": type(exc).__name__, "error": safe_err}
        if getattr(args, "json", False):
            print(json.dumps(err_payload, indent=2, sort_keys=True), file=sys.stderr)
        else:
            print(f"ERROR ({type(exc).__name__}): {safe_err}", file=sys.stderr)
        return 1
