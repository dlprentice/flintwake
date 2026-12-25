using System;
using System.Runtime.InteropServices;
using Godot.Bridge;

// ReSharper disable InconsistentNaming

namespace Godot.NativeInterop
{
    internal static class InteropUtils
    {
        public static GodotObject UnmanagedGetManaged(IntPtr unmanaged)
        {
            // The native pointer may be null
            if (unmanaged == IntPtr.Zero)
                return null;

            // Another thread may dispose of the managed instance, or replace it, after we got its handle. .NET may even have given the
            // handle to something else. The right instance is the one that points back to the native object.

            // First try to get the tied managed instance from a CSharpInstance script instance

            IntPtr gcHandlePtr = NativeFuncs.godotsharp_internal_unmanaged_get_script_instance_managed(
                unmanaged, out godot_bool hasCsScriptInstance);

            while (gcHandlePtr != IntPtr.Zero)
            {
                object target = GCHandle.FromIntPtr(gcHandlePtr).Target;
                if (target is GodotObject instance && instance.NativePtr == unmanaged)
                    return instance;

                IntPtr currentGCHandlePtr = NativeFuncs.godotsharp_internal_unmanaged_get_script_instance_managed(
                    unmanaged, out hasCsScriptInstance);

                if (currentGCHandlePtr == gcHandlePtr)
                {
                    // Look again, because a new instance may have got the same handle. A node that is being disposed is still the right one.
                    instance = GCHandle.FromIntPtr(gcHandlePtr).Target as GodotObject;
                    return instance != null && (instance.NativePtr == unmanaged
                        || (!instance.IsRefCounted && instance.NativePtr == IntPtr.Zero)) ? instance : null;
                }

                gcHandlePtr = currentGCHandlePtr;
            }

            // Otherwise, if the object has a CSharpInstance script instance, return null

            if (hasCsScriptInstance.ToBool())
                return null;

            // If it doesn't have a CSharpInstance script instance, try with native instance bindings.
            // This creates a managed instance if there is none.

            while ((gcHandlePtr = NativeFuncs.godotsharp_internal_unmanaged_get_instance_binding_managed(unmanaged)) != IntPtr.Zero)
            {
                object target = GCHandle.FromIntPtr(gcHandlePtr).Target;
                if (target is GodotObject instance && instance.NativePtr == unmanaged)
                    return instance;

                // The managed instance was collected or disposed. Only the one of a RefCounted can be replaced.

                if (!NativeFuncs.godotsharp_internal_unmanaged_instance_binding_let_go_of_managed(unmanaged, gcHandlePtr).ToBool())
                    return target as GodotObject;
            }

            return null;
        }

        public static void TieManagedToUnmanaged(GodotObject managed, IntPtr unmanaged,
            StringName nativeName, bool refCounted, Type type, Type nativeType)
        {
            IntPtr gcHandlePtr = refCounted ?
                managed.AllocOwnGCHandle() :
                GCHandle.ToIntPtr(CustomGCHandle.AllocStrong(managed, type));

            if (type == nativeType)
            {
                var nativeNameSelf = (godot_string_name)nativeName.NativeValue;
                NativeFuncs.godotsharp_internal_tie_native_managed_to_unmanaged(
                    gcHandlePtr, unmanaged, nativeNameSelf, refCounted.ToGodotBool());
            }
            else
            {
                unsafe
                {
                    // We don't dispose `script` ourselves here.
                    // `tie_user_managed_to_unmanaged` does it for us to avoid another P/Invoke call.
                    godot_ref script;
                    ScriptManagerBridge.GetOrLoadOrCreateScriptForType(type, &script);

                    // IMPORTANT: This must be called after GetOrCreateScriptBridgeForType
                    NativeFuncs.godotsharp_internal_tie_user_managed_to_unmanaged(
                        gcHandlePtr, unmanaged, &script, refCounted.ToGodotBool());
                }
            }
        }

        public static void TieManagedToUnmanagedWithPreSetup(GodotObject managed, IntPtr unmanaged,
            bool refCounted, Type type, Type nativeType)
        {
            if (type == nativeType)
                return;

            IntPtr gcHandlePtr = refCounted ?
                managed.AllocOwnGCHandle() :
                GCHandle.ToIntPtr(CustomGCHandle.AllocStrong(managed));
            NativeFuncs.godotsharp_internal_tie_managed_to_unmanaged_with_pre_setup(gcHandlePtr, unmanaged);
        }

        public static GodotObject EngineGetSingleton(string name)
        {
            using godot_string src = Marshaling.ConvertStringToNative(name);
            return UnmanagedGetManaged(NativeFuncs.godotsharp_engine_get_singleton(src));
        }
    }
}
