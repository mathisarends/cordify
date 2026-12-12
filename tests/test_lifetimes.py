import asyncio
from contextlib import asynccontextmanager

import pytest

from cordify import Plugin, PluginScope, PluginStatus, Scope, ScopeClosed, Service


async def test_registration_installation_rejects_closed_owners_and_tracks_early_disposal():
    async with Scope() as scope:
        states = []
        cleanups = []

        def install(state):
            states.append(state)
            return lambda: cleanups.append("removed")

        remove = scope.register(install)
        assert states[0].active
        await remove()
        assert not states[0].active
        await remove()
    assert cleanups == ["removed"]
    with pytest.raises(ScopeClosed):
        scope.register(install)
    assert len(states) == 1


async def test_entered_context_managers_exit_when_their_scope_closes():
    events = []

    @asynccontextmanager
    async def resource():
        events.append("enter")
        try:
            yield "value"
        finally:
            events.append("exit")

    async with Scope() as scope:
        assert await scope.enter(resource()) == "value"
        assert events == ["enter"]
    assert events == ["enter", "exit"]
    with pytest.raises(ScopeClosed):
        await scope.enter(resource())


_DEADLINE_SECONDS = 3


async def test_batch_rollback_releases_every_mount_even_when_a_teardown_fails():
    disposed = []

    class First(Plugin):
        async def teardown(self):
            disposed.append("first")

    class Second(Plugin):
        async def teardown(self):
            disposed.append("second")
            raise RuntimeError("close failed")

    class Last(Plugin):
        async def setup(self):
            raise ValueError("setup failed")

    async with Scope() as root:
        await root.plugin(Service(str, "keep"))
        with pytest.raises(RuntimeError, match="close failed"):
            await root.install([First(), Second(), Last()])
        assert disposed == ["second", "first"]
        assert root[str] == "keep"
        assert not root.active_plugins(Plugin)


async def test_owner_closing_during_acquisition_releases_the_late_resource():
    entering, resume = asyncio.Event(), asyncio.Event()
    closed = []

    @asynccontextmanager
    async def resource():
        entering.set()
        await resume.wait()
        try:
            yield
        finally:
            closed.append("resource")

    async with asyncio.timeout(_DEADLINE_SECONDS):
        owner = Scope()
        opening = asyncio.create_task(owner.enter(resource()))
        await entering.wait()
        await owner.aclose()
        resume.set()
        with pytest.raises(ScopeClosed):
            await opening
        assert closed == ["resource"]


async def test_publications_are_hidden_during_setup_and_while_stopping():
    starting = asyncio.Event()
    release = asyncio.Event()
    stopping = asyncio.Event()
    finish = asyncio.Event()
    states = []

    class Endpoint(Plugin, provides=True):
        async def setup(self, scope: PluginScope):
            def register(state):
                states.append(state)
                return lambda: None

            scope.register(register)
            starting.set()
            await release.wait()

        async def teardown(self):
            stopping.set()
            await finish.wait()

    async with asyncio.timeout(_DEADLINE_SECONDS), Scope() as root:
        pending = asyncio.create_task(root.plugin(Endpoint()))
        await starting.wait()
        assert Endpoint not in root and not states[0].active
        release.set()
        handle = await pending
        assert root[Endpoint] is handle.instance and states[0].active
        assert states[0].mount_id == handle.mount_id
        closing = asyncio.create_task(handle.aclose())
        await stopping.wait()
        try:
            assert Endpoint not in root and not states[0].active
            assert handle.status == PluginStatus.STOPPING
        finally:
            finish.set()
            await closing
