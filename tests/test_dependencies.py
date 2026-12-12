import asyncio
from typing import Protocol

import pytest

from cordify import (
    Emit,
    Inject,
    Key,
    Plugin,
    PluginScope,
    PluginState,
    PluginStatus,
    Scope,
    as_plugin_spec,
    hook,
    needs,
    observes,
)


class Backend(Protocol):
    def read(self) -> str: ...


class FakeBackend:
    def __init__(self, text: str) -> None:
        self.text = text

    def read(self) -> str:
        return self.text


async def test_fields_wait_without_needs_and_preserve_binding_during_every_cleanup():
    instances, cleaned = [], []

    class Feature(Plugin):
        backend = needs(Backend)
        state = PluginState(list[str])

        async def setup(self, scope: PluginScope) -> None:
            instances.append(self)
            self.state.append(self.backend.read())
            scope.effect(lambda: cleaned.append((self.backend.read(), tuple(self.state))))

        async def teardown(self) -> None:
            self.state.append("teardown")

    recipe = Feature()
    with pytest.raises(RuntimeError, match="recipe"):
        _ = recipe.backend
    async with Scope() as scope:
        handle = await scope.plugin(recipe)
        assert handle.status is PluginStatus.WAITING
        assert handle.missing_services == (Backend,)
        assert scope.plugin_diagnostics()[0].missing == (Backend,)
        scope.provide(Backend, FakeBackend("one"))
        await scope.settle()
        first = handle.instance
        assert first is instances[0] and first is not recipe
        restore = scope.provide(Backend, FakeBackend("two"))
        await scope.settle()
        assert instances[1] is not first
        assert instances[1].state == ["two"]
        assert cleaned == [("one", ("one", "teardown"))]
        with pytest.raises(RuntimeError, match="disposed activation"):
            _ = instances[0].backend
        await restore()
        await scope.settle()
        assert instances[2].backend.read() == "one"
        assert instances[2].state == ["one"]
    assert cleaned[-1] == ("one", ("one", "teardown"))
    assert handle.instance is None


async def test_optional_field_restarts_on_appearance_replacement_and_disappearance():
    starts, cleaned = [], []

    class Feature(Plugin):
        backend = observes(str)
        values = PluginState(list[str])

        async def setup(self, scope: PluginScope) -> None:
            starts.append(self)
            scope.effect(lambda: cleaned.append(self.backend))

    recipe = Feature()
    spec = as_plugin_spec(recipe)
    assert spec.needs == () and spec.observes == (str,)
    async with Scope() as scope:
        handle = await scope.plugin(recipe)
        assert handle.status is PluginStatus.ACTIVE and starts[0].backend is None
        assert scope.plugin_diagnostics() == ()
        remove = scope.provide(str, "first")
        await scope.settle()
        assert starts[1].backend == "first" and starts[1].values == []
        override = scope.provide(str, "second")
        await scope.settle()
        assert starts[2].backend == "second"
        await override()
        await scope.settle()
        assert starts[3].backend == "first"
        await remove()
        await scope.settle()
        assert starts[4].backend is None
    assert cleaned == [None, "first", "second", "first", None]
    assert len({id(instance) for instance in starts}) == 5


async def test_observed_service_mutation_keeps_the_activation_and_state():
    class Feature(Plugin):
        backend = observes(Backend)
        values = PluginState(list[str])

    backend = FakeBackend("first")
    async with Scope() as scope:
        scope.provide(Backend, backend)
        handle = await scope.plugin(Feature())
        active = handle.instance
        assert isinstance(active, Feature)
        active.values.append("retained")
        backend.text = "second"
        await scope.settle()
        assert handle.instance is active
        assert active.backend is backend and active.backend.read() == "second"
        assert active.values == ["retained"]


async def test_named_fields_inheritance_overrides_and_normalized_requirements():
    key = Key[str]("workspace.backend")

    class Parent(Plugin, needs=(key, key)):
        backend = needs(str)
        optional = observes(key)

    class Child(Parent):
        backend = needs(key)
        annotation_only: int

    recipe = Child(needs=(key, int, key))
    spec = as_plugin_spec(recipe)
    assert spec.needs == (key, int) and spec.observes == ()
    async with Scope() as root:
        root.provide(key, "parent")
        root.provide(int, 1)
        child = root.extend()
        child.provide(key, "child")
        first = await root.plugin(recipe)
        second = await child.plugin(recipe)
        assert isinstance(first.instance, Child) and isinstance(second.instance, Child)
        assert first.instance.backend == "parent"
        assert second.instance.backend == second.instance.optional == "child"
        with pytest.raises(AttributeError, match="read-only"):
            second.instance.backend = "changed"
        assert not hasattr(second.instance, "annotation_only")


async def test_constructor_values_are_fresh_and_explicit_clients_keep_identity():
    client = asyncio.Lock()

    class Feature(Plugin):
        def __init__(self, client: asyncio.Lock, *, label: str = "default") -> None:
            super().__init__()
            self.client = client
            self.label = label
            self.values: list[str] = []

    recipe = Feature(client, label="workspace")
    async with Scope() as one, Scope() as two:
        first = (await one.plugin(recipe)).instance
        second = (await two.plugin(recipe)).instance
        assert isinstance(first, Feature) and isinstance(second, Feature)
        first.values.append("one")
        assert second.values == recipe.values == []
        assert first.values is not second.values
        assert first.client is second.client is client
        assert first.label == second.label == "workspace"
        assert first.recipe is second.recipe is recipe


def test_class_inject_fields_are_rejected_with_migration_hint():
    with pytest.raises(TypeError, match=r"use needs\(key\) or observes\(key\)"):

        class Old(Plugin):
            backend: Inject[str]


async def test_event_observers_need_no_producer():
    class Notice(Emit):
        pass

    seen = []

    class Observer(Plugin):
        @hook(Notice)
        def observe(self, event: Notice) -> None:
            seen.append(event)

    async with Scope() as scope:
        handle = await scope.plugin(Observer())
        assert handle.status is PluginStatus.ACTIVE and handle.spec.needs == ()
        event = Notice()
        await scope.dispatch(event)
        assert seen == [event]
