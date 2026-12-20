#!/usr/bin/env bash
# Reproducible Tier-1 build script for open-source Valve Steam Audio (Apache-2.0,
# zero proprietary Intel IPP/MKL/Embree) + stechyo/godot-steam-audio (MIT)
# GDExtension built against Flintwake's live Godot 4.8 extension API.
#
# Output addon (git-ignored): local-data/tier1-addons/godot-steam-audio/
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORK_DIR="${FLINTWAKE_STEAM_AUDIO_WORK:-/var/tmp/flintwake-qa/tier1-steam-audio}"
OUT_ADDON="${FLINTWAKE_STEAM_AUDIO_OUT:-$REPO_ROOT/local-data/tier1-addons/godot-steam-audio}"
EDITOR_BIN="${FLINTWAKE_EDITOR_BIN:-$REPO_ROOT/bin/godot.linuxbsd.editor.x86_64.llvm.mono}"
JOBS="${FLINTWAKE_JOBS:-16}"

if [[ ! -x "$EDITOR_BIN" ]]; then
    echo "ERROR: Flintwake editor binary not found at $EDITOR_BIN" >&2
    exit 1
fi

mkdir -p "$WORK_DIR" "$OUT_ADDON"
SRC_DIR="$WORK_DIR/godot-steam-audio"

echo "[1/5] Preparing stechyo/godot-steam-audio (pinned) + submodules in $SRC_DIR..."
SA_ADDON_COMMIT="8f65c29b21c1d8cdbf2d6dbfc53c92ef95dd2a93"
if [[ ! -d "$SRC_DIR/.git" ]]; then
    git init "$SRC_DIR"
    git -C "$SRC_DIR" remote add origin https://github.com/stechyo/godot-steam-audio.git
    git -C "$SRC_DIR" fetch --depth 1 origin "$SA_ADDON_COMMIT"
    git -C "$SRC_DIR" checkout --detach "$SA_ADDON_COMMIT"
fi
CUR_SA_COMMIT="$(git -C "$SRC_DIR" rev-parse HEAD)"
if [[ "$CUR_SA_COMMIT" != "$SA_ADDON_COMMIT" ]]; then
    echo "ERROR: $SRC_DIR HEAD ($CUR_SA_COMMIT) != pinned $SA_ADDON_COMMIT" >&2
    exit 1
fi
git -C "$SRC_DIR" submodule update --init --recursive --depth 1

echo "[2/5] Building clean-room libphonon.so (Apache-2.0: IPP=OFF MKL=OFF EMBREE=OFF PFFFT+libmysofa)..."
SA_SRC="$SRC_DIR/src/lib/steamaudio"
SA_BUILD="$WORK_DIR/steamaudio-build"
SA_STAGE="$WORK_DIR/steamaudio-stage"
rm -rf "$SA_STAGE"

# Build open-source PFFFT + libmysofa statically with -fPIC if needed, or let Steam Audio CMake find/build them.
PFFFT_DIR="$SRC_DIR/src/lib/pffft"
PFFFT_BUILD="$WORK_DIR/pffft-build"
mkdir -p "$PFFFT_BUILD"
if [[ ! -f "$PFFFT_BUILD/libpffft.a" ]]; then
    clang -O3 -fPIC -c "$PFFFT_DIR/pffft.c" -o "$PFFFT_BUILD/pffft.o"
    clang -O3 -fPIC -c "$PFFFT_DIR/pffft_common.c" -o "$PFFFT_BUILD/pffft_common.o"
    clang -O3 -fPIC -c "$PFFFT_DIR/fftpack.c" -o "$PFFFT_BUILD/fftpack.o" 2>/dev/null || true
    ar rcs "$PFFFT_BUILD/libpffft.a" "$PFFFT_BUILD"/*.o
fi

MYSOFA_DIR="$SRC_DIR/src/lib/libmysofa"
MYSOFA_BUILD="$WORK_DIR/mysofa-build"
MYSOFA_INSTALL="$WORK_DIR/mysofa-install"
if [[ ! -f "$MYSOFA_INSTALL/lib/libmysofa.a" && ! -f "$MYSOFA_INSTALL/lib64/libmysofa.a" ]]; then
    cmake -S "$MYSOFA_DIR" -B "$MYSOFA_BUILD" \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
        -DCMAKE_C_FLAGS="-O3 -fPIC" \
        -DBUILD_TESTS=OFF \
        -DBUILD_SHARED_LIBS=OFF \
        -DCMAKE_INSTALL_PREFIX="$MYSOFA_INSTALL"
    cmake --build "$MYSOFA_BUILD" -j"$JOBS"
    cmake --install "$MYSOFA_BUILD"
fi
MYSOFA_LIB="$(find "$MYSOFA_INSTALL" -name 'libmysofa.a' | head -n 1)"

# Steam Audio core/CMakeLists.txt expects pre-staged dep trees under core/deps/ when building standalone.
mkdir -p "$SA_SRC/core/deps/pffft/include" "$SA_SRC/core/deps/pffft/lib/linux-x64/release"
cp -f "$PFFFT_DIR/pffft.h" "$SA_SRC/core/deps/pffft/include/"
cp -f "$PFFFT_BUILD/libpffft.a" "$SA_SRC/core/deps/pffft/lib/linux-x64/release/"

mkdir -p "$SA_SRC/core/deps/mysofa/include" "$SA_SRC/core/deps/mysofa/lib/linux-x64/release" "$SA_SRC/core/deps/zlib/include"
cp -f "$MYSOFA_INSTALL/include/mysofa.h" "$SA_SRC/core/deps/mysofa/include/"
cp -f "$MYSOFA_INSTALL/include/mysofa_export.h" "$SA_SRC/core/deps/mysofa/include/" 2>/dev/null || true
cp -f "$MYSOFA_LIB" "$SA_SRC/core/deps/mysofa/lib/linux-x64/release/libmysofa.a"
cp -f /usr/include/zlib.h /usr/include/zconf.h "$SA_SRC/core/deps/zlib/include/" 2>/dev/null || true

# Build Apache-2.0 Google FlatBuffers (`flatc` + headers) into Steam Audio's deps/flatbuffers/
FB_SRC="$WORK_DIR/flatbuffers"
FB_BUILD="$WORK_DIR/flatbuffers-build"
if [[ ! -x "$SA_SRC/core/deps/flatbuffers/bin/linux-x64/flatc" ]]; then
    if [[ ! -d "$FB_SRC/.git" ]]; then
        git clone --depth 1 --branch v23.5.26 https://github.com/google/flatbuffers.git "$FB_SRC"
    fi
    cmake -S "$FB_SRC" -B "$FB_BUILD" \
        -DCMAKE_BUILD_TYPE=Release \
        -DFLATBUFFERS_BUILD_TESTS=OFF \
        -DFLATBUFFERS_BUILD_FLATHASH=OFF
    cmake --build "$FB_BUILD" --target flatc -j"$JOBS"
    mkdir -p "$SA_SRC/core/deps/flatbuffers/bin/linux-x64" "$SA_SRC/core/deps/flatbuffers/include"
    cp -f "$FB_BUILD/flatc" "$SA_SRC/core/deps/flatbuffers/bin/linux-x64/flatc"
    cp -rf "$FB_SRC/include/flatbuffers" "$SA_SRC/core/deps/flatbuffers/include/"
elif [[ ! -f "$FB_SRC/LICENSE" ]]; then
    git clone --depth 1 --branch v23.5.26 https://github.com/google/flatbuffers.git "$FB_SRC"
fi

# Fix upstream ValveSoftware/steam-audio no-IPP bug in ArrayMath::multiplyAccumulate:
# inside the unaligned `else` branch, line 260 used aligned `float4::load(&outData[i])` (MOVAPS)
# right before `float4::storeu(&outData[i], y)`, causing SEGV_ACCERR on odd FFT channel strides (513 floats).
git -C "$SA_SRC" checkout -f HEAD -- core/src/core/array_math.cpp
python3 - "$SA_SRC/core/src/core/array_math.cpp" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
txt = p.read_text(encoding="utf-8")
old = """            y = float4::add(y, float4::load(&outData[i]));

            float4::storeu(&outData[i], y);"""
new = """            y = float4::add(y, float4::loadu(&outData[i]));

            float4::storeu(&outData[i], y);"""
oc, nc = txt.count(old), txt.count(new)
if oc != 1 or nc != 0:
    raise SystemExit(f"ERROR: patch drift for array_math.cpp float4::loadu (old_count={oc}, new_count={nc})")
p.write_text(txt.replace(old, new, 1), encoding="utf-8")
print("    Patched ValveSoftware/steam-audio array_math.cpp unaligned float4::loadu fix")
PY

PHONON_SO="$SA_BUILD/src/core/libphonon.so"
if [[ ! -f "$PHONON_SO" ]]; then
    rm -rf "$SA_BUILD"
    cmake -S "$SA_SRC/core" -B "$SA_BUILD" \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_C_COMPILER=gcc \
        -DCMAKE_CXX_COMPILER=g++ \
        -DMySOFA_LIBRARY="$SA_SRC/core/deps/mysofa/lib/linux-x64/release/libmysofa.a" \
        -DMySOFA_INCLUDE_DIR="$SA_SRC/core/deps/mysofa/include" \
        -DSTEAMAUDIO_ENABLE_IPP=OFF \
        -DSTEAMAUDIO_ENABLE_MKL=OFF \
        -DSTEAMAUDIO_ENABLE_EMBREE=OFF \
        -DSTEAMAUDIO_ENABLE_RADEONRAYS=OFF \
        -DSTEAMAUDIO_ENABLE_TRUEAUDIONEXT=OFF \
        -DSTEAMAUDIO_BUILD_TESTS=OFF \
        -DSTEAMAUDIO_BUILD_BENCHMARKS=OFF \
        -DSTEAMAUDIO_BUILD_ITESTS=OFF \
        -DSTEAMAUDIO_BUILD_SAMPLES=OFF
    cmake --build "$SA_BUILD" --target phonon -j"$JOBS"
else
    cmake --build "$SA_BUILD" --target phonon -j"$JOBS"
fi

if [[ ! -f "$PHONON_SO" ]]; then
    echo "ERROR: libphonon.so was not produced under $SA_BUILD" >&2
    exit 1
fi

echo "[3/5] Auditing libphonon.so for zero proprietary Intel IPP / MKL / Embree symbols..."
if nm -D --undefined-only "$PHONON_SO" | grep -iE 'ipps|ippi|mkl_|rtcNew|embree|tanCreate' ; then
    echo "ERROR: Proprietary symbols leaked into libphonon.so!" >&2
    exit 1
fi
echo "    OK: ZERO proprietary Intel IPP/MKL/Embree symbols in $PHONON_SO"

# Stage headers & libphonon.so where godot-steam-audio SConstruct expects them
mkdir -p "$SA_SRC/lib/linux-x64" "$SA_SRC/unity/include/phonon"
cp -f "$PHONON_SO" "$SA_SRC/lib/linux-x64/libphonon.so"
cp -f "$SA_SRC/core/src/core/phonon.h" "$SA_SRC/unity/include/phonon/"
cp -f "$SA_BUILD/phonon_version.h" "$SA_SRC/unity/include/phonon/" 2>/dev/null || \
    cp -f "$SA_SRC/core/src/core/phonon_version.h" "$SA_SRC/unity/include/phonon/" 2>/dev/null || true

echo "[4/5] Applying clean-room no-Embree default, zero-init, and shutdown-hardened teardown fixes & building godot-steam-audio GDExtension..."
git -C "$SRC_DIR" checkout -f "$SA_ADDON_COMMIT" -- src/config.cpp src/server_init.cpp src/register_types.cpp src/server.hpp src/server.cpp src/stream.cpp src/player.hpp src/player.cpp
python3 - "$SRC_DIR/src/config.cpp" "$SRC_DIR/src/server_init.cpp" "$SRC_DIR/src/register_types.cpp" "$SRC_DIR/src/server.hpp" "$SRC_DIR/src/server.cpp" "$SRC_DIR/src/stream.cpp" "$SRC_DIR/src/player.cpp" "$SRC_DIR/src/player.hpp" <<'PY'
import pathlib, sys

def replace_exact_once(text: str, old: str, new: str, label: str) -> str:
    oc = text.count(old)
    nc = text.count(new)
    if oc != 1 or nc != 0:
        raise SystemExit(f"ERROR: patch drift for {label} (old_count={oc}, new_count={nc})")
    return text.replace(old, new, 1)

cfg_p = pathlib.Path(sys.argv[1])
cfg = cfg_p.read_text(encoding="utf-8")
cfg = replace_exact_once(
    cfg,
    "IPLSceneType SteamAudioConfig::scene_type = IPL_SCENETYPE_EMBREE;",
    "IPLSceneType SteamAudioConfig::scene_type = IPL_SCENETYPE_DEFAULT;",
    "config.cpp scene_type default",
)
cfg = replace_exact_once(
    cfg,
    "\tSteamAudioServer::get_singleton()->get_global_state();\n\tset_physics_process(true);",
    "\tif (SteamAudioServer *s = SteamAudioServer::get_singleton()) {\n\t\ts->get_global_state();\n\t}\n\tset_physics_process(true);",
    "config.cpp ready_internal null-guard",
)
cfg = replace_exact_once(
    cfg,
    "\tSteamAudioServer::get_singleton()->tick();",
    "\tif (SteamAudioServer *s = SteamAudioServer::get_singleton()) {\n\t\ts->tick();\n\t}",
    "config.cpp process_internal null-guard",
)
cfg_p.write_text(cfg, encoding="utf-8")

init_p = pathlib.Path(sys.argv[2])
init = init_p.read_text(encoding="utf-8")
for sym in (
    ("IPLHRTFSettings hrtf_cfg;", "IPLHRTFSettings hrtf_cfg{};", "server_init.cpp hrtf_cfg"),
    ("IPLAmbisonicsDecodeEffectSettings ambi_dec_cfg;", "IPLAmbisonicsDecodeEffectSettings ambi_dec_cfg{};", "server_init.cpp ambi_dec_cfg"),
    ("IPLAmbisonicsEncodeEffectSettings ambi_enc_cfg;", "IPLAmbisonicsEncodeEffectSettings ambi_enc_cfg{};", "server_init.cpp ambi_enc_cfg"),
    ("IPLSpeakerLayout layout;", "IPLSpeakerLayout layout{};", "server_init.cpp layout"),
):
    init = replace_exact_once(init, sym[0], sym[1], sym[2])
old_embree = """\tif (scene_cfg.type == IPL_SCENETYPE_EMBREE) {
\t\tIPLEmbreeDeviceSettings embree_cfg{};
\t\tif (embree_dev == nullptr) {
\t\t\tIPLerror err = iplEmbreeDeviceCreate(ctx, &embree_cfg, &embree_dev);
\t\t\thandleErr(err);
\t\t}
\t\tscene_cfg.embreeDevice = embree_dev;
\t}"""
new_embree = """\tif (scene_cfg.type == IPL_SCENETYPE_EMBREE) {
\t\tIPLEmbreeDeviceSettings embree_cfg{};
\t\tif (embree_dev == nullptr) {
\t\t\tIPLerror err = iplEmbreeDeviceCreate(ctx, &embree_cfg, &embree_dev);
\t\t\tif (err != IPL_STATUS_SUCCESS || embree_dev == nullptr) {
\t\t\t\tSteamAudioConfig::scene_type = IPL_SCENETYPE_DEFAULT;
\t\t\t\tscene_cfg.type = IPL_SCENETYPE_DEFAULT;
\t\t\t\tSteamAudio::log(SteamAudio::log_info, "Embree unavailable in clean-room libphonon; using built-in default raytracer.");
\t\t\t}
\t\t}
\t\tif (scene_cfg.type == IPL_SCENETYPE_EMBREE) {
\t\t\tscene_cfg.embreeDevice = embree_dev;
\t\t}
\t}"""
init = replace_exact_once(init, old_embree, new_embree, "server_init.cpp no-Embree fallback")
init_p.write_text(init, encoding="utf-8")

# Fix SteamAudioServer + Ref<Thread> ObjectDB leaks at exit AND close the SERVERS-vs-AudioDriver
# shutdown race (`main/main.cpp` deinitializes SERVERS extensions before `audio_server->finish()`):
# file-scope immortal seq_cst atomics (`g_srv`, `g_shutting_down`, `g_active_mix`) let audio threads
# drain cleanly before `~SteamAudioServer()` frees `global_state` and `memdelete(srv)` runs.
reg_p = pathlib.Path(sys.argv[3])
reg = reg_p.read_text(encoding="utf-8")
old_uninit = """void uninit_ext(ModuleInitializationLevel p_level) {
\tif (p_level == MODULE_INITIALIZATION_LEVEL_SERVERS) {
\t\t// Should call this to not leak, but thread->wait_for_finish() crashes...
\t\t// the program is exiting anyway so I'm not too concerned
\t\t// memdelete(srv);
\t}
}"""
new_uninit = """void uninit_ext(ModuleInitializationLevel p_level) {
\tif (p_level == MODULE_INITIALIZATION_LEVEL_SERVERS) {
\t\tif (srv != nullptr) {
\t\t\tmemdelete(srv);
\t\t\tsrv = nullptr;
\t\t}
\t}
}"""
reg = replace_exact_once(reg, old_uninit, new_uninit, "register_types.cpp uninit_ext")
reg_p.write_text(reg, encoding="utf-8")

srv_h_p = pathlib.Path(sys.argv[4])
srv_h = srv_h_p.read_text(encoding="utf-8")
old_h_sig = """\tstatic SteamAudioServer *get_singleton();
\tGlobalSteamAudioState *get_global_state(bool should_init = true);"""
new_h_sig = """\tstatic SteamAudioServer *get_singleton();
\tstatic bool try_enter_mix(SteamAudioServer *&r_srv, GlobalSteamAudioState *&r_gs);
\tstatic void leave_mix();
\tGlobalSteamAudioState *get_global_state(bool should_init = true);"""
srv_h = replace_exact_once(srv_h, old_h_sig, new_h_sig, "server.hpp mix-guard decls")
srv_h = replace_exact_once(
    srv_h,
    "\tRef<Thread> refl_thread;\n",
    "\tRef<Thread> refl_thread;\n\tbool owns_singleton = false;\n",
    "server.hpp owns_singleton member",
)
srv_h_p.write_text(srv_h, encoding="utf-8")

srv_p = pathlib.Path(sys.argv[5])
srv = srv_p.read_text(encoding="utf-8")
srv = replace_exact_once(
    srv,
    "#include <algorithm>\n",
    "#include <algorithm>\n#include <atomic>\n#include <thread>\n\nstatic std::atomic<SteamAudioServer *> g_srv{ nullptr };\nstatic std::atomic<bool> g_shutting_down{ false };\nstatic std::atomic<int> g_active_mix{ 0 };\n",
    "server.cpp atomics and includes",
)
srv = replace_exact_once(
    srv,
    "void SteamAudioServer::tick() {\n\tif (Engine::get_singleton()->is_editor_hint()) {\n\t\treturn;\n\t}\n",
    "void SteamAudioServer::tick() {\n\tif (!owns_singleton || self != this) {\n\t\treturn;\n\t}\n\tif (Engine::get_singleton()->is_editor_hint()) {\n\t\treturn;\n\t}\n",
    "server.cpp tick owns_singleton guard",
)
old_wait = """\t\t{
\t\t\tstd::unique_lock<std::mutex> lock(this->refl_mux);
\t\t\tcv.wait(lock, [&] { return is_refl_thread_processing.load() || !is_running.load(); });
\t\t}"""
new_wait = """\t\t{
\t\t\tstd::unique_lock<std::mutex> lock(this->refl_mux);
\t\t\tcv.wait(lock, [&] { return is_refl_thread_processing.load() || !is_running.load(); });
\t\t\tif (!this->is_running.load()) {
\t\t\t\tis_refl_thread_processing.store(false);
\t\t\t\tbreak;
\t\t\t}
\t\t}"""
srv = replace_exact_once(srv, old_wait, new_wait, "server.cpp run_refl_sim wait break")

old_ctor_dtor = """SteamAudioServer::SteamAudioServer() {
\tself = this;
\tis_global_state_init.store(false);
\tis_refl_thread_processing.store(false);
\tis_running.store(true);
\tlocal_states_have_changed.store(false);
}

SteamAudioServer::~SteamAudioServer() {
\tis_running.store(false);
\t{
\t\tstd::unique_lock<std::mutex> lock(refl_mux);
\t\tcv.notify_one();
\t}
\tif (refl_thread.is_valid()) {
\t\trefl_thread->wait_to_finish();
\t\trefl_thread.unref();
\t}

\tif (!self->is_global_state_init.load()) {
\t\treturn;
\t}
\tSteamAudio::log(SteamAudio::log_debug, "destroying steam audio server");

\tiplAmbisonicsDecodeEffectRelease(&self->global_state.ambi_dec_effect);
\tiplAmbisonicsEncodeEffectRelease(&self->global_state.ambi_enc_effect);
\tiplHRTFRelease(&self->global_state.hrtf);
\tiplSimulatorRelease(&self->global_state.sim);
\tiplSceneRelease(&self->global_state.scene);
\tiplContextRelease(&self->global_state.ctx);
}

void SteamAudioServer::_bind_methods() {
\tClassDB::bind_method(D_METHOD("tick"), &SteamAudioServer::tick);
\tClassDB::bind_static_method("SteamAudioServer", D_METHOD("get_singleton"),
\t\t\t&SteamAudioServer::get_singleton);
}

SteamAudioServer *SteamAudioServer::get_singleton() {
\treturn self;
}

SteamAudioServer *SteamAudioServer::self = nullptr;"""
new_ctor_dtor = """SteamAudioServer::SteamAudioServer() {
\tis_global_state_init.store(false);
\tis_refl_thread_processing.store(false);
\tis_running.store(true);
\tlocal_states_have_changed.store(false);
\tif (self == nullptr) {
\t\tself = this;
\t\towns_singleton = true;
\t\tg_shutting_down.store(false, std::memory_order_seq_cst);
\t\tg_srv.store(this, std::memory_order_seq_cst);
\t}
}

SteamAudioServer::~SteamAudioServer() {
\tif (owns_singleton) {
\t\tg_shutting_down.store(true, std::memory_order_seq_cst);
\t\tg_srv.store(nullptr, std::memory_order_seq_cst);
\t\twhile (g_active_mix.load(std::memory_order_seq_cst) > 0) {
\t\t\tstd::this_thread::yield();
\t\t}
\t}
\t{
\t\tstd::lock_guard<std::mutex> lock(refl_mux);
\t\tis_running.store(false);
\t\tcv.notify_all();
\t}
\tif (refl_thread.is_valid()) {
\t\tif (refl_thread->is_started()) {
\t\t\trefl_thread->wait_to_finish();
\t\t}
\t\trefl_thread.unref();
\t}

\tif (is_global_state_init.load()) {
\t\tSteamAudio::log(SteamAudio::log_debug, "destroying steam audio server");
\t\tiplAmbisonicsDecodeEffectRelease(&global_state.ambi_dec_effect);
\t\tiplAmbisonicsEncodeEffectRelease(&global_state.ambi_enc_effect);
\t\tiplHRTFRelease(&global_state.hrtf);
\t\tiplSimulatorRelease(&global_state.sim);
\t\tiplSceneRelease(&global_state.scene);
\t\tiplContextRelease(&global_state.ctx);
\t\tis_global_state_init.store(false);
\t}
\tif (owns_singleton && self == this) {
\t\tself = nullptr;
\t}
}

void SteamAudioServer::_bind_methods() {
\tClassDB::bind_method(D_METHOD("tick"), &SteamAudioServer::tick);
\tClassDB::bind_static_method("SteamAudioServer", D_METHOD("get_singleton"),
\t\t\t&SteamAudioServer::get_singleton);
}

SteamAudioServer *SteamAudioServer::get_singleton() {
\treturn g_shutting_down.load(std::memory_order_seq_cst) ? nullptr : g_srv.load(std::memory_order_seq_cst);
}

bool SteamAudioServer::try_enter_mix(SteamAudioServer *&r_srv, GlobalSteamAudioState *&r_gs) {
\tr_srv = nullptr;
\tr_gs = nullptr;
\tg_active_mix.fetch_add(1, std::memory_order_seq_cst);
\tif (g_shutting_down.load(std::memory_order_seq_cst)) {
\t\tg_active_mix.fetch_sub(1, std::memory_order_seq_cst);
\t\treturn false;
\t}
\tSteamAudioServer *s = g_srv.load(std::memory_order_seq_cst);
\tif (s == nullptr || !s->is_global_state_init.load(std::memory_order_seq_cst)) {
\t\tg_active_mix.fetch_sub(1, std::memory_order_seq_cst);
\t\treturn false;
\t}
\tr_srv = s;
\tr_gs = &s->global_state;
\treturn true;
}

void SteamAudioServer::leave_mix() {
\tg_active_mix.fetch_sub(1, std::memory_order_seq_cst);
}

SteamAudioServer *SteamAudioServer::self = nullptr;"""
srv = replace_exact_once(srv, old_ctor_dtor, new_ctor_dtor, "server.cpp ctor/dtor/mix-guard")
srv = replace_exact_once(
    srv,
    "GlobalSteamAudioState *SteamAudioServer::get_global_state(bool should_init) {\n\tself->init_mux.lock();",
    "GlobalSteamAudioState *SteamAudioServer::get_global_state(bool should_init) {\n\tif (g_shutting_down.load(std::memory_order_seq_cst) || self == nullptr) {\n\t\treturn nullptr;\n\t}\n\tself->init_mux.lock();",
    "server.cpp get_global_state null/shutdown guard",
)
srv_p.write_text(srv, encoding="utf-8")

# Patch stream.cpp to guard every _mix() call with file-scope try_enter_mix/leave_mix RAII
# and reuse the guarded `gs` pointer instead of re-calling get_singleton().
str_p = pathlib.Path(sys.argv[6])
str_txt = str_p.read_text(encoding="utf-8")
old_mix_enter = """\tauto gs = SteamAudioServer::get_singleton()->get_global_state(false);
\tif (gs == nullptr) {
\t\treturn frames;
\t}"""
new_mix_enter = """\tstruct MixScopeGuard {
\t\tbool active = false;
\t\tSteamAudioServer *srv = nullptr;
\t\tGlobalSteamAudioState *gs = nullptr;
\t\tMixScopeGuard() { active = SteamAudioServer::try_enter_mix(srv, gs); }
\t\t~MixScopeGuard() {
\t\t\tif (active) {
\t\t\t\tSteamAudioServer::leave_mix();
\t\t\t}
\t\t}
\t} mix_guard;
\tif (!mix_guard.active || mix_guard.gs == nullptr) {
\t\treturn frames;
\t}
\tGlobalSteamAudioState *gs = mix_guard.gs;"""
str_txt = replace_exact_once(str_txt, old_mix_enter, new_mix_enter, "stream.cpp _mix RAII guard")
str_txt = replace_exact_once(
    str_txt,
    "\tLocalSteamAudioState *ls = parent->get_local_state();\n",
    "\tLocalSteamAudioState *ls = parent->get_local_state(mix_guard.srv, gs);\n",
    "stream.cpp _mix first get_local_state pinned srv/gs",
)
str_txt = replace_exact_once(
    str_txt,
    "\tls = parent->get_local_state();\n",
    "\tls = parent->get_local_state(mix_guard.srv, gs);\n",
    "stream.cpp _mix second get_local_state pinned srv/gs",
)
old_mix_gs2 = """\tauto gs_local = SteamAudioServer::get_singleton()->get_global_state(false);
\tif (gs_local != nullptr && frames > gs_local->audio_cfg.frameSize) {
\t\tframes = gs_local->audio_cfg.frameSize;
\t}"""
new_mix_gs2 = """\tif (frames > gs->audio_cfg.frameSize) {
\t\tframes = gs->audio_cfg.frameSize;
\t}"""
str_txt = replace_exact_once(str_txt, old_mix_gs2, new_mix_gs2, "stream.cpp _mix reuse guarded gs")
str_p.write_text(str_txt, encoding="utf-8")

# Guard ~SteamAudioPlayer() against shutdown-order teardown and avoid re-initializing global state.
pl_p = pathlib.Path(sys.argv[7])
pl_txt = pl_p.read_text(encoding="utf-8")
old_pl_dtor = """\tSteamAudioServer::get_singleton()->remove_local_state(&local_state);
\tauto gs = SteamAudioServer::get_singleton()->get_global_state();

\tiplSourceRemove(local_state.src.src, gs->sim);
\tiplSourceRelease(&local_state.src.src);
\tiplDirectEffectRelease(&local_state.fx.direct);
\tiplReflectionEffectRelease(&local_state.fx.refl);
\tiplAmbisonicsDecodeEffectRelease(&local_state.fx.dec);
\tiplAmbisonicsDecodeEffectRelease(&local_state.fx.refl_dec);
\tiplAmbisonicsEncodeEffectRelease(&local_state.fx.enc);

\tiplAudioBufferFree(gs->ctx, &local_state.bufs.in);
\tiplAudioBufferFree(gs->ctx, &local_state.bufs.direct);
\tiplAudioBufferFree(gs->ctx, &local_state.bufs.ambi);
\tiplAudioBufferFree(gs->ctx, &local_state.bufs.out);
\tiplAudioBufferFree(gs->ctx, &local_state.bufs.mono);
\tiplAudioBufferFree(gs->ctx, &local_state.bufs.refl_ambi);
\tiplAudioBufferFree(gs->ctx, &local_state.bufs.refl_out);"""
new_pl_dtor = """\tif (SteamAudioServer *s = SteamAudioServer::get_singleton()) {
\t\ts->remove_local_state(&local_state);
\t\tif (GlobalSteamAudioState *gs = s->get_global_state(false)) {
\t\t\tiplSourceRemove(local_state.src.src, gs->sim);
\t\t\tiplSourceRelease(&local_state.src.src);
\t\t\tiplDirectEffectRelease(&local_state.fx.direct);
\t\t\tiplReflectionEffectRelease(&local_state.fx.refl);
\t\t\tiplAmbisonicsDecodeEffectRelease(&local_state.fx.dec);
\t\t\tiplAmbisonicsDecodeEffectRelease(&local_state.fx.refl_dec);
\t\t\tiplAmbisonicsEncodeEffectRelease(&local_state.fx.enc);

\t\t\tiplAudioBufferFree(gs->ctx, &local_state.bufs.in);
\t\t\tiplAudioBufferFree(gs->ctx, &local_state.bufs.direct);
\t\t\tiplAudioBufferFree(gs->ctx, &local_state.bufs.ambi);
\t\t\tiplAudioBufferFree(gs->ctx, &local_state.bufs.out);
\t\t\tiplAudioBufferFree(gs->ctx, &local_state.bufs.mono);
\t\t\tiplAudioBufferFree(gs->ctx, &local_state.bufs.refl_ambi);
\t\t\tiplAudioBufferFree(gs->ctx, &local_state.bufs.refl_out);
\t\t}
\t}"""
pl_txt = replace_exact_once(pl_txt, old_pl_dtor, new_pl_dtor, "player.cpp dtor null/shutdown guard")
old_pl_local = """LocalSteamAudioState *SteamAudioPlayer::get_local_state() {
\tif (!can_load_local_state.load()) {
\t\treturn nullptr;
\t}
\tif (!is_local_state_init.load()) {
\t\tinit_local_state();
\t}
\treturn &local_state;
}

void SteamAudioPlayer::init_local_state() {
\tSteamAudio::log(SteamAudio::log_debug, "init local state");
\tauto gs = SteamAudioServer::get_singleton()->get_global_state();"""
new_pl_local = """LocalSteamAudioState *SteamAudioPlayer::get_local_state(SteamAudioServer *p_srv, GlobalSteamAudioState *p_gs) {
\tif (!can_load_local_state.load()) {
\t\treturn nullptr;
\t}
\tif (!is_local_state_init.load()) {
\t\tinit_local_state(p_srv, p_gs);
\t}
\treturn is_local_state_init.load() ? &local_state : nullptr;
}

void SteamAudioPlayer::init_local_state(SteamAudioServer *p_srv, GlobalSteamAudioState *p_gs) {
\tSteamAudio::log(SteamAudio::log_debug, "init local state");
\tSteamAudioServer *s = p_srv != nullptr ? p_srv : SteamAudioServer::get_singleton();
\tif (s == nullptr) {
\t\treturn;
\t}
\tGlobalSteamAudioState *gs = p_gs != nullptr ? p_gs : s->get_global_state(false);
\tif (gs == nullptr) {
\t\treturn;
\t}"""
pl_txt = replace_exact_once(pl_txt, old_pl_local, new_pl_local, "player.cpp get/init_local_state pinned srv/gs")
pl_txt = replace_exact_once(
    pl_txt,
    "\tSteamAudioServer::get_singleton()->add_local_state(&this->local_state);\n",
    "\ts->add_local_state(&this->local_state);\n",
    "player.cpp init_local_state reuse captured s",
)
pl_txt = replace_exact_once(
    pl_txt,
    "\t\t\tif (!Engine::get_singleton()->is_editor_hint() && is_local_state_init.load()) {\n\t\t\t\tSteamAudioServer::get_singleton()->remove_local_state(&local_state);\n\t\t\t}",
    "\t\t\tif (!Engine::get_singleton()->is_editor_hint() && is_local_state_init.load()) {\n\t\t\t\tif (SteamAudioServer *s = SteamAudioServer::get_singleton()) {\n\t\t\t\t\ts->remove_local_state(&local_state);\n\t\t\t\t}\n\t\t\t}",
    "player.cpp NOTIFICATION_EXIT_TREE null-guard",
)
pl_p.write_text(pl_txt, encoding="utf-8")

pl_h_p = pathlib.Path(sys.argv[8])
pl_h = pl_h_p.read_text(encoding="utf-8")
pl_h = replace_exact_once(
    pl_h,
    "#include \"steam_audio.hpp\"\n",
    "#include \"steam_audio.hpp\"\nclass SteamAudioServer;\n",
    "player.hpp forward-declare SteamAudioServer",
)
pl_h = replace_exact_once(
    pl_h,
    "\tvoid init_local_state();\n",
    "\tvoid init_local_state(SteamAudioServer *p_srv = nullptr, GlobalSteamAudioState *p_gs = nullptr);\n",
    "player.hpp init_local_state signature",
)
pl_h = replace_exact_once(
    pl_h,
    "\tLocalSteamAudioState *get_local_state();\n",
    "\tLocalSteamAudioState *get_local_state(SteamAudioServer *p_srv = nullptr, GlobalSteamAudioState *p_gs = nullptr);\n",
    "player.hpp get_local_state signature",
)
pl_h_p.write_text(pl_h, encoding="utf-8")
PY

# Build template_debug (used by Editor + debug builds) and template_release (used by Release templates)
for TARGET in template_debug template_release; do
    (
        cd "$SRC_DIR"
        STEAM_AUDIO_LIB_PATH="$SA_SRC/lib" uvx --from scons scons -j"$JOBS" \
            platform=linux arch=x86_64 target="$TARGET" \
            use_llvm=yes
    )
done

echo "[5/5] Staging clean-room Tier-1 addon into $OUT_ADDON..."
rm -rf "$OUT_ADDON"
mkdir -p "$OUT_ADDON"
cp -r "$SRC_DIR/project/addons/godot-steam-audio/." "$OUT_ADDON/"
cp -f "$PHONON_SO" "$OUT_ADDON/bin/libphonon.so"
cp -f "$SRC_DIR/LICENSE" "$OUT_ADDON/LICENSE.godot-steam-audio"
cp -f "$SRC_DIR/src/lib/godot-cpp/LICENSE.md" "$OUT_ADDON/LICENSE.godot-cpp"
cp -f "$SA_SRC/LICENSE.md" "$OUT_ADDON/LICENSE.steam-audio"
cp -f "$SA_SRC/core/THIRDPARTY.md" "$OUT_ADDON/THIRDPARTY.steam-audio.md"
cp -f "$MYSOFA_DIR/LICENSE" "$OUT_ADDON/LICENSE.libmysofa"
python3 -I - "$MYSOFA_DIR/src/hrtf/kdtree.c" "$OUT_ADDON/LICENSE.libmysofa-kdtree" "John Tsiombikas|Tamas Nepusz" \
         "$MYSOFA_DIR/src/resampler/speex_resampler.c" "$OUT_ADDON/LICENSE.libmysofa-speex-resampler" "Jean-Marc Valin|Thorvald Natvig" \
         "$MYSOFA_DIR/src/resampler/arch.h" "$OUT_ADDON/LICENSE.libmysofa-speex-resampler" "Jean-Marc Valin|Xiph.org Foundation" <<'PY'
import pathlib, sys

def _extract_leading_comments(path_str: str, needles: list[str], *, include_following_doxygen: bool = False) -> str:
    src = pathlib.Path(path_str).read_text(encoding="utf-8")
    end = src.find("*/")
    if end == -1:
        raise SystemExit(f"ERROR: missing license comment end in {path_str}")
    header = src[:end + 2]
    tail_start = end + 2
    while True:
        if src[tail_start:tail_start + 3] == "\n/*":
            next_end = src.find("*/", tail_start)
            if next_end == -1:
                break
            block = src[tail_start + 1:next_end + 2]
            if include_following_doxygen or "written by" in block or "Copyright" in block or "Redistribution" in block:
                header = src[:next_end + 2]
                tail_start = next_end + 2
                continue
        break
    for needle in needles:
        if needle not in header:
            raise SystemExit(f"ERROR: expected {needle!r} in extracted notice from {path_str}")
    return header.rstrip() + "\n"

kd_hdr = _extract_leading_comments(sys.argv[1], sys.argv[3].split("|"))
pathlib.Path(sys.argv[2]).write_text(kd_hdr, encoding="utf-8")
sr_hdr = _extract_leading_comments(sys.argv[4], sys.argv[6].split("|"))
arch_hdr = _extract_leading_comments(sys.argv[7], sys.argv[9].split("|"), include_following_doxygen=True)
pathlib.Path(sys.argv[5]).write_text(
    sr_hdr + "\n--- libmysofa/src/resampler/arch.h (also applies to stack_alloc.h, Copyright (C) 2002 Jean-Marc Valin) ---\n" + arch_hdr,
    encoding="utf-8",
)
PY
cp -f "$PFFFT_DIR/LICENSE.txt" "$OUT_ADDON/LICENSE.pffft"
cp -f "$FB_SRC/LICENSE" "$OUT_ADDON/LICENSE.flatbuffers"
cat > "$OUT_ADDON/NOTICE" <<'EOF'
Flintwake Engine Tier-1 Addon: godot-steam-audio (No-IPP/MKL/Embree Build)

This optional Tier-1 addon bundles and/or statically links the following
open-source components. No proprietary Intel IPP/MKL (or Embree, Apache-2.0)
libraries are included.

1. ValveSoftware/steam-audio (libphonon.so)
   License: Apache License 2.0 (see LICENSE.steam-audio)
   Local modification notice (Apache-2.0 Section 4(b)):
   - core/src/core/array_math.cpp: changed aligned float4::load(&outData[i])
     to unaligned float4::loadu(&outData[i]) in the non-IPP fallback branch.

2. stechyo/godot-steam-audio (GDExtension bindings)
   License: MIT License (see LICENSE.godot-steam-audio)
   Local modification notice:
   - src/config.cpp: changed default scene_type to IPL_SCENETYPE_DEFAULT and
     null-guarded SteamAudioServer::get_singleton() calls.
   - src/server_init.cpp: zero-initialized IPL settings structs and added
     no-Embree fallback to IPL_SCENETYPE_DEFAULT when Embree is absent.
   - src/register_types.cpp: restored memdelete(srv) + nulling in uninit_ext().
   - src/server.hpp, src/server.cpp: added file-scope seq_cst mix-drain guard
     (try_enter_mix/leave_mix), single-owner owns_singleton guard, fixed
     reflection-thread shutdown lock/break race, checked is_started() before
     wait_to_finish(), and cleared g_srv/self.
   - src/stream.cpp: wrapped _mix() in RAII try_enter_mix/leave_mix guard,
     passed pinned srv/gs to get_local_state(), and reused guarded gs.
   - src/player.hpp, src/player.cpp: propagated pinned srv/gs into
     get_local_state()/init_local_state(), null-guarded SteamAudioServer
     teardown/EXIT_TREE, and switched dtor lookup to get_global_state(false).

3. godotengine/godot-cpp (GDExtension C++ bindings)
   License: MIT License (see LICENSE.godot-cpp)

4. hoene/libmysofa (linked statically into libphonon.so)
   License: BSD-3-Clause (see LICENSE.libmysofa)
   Embedded BSD-3-Clause components linked via libmysofa.a:
   - src/hrtf/kdtree.c: Copyright (C) 2007-2011 John Tsiombikas; single
     nearest neighbor search by Tamas Nepusz (see LICENSE.libmysofa-kdtree)
   - src/resampler/speex_resampler.c: Copyright (C) 2007-2008 Jean-Marc Valin,
     Copyright (C) 2008 Thorvald Natvig; arch.h (2003) / stack_alloc.h (2002)
     Xiph.org Foundation BSD-3 (see LICENSE.libmysofa-speex-resampler)

5. PFFFT (incl. NCAR/UCAR FFTPACK v4, linked statically into libphonon.so)
   License: BSD-3-Clause (see LICENSE.pffft)

6. google/flatbuffers (build-time flatc codegen & generated headers)
   License: Apache License 2.0 (see LICENSE.flatbuffers)

7. CIPIC HRTF Database (embedded HRTF dataset; University of California Regents)
   Notice: see THIRDPARTY.steam-audio.md ("CIPIC HRTF Database")

8. Google Spherical Harmonics Library (embedded in Steam Audio)
   License: Apache License 2.0 (see THIRDPARTY.steam-audio.md)
EOF
echo "STEAM_AUDIO_TIER1_BUILD_OK out=$OUT_ADDON"
ls -lh "$OUT_ADDON/bin/"
