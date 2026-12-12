from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from cordify import (
    Inject,
    Plugin,
    PluginScope,
    PluginSpec,
    PluginStatus,
    Scope,
    as_plugin_spec,
    binding_plan,
    registration,
)


async def test_framework_can_plan_and_install_through_public_contracts():
    steps = []
    handlers = {}

    class Route:
        needs = (dict,)

        def registration_name(self, callback):
            return callback.__name__

        def mount(self, scope, callback):
            assert isinstance(scope, PluginScope)
            table = scope[dict]
            table[callback.__name__] = callback
            scope.effect(lambda: table.pop(callback.__name__))

    class Endpoint(Plugin):
        def plugin_spec(self):
            spec = super().plugin_spec()
            return replace(spec, needs=(*spec.needs, int))

        @asynccontextmanager
        async def lifecycle(self):
            steps.append("before")
            async with super().lifecycle():
                yield
            steps.append("after")

        async def setup(self, scope):
            assert scope is self.scope and isinstance(scope, PluginScope)
            assert scope[int] == 7
            steps.append("setup")
            scope.effect(lambda: steps.append("close"))

        async def teardown(self, scope):
            steps.append("teardown")

        @registration(Route())
        def hello(self, name: str, user: Inject[str]) -> str:
            return f"{name} ({user})"

    recipe = Endpoint()
    spec = as_plugin_spec(recipe)
    assert spec.needs == (dict, int)
    assert spec.registrations[0].name == "hello"
    ((route, method),) = recipe.registration_entries()
    assert isinstance(route, Route)
    plan = binding_plan(method)
    assert tuple(plan.public_signature.parameters) == ("name",)
    assert plan.public_signature.return_annotation is str
    with pytest.raises(TypeError):
        plan.public_signature.bind(name="guest", user="spoofed")
    assert not steps and not handlers

    async with Scope() as root:
        root.provide(dict, handlers)
        handle = await root.plugin(spec)
        assert handle.status == PluginStatus.WAITING
        root.provide(int, 7)
        await root.settle()
        async with root.fork() as call:
            call.provide(str, "alice")
            arguments = plan.bind(call, kwargs={"name": "guest"})
            assert handlers["hello"](**arguments.arguments) == "guest (alice)"
        await handle.aclose()
        assert not handlers
    assert steps == ["before", "setup", "teardown", "after", "close"]


async def test_structural_recipe_without_a_plugin_base_and_invalid_declarations():
    class External:
        def plugin_spec(self):
            async def mount(scope):
                scope.provide(int, 42)
                yield

            return PluginSpec("external", mount, provides=(int,))

    class Invalid:
        def plugin_spec(self):
            return None

    async with Scope() as scope:
        with pytest.raises(TypeError, match="PluginSpec"):
            await scope.plugin(Invalid())
        with pytest.raises(TypeError, match="recipe"):
            await scope.plugin(External)
        handle = await scope.plugin(External())
        assert scope[int] == 42
        await handle.aclose()
        assert int not in scope


async def test_recipe_retains_single_pass_constructor_arguments():
    recipe = Plugin(needs=iter([str]))
    async with Scope() as scope:
        scope.provide(str, "ready")
        handle = await scope.plugin(recipe)
        assert handle.instance.needs == (str,)
