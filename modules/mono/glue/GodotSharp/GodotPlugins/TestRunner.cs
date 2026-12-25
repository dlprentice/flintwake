using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;
using System.Xml;
using System.Xml.Linq;
using Godot;
using Godot.NativeInterop;

#nullable enable

namespace GodotPlugins
{
    internal static class TestRunner
    {
        private const int DefaultTestTimeoutMs = 30000;

        private static readonly HashSet<string> TestAttributeNames = new(StringComparer.Ordinal)
        {
            "FactAttribute",
            "TheoryAttribute",
            "TestAttribute",
            "TestMethodAttribute",
            "FlintwakeTestAttribute",
        };

        // These also mark tests, but the runner doesn't know what they ask for.
        private static readonly HashSet<string> UnsupportedTestAttributeNames = new(StringComparer.Ordinal)
        {
            "TestCaseAttribute",
            "TestCaseSourceAttribute",
            "MemberDataAttribute",
            "ClassDataAttribute",
            "DataRowAttribute",
            "DynamicDataAttribute",
        };

        // The same on a parameter. Such a test would run once, with the default value.
        private static readonly HashSet<string> UnsupportedParameterAttributeNames = new(StringComparer.Ordinal)
        {
            "ValuesAttribute",
            "ValueSourceAttribute",
            "RangeAttribute",
            "RandomAttribute",
        };

        private static readonly HashSet<string> SetupAttributeNames = new(StringComparer.Ordinal)
        {
            "SetUpAttribute",
            "TearDownAttribute",
            "OneTimeSetUpAttribute",
            "OneTimeTearDownAttribute",
            "TestInitializeAttribute",
            "TestCleanupAttribute",
            "ClassInitializeAttribute",
            "ClassCleanupAttribute",
        };

        private static readonly HashSet<string> SharedSetupAttributeNames = new(StringComparer.Ordinal)
        {
            "AssemblyInitializeAttribute",
            "AssemblyCleanupAttribute",
        };

        private static readonly HashSet<string> SetupInterfaceNames = new(StringComparer.Ordinal)
        {
            "IAsyncLifetime",
            "IClassFixture`1",
        };

        private static readonly HashSet<string> IgnoreAttributeNames = new(StringComparer.Ordinal)
        {
            "IgnoreAttribute",
            "SkipAttribute",
        };

        private sealed record TestCaseSpec(
            Type DeclaringType,
            MethodInfo Method,
            string DisplayName,
            object?[]? InlineArgs,
            string? SkipReason,
            string? Unsupported); // Why the runner can't run it as it is meant.

        private sealed record TestCaseResult(
            string Name,
            string Status,
            double DurationMs,
            string? ErrorMessage,
            string? StackTrace);

        private sealed class TestSession
        {
            public required string DllPath;
            public required string Filter;
            public required string TrxPath;
            public required bool AllowSkip;
            public required int TimeoutMs;
            public required DateTime StartUtc;
            public required Stopwatch TotalSw;
            public required List<TestCaseSpec> Cases;
            public readonly List<TestCaseResult> Results = new();
            public int NextIndex;
            public int Passed;
            public int Failed;
            public int Skipped;

            // Active async case state (non-blocking across Main::iteration frames).
            public TestCaseSpec? ActiveSpec;
            public object? ActiveInstance;
            public Task? ActiveTask;
            public Stopwatch? ActiveSw;
        }

        private static TestSession? _session;

        private static int GetTestTimeoutMs()
        {
            string? raw = System.Environment.GetEnvironmentVariable("FLINTWAKE_TEST_TIMEOUT_MS");
            if (!string.IsNullOrEmpty(raw) && int.TryParse(raw, NumberStyles.Integer, CultureInfo.InvariantCulture, out int ms))
            {
                return Math.Clamp(ms, 50, 600000);
            }
            return DefaultTestTimeoutMs;
        }

        // Returns -1 while an async test is pending across engine frames; returns final exit code (>= 0) on completion.
        [UnmanagedCallersOnly]
        internal static unsafe int RunTests(char* nDllPath, char* nFilter, char* nTrxPath, godot_bool allowSkip)
        {
            string dllPath = nDllPath != null ? new string(nDllPath) : string.Empty;
            string filter = nFilter != null ? new string(nFilter) : string.Empty;
            string trxPath = nTrxPath != null ? new string(nTrxPath) : string.Empty;
            bool allowSkipped = allowSkip.ToBool();

            try
            {
                if (_session == null)
                {
                    var totalSw = Stopwatch.StartNew();
                    DateTime startUtc = DateTime.UtcNow;

                    // A run that breaks off must not leave the results of an earlier one.
                    if (File.Exists(trxPath)) // Delete() fails if the folder doesn't exist yet.
                    {
                        File.Delete(trxPath);
                    }

                    if (string.IsNullOrWhiteSpace(dllPath) || !File.Exists(dllPath))
                    {
                        GD.PrintErr($"FLINTWAKE_DOTNET_TEST_ERROR assembly not found: '{dllPath}'");
                        return 1;
                    }

                    var (assembly, _) = Main.LoadIsolatedTestAssembly(dllPath);
                    List<TestCaseSpec> cases = DiscoverTests(assembly, filter);

                    if (cases.Count == 0)
                    {
                        EmitSummary(dllPath, filter, 0, 0, 0, 0, totalSw.Elapsed.TotalMilliseconds, 2);
                        if (!string.IsNullOrWhiteSpace(trxPath))
                        {
                            TryWriteTrx(trxPath, dllPath, startUtc, DateTime.UtcNow, new List<TestCaseResult>(), exitCode: 2);
                        }
                        GD.PrintErr($"FLINTWAKE_DOTNET_TEST_ERROR no tests matched (dll='{dllPath}', filter='{filter}')");
                        return 2;
                    }

                    _session = new TestSession
                    {
                        DllPath = dllPath,
                        Filter = filter,
                        TrxPath = trxPath,
                        AllowSkip = allowSkipped,
                        TimeoutMs = GetTestTimeoutMs(),
                        StartUtc = startUtc,
                        TotalSw = totalSw,
                        Cases = cases,
                    };
                }

                return StepSession(_session);
            }
            catch (Exception e)
            {
                _session = null;
                GD.PrintErr($"FLINTWAKE_DOTNET_TEST_ERROR unhandled exception: {e}");
                return 1;
            }
        }

        private static int StepSession(TestSession s)
        {
            while (true)
            {
                if (s.ActiveTask != null && s.ActiveSpec != null && s.ActiveSw != null)
                {
                    bool timedOut = s.ActiveSw.ElapsedMilliseconds >= s.TimeoutMs;
                    if (!s.ActiveTask.IsCompleted && !timedOut)
                    {
                        // Yield back to Main::iteration() so SceneTree frames and GodotTaskScheduler advance.
                        return -1;
                    }

                    TestCaseResult res = FinishAsyncCase(s.ActiveSpec, s.ActiveInstance, s.ActiveTask, s.ActiveSw, timedOut, s.TimeoutMs);
                    s.ActiveSpec = null;
                    s.ActiveInstance = null;
                    s.ActiveTask = null;
                    s.ActiveSw = null;
                    RecordCaseResult(s, res);
                }

                if (s.NextIndex >= s.Cases.Count)
                {
                    int exitCode = 0;
                    if (s.Failed > 0)
                    {
                        exitCode = 1;
                    }
                    else if (s.Skipped > 0 && !s.AllowSkip)
                    {
                        exitCode = 3;
                    }

                    s.TotalSw.Stop();
                    if (!string.IsNullOrWhiteSpace(s.TrxPath))
                    {
                        if (!TryWriteTrx(s.TrxPath, s.DllPath, s.StartUtc, DateTime.UtcNow, s.Results, exitCode))
                        {
                            exitCode = 1;
                        }
                    }
                    EmitSummary(s.DllPath, s.Filter, s.Results.Count, s.Passed, s.Failed, s.Skipped, s.TotalSw.Elapsed.TotalMilliseconds, exitCode);

                    _session = null;
                    return exitCode;
                }

                TestCaseSpec tc = s.Cases[s.NextIndex++];
                if (TryStartCase(tc, out TestCaseResult? immediateResult, out object? instance, out Task? pendingTask, out Stopwatch? caseSw))
                {
                    RecordCaseResult(s, immediateResult!);
                }
                else
                {
                    s.ActiveSpec = tc;
                    s.ActiveInstance = instance;
                    s.ActiveTask = pendingTask;
                    s.ActiveSw = caseSw;
                    // Return -1 so Godot advances at least one real frame for awaiting tests.
                    return -1;
                }
            }
        }

        private static void RecordCaseResult(TestSession s, TestCaseResult res)
        {
            s.Results.Add(res);
            switch (res.Status)
            {
                case "passed":
                    s.Passed++;
                    break;
                case "skipped":
                    s.Skipped++;
                    break;
                default:
                    s.Failed++;
                    break;
            }

            string caseJson = JsonSerializer.Serialize(new
            {
                name = res.Name,
                status = res.Status,
                duration_ms = Math.Round(res.DurationMs, 3),
                error = res.ErrorMessage ?? string.Empty,
            });
            GD.Print($"FLINTWAKE_DOTNET_TEST_CASE {caseJson}");
            if (res.Status == "failed")
            {
                GD.PrintErr($"FLINTWAKE_DOTNET_TEST_FAIL {res.Name}: {res.ErrorMessage}");
            }
        }

        private static List<TestCaseSpec> DiscoverTests(Assembly assembly, string filter)
        {
            var specs = new List<TestCaseSpec>();
            Type[] types;
            try
            {
                types = assembly.GetTypes();
            }
            catch (ReflectionTypeLoadException rtle)
            {
                var loaderMsgs = rtle.LoaderExceptions
                    .Where(e => e != null)
                    .Select(e => e!.Message)
                    .Distinct()
                    .ToArray();
                throw new InvalidOperationException(
                    $"Failed to load all types from '{assembly.GetName().Name}': {string.Join("; ", loaderMsgs)}", rtle);
            }

            Array.Sort(types, (a, b) => string.CompareOrdinal(a.FullName, b.FullName));

            SharedSetup shared = FindSharedSetup(assembly, types);
            foreach (Type type in types)
            {
                string? typeUnsupported = null;
                if ((type.IsAbstract && !type.IsSealed) || type.ContainsGenericParameters) // Static classes are abstract and sealed.
                {
                    if (type.IsInterface || types.Any(t => IsMadeFrom(t, type)))
                        continue; // Its tests run in those classes.
                    typeUnsupported = "The class is abstract or generic, and no other class here is made from it.";
                }

                string? typeSkip = GetIgnoreReason(type.GetCustomAttributes(inherit: true));
                MethodInfo[] methods = GetAllMethods(type);

                typeUnsupported ??= FindUnsupportedSetup(type, methods) ?? shared.NamedFor(type);

                var seenMethods = new HashSet<string>(StringComparer.Ordinal);
                foreach (MethodInfo method in methods)
                {
                    if (method.DeclaringType == typeof(object))
                        continue;
                    string methodKey = $"{(method.IsPrivate ? method.DeclaringType : null)}{method.Name}`{method.GetGenericArguments().Length}({string.Join(",", method.GetParameters().Select(p => p.ParameterType.FullName ?? p.ParameterType.ToString()))})";
                    if (!seenMethods.Add(methodKey))
                        continue;

                    object[] attrs = method.GetCustomAttributes(inherit: true);
                    object? unsupportedAttr = attrs.FirstOrDefault(a => HasName(a.GetType(), UnsupportedTestAttributeNames));
                    object? testAttr = attrs.FirstOrDefault(a => HasName(a.GetType(), TestAttributeNames)) ?? unsupportedAttr;
                    if (testAttr == null)
                        continue;

                    string? unsupported = typeUnsupported;
                    unsupportedAttr ??= method.GetParameters().SelectMany(p => p.GetCustomAttributes(inherit: true))
                        .FirstOrDefault(a => HasName(a.GetType(), UnsupportedParameterAttributeNames));
                    if (unsupportedAttr != null)
                    {
                        unsupported = $"This runner doesn't know [{ShortName(unsupportedAttr.GetType())}]. Use [Theory] with [InlineData] instead.";
                    }
                    else if (method.IsGenericMethodDefinition)
                    {
                        unsupported = "This runner can't call a generic method.";
                    }

                    string? skipReason = typeSkip ?? GetSkipProperty(testAttr) ?? GetIgnoreReason(attrs);
                    string baseName = $"{type.FullName}.{method.Name}";

                    var inlineDatas = attrs
                        .Where(a => string.Equals(a.GetType().Name, "InlineDataAttribute", StringComparison.Ordinal))
                        .ToList();

                    if (inlineDatas.Count > 0 && unsupported == null)
                    {
                        int rowIdx = 0;
                        foreach (object idAttr in inlineDatas)
                        {
                            object?[]? rowArgs = ExtractInlineDataArgs(idAttr);
                            string argsLabel = rowArgs != null
                                ? string.Join(", ", rowArgs.Select(v => v?.ToString() ?? "null"))
                                : rowIdx.ToString(CultureInfo.InvariantCulture);
                            string displayName = $"{baseName}({argsLabel})";
                            if (MatchesFilter(displayName, filter))
                            {
                                specs.Add(new TestCaseSpec(type, method, displayName, rowArgs, skipReason, null));
                            }
                            rowIdx++;
                        }
                    }
                    else
                    {
                        if (MatchesFilter(baseName, filter))
                        {
                            specs.Add(new TestCaseSpec(type, method, baseName, null, skipReason, unsupported));
                        }
                    }
                }
            }

            return specs;
        }

        private static bool HasName(Type? attribute, HashSet<string> names)
        {
            for (; attribute != null; attribute = attribute.BaseType) // [Theory] can be derived from [Fact], and so can one of the project's own.
            {
                if (names.Contains(attribute.Name))
                    return true;
            }
            return false;
        }

        // GetMethods() leaves out the private methods of base classes. The class itself comes first, so that its own version of a method counts.
        private static MethodInfo[] GetAllMethods(Type type)
        {
            var methods = new List<MethodInfo>();
            for (Type? t = type; t != null && t != typeof(object) && t.Assembly != typeof(GodotObject).Assembly; t = t.BaseType)
            {
                methods.AddRange(t.GetMethods(BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance | BindingFlags.Static | BindingFlags.DeclaredOnly));
            }
            return methods.OrderBy(m => m.Name, StringComparer.Ordinal).ToArray();
        }

        private static string ShortName(Type attribute) => attribute.Name.Replace("Attribute", string.Empty);

        private static bool IsMadeFrom(Type type, Type baseType)
        {
            for (Type? t = type.BaseType; t != null; t = t.BaseType)
            {
                if (t == baseType || (t.IsGenericType && t.GetGenericTypeDefinition() == baseType))
                    return true;
            }
            return false;
        }

        // Without its preparation a test proves something else, and a failing clean-up would go unnoticed.
        private static string? FindUnsupportedSetup(Type type, MethodInfo[] methods)
        {
            string? name = methods.SelectMany(m => m.GetCustomAttributes(inherit: true)).Select(a => a.GetType())
                .Where(a => HasName(a, SetupAttributeNames)).Select(a => $"[{ShortName(a)}]").FirstOrDefault()
                ?? type.GetInterfaces().Select(i => i.Name).FirstOrDefault(SetupInterfaceNames.Contains);
            if (name == null && typeof(IAsyncDisposable).IsAssignableFrom(type) && !typeof(IDisposable).IsAssignableFrom(type))
            {
                name = nameof(IAsyncDisposable);
            }
            return name == null ? null : $"The class uses {name}, which this runner never calls. Use the constructor and Dispose() instead.";
        }

        // Preparation that a class of its own does for others: a whole assembly, a namespace or a collection.
        private sealed record SharedSetup(string? ForAll, List<string?> Namespaces, bool ForCollections)
        {
            public string? NamedFor(Type type)
            {
                string? name = ForAll;
                if (name == null && Namespaces.Any(n => n == null || type.Namespace == n || (type.Namespace ?? string.Empty).StartsWith(n + ".", StringComparison.Ordinal)))
                    name = "[SetUpFixture]";
                for (Type? t = type; name == null && ForCollections && t != null; t = t.BaseType)
                {
                    if (t.GetCustomAttributesData().Any(a => a.AttributeType.Name.StartsWith("CollectionAttribute", StringComparison.Ordinal)))
                        name = "ICollectionFixture";
                }
                return name == null ? null : $"The class relies on {name}, which this runner never calls. Use the constructor and Dispose() instead.";
            }
        }

        // Looks at every class once, not again for each of them: with hundreds of classes that took minutes.
        private static SharedSetup FindSharedSetup(Assembly assembly, Type[] types)
        {
            const BindingFlags Own = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance | BindingFlags.Static | BindingFlags.DeclaredOnly;
            string? forAll = assembly.GetCustomAttributesData().Select(a => a.AttributeType.Name)
                .FirstOrDefault(n => n.StartsWith("AssemblyFixtureAttribute", StringComparison.Ordinal));
            Type? starter = forAll != null ? null : types.FirstOrDefault(
                t => t.GetMethods(Own).SelectMany(m => m.GetCustomAttributesData()).Any(a => SharedSetupAttributeNames.Contains(a.AttributeType.Name)));
            if (starter != null)
                forAll = $"[AssemblyInitialize] or [AssemblyCleanup] in {starter.Name}";
            return new SharedSetup(forAll,
                types.Where(t => t.GetCustomAttributesData().Any(a => a.AttributeType.Name == "SetUpFixtureAttribute")).Select(t => t.Namespace).ToList(),
                types.Any(t => t.GetInterfaces().Any(i => i.Name == "ICollectionFixture`1")));
        }

        private static bool MatchesFilter(string name, string filter)
        {
            if (string.IsNullOrEmpty(filter))
                return true;
            return name.Contains(filter, StringComparison.OrdinalIgnoreCase);
        }

        private static string? GetSkipProperty(object attr)
        {
            PropertyInfo? prop = attr.GetType().GetProperty("Skip", BindingFlags.Public | BindingFlags.Instance);
            if (prop != null && prop.PropertyType == typeof(string))
            {
                string? val = prop.GetValue(attr) as string;
                if (!string.IsNullOrWhiteSpace(val))
                    return val;
            }
            return null;
        }

        private static string? GetIgnoreReason(object[] attrs)
        {
            foreach (object attr in attrs)
            {
                if (!IgnoreAttributeNames.Contains(attr.GetType().Name))
                    continue;
                PropertyInfo? reasonProp = attr.GetType().GetProperty("Reason", BindingFlags.Public | BindingFlags.Instance)
                    ?? attr.GetType().GetProperty("Skip", BindingFlags.Public | BindingFlags.Instance);
                string? reason = reasonProp?.GetValue(attr) as string;
                return string.IsNullOrWhiteSpace(reason) ? "skipped" : reason;
            }
            return null;
        }

        private static object?[]? ExtractInlineDataArgs(object attr)
        {
            PropertyInfo? dataProp = attr.GetType().GetProperty("Data", BindingFlags.Public | BindingFlags.Instance);
            if (dataProp?.GetValue(attr) is object?[] arrProp)
                return arrProp;
            FieldInfo? dataField = attr.GetType().GetFields(BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance)
                .FirstOrDefault(f => f.FieldType == typeof(object[]));
            if (dataField?.GetValue(attr) is object?[] arrField)
                return arrField;
            return null;
        }

        private static Exception? DisposeInstanceSafely(object? instance)
        {
            if (instance is IDisposable disp)
            {
                try
                {
                    disp.Dispose();
                }
                catch (Exception e)
                {
                    return e;
                }
            }
            return null;
        }

        private static Task? ExtractTaskFromReturn(MethodInfo method, object? ret)
        {
            Type retType = method.ReturnType;
            if (retType == typeof(void))
            {
                if (method.IsDefined(typeof(AsyncStateMachineAttribute), inherit: false))
                {
                    throw new InvalidOperationException("Unsupported 'async void' test method; return Task or ValueTask instead.");
                }
                return null;
            }

            if (typeof(Task).IsAssignableFrom(retType))
            {
                if (ret is not Task t)
                {
                    throw new InvalidOperationException($"Async test method '{method.Name}' returned null Task.");
                }
                return t;
            }

            if (retType == typeof(ValueTask))
            {
                return ret is ValueTask vt ? vt.AsTask() : Task.CompletedTask;
            }

            if (retType.IsGenericType && retType.GetGenericTypeDefinition() == typeof(ValueTask<>))
            {
                MethodInfo? asTask = retType.GetMethod("AsTask", BindingFlags.Public | BindingFlags.Instance);
                if (asTask != null && ret != null && asTask.Invoke(ret, null) is Task vtTask)
                {
                    return vtTask;
                }
                throw new InvalidOperationException($"Failed to convert ValueTask<T> return value for '{method.Name}'.");
            }

            throw new InvalidOperationException($"Test method '{method.Name}' returns {retType.Name}, which this runner doesn't look at. Return void, Task or ValueTask instead.");
        }

        // Returns true if the test completed synchronously; false if pending async across frames.
        private static bool TryStartCase(
            TestCaseSpec tc,
            out TestCaseResult? immediateResult,
            out object? instance,
            out Task? pendingTask,
            out Stopwatch? sw)
        {
            immediateResult = null;
            instance = null;
            pendingTask = null;
            sw = null;

            if (tc.SkipReason != null)
            {
                immediateResult = new TestCaseResult(tc.DisplayName, "skipped", 0.0, tc.SkipReason, null);
                return true;
            }
            if (tc.Unsupported != null)
            {
                immediateResult = new TestCaseResult(tc.DisplayName, "failed", 0.0, tc.Unsupported, null);
                return true;
            }

            sw = Stopwatch.StartNew();
            try
            {
                if (!tc.Method.IsStatic)
                {
                    instance = Activator.CreateInstance(tc.DeclaringType);
                }

                object?[] invokeArgs = BuildInvokeArguments(tc);
                object? ret = tc.Method.Invoke(instance, invokeArgs);
                Task? task = ExtractTaskFromReturn(tc.Method, ret);

                if (task != null)
                {
                    if (!task.IsCompleted)
                    {
                        pendingTask = task;
                        return false;
                    }
                    immediateResult = FinishAsyncCase(tc, instance, task, sw, timedOut: false, timeoutMs: 0);
                    return true;
                }

                Exception? disposeEx = DisposeInstanceSafely(instance);
                sw.Stop();
                if (disposeEx != null)
                {
                    immediateResult = new TestCaseResult(tc.DisplayName, "failed", sw.Elapsed.TotalMilliseconds,
                        $"Fixture Dispose failed: {disposeEx.Message}", disposeEx.ToString());
                }
                else
                {
                    immediateResult = new TestCaseResult(tc.DisplayName, "passed", sw.Elapsed.TotalMilliseconds, null, null);
                }
                return true;
            }
            catch (TargetInvocationException tie)
            {
                Exception inner = tie.InnerException ?? tie;
                Exception? disposeEx = DisposeInstanceSafely(instance);
                sw.Stop();
                string msg = disposeEx != null ? $"{inner.Message} (also Dispose failed: {disposeEx.Message})" : inner.Message;
                immediateResult = new TestCaseResult(tc.DisplayName, "failed", sw.Elapsed.TotalMilliseconds, msg, inner.ToString());
                return true;
            }
            catch (Exception e)
            {
                Exception? disposeEx = DisposeInstanceSafely(instance);
                sw.Stop();
                string msg = disposeEx != null ? $"{e.Message} (also Dispose failed: {disposeEx.Message})" : e.Message;
                immediateResult = new TestCaseResult(tc.DisplayName, "failed", sw.Elapsed.TotalMilliseconds, msg, e.ToString());
                return true;
            }
        }

        private static TestCaseResult FinishAsyncCase(
            TestCaseSpec tc,
            object? instance,
            Task task,
            Stopwatch sw,
            bool timedOut,
            int timeoutMs)
        {
            Exception? testEx = null;
            if (timedOut)
            {
                testEx = new TimeoutException($"Async test '{tc.DisplayName}' timed out after {timeoutMs}ms.");
            }
            else if (task.IsFaulted)
            {
                testEx = task.Exception?.InnerExceptions.Count == 1 ? task.Exception.InnerExceptions[0] : task.Exception;
            }
            else if (task.IsCanceled)
            {
                testEx = new TaskCanceledException(task);
            }

            Exception? disposeEx = DisposeInstanceSafely(instance);
            sw.Stop();

            if (testEx != null)
            {
                string msg = disposeEx != null ? $"{testEx.Message} (also Dispose failed: {disposeEx.Message})" : testEx.Message;
                return new TestCaseResult(tc.DisplayName, "failed", sw.Elapsed.TotalMilliseconds, msg, testEx.ToString());
            }
            if (disposeEx != null)
            {
                return new TestCaseResult(tc.DisplayName, "failed", sw.Elapsed.TotalMilliseconds,
                    $"Fixture Dispose failed: {disposeEx.Message}", disposeEx.ToString());
            }
            return new TestCaseResult(tc.DisplayName, "passed", sw.Elapsed.TotalMilliseconds, null, null);
        }

        private static object?[] BuildInvokeArguments(TestCaseSpec tc)
        {
            ParameterInfo[] parameters = tc.Method.GetParameters();
            if (parameters.Length == 0)
            {
                if (tc.InlineArgs != null && tc.InlineArgs.Length > 0)
                {
                    throw new InvalidOperationException($"Test '{tc.DisplayName}' supplied {tc.InlineArgs.Length} inline argument(s) for a parameterless method.");
                }
                return Array.Empty<object?>();
            }

            SceneTree? tree = Engine.GetMainLoop() as SceneTree;
            var args = new object?[parameters.Length];
            int inlineIdx = 0;

            for (int i = 0; i < parameters.Length; i++)
            {
                Type pt = parameters[i].ParameterType;
                if (pt == typeof(SceneTree))
                {
                    args[i] = tree;
                }
                else if (pt == typeof(Window))
                {
                    args[i] = tree?.Root;
                }
                else if (tc.InlineArgs != null && inlineIdx < tc.InlineArgs.Length)
                {
                    args[i] = tc.InlineArgs[inlineIdx++];
                }
                else if (parameters[i].HasDefaultValue)
                {
                    args[i] = parameters[i].DefaultValue;
                }
                else
                {
                    throw new InvalidOperationException($"Unsupported or missing test parameter '{parameters[i].Name}' of type '{pt.FullName}'.");
                }
            }

            if (tc.InlineArgs != null && inlineIdx < tc.InlineArgs.Length)
            {
                throw new InvalidOperationException(
                    $"Test '{tc.DisplayName}' supplied {tc.InlineArgs.Length} inline argument(s) but only {inlineIdx} parameter(s) consumed them.");
            }

            return args;
        }

        private static void EmitSummary(string dll, string filter, int total, int passed, int failed, int skipped, double durationMs, int exitCode)
        {
            string summaryJson = JsonSerializer.Serialize(new
            {
                dll,
                filter,
                total,
                passed,
                failed,
                skipped,
                duration_ms = Math.Round(durationMs, 3),
                exit_code = exitCode,
            });
            GD.Print($"FLINTWAKE_DOTNET_TEST_SUMMARY {summaryJson}");
        }

        private static string SanitizeXml(string? input)
        {
            if (string.IsNullOrEmpty(input))
                return string.Empty;

            var sb = new StringBuilder(input.Length);
            for (int i = 0; i < input.Length; i++)
            {
                char c = input[i];
                if (char.IsHighSurrogate(c))
                {
                    if (i + 1 < input.Length && char.IsLowSurrogate(input[i + 1]))
                    {
                        sb.Append(c);
                        sb.Append(input[++i]);
                    }
                    else
                    {
                        sb.Append('\uFFFD');
                    }
                }
                else if (char.IsLowSurrogate(c))
                {
                    sb.Append('\uFFFD');
                }
                else if (c == '\t' || c == '\n' || c == '\r' || (c >= 0x20 && c <= 0xD7FF) || (c >= 0xE000 && c <= 0xFFFD))
                {
                    sb.Append(c);
                }
                else
                {
                    sb.Append($"\\u{(int)c:X4}");
                }
            }
            return sb.ToString();
        }

        private static bool TryWriteTrx(string trxPath, string dllPath, DateTime startUtc, DateTime endUtc, List<TestCaseResult> results, int exitCode)
        {
            try
            {
                string? dir = Path.GetDirectoryName(trxPath);
                if (!string.IsNullOrEmpty(dir))
                {
                    Directory.CreateDirectory(dir);
                }

                XNamespace ns = "http://microsoft.com/schemas/VisualStudio/TeamTest/2010";
                int total = results.Count;
                int passed = results.Count(r => r.Status == "passed");
                int failed = results.Count(r => r.Status == "failed");
                int skipped = results.Count(r => r.Status == "skipped");
                string overallOutcome = (exitCode == 0) ? "Completed" : "Failed";

                string safeDll = SanitizeXml(dllPath);
                Guid testListId = new("8c84fa94-04c1-424b-9868-57a2d4851a1d");
                var unitTests = new List<XElement>();
                var testEntries = new List<XElement>();
                var unitResults = new List<XElement>();

                foreach (TestCaseResult r in results)
                {
                    Guid testId = Guid.NewGuid();
                    Guid execId = Guid.NewGuid();
                    string safeName = SanitizeXml(r.Name);
                    string outcome = r.Status switch
                    {
                        "passed" => "Passed",
                        "skipped" => "NotExecuted",
                        _ => "Failed",
                    };

                    unitTests.Add(new XElement(ns + "UnitTest",
                        new XAttribute("name", safeName),
                        new XAttribute("storage", safeDll),
                        new XAttribute("id", testId.ToString()),
                        new XElement(ns + "Execution", new XAttribute("id", execId.ToString())),
                        new XElement(ns + "TestMethod",
                            new XAttribute("codeBase", safeDll),
                            new XAttribute("className", safeName),
                            new XAttribute("name", safeName))));

                    testEntries.Add(new XElement(ns + "TestEntry",
                        new XAttribute("testId", testId.ToString()),
                        new XAttribute("executionId", execId.ToString()),
                        new XAttribute("testListId", testListId.ToString())));

                    var ur = new XElement(ns + "UnitTestResult",
                        new XAttribute("executionId", execId.ToString()),
                        new XAttribute("testId", testId.ToString()),
                        new XAttribute("testName", safeName),
                        new XAttribute("computerName", SanitizeXml(System.Environment.MachineName)),
                        new XAttribute("duration", TimeSpan.FromMilliseconds(r.DurationMs).ToString("c", CultureInfo.InvariantCulture)),
                        new XAttribute("outcome", outcome),
                        new XAttribute("testListId", testListId.ToString()));

                    if (!string.IsNullOrEmpty(r.ErrorMessage))
                    {
                        ur.Add(new XElement(ns + "Output",
                            new XElement(ns + "ErrorInfo",
                                new XElement(ns + "Message", SanitizeXml(r.ErrorMessage)),
                                string.IsNullOrEmpty(r.StackTrace) ? null : new XElement(ns + "StackTrace", SanitizeXml(r.StackTrace)))));
                    }
                    unitResults.Add(ur);
                }

                var doc = new XDocument(
                    new XDeclaration("1.0", "utf-8", null),
                    new XElement(ns + "TestRun",
                        new XAttribute("id", Guid.NewGuid().ToString()),
                        new XAttribute("name", SanitizeXml(Path.GetFileName(dllPath))),
                        new XElement(ns + "Times",
                            new XAttribute("creation", startUtc.ToString("O", CultureInfo.InvariantCulture)),
                            new XAttribute("start", startUtc.ToString("O", CultureInfo.InvariantCulture)),
                            new XAttribute("finish", endUtc.ToString("O", CultureInfo.InvariantCulture))),
                        new XElement(ns + "ResultSummary",
                            new XAttribute("outcome", overallOutcome),
                            new XElement(ns + "Counters",
                                new XAttribute("total", total),
                                new XAttribute("executed", passed + failed),
                                new XAttribute("passed", passed),
                                new XAttribute("failed", failed),
                                new XAttribute("notExecuted", skipped))),
                        new XElement(ns + "TestDefinitions", unitTests),
                        new XElement(ns + "TestEntries", testEntries),
                        new XElement(ns + "TestLists",
                            new XElement(ns + "TestList", new XAttribute("name", "Results Not in a List"), new XAttribute("id", testListId.ToString()))),
                        new XElement(ns + "Results", unitResults)));

                // Serialize completely in memory before atomically replacing destination TRX.
                using var xml = new MemoryStream();
                using (var writer = XmlWriter.Create(xml, new XmlWriterSettings { Encoding = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false), Indent = true }))
                {
                    doc.Save(writer);
                }

                string tmpPath = trxPath + $".tmp.{System.Environment.ProcessId}.{Guid.NewGuid():N}";
                File.WriteAllBytes(tmpPath, xml.ToArray());
                File.Move(tmpPath, trxPath, overwrite: true);
                return true;
            }
            catch (Exception e)
            {
                GD.PrintErr($"FLINTWAKE_DOTNET_TEST_TRX_ERROR failed to write '{trxPath}': {e}");
                return false;
            }
        }
    }
}
