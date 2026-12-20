# Contributing to Flintwake Engine

Flintwake Engine is an **MIT-licensed, agentic-native fork of Godot 4.8-stable** (`upstream-4.8-stable` = `6b1d9928daae3867beddb1110a99468b4b09cf34`).

## Do NOT Submit Flintwake Issues or PRs Upstream

- **Never submit Flintwake bugs, logs, feature requests, or AI-generated PRs to `godotengine/godot`.**
- Report Flintwake-specific bugs and proposals in this repository only.
- If you suspect an issue also exists in stock Godot, reproduce it cleanly on an unmodified upstream Godot 4.8-stable binary with a minimal reproduction project before ever filing upstream.
- Keep `upstream` Git push disabled (`git remote set-url --push upstream DISABLED`).

## Core Engineering Rules

1. **Zero AI Amnesia:** Preserve 100% compatibility with stock Godot 4.x `.tscn`/`.tres` scene formats, node APIs, and C# signatures. All engine additions must stay internal or strictly additive (`Flintwake.*`, `modules/agent_bridge`, opt-in features), verified against exact ClassDB hashes (`CORE=3328341454`, `EDITOR=4127424438`). Keep `short_name = "godot"` and `status = "stable"` in `version.py` (`BUILD_NAME=flintwake`).
2. **MIT Clean-Room Core (Tier 0):** Static core accepts **MIT / Apache-2.0 / BSD-3** source only. Never commit proprietary SDK binaries, GPL/LGPL/AGPL code, or model weights. Any `thirdparty/` addition must include its license file plus entries in `COPYRIGHT.txt` and `thirdparty/README.md`. See [docs/flintwake/TECH_RADAR.md](docs/flintwake/TECH_RADAR.md).
3. **Atomic, Proven Commits:** One focused commit per fix or feature, with a reproducible before/after entry in [docs/flintwake/PROOFS.md](docs/flintwake/PROOFS.md). Keep living docs within their line caps (`AGENTS.md <= 75`, `STATUS.md <= 100`, `PLAN.md <= 220`, `TECH_RADAR.md <= 120`).
4. **AI Agent Transparency:** Disclose AI-assisted contributions clearly in PR descriptions and ensure every check below passes against fresh local output before submitting.
5. **CI Guard:** GitHub Actions are kept disabled / manual-only (`.github/workflows/flintwake-hygiene.yml` uses `workflow_dispatch` only) so forks do not trigger upstream Godot CI suites.

## Required Local Checks

```bash
# Repository hygiene, clean-room allowlist, MCP token budget, skills freshness & rebase dry-run
python3 tools/flintwake/check_hygiene.py --require-binary

# Portable offline Forge verification (zero API keys, zero GPU required)
./tools/flintwake/verify_phase3.sh offline

# Outer-loop Forge unit tests
pytest -q tools/flintwake/tests/test_outer_loop.py
```

For C++ engine changes, build via `./tools/flintwake/build.sh`, keep `DISPLAY`/`WAYLAND_DISPLAY` unset with `--display-driver offscreen --audio-driver Dummy`, and follow the relevant `verify_phase*.sh` suite plus `docs/flintwake/PLAN.md` exit gates.

## License

Contributions are submitted under the repository's [MIT License](LICENSE.txt). Upstream Godot copyright notices and third-party attributions remain preserved in [COPYRIGHT.txt](COPYRIGHT.txt), [LICENSE.txt](LICENSE.txt), and [thirdparty/README.md](thirdparty/README.md).
