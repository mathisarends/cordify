from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass

from .di import binding_plan
from .effects import resolve
from .keys import ServiceKey
from .scope import Scope
from .spec import PluginSpec


@dataclass(frozen=True)
class Service[T]:
    """Publish a caller-owned value. Removing the binding leaves the value open."""

    key: ServiceKey[T]
    value: T

    def plugin_spec(self) -> PluginSpec:
        return PluginSpec(self.key.__name__, self._publish, provides=(self.key,))

    async def _publish(self, scope: Scope) -> AsyncGenerator[None, None]:
        scope.provide(self.key, self.value)
        yield


@dataclass(frozen=True)
class Provider[T]:
    """Construct a value per activation using a class or a sync or async factory.

    Required Inject parameters govern activation. Optional injections are observed
    and rebuild the value when their binding changes. Use Plugin.setup for resources
    requiring an explicit close or an async context manager.
    """

    key: ServiceKey[T]
    factory: Callable[..., T | Awaitable[T]]

    def plugin_spec(self) -> PluginSpec:
        plan = binding_plan(self.factory)
        try:
            plan.public_signature.bind()
        except TypeError as exc:
            raise TypeError(
                f"Provider for {self.key.__name__} requires Inject parameters: {exc}"
            ) from exc
        required = tuple(dep.key for dep in plan.dependencies.values() if not dep.optional)
        observed = tuple(dep.key for dep in plan.dependencies.values() if dep.optional)

        async def publish(scope: Scope) -> AsyncGenerator[None, None]:
            bound = plan.bind(scope)
            value = await resolve(self.factory(*bound.args, **bound.kwargs))
            scope.provide(self.key, value)
            yield

        return PluginSpec(
            self.key.__name__, publish, needs=required, observes=observed, provides=(self.key,)
        )
