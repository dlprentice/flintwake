"""check_game.py must catch a game that looks moved to a release but still ships a part of an older one."""
from __future__ import annotations

import hashlib
import re
import pathlib
import struct
import subprocess
import sys
import zipfile

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "check_game.py"
VERSION = "4.8.0.1-flintwake.9"


@pytest.fixture
def release(tmp_path):
    folder = tmp_path / "release"
    (folder / "bin").mkdir(parents=True)
    (folder / "local-data/nupkgs").mkdir(parents=True)
    (folder / "COMMIT").write_text("c0ffee" * 6 + "abcd\n")
    (folder / "bin/godot.linuxbsd.template_release.x86_64.llvm.mono").write_bytes(b"new program")
    with zipfile.ZipFile(folder / f"local-data/nupkgs/GodotSharp.{VERSION}.nupkg", "w") as package:
        package.writestr("lib/net10.0/GodotSharp.dll", b"new bindings")
    names = [p for p in folder.rglob("*") if p.is_file()]
    (folder / "SHA256SUMS").write_text("".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(folder)}\n" for p in names))
    return folder


def check(release, path):
    run = subprocess.run([sys.executable, str(SCRIPT), "--release", str(release), str(path)], capture_output=True, text=True,
                         env={"HOME": str(path / "nobody")})
    print(run.stdout + run.stderr)
    return run


@pytest.mark.parametrize("program, bindings, result", [
    (b"new program", b"new bindings", "PASS"),
    (b"new program", b"old bindings", "FAIL"),
    (b"old program", b"new bindings", "FAIL"),
])
def test_an_export_must_have_both_parts(tmp_path, release, program, bindings, result):
    game = tmp_path / "game"
    data = game / "data_Game_linuxbsd_x86_64"
    data.mkdir(parents=True)
    (game / "Game.x86_64").write_bytes(program)
    (data / "GodotSharp.dll").write_bytes(bindings)
    run = check(release, game)
    assert run.stdout.startswith(result) and run.returncode == (result == "FAIL")


def test_every_pin_in_a_project_must_be_moved(tmp_path, release):
    project = tmp_path / "project"
    project.mkdir()
    (project / "project.godot").touch()
    text = f'<Project Sdk="Godot.NET.Sdk/{VERSION}">\n<PackageReference Include="GodotSharp" Version="{VERSION}" />\n</Project>'
    (project / "Game.csproj").write_text(text)
    assert check(release, project).stdout.startswith("PASS")
    (project / "Game.csproj").write_text(text.replace("flintwake.9\" />", "flintwake.3\" />"))
    assert "Game.csproj:2 still says 4.8.0.1-flintwake.3" in check(release, project).stdout
    (project / "Game.csproj").write_text(text.replace(f"Sdk/{VERSION}", "Sdk/4.8.0"))
    assert "Game.csproj:1 still says Godot.NET.Sdk/4.8.0" in check(release, project).stdout


@pytest.mark.parametrize("name, text", [
    ("Tools.csproj", '<Project><ItemGroup><PackageReference Include="GodotSharp" Version="4.8.0" /></ItemGroup></Project>'),
    ("Tools.csproj", '<Project><Sdk Name="Godot.NET.Sdk" Version="4.8.0" /></Project>'),
    ("Directory.Packages.props", '<Project><ItemGroup><PackageVersion Include="GodotSharpEditor" Version="4.8.0" /></ItemGroup></Project>'),
    ("global.json", '{"msbuild-sdks": {"Godot.NET.Sdk": "4.8.0"}}'),
    ("Tools.csproj", '<Project><ItemGroup><PackageReference Include="GodotSharp" PrivateAssets="all" Version="4.8.0" /></ItemGroup></Project>'),
    ("Tools.csproj", '<Project><ItemGroup><PackageReference Include="GodotSharp"><Version>4.8.0</Version></PackageReference></ItemGroup></Project>'),
])
def test_a_second_pin_on_stock_godot_is_found(tmp_path, release, name, text):
    project = tmp_path / "project"
    project.mkdir()
    (project / "project.godot").touch()
    (project / "Game.csproj").write_text(f'<Project Sdk="Godot.NET.Sdk/{VERSION}" />')
    (project / name).write_text(text)
    run = check(release, project)
    assert run.returncode == 1 and re.search(rf"{re.escape(name)}(:1)? still says .*4\.8\.0", run.stdout)


@pytest.mark.parametrize("name", ["Directory.Packages.props", "Tools.targets"])
def test_a_pin_that_is_commented_out_is_none(tmp_path, release, name):
    project = tmp_path / "project"
    project.mkdir()
    (project / "project.godot").touch()
    (project / "Game.csproj").write_text(f'<Project Sdk="Godot.NET.Sdk/{VERSION}" />')
    (project / name).write_text('<Project>\n<!-- <PackageVersion Include="GodotSharpEditor" Version="4.8.0" />\n  Godot.NET.Sdk/4.8.0 -->\n</Project>')
    assert check(release, project).returncode == 0
    (project / name).write_text("<Project>")
    run = check(release, project)
    assert run.returncode == 1 and f"{name}: cannot read project XML" in run.stdout


@pytest.mark.parametrize("name, line, found", [
    ("run.sh", 'for candidate in "$root/../flintwake" "$HOME/dev/flintwake"; do', ["$root/../flintwake", "$HOME/dev/flintwake"]),
    ("run.sh", 'ENGINE="${ENGINE:-$HOME/dev/flintwake}"', ["$HOME/dev/flintwake"]),
    ("NuGet.Config", '<add key="flintwake" value="../flintwake/local-data/nupkgs" />', ["../flintwake/local-data/nupkgs"]),
    ("run.sh", 'engine="${ENGINE:-$(dirname "$game")/flintwake}"', ["/flintwake"]),
    ("run.sh", 'python3 ../flintwake/tools/flintwake/agent_cli.py', ["../flintwake/tools/flintwake/agent_cli.py"]),
    ("build.py", 'ENGINE = ROOT.parent / "flintwake"', ["flintwake"]),
    ("build.py", "TOOLS = engine / 'tools' / 'flintwake'", []),
    ("run.sh", 'python3 $ENGINE/tools/flintwake/agent_cli.py', []),
    ("run.sh", f'ENGINE="$HOME/dev/flintwake/release/{VERSION}"', []),
    ("run.sh", 'source tools/flintwake.sh; CACHE=/var/tmp/cache/flintwake-nuget  # https://github.com/someone/flintwake', []),
])
def test_a_path_to_another_engine_folder_is_found(tmp_path, release, name, line, found):
    project = tmp_path / "project"
    project.mkdir()
    (project / "project.godot").touch()
    (project / "Game.csproj").write_text(f'<Project Sdk="Godot.NET.Sdk/{VERSION}" />')
    (project / name).write_text(line + "\n")
    run = check(release, project)
    assert run.returncode == bool(found) and run.stdout.count("names another engine folder") == len(found)
    assert all(path in run.stdout for path in found)


def test_an_old_number_in_a_page_is_only_listed(tmp_path, release):
    project = tmp_path / "project"
    project.mkdir()
    (project / "project.godot").touch()
    (project / "Game.csproj").write_text(f'<Project Sdk="Godot.NET.Sdk/{VERSION}" />')
    (project / "AGENTS.md").write_text("The game runs on 4.8.0.1-flintwake.3.\n")
    run = check(release, project)
    assert run.returncode == 0 and "note: AGENTS.md:1 mentions 4.8.0.1-flintwake.3" in run.stdout


def test_a_cached_package_from_another_build_is_found(tmp_path, release):
    project = tmp_path / "project"
    cached = project / "local-data/nuget-packages/godotsharp" / VERSION / "lib/net10.0"
    cached.mkdir(parents=True)
    (project / "project.godot").touch()
    (project / "Game.csproj").write_text(f'<Project Sdk="Godot.NET.Sdk/{VERSION}" />')
    (cached / "GodotSharp.dll").write_bytes(b"new bindings")
    assert check(release, project).returncode == 0
    (cached / "GodotSharp.dll").write_bytes(b"same number, other build")
    assert "another build with the same number" in check(release, project).stdout


def test_a_damaged_release_is_refused(tmp_path, release):
    (release / "bin/godot.linuxbsd.template_release.x86_64.llvm.mono").write_bytes(b"damaged")
    run = check(release, release)
    assert run.returncode != 0 and "differs from SHA256SUMS" in run.stderr


@pytest.mark.parametrize("version,reference,valid", [
    (VERSION + "-candidate.2", VERSION + "-candidate.2", True),
    (VERSION, VERSION + "-candidate.2", False),
    (VERSION + "-candidate.2", VERSION + "-candidate.1", False),
])
def test_a_candidate_is_a_distinct_build(tmp_path, release, version, reference, valid):
    package = release / f"local-data/nupkgs/GodotSharp.{VERSION}.nupkg"
    package.rename(package.with_name(f"GodotSharp.{version}.nupkg"))
    sums = release / "SHA256SUMS"
    sums.write_text(sums.read_text().replace(VERSION, version))
    project = tmp_path / "game"
    project.mkdir()
    (project / "project.godot").touch()
    (project / "Game.csproj").write_text(
        f'<Project Sdk="Godot.NET.Sdk/{version}">\n<PackageReference Include="GodotSharp" Version="{reference}" />\n</Project>')
    run = check(release, project)
    assert run.returncode == (0 if valid else 1), run.stdout + run.stderr


def test_a_version_mention_is_not_an_sdk_pin(tmp_path, release):
    project = tmp_path / "game"
    project.mkdir()
    (project / "project.godot").touch()
    (project / "Game.csproj").write_text(f'<Project Sdk="Microsoft.NET.Sdk"><!-- Godot.NET.Sdk/{VERSION} --></Project>')
    run = check(release, project)
    assert run.returncode == 1 and "no .csproj pins" in run.stdout, run.stdout + run.stderr


@pytest.mark.parametrize("entry", [
    f'<Sdk Name="Godot.NET.Sdk" Version="{VERSION}" />',
    f'<ItemGroup><PackageReference Include="GodotSharp" Version="{VERSION}" /></ItemGroup>',
])
def test_a_real_reference_counts_and_old_xml_comments_do_not(tmp_path, release, entry):
    project = tmp_path / "game"
    project.mkdir()
    (project / "project.godot").touch()
    csproj = project / "Game.csproj"
    csproj.write_text(f'<Project><!-- previously\n Godot.NET.Sdk/4.8.0 -->\n{entry}</Project>')
    assert check(release, project).returncode == 0
    csproj.write_text(csproj.read_text().removesuffix("</Project>"))
    run = check(release, project)
    assert run.returncode == 1 and "cannot read project XML" in run.stdout


def test_a_commit_in_the_program_is_not_enough(tmp_path, release):
    game = tmp_path / "game"
    game.mkdir()
    (game / "GodotSharp.dll").write_bytes(b"new bindings")
    program = b"another program " + (release / "COMMIT").read_bytes()
    (game / "Game.x86_64").write_bytes(program)
    assert check(release, game).returncode == 1
    (release / "bin/extra_template_release.mono").write_bytes(program)
    run = check(release, game)
    assert run.returncode != 0 and "SHA256SUMS" in run.stderr


def test_an_embedded_pack_can_only_change_the_two_section_fields(tmp_path, release):
    # A small ELF64 image with a section name table at 256 and a pck section header at 192.
    template = bytearray(317)
    template[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<Q", template, 40, 64)
    struct.pack_into("<HHH", template, 58, 64, 3, 1)
    struct.pack_into("<QQ", template, 128 + 24, 256, 5)
    struct.pack_into("<I", template, 192, 1)
    template[256:261] = b"\0pck\0"
    template[261:301] = (release / "COMMIT").read_bytes()[:40]
    (release / "bin/godot.linuxbsd.template_release.x86_64.llvm.mono").write_bytes(template)
    sums = release / "SHA256SUMS"
    sums.write_text(sums.read_text().replace(hashlib.sha256(b"new program").hexdigest(), hashlib.sha256(template).hexdigest()))
    pack = b"GDPC" + bytes(100)
    game = tmp_path / "game"
    game.mkdir()
    (game / "GodotSharp.dll").write_bytes(b"new bindings")
    exe = game / "Game.x86_64"
    data = template + bytes(3) + pack + struct.pack("<Q4s", len(pack), b"GDPC")
    struct.pack_into("<QQ", data, 192 + 24, len(template), len(data) - len(template))
    exe.write_bytes(data)
    assert check(release, game).returncode == 0
    for at in (190, 192 + 24, 192 + 32, 317, 320, -12, -1):
        changed = data.copy()
        changed[at] ^= 1
        exe.write_bytes(changed)
        assert check(release, game).returncode == 1, at
