"""--test-dotnet may only end with exit code 0 when every C# test really ran as it is meant, and passed.

Runs headless. See csharp_project.py for how to test another build.
"""
from __future__ import annotations

import json
import subprocess
import xml.etree.ElementTree as ET

import pytest
from csharp_project import BINARY, build, isolated_env, scene, write_project

# The runner knows the attributes of the test frameworks by name, so the project can bring its own.
TESTS_CS = """
using Godot;
using System;
using System.Threading.Tasks;

public class FactAttribute : Attribute { }
public class OurFactAttribute : FactAttribute { }
public class TestAttribute : Attribute { }
public class TestCaseAttribute : Attribute { public TestCaseAttribute(int number) { } }
public class MemberDataAttribute : Attribute { public MemberDataAttribute(string name) { } }
[AttributeUsage(AttributeTargets.Parameter)] public class ValuesAttribute : Attribute { public ValuesAttribute(int number) { } }
public class SetUpAttribute : Attribute { }
public class TearDownAttribute : Attribute { }
public class SetUpFixtureAttribute : Attribute { }
public class OneTimeSetUpAttribute : Attribute { }
public class AssemblyInitializeAttribute : Attribute { }
public class CollectionAttribute : Attribute { public CollectionAttribute(string name) { } }
public interface ICollectionFixture<T> { }
public interface IAsyncLifetime { Task InitializeAsync(); }

namespace Good
{
    public class Plain { [Fact] public void Passes() { } }
    public class Made<T> { [Fact] public void Inherited() { } }
    public class FromGeneric : Made<int> { }
    public abstract class Base { [Fact] public void AlsoInherited() { } }
    public class FromAbstract : Base { }
}
namespace DerivedAttribute
{
    public class A { [Fact] public void Passes() { } }
    public class B { [OurFact] public void Fails() => throw new Exception("deliberate"); }
}
namespace TestCase
{
    public class A { [Fact] public void Passes() { } }
    public class B { [TestCase(1)] public void Fails(int number) => throw new Exception("deliberate"); }
}
namespace GenericMethod
{
    public class A { [Fact] public void Passes() { } }
    public class B { [Fact] public void Fails<T>() => throw new Exception("deliberate"); }
}
namespace SameName
{
    public class A { [Fact] public void Passes() { } [Fact] public void Passes<T>() => throw new Exception("deliberate"); }
}
namespace MemberData
{
    public class A { [Fact, MemberData("Rows")] public void Passes(int number = 0) { if (number != 0) throw new Exception("deliberate"); } }
}
namespace ParameterValues
{
    public class A { [Test] public void Passes([Values(1)] int number = 0) { if (number != 0) throw new Exception("deliberate"); } }
}
namespace GenericClass
{
    public class A { [Fact] public void Passes() { } }
    public class B<T> { [Fact] public void Fails() => throw new Exception("deliberate"); }
}
namespace AbstractClass
{
    public class A { [Fact] public void Passes() { } }
    public abstract class B { [Fact] public void Fails() => throw new Exception("deliberate"); }
}
namespace SetUp
{
    public class A { [SetUp] public void Prepare() => throw new Exception("deliberate"); [Test] public void Passes() { } }
}
namespace TearDown
{
    public class Base { [TearDown] public void Check() => throw new Exception("deliberate"); }
    public class A : Base { [Test] public void Passes() { } }
}
namespace AsyncLifetime
{
    public class A : IAsyncLifetime
    {
        public Task InitializeAsync() => throw new Exception("deliberate");
        [Fact] public void Passes() { }
    }
}
namespace AsyncDisposal
{
    public class A : IAsyncDisposable
    {
        public ValueTask DisposeAsync() => throw new Exception("deliberate");
        [Fact] public void Passes() { }
    }
}
namespace SetUpForOthers
{
    [SetUpFixture] public class Prepares { [OneTimeSetUp] public void Prepare() => throw new Exception("deliberate"); }
    namespace Deeper { public class A { [Test] public void Passes() { } } }
}
namespace SharedByCollection
{
    public class Definition : ICollectionFixture<int> { }
    [Collection("shared")] public class Base { }
    public class A : Base { [Fact] public void Passes() { } }
}
namespace PrivateInBase
{
    public abstract class Base { [Fact] void Fails() => throw new Exception("deliberate"); }
    public class A : Base { [Fact] public void Passes() { } }
}
#if SHARED
namespace Elsewhere { public class Prepares { [AssemblyInitialize] public static void Prepare() => throw new Exception("deliberate"); } }
#endif
namespace ReturnsFalse
{
    public class A { [Fact] public bool Passes() => false; }
}
namespace Frames
{
    public class A
    {
        [Fact] public async Task Waits(SceneTree tree)
        {
            for (int i = 0; i < 20; i++) await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
        }
        [Fact] public void ZFails() => throw new Exception("deliberate");
    }
}
namespace Quits
{
    public class A
    {
        [Fact] public async Task Quits(SceneTree tree)
        {
            tree.Quit();
            for (int i = 0; i < 20; i++) await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
            throw new Exception("deliberate");
        }
    }
}
namespace LastFrame
{
    public class A
    {
        [Fact] public async Task QuitsWhenDone(SceneTree tree)
        {
            await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
            tree.Quit();
        }
    }
}
namespace LastWord
{
    public class A
    {
        [Fact] public async Task QuitsWithAnError(SceneTree tree)
        {
            await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
            tree.Quit(5);
        }
    }
}
namespace LastWordAtOnce
{
    public class A
    {
        [Fact] public void QuitsWithAnError(SceneTree tree) => tree.Quit(5);
    }
}
namespace OtherBuild
{
    public class A
    {
        [Fact] public void Passes()
        {
#if OTHER
            throw new Exception("deliberate");
#endif
        }
    }
}
"""


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    work = tmp_path_factory.mktemp("test-runner")
    env = isolated_env(work)
    game = work / "game"
    main_cs = "using Godot;\npublic partial class Main : Node { }\n"
    write_project(game, "Runner", {"Main.cs": main_cs, "Tests.cs": TESTS_CS, "Main.tscn": scene("Main", "Node")})
    build(game, env)
    return game, env


def run(project, only: str, *options: str, dll=None):
    game, env = project
    dll = dll or game / ".godot/mono/temp/bin/Debug/Runner.dll"
    trx = game.parent / "results.trx"
    trx.write_text("results of an earlier run")
    done = subprocess.run(
        [str(BINARY), "--headless", "--path", str(game), "--test-dotnet", str(dll), "--test-filter", only, "--test-trx", str(trx), *options],
        env=env, capture_output=True, text=True, errors="replace", timeout=120,
    )
    log = done.stdout + done.stderr
    summary = [json.loads(line.split(" ", 1)[1]) for line in log.splitlines() if line.startswith("FLINTWAKE_DOTNET_TEST_SUMMARY ")]
    return done.returncode, summary, trx, log


def test_good_tests_pass_and_the_results_can_be_read(project):
    code, summary, trx, log = run(project, "Good.")
    assert code == 0 and summary[0]["passed"] == 3, log
    counters = ET.parse(trx).getroot().find(".//{*}Counters")
    assert counters.attrib["passed"] == "3"


def test_the_results_may_go_into_a_new_folder(project):
    game, _ = project
    trx = game.parent / "new/folder/results.trx"
    code, _, _, log = run(project, "Good.", "--test-trx", str(trx))
    assert code == 0 and trx.exists(), log


def test_the_last_test_may_quit_the_game(project):
    code, summary, trx, log = run(project, "LastFrame.")
    assert code == 0 and summary[0]["passed"] == 1 and trx.read_text().startswith("<?xml"), log
    for name in ("LastWord.", "LastWordAtOnce."):
        code, summary, _, log = run(project, name)
        assert code == 5 and summary[0]["passed"] == 1, log


@pytest.mark.parametrize("name", ["DerivedAttribute", "TestCase", "GenericMethod", "SameName", "MemberData", "ParameterValues", "GenericClass",
                                  "AbstractClass", "SetUp", "TearDown", "SetUpForOthers", "SharedByCollection", "PrivateInBase", "AsyncLifetime", "AsyncDisposal", "ReturnsFalse"])
def test_what_the_runner_leaves_out_fails(project, name):
    code, summary, _, log = run(project, f"{name}.")
    assert code == 1 and summary[0]["failed"] == 1 and summary[0]["exit_code"] == 1, log


@pytest.mark.parametrize("name, options", [("Frames", ["--quit-after", "5"]), ("Quits", [])])
def test_a_run_that_breaks_off_fails(project, name, options):
    code, summary, trx, log = run(project, f"{name}.", *options)
    assert code == 1 and not summary and not trx.exists(), log


def test_preparation_for_the_whole_assembly_is_not_left_out(project):
    game, env = project
    build(game, env, "-p:DefineConstants=SHARED")
    code, _, _, log = run(project, "Good.Plain.")
    build(game, env)
    assert code == 1 and "AssemblyInitialize" in log and run(project, "Good.Plain.")[0] == 0, log


def test_another_build_of_the_project_is_not_mistaken_for_it(project):
    game, env = project
    other = game.parent / "other"
    build(game, env, "-p:DefineConstants=OTHER", "-o", str(other))
    # The project itself keeps the build that it loads.
    build(game, env)
    assert run(project, "OtherBuild.")[0] == 0
    code, _, _, log = run(project, "OtherBuild.", dll=other / "Runner.dll")
    assert code == 1 and "another build" in log, log


def test_a_summary_says_if_the_results_could_not_be_written(project):
    game, env = project
    blocked = game.parent / "blocked"
    blocked.write_text("a file where a folder has to be")
    code, summary, _, log = run(project, "Good.", "--test-trx", str(blocked / "results.trx"))
    assert code == 1 and summary[0]["passed"] == 3 and summary[0]["exit_code"] == 1, log
