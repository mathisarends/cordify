"""Consumer types checked by both ty and Pyright."""

from typing import assert_type

from cordify import (
    Emit,
    Inject,
    Key,
    Plugin,
    PluginHandle,
    PluginRecipe,
    PluginScope,
    PluginState,
    Provider,
    Scope,
    Service,
    hook,
    needs,
    observes,
)


class Pool:
    pass


class Fetch(Emit):
    pass


class Reader(Plugin, provides=True):
    pool = needs(Pool)
    label = observes(str)
    seen = PluginState[list[int]](list)

    async def setup(self, scope: PluginScope) -> None:
        assert_type(self.pool, Pool)
        assert_type(self.label, str | None)
        assert_type(self.seen, list[int])
        assert_type(scope[Pool], Pool)

    @hook(Fetch)
    def read(self, event: Fetch, number: Inject[int]) -> None:
        assert_type(number, int)
        self.seen.append(number)


async def create_pool() -> Pool:
    return Pool()


async def consume(scope: Scope) -> None:
    key = Key[str]("label")
    service: Service[str] = Service(key, "demo")
    provider: Provider[Pool] = Provider(Pool, create_pool)
    recipe: PluginRecipe = Reader()
    assert_type(scope.get(key), str | None)
    assert_type(scope[Reader], Reader)
    handles = await scope.install([recipe, service, provider])
    assert_type(handles, tuple[PluginHandle, ...])
    assert_type(await scope.dispatch(Fetch()), None)
