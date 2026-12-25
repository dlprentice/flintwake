"""A file that a full disk cuts off must not be reported as saved.

Runs headless, on Linux. A limit on the size of files stands in for the full disk; it is set ten bytes below what each file needs.
"""
from __future__ import annotations

import http.server
import re
import resource
import subprocess
import threading

import pytest
from csharp_project import BINARY, isolated_env
from test_run_control import project

# How to save, and how to see that the result is whole.
SAVES = {
    "closed": ("var f := FileAccess.open(p, FileAccess.WRITE); f.store_string(text); f.close(); return f.get_error()", "FileAccess.get_file_as_string(p) == text"),
    "flushed": ("var f := FileAccess.open(p, FileAccess.WRITE); f.store_string(text); f.flush(); return f.get_error()", "FileAccess.get_file_as_string(p) == text"),
    "encrypted": ("var f := FileAccess.open_encrypted_with_pass(p, FileAccess.WRITE, 'x'); f.store_string(text); f.close(); return f.get_error()",
                  "FileAccess.open_encrypted_with_pass(p, FileAccess.READ, 'x').get_as_text() == text"),
    "compressed": ("var f := FileAccess.open_compressed(p, FileAccess.WRITE); f.store_string(text); f.close(); return f.get_error()",
                   "FileAccess.open_compressed(p, FileAccess.READ).get_as_text() == text"),
    "config": ("return config.save(p)", "ConfigFile.new().load(p) == OK"),
    "config-encrypted": ("return config.save_encrypted_pass(p, 'x')", "ConfigFile.new().load_encrypted_pass(p, 'x') == OK"),
    "settings.godot": ("return ProjectSettings.save_custom(p)", "ConfigFile.new().load(p) == OK"),
    "settings.binary": ("return ProjectSettings.save_custom(p)", "FileAccess.get_file_as_bytes(p).slice(0, 4).get_string_from_ascii() == 'ECFG'"),
    "copy": ("return DirAccess.copy_absolute('res://big.txt', p)", "FileAccess.get_file_as_bytes(p) == FileAccess.get_file_as_bytes('res://big.txt')"),
    "download": ("var h := HTTPRequest.new(); add_child(h); h.download_file = p; h.request('http://127.0.0.1:PORT/'); var r: Array = await h.request_completed; h.queue_free(); return r[0]",
                 "FileAccess.get_file_as_string(p) == text"),
    "resource.tres": ("return ResourceSaver.save(thing, p)", "ResourceLoader.load(p, '', 0).get_meta('text') == text"),
    "resource.res": ("return ResourceSaver.save(thing, p)", "ResourceLoader.load(p, '', 0).get_meta('text') == text"),
    "small.res": ("return ResourceSaver.save(thing, p, ResourceSaver.FLAG_COMPRESS)", "ResourceLoader.load(p, '', 0).get_meta('text') == text"),
    "scene.tscn": ("return ResourceSaver.save(scene, p)", "ResourceLoader.load(p, '', 0).can_instantiate()"),
    "script.gd": ("return ResourceSaver.save(script_text, p)", "FileAccess.get_file_as_string(p) == script_text.source_code"),
    "shader.gdshader": ("return ResourceSaver.save(shader, p)", "FileAccess.get_file_as_string(p) == shader.code"),
    "data.json": ("var j := JSON.new(); j.parse('[1, 2, 3, 4, 5, 6, 7, 8, 9]', true); return ResourceSaver.save(j, p)", "JSON.parse_string(FileAccess.get_file_as_string(p)).size() == 9"),
    "picture.png": ("return picture.save_png(p)", "Image.load_from_file(p).get_size() == picture.get_size()"),
    "picture.jpg": ("return picture.save_jpg(p)", "Image.load_from_file(p).get_size() == picture.get_size()"),
    "picture.webp": ("return picture.save_webp(p)", "Image.load_from_file(p).get_size() == picture.get_size()"),
    "picture.exr": ("return picture.save_exr(p)", "Image.load_from_file(p).get_size() == picture.get_size()"),
    "picture.dds": ("return picture.save_dds(p)", "ResourceLoader.load(p, '', 0).get_size() == Vector2(40, 40)"),
    "sound.wav": ("return sound.save_to_wav(p)", "AudioStreamWAV.load_from_file(p).data.size() == 30"),
    "model.glb": ("var g := GLTFDocument.new(); var s := GLTFState.new(); g.append_from_scene(model, s); return g.write_to_filesystem(s, p)",
                  "GLTFDocument.new().append_from_file(p, GLTFState.new()) == OK"),
    "model.gltf": ("var g := GLTFDocument.new(); var s := GLTFState.new(); g.append_from_scene(model, s); return g.write_to_filesystem(s, p)",
                   "GLTFDocument.new().append_from_file(p, GLTFState.new()) == OK"),
    "game.pck": ("var k := PCKPacker.new(); k.pck_start(p); k.add_file('res://packed.txt', 'res://big.txt'); return k.flush()",
                 "ProjectSettings.load_resource_pack(p) and FileAccess.file_exists('res://packed.txt')"),
    "files.zip": ("var z := ZIPPacker.new(); z.open(p); z.start_file('a'); z.write_file(text.to_utf8_buffer()); z.close_file(); return z.close()",
                  "ZIPReader.new().open(p) == OK"),
    "private.key": ("return key.save(p)", "CryptoKey.new().load(p) == OK"),
    "public.crt": ("return certificate.save(p)", "X509Certificate.new().load(p) == OK"),
}
GAME = """extends Node
var text := "0123456789".repeat(3)
var config := ConfigFile.new()
var thing := Resource.new()
var scene := PackedScene.new()
var script_text := GDScript.new()
var shader := Shader.new()
var picture := Image.create(40, 40, false, Image.FORMAT_RGBA8)
var sound := AudioStreamWAV.new()
var model := Node3D.new()
var key := Crypto.new().generate_rsa(1024)
var certificate := Crypto.new().generate_self_signed_certificate(key, "CN=test,O=test,C=IT")

func _ready() -> void:
\tconfig.set_value("player", "name", text)
\tthing.set_meta("text", text)
\tvar node := Node.new()
\tnode.name = "Saved"
\tscene.pack(node)
\tnode.free()
\tscript_text.source_code = "extends Node\\n# " + text + "\\n"
\tshader.code = "shader_type spatial;\\n// " + text + "\\n"
\tsound.data = text.to_utf8_buffer()
\tvar box := MeshInstance3D.new()
\tbox.mesh = BoxMesh.new()
\tmodel.add_child(box)
\tfor name: String in SAVES:
\t\tvar p := "user://" + name
\t\tvar first: int = await call(SAVES[name], p)
\t\tvar size := FileAccess.get_file_as_bytes(p).size()
\t\tprint("READ %s %d" % [name, int(call(SAVES[name].replace("save_", "read_"), p))])
\t\tDirAccess.remove_absolute(p)
\t\tprint("SAVED %s %d %d" % [name, first, size])
\t\tOS.read_string_from_stdin(10)
\t\tvar second: int = await call(SAVES[name], p)
\t\tprint("CUT %s %d %d" % [name, second, FileAccess.get_file_as_bytes(p).size()])
\t\tOS.read_string_from_stdin(10)
\tmodel.free()
\tget_tree().quit()

"""


@pytest.fixture(scope="module")
def server():
    class Text(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "30")
            self.end_headers()
            self.wfile.write(b"0123456789" * 3)

        def log_message(self, *_args):
            pass
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Text) as running:
        threading.Thread(target=running.serve_forever, daemon=True).start()
        yield running
        running.shutdown()


@pytest.fixture(scope="module")
def answers(tmp_path_factory, server) -> dict[str, tuple[int, int, bool, int, int]]:
    """For each way to save: its answer, the size of the file and whether it can be read, then answer and size when the disk is full."""
    tmp_path = tmp_path_factory.mktemp("disk")
    names = {name: "save_" + re.sub(r"\W", "_", name) for name in SAVES}
    script = GAME.replace("SAVES", str(names).replace("'", '"'))
    for name, (save, whole) in SAVES.items():
        script += f"func {names[name]}(p: String) -> int:\n\t" + save.replace("; ", "\n\t").replace("PORT", str(server.server_port)) + "\n\n"
        script += f"func {names[name].replace('save_', 'read_')}(p: String) -> bool:\n\treturn {whole}\n\n"
    game = project(tmp_path, script)
    (game / "big.txt").write_text("0123456789" * 20_000)
    run = subprocess.Popen(
        [str(BINARY), "--headless", "--path", str(game)], env=isolated_env(tmp_path), text=True, errors="replace",
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        restore_signals=False,  # So that a write beyond the limit fails instead of ending the engine.
    )
    found, readable, log = {}, {}, []
    try:
        for line in run.stdout:
            log.append(line)
            if match := re.match(r"READ (\S+) (\d)", line):
                readable[match[1]] = match[2] == "1"
            if match := re.match(r"(SAVED|CUT) (\S+) (\d+) (\d+)", line):
                kind, name, answer, size = match[1], match[2], int(match[3]), int(match[4])
                found[name] = (answer, size, readable.get(name)) if kind == "SAVED" else (*found[name], answer, size)
                room = size - 10 if kind == "SAVED" else resource.RLIM_INFINITY
                resource.prlimit(run.pid, resource.RLIMIT_FSIZE, (room, resource.RLIM_INFINITY))
                run.stdin.write("\n")  # The game waits, so that the limit counts for the right save.
                run.stdin.flush()
        assert run.wait(timeout=60) == 0, "".join(log)[-3000:]
    finally:
        run.kill()
    return found


@pytest.mark.parametrize("name", SAVES)
def test_a_save_that_the_disk_cuts_off_is_not_reported_as_done(answers, name):
    answer, size, readable, cut_answer, cut_size = answers[name]
    assert answer == 0 and size > 10 and readable, "saving fails even with enough room"
    assert cut_size < size, "nothing was cut off"
    assert cut_answer != 0
