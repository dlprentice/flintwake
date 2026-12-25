using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Godot.NativeInterop;

#nullable enable

namespace Godot
{
    internal static class DisposablesTracker
    {
        private const int DefaultDrainBudgetMs = 1500;
        private const int DisposalShutdownBit = 0x40000000;
        private static int _shutdownStarted;
        private static int _registrationClosed;
        private static int _disposalGateState;
        private static long _managedLateSkips;

        internal static bool IsShutDown => (Volatile.Read(ref _disposalGateState) & DisposalShutdownBit) != 0;
        internal static long ManagedLateSkips => Volatile.Read(ref _managedLateSkips);

        internal static bool TryEnterDisposal()
        {
            while (true)
            {
                int cur = Volatile.Read(ref _disposalGateState);
                if ((cur & DisposalShutdownBit) != 0)
                {
                    Interlocked.Increment(ref _managedLateSkips);
                    return false;
                }
                if (Interlocked.CompareExchange(ref _disposalGateState, cur + 1, cur) == cur)
                    return true;
            }
        }

        internal static void ExitDisposal()
        {
            Interlocked.Decrement(ref _disposalGateState);
        }

        private static bool CloseDisposalGateAndWait(int timeoutMs)
        {
            Interlocked.Or(ref _disposalGateState, DisposalShutdownBit);
            var sw = Stopwatch.StartNew();
            while ((Volatile.Read(ref _disposalGateState) & ~DisposalShutdownBit) != 0)
            {
                if (sw.ElapsedMilliseconds >= timeoutMs)
                    return false;
                Thread.Sleep(1);
            }
            return true;
        }

        [UnmanagedCallersOnly]
        internal static void OnGodotShuttingDown()
        {
            try
            {
                OnGodotShuttingDownImpl();
            }
            catch (Exception e)
            {
                ExceptionUtils.LogException(e);
            }
            finally
            {
                Volatile.Write(ref _registrationClosed, 1);
                CloseDisposalGateAndWait(250);
            }
        }

        private static int GetDrainBudgetMs()
        {
            string? envBudget = System.Environment.GetEnvironmentVariable("FLINTWAKE_DRAIN_BUDGET_MS");
            if (!string.IsNullOrEmpty(envBudget) && int.TryParse(envBudget, NumberStyles.Integer, CultureInfo.InvariantCulture, out int parsed))
            {
                return Math.Clamp(parsed, 100, 10000);
            }
            return DefaultDrainBudgetMs;
        }

        private static int CountPendingFinalizers()
        {
            int dead = 0;
            foreach (WeakReference<GodotObject> item in GodotObjectInstances.Keys)
            {
                if (!item.TryGetTarget(out _))
                    dead++;
            }
            foreach (WeakReference<IDisposable> item in OtherInstances.Keys)
            {
                if (!item.TryGetTarget(out _))
                    dead++;
            }
            return dead;
        }

        private static void DrainFinalizersBounded(int maxPasses, Stopwatch sw, int budgetMs, ref bool timedOut)
        {
            if (timedOut)
                return;

            for (int pass = 0; pass < maxPasses; pass++)
            {
                int remainingMs = budgetMs - (int)sw.ElapsedMilliseconds;
                if (remainingMs <= 0)
                {
                    timedOut = true;
                    return;
                }

                int beforeCount = GodotObjectInstances.Count + OtherInstances.Count;

                GC.Collect(GC.MaxGeneration, GCCollectionMode.Forced, blocking: true, compacting: false);

                remainingMs = budgetMs - (int)sw.ElapsedMilliseconds;
                if (remainingMs <= 0)
                {
                    timedOut = true;
                    return;
                }

                Task waitTask = Task.Run(GC.WaitForPendingFinalizers);
                if (!waitTask.Wait(remainingMs))
                {
                    timedOut = true;
                    return;
                }

                int afterCount = GodotObjectInstances.Count + OtherInstances.Count;
                if (afterCount >= beforeCount && CountPendingFinalizers() == 0)
                {
                    return;
                }
            }
        }

        private sealed class StrictAuditSnapshot
        {
            public int PendingGodotObjects;
            public int AliveRefCounted;
            public readonly Dictionary<string, int> LeakedByType = new(StringComparer.Ordinal);
        }

        private static StrictAuditSnapshot CaptureStrictAudit()
        {
            var snap = new StrictAuditSnapshot();
            // The editor keeps wrappers of its own until the end, and nothing tells them apart from the project's.
            bool countRefCounted = !Engine.IsEditorHint();
            foreach (WeakReference<GodotObject> item in GodotObjectInstances.Keys)
            {
                if (!item.TryGetTarget(out GodotObject? obj))
                {
                    snap.PendingGodotObjects++;
                    continue;
                }

                if (countRefCounted && obj is RefCounted)
                {
                    snap.AliveRefCounted++;
                    string name = obj.GetType().Name;
                    snap.LeakedByType[name] = snap.LeakedByType.TryGetValue(name, out int c) ? c + 1 : 1;
                }
            }
            return snap;
        }

        private static void EmitStrictAuditIfNeeded(StrictAuditSnapshot snap, bool timedOut, int budgetMs)
        {
            // After Phase 1 drain, any remaining alive Array/Dictionary/NodePath is genuinely
            // still rooted by user code at shutdown (excluding engine-internal static StringNames
            // and short-lived implicit Variant.Disposer temporaries already drained in Phase 1).
            int rootedCollections = 0;
            int remainingPendingOther = 0;
            foreach (WeakReference<IDisposable> item in OtherInstances.Keys)
            {
                if (!item.TryGetTarget(out IDisposable? disp))
                {
                    remainingPendingOther++;
                    continue;
                }

                if (disp is Collections.Array or Collections.Dictionary or NodePath)
                {
                    rootedCollections++;
                    string name = disp.GetType().Name;
                    snap.LeakedByType[name] = snap.LeakedByType.TryGetValue(name, out int c) ? c + 1 : 1;
                }
            }

            if (snap.PendingGodotObjects == 0 && snap.AliveRefCounted == 0 && rootedCollections == 0 && remainingPendingOther == 0 && !timedOut)
                return;

            var sb = new StringBuilder();
            sb.Append("FLINTWAKE_LIFETIME_STRICT undisposed wrappers at shutdown: ");
            sb.Append(CultureInfo.InvariantCulture, $"pending_objects={snap.PendingGodotObjects}, alive_refcounted={snap.AliveRefCounted}, rooted_collections={rootedCollections}");
            if (remainingPendingOther > 0)
            {
                sb.Append(CultureInfo.InvariantCulture, $", remaining_pending_other={remainingPendingOther}");
            }
            if (timedOut)
            {
                sb.Append(CultureInfo.InvariantCulture, $", drain_timed_out_ms={budgetMs}");
            }
            if (snap.LeakedByType.Count > 0)
            {
                sb.Append(", types=");
                var sorted = new List<KeyValuePair<string, int>>(snap.LeakedByType);
                sorted.Sort((a, b) => b.Value != a.Value ? b.Value.CompareTo(a.Value) : string.CompareOrdinal(a.Key, b.Key));
                int limit = Math.Min(sorted.Count, 12);
                for (int i = 0; i < limit; i++)
                {
                    if (i > 0)
                        sb.Append(',');
                    sb.Append(sorted[i].Key).Append(':').Append(sorted[i].Value.ToString(CultureInfo.InvariantCulture));
                }
            }

            GD.PushWarning(sb.ToString());
        }

        private static int DisposeAliveGodotObjects()
        {
            int count = 0;
            foreach (WeakReference<GodotObject> item in GodotObjectInstances.Keys)
            {
                if (item.TryGetTarget(out GodotObject? self))
                {
                    count++;
                    try
                    {
                        self.Dispose();
                    }
                    catch (Exception e)
                    {
                        ExceptionUtils.LogException(e);
                    }
                }
            }
            return count;
        }

        private static int DisposeAliveOtherInstances()
        {
            int count = 0;
            foreach (WeakReference<IDisposable> item in OtherInstances.Keys)
            {
                if (item.TryGetTarget(out IDisposable? self))
                {
                    count++;
                    try
                    {
                        self.Dispose();
                    }
                    catch (Exception e)
                    {
                        ExceptionUtils.LogException(e);
                    }
                }
            }
            return count;
        }

        private static void OnGodotShuttingDownImpl()
        {
            if (Interlocked.Exchange(ref _shutdownStarted, 1) != 0)
                return;

            bool isStdoutVerbose;
            bool strictLifetime = string.Equals(
                System.Environment.GetEnvironmentVariable("FLINTWAKE_LIFETIME_STRICT"),
                "1",
                StringComparison.Ordinal);

            try
            {
                isStdoutVerbose = OS.IsStdOutVerbose();
            }
            catch (ObjectDisposedException)
            {
                // OS singleton already disposed. Maybe OnUnloading was called twice.
                isStdoutVerbose = false;
            }

            if (isStdoutVerbose)
                GD.Print("Unloading: Draining finalizers and disposing tracked instances...");

            int budgetMs = GetDrainBudgetMs();
            var sw = Stopwatch.StartNew();
            bool timedOut = false;

            // Phase 1: Drain already-unreachable wrappers while native servers (RenderingServer,
            // ObjectDB, StringName) are still alive so late .NET finalizers never run after teardown.
            DrainFinalizersBounded(maxPasses: 4, sw, budgetMs, ref timedOut);

            // Count only now: anything that nobody holds on to has just been collected, so what's left is still referenced.
            if (strictLifetime)
            {
                EmitStrictAuditIfNeeded(CaptureStrictAudit(), timedOut, budgetMs);
            }

            // Phase 2: Close registration before the terminal disposal sweep so worker threads
            // cannot register strongly-rooted collections after the snapshot.
            Volatile.Write(ref _registrationClosed, 1);
            Thread.MemoryBarrier();

            // Dispose Godot Objects first, and only then dispose other disposables
            // like StringName, NodePath, Godot.Collections.Array/Dictionary, etc.
            // The Godot Object Dispose() method may need any of the later instances.
            int disposedObjects = DisposeAliveGodotObjects();

            // Disposing GodotObjects may drop the last managed references to other wrappers.
            if (disposedObjects > 0 || CountPendingFinalizers() > 0)
            {
                DrainFinalizersBounded(maxPasses: 2, sw, budgetMs, ref timedOut);
                DisposeAliveGodotObjects();
            }

            int disposedOther = DisposeAliveOtherInstances();

            // Phase 3: Final bounded drain only if Phase 2 actually disposed instances or pending remain.
            if (disposedOther > 0 || CountPendingFinalizers() > 0)
            {
                DrainFinalizersBounded(maxPasses: 2, sw, budgetMs, ref timedOut);
            }

            if (strictLifetime && timedOut)
            {
                GD.PushWarning($"FLINTWAKE_LIFETIME_STRICT shutdown finalizer drain reached budget ({budgetMs}ms); remaining_objects={GodotObjectInstances.Count}, remaining_other={OtherInstances.Count}, managed_late_skips={ManagedLateSkips}");
            }

            // Close managed disposal admission and wait for all active in-flight disposals
            // (including GCHandle lookups in GodotObject.Dispose) to finish before C++ teardown.
            int gateWaitMs = Math.Max(250, budgetMs - (int)sw.ElapsedMilliseconds);
            bool gateDrained = CloseDisposalGateAndWait(gateWaitMs);
            if (!gateDrained && strictLifetime)
            {
                GD.PushWarning($"FLINTWAKE_LIFETIME_STRICT in-flight managed disposals did not finish within {gateWaitMs}ms");
            }

            if (isStdoutVerbose)
                GD.Print("Unloading: Finished disposing tracked instances.");
        }

        private static ConcurrentDictionary<WeakReference<GodotObject>, byte> GodotObjectInstances { get; } =
            new();

        private static ConcurrentDictionary<WeakReference<IDisposable>, byte> OtherInstances { get; } =
            new();

        public static WeakReference<GodotObject> RegisterGodotObject(GodotObject godotObject)
        {
            var weakReferenceToSelf = new WeakReference<GodotObject>(godotObject);
            if (Volatile.Read(ref _registrationClosed) == 0)
            {
                GodotObjectInstances.TryAdd(weakReferenceToSelf, 0);
            }
            return weakReferenceToSelf;
        }

        public static WeakReference<IDisposable> RegisterDisposable(IDisposable disposable)
        {
            var weakReferenceToSelf = new WeakReference<IDisposable>(disposable);
            if (Volatile.Read(ref _registrationClosed) == 0)
            {
                OtherInstances.TryAdd(weakReferenceToSelf, 0);
            }
            return weakReferenceToSelf;
        }

        public static void UnregisterGodotObject(GodotObject godotObject, WeakReference<GodotObject> weakReferenceToSelf)
        {
            if (!GodotObjectInstances.TryRemove(weakReferenceToSelf, out _))
                throw new ArgumentException("Godot Object not registered.", nameof(weakReferenceToSelf));
        }

        public static void UnregisterDisposable(WeakReference<IDisposable> weakReference)
        {
            if (!OtherInstances.TryRemove(weakReference, out _))
                throw new ArgumentException("Disposable not registered.", nameof(weakReference));
        }

        internal static bool TryUnregisterGodotObject(WeakReference<GodotObject> weakReferenceToSelf)
        {
            return GodotObjectInstances.TryRemove(weakReferenceToSelf, out _);
        }

        internal static bool TryUnregisterDisposable(WeakReference<IDisposable> weakReference)
        {
            return OtherInstances.TryRemove(weakReference, out _);
        }
    }
}
