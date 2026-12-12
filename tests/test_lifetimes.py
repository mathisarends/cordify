from contextlib import asynccontextmanager

import pytest

from cordify import Scope, ScopeClosed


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
