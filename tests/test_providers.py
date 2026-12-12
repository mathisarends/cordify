from typing import Annotated

import pytest

from cordify import (
    Inject,
    InjectMarker,
    Key,
    Plugin,
    PluginStatus,
    Provider,
    Scope,
    Service,
    as_plugin_spec,
    binding_plan,
    needs,
)


class Store:
    def __init__(self, path: Inject[str], *, size: int = 5):
        self.path = path
        self.size = size


async def test_constructor_injection_is_planned_offline_and_scoped_per_activation():
    class Reader(Plugin, provides=True):
        store = needs(Store)

    provider = Provider(Store, Store)
    spec = as_plugin_spec(provider)
    assert spec.needs == (str,) and spec.provides == (Store,)
    assert binding_plan(Store).public_signature.return_annotation is Store
    async with Scope() as root:
        await root.plugin(Service(str, "shared"))
        async with root.fork() as first, root.fork() as second:
            await first.install([Reader(), provider], strict=True)
            await second.install([Reader(), provider], strict=True)
            assert first[Reader].store is first[Store]
            assert second[Store] is not first[Store]
            assert first[Store].size == 5 and second[Store].path == "shared"
            restore = first.provide(str, "override")
            await first.settle()
            assert first[Reader].store.path == "override"
            assert second[Reader].store.path == "shared"
            await restore()
            await first.settle()
            assert first[Reader].store.path == "shared"


async def test_async_factory_reacts_to_optional_and_required_dependencies():
    ready = []

    async def create(path: Inject[str], size: Inject[int | None]) -> Store:
        ready.append((path, size))
        return Store(path, size=1 if size is None else size)

    async with Scope() as root:
        handle = await root.plugin(Provider(Store, create))
        assert handle.spec.observes == (int,)
        assert handle.status == PluginStatus.WAITING and not ready
        path = await root.plugin(Service(str, "a"))
        await root.settle()
        assert root[Store].size == 1
        limit = await root.plugin(Service(int, 8))
        await root.settle()
        assert root[Store].size == 8
        await limit.aclose()
        await root.settle()
        await path.aclose()
        await root.settle()
        assert handle.status == PluginStatus.WAITING
        assert Store not in root and ready == [("a", None), ("a", 8), ("a", None)]


async def test_named_service_values_retain_identity_and_are_never_called():
    key = Key[str]("directory")

    def factory(path: Annotated[str, InjectMarker(key)]) -> Store:
        return Store(path)

    async with Scope() as scope:
        await scope.install([Provider(Store, factory), Service(key, "db"), Service(type, Store)])
        assert scope[type] is Store
        assert scope[Store].path == "db"


async def test_invalid_factory_and_cycles_are_rejected_before_startup():
    work = []

    def unresolved(path: str) -> Store:
        return Store(path)

    def store(path: Inject[str]) -> Store:
        work.append(path)
        return Store(path)

    def label(value: Inject[Store]) -> str:
        return value.path

    async with Scope() as scope:
        with pytest.raises(TypeError, match=r"Store.*Inject.*path"):
            await scope.plugin(Provider(Store, unresolved))
        with pytest.raises(RuntimeError, match="cyclic"):
            await scope.install([Provider(str, label), Provider(Store, store)], strict=True)
        assert not scope.inspect_plugins().mounts and not work


async def test_failed_provider_rolls_back_batch_in_reverse_order():
    removed = []

    class First(Plugin):
        async def setup(self, scope):
            scope.effect(lambda: removed.append("first"))

    def broken(value: Inject[int]) -> Store:
        raise ValueError("failed")

    async with Scope() as scope:
        with pytest.raises(ValueError, match="failed"):
            await scope.install([First(), Service(int, 1), Provider(Store, broken)])
        assert int not in scope and Store not in scope
        assert scope.inspect_plugins().mounts == ()
    assert removed == ["first"]


def test_variadic_parameters_cannot_be_injected():
    def invalid(*args: Inject[int]):
        pass

    with pytest.raises(TypeError, match="variadic"):
        binding_plan(invalid)
