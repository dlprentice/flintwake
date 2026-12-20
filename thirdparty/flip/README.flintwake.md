# NVlabs FLIP (Tier 0 — BSD-3-Clause)

- **Upstream:** `https://github.com/NVlabs/flip`
- **Pinned Commit:** `6540b718977062a930874cd054e82b866a2e8a70`
- **License:** BSD-3-Clause (`thirdparty/flip/LICENSE`, Copyright 2020-2025 NVIDIA CORPORATION & AFFILIATES)
- **Files:** Verbatim `src/cpp/FLIP.h` and `LICENSE` (CPU LDR-FLIP evaluator used by `modules/agent_bridge/agent_flip_diff.cpp` for `visual_diff`).
- **Modifications:** None. Compiled with `-fno-exceptions` and local clang diagnostic suppression for `-Wdeprecated-copy-with-user-provided-copy` at the include site.
