from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator, Iterable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Self, cast, overload
from uuid import uuid4
from weakref import ref

from .declarations import Plugin
from .effects import Disposer, effect
from .events import Event, EventBus
from .hooks import HookFactory, ListenerFactory
from .inspection import ScopeSnapshot, inspect_scope
from .keys import Key as Key
from .keys import MissingService, ServiceKey
from .plugin import PluginHandle, PluginLike, PluginRuntime, PluginStatus, as_plugin_spec
from .spec import PluginDependencyIssue, PluginSpec, awaits_provider

_current: ContextVar[Scope | None] = ContextVar("cordify_scope", default=None)


class ScopeClosed(RuntimeError):
    pass


@dataclass(eq=False)
class _Binding:
    value: Any
    owner: Scope
    binding_id: str = field(default_factory=lambda: uuid4().hex)


@dataclass
class _Scope:
    parent: _Scope | None = None
    services: dict[ServiceKey[Any], list[_Binding]] = field(default_factory=dict)
    event_bus: EventBus = field(default_factory=EventBus)


class RegistrationState:
    """Visibility of an owned registration throughout plugin startup and disposal."""

    def __init__(self, owner: Scope) -> None:
        self._owner = owner
        self._disposed = False

    @property
    def mount_id(self) -> str | None:
        """The owning mount, or None for a registration made directly on a scope."""
        handle = self._owner._handle
        return handle.mount_id if handle is not None else None

    @property
    def active(self) -> bool:
        return not self._disposed and self._owner._registrations_active()

    @contextmanager
    def activate(self) -> Generator[None, None, None]:
        """Invoke an owned callback in its registration's ambient scope."""
        with self._owner.activate():
            yield


class PluginScope:
    """Resource and registration operations for one owner.

    Class-plugin lifecycle methods receive this view of their activation's Scope.
    It shares the owner's services, event bus and cleanup stack, while composition
    and closure remain with the framework. It is not a separate service container.
    """

    def __init__(self, owner: Scope) -> None:
        self._owner = owner

    def __getitem__[T](self, key: ServiceKey[T]) -> T:
        return self._owner[key]

    def __contains__(self, key: ServiceKey[Any]) -> bool:
        return key in self._owner

    @overload
    def get[T](self, key: ServiceKey[T]) -> T | None: ...

    @overload
    def get[T, D](self, key: ServiceKey[T], default: D) -> T | D: ...

    def get(self, key: ServiceKey[Any], default: Any = None) -> Any:
        """Return the visible service for ``key``, or ``default`` when none is provided."""
        return self._owner.get(key, default)

    @property
    def owner_name(self) -> str:
        """The activation name used in registration diagnostics."""
        return self._owner.owner_name

    async def enter[T](self, manager: AbstractAsyncContextManager[T]) -> T:
        """Acquire an async resource and close it with this owner, including rollback."""
        return await self._owner.enter(manager)

    def effect(self, cleanup: Callable[[], object]) -> Disposer:
        """Own a sync or async cleanup callback without calling it now.

        Cleanup runs at most once, in reverse acquisition order, even after failed
        setup. The returned async disposer can release it earlier.
        """
        return self._owner.effect(cleanup)

    def provide[T](self, key: ServiceKey[T], implementation: T) -> Disposer:
        """Publish a service for this activation; other plugins see it once active."""
        return self._owner.provide(key, implementation)

    def register(self, install: Callable[[RegistrationState], Callable[[], object]]) -> Disposer:
        """Install synchronously with owned visibility and idempotent cleanup."""
        return self._owner.register(install)

    @overload
    def on[H](
        self, event: HookFactory[H], fn: None = None, *, prepend: bool = False, priority: int = 0
    ) -> H: ...

    @overload
    def on[C](
        self,
        event: ListenerFactory[C],
        fn: C,
        *,
        prepend: bool = False,
        priority: int = 0,
    ) -> Disposer: ...

    def on(
        self,
        event: HookFactory[Any] | ListenerFactory[Any],
        fn: Any = None,
        *,
        prepend: bool = False,
        priority: int = 0,
    ) -> Any:
        """Register a typed hook owned by this activation, directly or as a decorator."""
        return self._owner.on(event, fn, prepend=prepend, priority=priority)

    async def dispatch[R](
        self, event: Event[R], *, default: Callable[[], R | Awaitable[R]] | None = None
    ) -> R:
        """Dispatch an event from this activation."""
        return await self._owner.dispatch(event, default=default)


class Scope:
    """A service/event scope with an AsyncExitStack for every owner.

    Plugins share their mount's service scope. ``extend()`` creates an isolated
    child which inherits parent services and listeners, with local overrides.
    Extended scopes share one plugin runtime. A fork reconciles its own plugins.
    """

    def __init__(self) -> None:
        self._scope = _Scope()
        self._runtime = PluginRuntime()
        self._stack = AsyncExitStack()
        self._closed = False
        self._handle: PluginHandle | None = None
        self._plugin_scope = PluginScope(self)

    @property
    def plugin_scope(self) -> PluginScope:
        """The stable plugin-facing view sharing this owner's lifetime and registrations."""
        return self._plugin_scope

    @classmethod
    def current(cls) -> Scope | None:
        """The owner of registrations in the current asynchronous call chain."""
        return _current.get()

    def _new_owner(self, scope: _Scope | None = None) -> Self:
        """Give the owner its own cleanup stack in this tree's runtime."""
        owner = type(self)()
        owner._scope = self._scope if scope is None else scope
        owner._runtime = self._runtime
        return owner

    @contextmanager
    def activate(self) -> Generator[Self, None, None]:
        token = _current.set(self)
        try:
            yield self
        finally:
            _current.reset(token)

    def _check_open(self) -> None:
        if self._closed:
            raise ScopeClosed("This scope has been disposed")

    def _registrations_active(self) -> bool:
        return not self._closed and (
            self._handle is None
            or self._handle.status == PluginStatus.ACTIVE
            or Scope.current() is self
        )

    def _binding[T](self, key: ServiceKey[T], *, exclude: PluginHandle | None = None) -> _Binding:
        scope: _Scope | None = self._scope
        while scope is not None:
            for binding in reversed(scope.services.get(key, ())):
                handle = binding.owner._handle
                if exclude is not None and handle is exclude:
                    continue
                current = Scope.current()
                if (
                    handle is None
                    or handle.status == PluginStatus.ACTIVE
                    or handle is self._handle
                    or (
                        current is not None
                        and current._closed
                        and handle.status == PluginStatus.STOPPING
                    )
                ):
                    return binding
            scope = scope.parent
        raise MissingService(key)

    def __getitem__[T](self, key: ServiceKey[T]) -> T:
        return cast(T, self._binding(key).value)

    def __contains__(self, key: ServiceKey[Any]) -> bool:
        try:
            self._binding(key)
        except MissingService:
            return False
        return True

    @overload
    def get[T](self, key: ServiceKey[T]) -> T | None: ...

    @overload
    def get[T, D](self, key: ServiceKey[T], default: D) -> T | D: ...

    def get(self, key: ServiceKey[Any], default: Any = None) -> Any:
        """Return the visible service for ``key``, or ``default`` when none is provided."""
        try:
            return self[key]
        except MissingService:
            return default

    def effect(self, cleanup: Callable[[], Any]) -> Disposer:
        self._check_open()
        dispose = effect(cleanup)
        self._stack.push_async_callback(dispose)
        return dispose

    async def enter[T](self, manager: AbstractAsyncContextManager[T]) -> T:
        """Enter an async context manager and exit it when this scope closes."""
        self._check_open()
        value = await manager.__aenter__()
        if self._closed:
            # The owner may have drained its stack while acquisition was suspended.
            await manager.__aexit__(None, None, None)
            raise ScopeClosed("Scope closed during resource acquisition")
        self._stack.push_async_exit(manager)
        return value

    def register(self, install: Callable[[RegistrationState], Callable[[], Any]]) -> Disposer:
        """Install synchronously while open, then own cleanup and visibility together.

        The installer must return cleanup; it must unwind its own changes if it raises.
        The returned disposer is idempotent, including when the context later closes.
        """
        self._check_open()
        registration = RegistrationState(self)
        cleanup = install(registration)
        dispose = effect(cleanup)

        async def remove() -> None:
            registration._disposed = True
            await dispose()

        return self.effect(remove)

    @property
    def owner_name(self) -> str:
        """A diagnostic name for registrations owned by this context."""
        return self._handle.name if self._handle is not None else f"Scope@{id(self):x}"

    def provide[T](self, key: ServiceKey[T], implementation: T) -> Disposer:
        self._check_open()
        bindings = self._scope.services.setdefault(key, [])
        binding = _Binding(implementation, self)
        bindings.append(binding)
        self._runtime.changed()

        def remove() -> None:
            bindings.remove(binding)
            if not bindings:
                del self._scope.services[key]
            self._runtime.changed()

        return self.effect(remove)

    def extend(self) -> Self:
        self._check_open()
        child = self._new_owner(
            _Scope(
                parent=self._scope,
                event_bus=EventBus(self._scope.event_bus),
            )
        )
        self.effect(child.aclose)
        return child

    def fork(self) -> Self:
        """Create a caller-owned child with inherited services and listeners.

        Its plugin activations, diagnostics and reconciliation failures are local.
        Close the fork before its parent; short-lived forks own their cleanup.
        """
        self._check_open()
        child = type(self)()
        child._scope = _Scope(parent=self._scope, event_bus=EventBus(self._scope.event_bus))
        detach = self._runtime.follow_changes(child._runtime)
        child.effect(detach)
        return child

    @overload
    def on[H](
        self, event: HookFactory[H], fn: None = None, *, prepend: bool = False, priority: int = 0
    ) -> H: ...

    @overload
    def on[C](
        self,
        event: ListenerFactory[C],
        fn: C,
        *,
        prepend: bool = False,
        priority: int = 0,
    ) -> Disposer: ...

    def on(self, event: Any, fn: Any = None, *, prepend: bool = False, priority: int = 0) -> Any:
        self._check_open()
        if not isinstance(event, type) or not issubclass(event, Event):
            raise TypeError("Listener keys must be Event classes")
        if fn is not None:
            return self.add_listener(event, fn, prepend=prepend, priority=priority)
        return event._hook(self, prepend=prepend, priority=priority)

    def add_listener[C: Callable](
        self,
        event: ListenerFactory[C],
        callback: C,
        *,
        prepend: bool = False,
        priority: int = 0,
    ) -> Disposer:
        return self._scope.event_bus.on(self, event, callback, prepend=prepend, priority=priority)

    @overload
    def hook[H](
        self, event: HookFactory[H], fn: None = None, *, prepend: bool = False, priority: int = 0
    ) -> H: ...

    @overload
    def hook[C](
        self,
        event: ListenerFactory[C],
        fn: C,
        *,
        prepend: bool = False,
        priority: int = 0,
    ) -> Disposer: ...

    def hook(self, event: Any, fn: Any = None, *, prepend: bool = False, priority: int = 0) -> Any:
        """Register an owned hook; direct calls return a disposer."""
        return self.on(event, fn, prepend=prepend, priority=priority)

    async def dispatch[R](
        self, event: Event[R], *, default: Callable[[], R | Awaitable[R]] | None = None
    ) -> R:
        return await self._scope.event_bus.dispatch(self, event, default=default)

    async def __aenter__(self) -> Self:
        self._check_open()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def plugin(self, spec: PluginLike) -> PluginHandle:
        """Retain a plugin recipe; activate it while its declared needs are available."""
        self._check_open()
        spec = as_plugin_spec(spec)
        handle = self._runtime.retain(spec, self)
        retained = ref(handle)

        async def close_handle() -> None:
            # Runtime ownership keeps live handles alive; the exit stack must
            # not retain handles already removed by an explicit aclose().
            current = retained()
            if current is not None:
                await current.aclose()

        self.effect(close_handle)
        try:
            if handle._signature() is not None:
                await handle._activate()
            return handle
        except BaseException:
            await handle.aclose()
            raise

    async def install(
        self,
        plugins: Iterable[PluginLike],
        *,
        strict: bool = False,
        settle: bool = False,
    ) -> tuple[PluginHandle, ...]:
        """Retain each recipe once, optionally waiting for composition to settle.

        Missing dependencies remain waiting unless ``strict`` is true.
        """
        self._check_open()
        specs = tuple(as_plugin_spec(value) for value in plugins)
        if strict:
            _check_declared_dependencies(specs, self)
        mounted, pending = await self._install_ready(specs)
        if pending and strict:
            await _rollback(mounted)
            missing = "; ".join(
                f"{spec.name}: {', '.join(k.__name__ for k in spec.needs if k not in self)}"
                for spec in pending
            )
            raise RuntimeError(f"Unresolved plugin dependencies (missing or cyclic): {missing}")
        try:
            for spec in pending:
                handle = await self.plugin(spec)
                mounted.append(handle)
            if settle:
                await self.settle()
        except BaseException:
            await _rollback(mounted)
            raise
        return tuple(mounted)

    def inspect_plugins(self) -> ScopeSnapshot:
        """Read retained mounts in this runtime and services visible here.

        Extended scopes share the runtime. Forks include inherited bindings but
        keep their mounts separate. Call settle() first for reconciled state.
        """
        return inspect_scope(self)

    def plugin_diagnostics(self) -> tuple[PluginDependencyIssue, ...]:
        """Snapshot waiting plugins in the shared runtime, including extended scopes.

        Call ``await settle()`` first to observe completed dependency reconciliation.
        Each issue resolves services in the waiting plugin's own mount scope.
        Inspection neither activates plugins nor rejects deferred dependencies.
        """
        return self._runtime.diagnostics()

    async def install_available(self, plugins: Iterable[PluginLike]) -> tuple[PluginSpec, ...]:
        """Mount ready recipes and return the remainder for a later installation phase.

        A declared provider in the batch takes precedence over its observer even
        when the provider needs a service that the next phase will supply.
        """
        self._check_open()
        _, pending = await self._install_ready(plugins, partial=True)
        return tuple(pending)

    def active_plugins[P: Plugin](self, kind: type[P]) -> tuple[P, ...]:
        """Snapshot active plugins of ``kind`` in the shared runtime, including extended scopes."""
        return self._runtime.activations(kind)

    async def settle(self) -> None:
        """Wait for scheduled dependency teardown/rebuild; report background setup failures."""
        runtime = self._runtime
        if asyncio.current_task() is runtime.task:
            return
        if runtime.dirty:
            runtime.changed()
        while runtime.task is not None and not runtime.task.done():
            await asyncio.shield(runtime.task)
        if runtime.errors:
            errors, runtime.errors = runtime.errors, []
            raise ExceptionGroup("Plugin composition failed", errors)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._stack.aclose()

    def _needs_met(self, spec: PluginSpec) -> bool:
        return all(key in self for key in spec.needs)

    async def _install_ready(
        self, plugins: Iterable[PluginLike], *, partial: bool = False
    ) -> tuple[list[PluginHandle], list[PluginSpec]]:
        pending = [as_plugin_spec(spec) for spec in plugins]
        mounted: list[PluginHandle] = []
        available = None if partial else self.__contains__
        try:
            while pending:
                progress = False
                for spec in tuple(pending):
                    if self._needs_met(spec) and not awaits_provider(spec, pending, available):
                        handle = await self.plugin(spec)
                        mounted.append(handle)
                        pending.remove(spec)
                        progress = True
                if progress:
                    continue
                if partial:
                    break
                # Only observed providers remain ahead of these recipes, so one must go first.
                unblocked = next((spec for spec in pending if self._needs_met(spec)), None)
                if unblocked is None:
                    break
                handle = await self.plugin(unblocked)
                mounted.append(handle)
                pending.remove(unblocked)
            if partial:
                await self.settle()
        except BaseException:
            await _rollback(mounted)
            raise
        return mounted, pending


async def _rollback(mounted: Iterable[PluginHandle]) -> None:
    """A broken teardown must not leave the rest of the batch installed."""
    async with AsyncExitStack() as cleanup:
        for handle in mounted:
            cleanup.push_async_callback(handle.aclose)


def _check_declared_dependencies(specs: tuple[PluginSpec, ...], scope: Scope) -> None:
    """Reject a closed dependency cycle before running any setup callbacks.

    Undeclared providers (function plugins and manual scope.provide) still require
    the normal runtime check. Do not infer their outputs from their class names.
    """
    pending = list(specs)
    required: set[ServiceKey[Any]] = set()
    for spec in specs:
        required.update(spec.needs)
    available = {key for key in required if key in scope}
    while pending:
        ready = [spec for spec in pending if set(spec.needs) <= available]
        if not ready:
            promised = available.copy()
            for spec in pending:
                promised.update(spec.provides)
            if required <= promised:
                names = ", ".join(spec.name for spec in pending)
                raise RuntimeError(f"Unresolved plugin dependencies (cyclic): {names}")
            return
        # A ready manual provider may satisfy arbitrary keys at runtime.
        if any(not spec.provides for spec in ready):
            return
        for spec in ready:
            available.update(spec.provides)
            pending.remove(spec)
