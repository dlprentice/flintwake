def can_build(env, platform):
    if platform in ("web", "android", "ios", "visionos"):
        return False
    return bool(env.debug_features or env.get("agent_bridge_release", False) or env.get("release_profile", False))


def get_opts(platform):
    from SCons.Variables import BoolVariable

    return [
        BoolVariable(
            "agent_bridge_release",
            "Include Flintwake modules/agent_bridge in release template builds (e.g. template_release_profile)",
            False,
        ),
    ]


def configure(env):
    pass
