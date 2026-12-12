from itertools import permutations

import pytest

from cordify import Bundle, Emit, Plugin, Scope, Waterfall, hook


class Trace(Waterfall[str]):
    pass


class Ping(Emit):
    pass


@pytest.mark.parametrize("registration_order", list(permutations((-100, 0, 100))))
async def test_waterfall_priority_defines_nesting_independently_of_registration_order(
    registration_order,
):
    seen = []

    def listener(priority):

        async def around(event, next_):
            seen.append((priority, "before"))
            result = await next_()
            seen.append((priority, "after"))
            return result

        return around

    async with Scope() as scope:
        for priority in registration_order:
            scope.on(Trace, listener(priority), priority=priority)
        assert await scope.dispatch(Trace(), default=lambda: "core") == "core"
    assert seen == [
        (-100, "before"),
        (0, "before"),
        (100, "before"),
        (100, "after"),
        (0, "after"),
        (-100, "after"),
    ]


async def test_priorities_apply_across_inherited_scopes_and_base_event_types_with_stable_ties():
    seen = []
    async with Scope() as parent:
        child = parent.extend()
        parent.on(Ping, lambda ev: seen.append("parent-low"), priority=20)
        parent.on(Emit, lambda ev: seen.append("parent-first"))
        parent.on(Ping, lambda ev: seen.append("parent-second"))
        child.on(Ping, lambda ev: seen.append("child-high"), priority=-20)
        child.on(Ping, lambda ev: seen.append("child-tie"))
        child.on(Ping, lambda ev: seen.append("child-prepend"), prepend=True)
        await child.dispatch(Ping())
    assert seen == [
        "child-high",
        "parent-first",
        "parent-second",
        "child-prepend",
        "child-tie",
        "parent-low",
    ]


async def test_priority_survives_plugin_unload_and_reactivation():
    seen = []
    bundle = Bundle("early")
    bundle.on(Ping, lambda ev: seen.append("early"), priority=-50)
    async with Scope() as scope:
        scope.on(Ping, lambda ev: seen.append("normal"))
        handle = await scope.plugin(bundle)
        await scope.dispatch(Ping())
        await handle.aclose()
        await scope.dispatch(Ping())
        await scope.plugin(bundle)
        await scope.dispatch(Ping())
    assert seen == ["early", "normal", "normal", "early", "normal"]


async def test_priority_flows_through_all_declaration_and_imperative_hook_apis():
    seen = []

    class Feature(Plugin):
        @hook(Ping, priority=-50)
        def observe(self, event):
            seen.append("class")

    class Explicit(Plugin):
        async def setup(self, scope):
            scope.on(Ping, lambda ev: seen.append("setup"), priority=-20)

    async with Scope() as scope:
        await scope.install([Feature(), Explicit()])
        scope.on(Ping, lambda ev: seen.append("scope-decorator"), priority=20)
        dispose = scope.on(Ping, lambda ev: seen.append("scope-imperative"), priority=30)
        await scope.dispatch(Ping())
        assert seen == [
            "class",
            "setup",
            "scope-decorator",
            "scope-imperative",
        ]
        seen.clear()
        await dispose()
        await scope.dispatch(Ping())
        assert "scope-imperative" not in seen


@pytest.mark.parametrize("priority", [True, 1.5, "early"])
async def test_priorities_require_integers(priority):
    async with Scope() as scope:
        with pytest.raises(TypeError, match="priority"):
            scope.on(Ping, lambda ev: None, priority=priority)
    with pytest.raises(TypeError, match="priority"):
        hook(Ping, priority=priority)
    with pytest.raises(TypeError, match="priority"):
        Bundle("invalid").add_hook(Ping, lambda ev: None, priority=priority)
