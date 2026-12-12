from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .keys import MissingService, ServiceKey
from .plugin import PluginHandle, PluginStatus
from .spec import RegistrationName

if TYPE_CHECKING:
    from .scope import Scope


@dataclass(frozen=True, slots=True)
class ServiceBinding:
    """One visible publication. A direct scope publication has no plugin owner."""

    key: ServiceKey[Any]
    binding_id: str
    mount_id: str | None
    provider: str | None
    inherited: bool


@dataclass(frozen=True, slots=True)
class ServiceDependency:
    """Candidate IDs are declarations, never evidence of a successful publication."""

    key: ServiceKey[Any]
    binding: ServiceBinding | None
    candidates: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MountInfo:
    """Current state without the recipe, activation, service values or setup error."""

    mount_id: str
    name: str
    status: PluginStatus
    slot: str | None
    needs: tuple[ServiceDependency, ...]
    observes: tuple[ServiceDependency, ...]
    provides: tuple[ServiceKey[Any], ...]
    published: tuple[ServiceKey[Any], ...]
    hooks: tuple[str, ...]
    registrations: tuple[RegistrationName, ...]

    @property
    def missing(self) -> tuple[ServiceDependency, ...]:
        """Only absent required bindings block activation."""
        return tuple(need for need in self.needs if need.binding is None)


@dataclass(frozen=True, slots=True)
class ScopeSnapshot:
    mounts: tuple[MountInfo, ...]
    services: tuple[ServiceBinding, ...]

    def mount(self, mount_id: str) -> MountInfo | None:
        """Look up a retained mount, including one that has never activated."""
        return next((entry for entry in self.mounts if entry.mount_id == mount_id), None)

    def dependencies(self, mount_id: str) -> tuple[MountInfo, ...]:
        """Follow missing requirements breadth first, visiting each candidate at most once."""
        mounts = {entry.mount_id: entry for entry in self.mounts}
        if mount_id not in mounts:
            return ()
        seen = {mount_id}
        pending = deque([mounts[mount_id]])
        result: list[MountInfo] = []
        while pending:
            for need in pending.popleft().missing:
                for candidate in need.candidates:
                    if candidate not in seen:
                        seen.add(candidate)
                        provider = mounts[candidate]
                        result.append(provider)
                        pending.append(provider)
        return tuple(result)


def inspect_scope(scope: Scope) -> ScopeSnapshot:
    handles = tuple(handle for handle in scope._runtime._handles if not handle._mount._closed)
    mounts = tuple(_mount_info(handle, handles) for handle in handles)
    keys: dict[ServiceKey[Any], None] = {}
    current = scope._scope
    while current is not None:
        keys.update(dict.fromkeys(current.services))
        current = current.parent
    services = tuple(
        binding for key in keys if (binding := _visible_binding(scope, key)) is not None
    )
    return ScopeSnapshot(mounts, services)


def _mount_info(handle: PluginHandle, handles: tuple[PluginHandle, ...]) -> MountInfo:
    spec = handle.spec
    scope = handle._mount._scope
    published = tuple(
        key
        for key, bindings in scope.services.items()
        if any(binding.owner._handle is handle for binding in bindings)
        and handle.status == PluginStatus.ACTIVE
    )
    hooks = tuple(
        listener.event.__name__
        for listener in scope.event_bus.listeners
        if listener.owner._handle is handle and handle.status == PluginStatus.ACTIVE
    )
    return MountInfo(
        mount_id=handle.mount_id,
        name=handle.name,
        status=handle.status,
        slot=spec.slot,
        needs=tuple(_dependency(handle, key, handles) for key in spec.needs),
        observes=tuple(_dependency(handle, key, handles) for key in spec.observes),
        provides=spec.provides,
        published=published,
        hooks=hooks,
        registrations=spec.registrations,
    )


def _dependency(
    consumer: PluginHandle, key: ServiceKey[Any], handles: tuple[PluginHandle, ...]
) -> ServiceDependency:
    binding = _visible_binding(consumer._mount, key, exclude=consumer)
    if binding is not None:
        return ServiceDependency(key, binding, ())
    candidates: list[str] = []
    current = consumer._mount._scope
    while current is not None:
        for other in handles:
            if other is consumer or other._mount._scope is not current:
                continue
            if key in other.spec.provides:
                candidates.append(other.mount_id)
        current = current.parent
    return ServiceDependency(key, None, tuple(candidates))


def _visible_binding(
    scope: Scope, key: ServiceKey[Any], *, exclude: PluginHandle | None = None
) -> ServiceBinding | None:
    try:
        binding = scope._binding(key, exclude=exclude)
    except MissingService:
        return None
    provider = binding.owner._handle
    if provider is not None and provider.status != PluginStatus.ACTIVE:
        return None
    return ServiceBinding(
        key=key,
        binding_id=binding.binding_id,
        mount_id=provider.mount_id if provider is not None else None,
        provider=provider.name if provider is not None else None,
        inherited=binding.owner._scope is not scope._scope,
    )
