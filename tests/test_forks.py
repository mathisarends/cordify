import asyncio

import pytest

from cordify import Emit, Inject, Plugin, PluginStatus, Scope, hook, needs


class Ping(Emit):
    pass


async def test_forks_isolate_mounts_but_follow_inherited_provider_changes():
    class Reader(Plugin, provides=True):
        value = needs(str)

    async with Scope() as root, root.fork() as first, root.fork() as second:
        handle = await first.plugin(Reader())
        assert handle.status == PluginStatus.WAITING
        assert first.plugin_diagnostics()[0].missing == (str,)
        assert not root.plugin_diagnostics() and not second.plugin_diagnostics()
        root.provide(str, "parent")
        await first.settle()
        original = first[Reader]
        assert original.value == "parent"
        assert Reader not in root and Reader not in second
        remove = first.provide(str, "child")
        await first.settle()
        assert first[Reader].value == "child" and not original.is_active
        assert second[str] == "parent"
        await remove()
        await first.settle()
        assert first[Reader].value == "parent"
        assert first.inspect_plugins().mounts[0].needs[0].binding.inherited


async def test_concurrent_forks_bind_parameters_per_dispatch_and_fields_per_activation():
    seen = []

    class Observer(Plugin):
        owner = needs(str)

        @hook(Ping)
        async def watch(self, event: Ping, identity: Inject[str]) -> None:
            await asyncio.sleep(0)
            seen.append((self.owner, identity))

    async with Scope() as root:
        root.provide(str, "app")
        await root.plugin(Observer())

        async def invoke(name):
            async with root.fork() as call:
                call.provide(str, name)
                await call.dispatch(Ping())

        await asyncio.gather(invoke("alice"), invoke("bob"))
        assert sorted(seen) == [("app", "alice"), ("app", "bob")]


async def test_failed_fork_does_not_poison_parent_or_siblings():
    class Broken(Plugin, needs=(int,)):
        async def setup(self):
            raise ValueError("unavailable")

    async with Scope() as root, root.fork() as first, root.fork() as second:
        await first.plugin(Broken())
        root.provide(int, 7)
        with pytest.raises(ExceptionGroup) as failure:
            await first.settle()
        assert failure.value.subgroup(ValueError)
        await root.settle()
        await second.settle()
        assert root[int] == second[int] == 7
