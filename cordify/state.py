from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Self, overload

if TYPE_CHECKING:
    from .declarations import Plugin


class PluginState[T]:
    """Declare a fresh value for every mount, including dependency restarts.

    The recipe has no runtime state. A synchronous factory runs before setup.
    Keep service bindings in dependency fields; use state for mutable runtime data.
    State remains available through teardown and owned cleanup, then is released.
    Acquire resources in setup and register cleanup with the activation.
    """

    def __init__(self, factory: Callable[[], T]) -> None:
        if not callable(factory):
            raise TypeError("PluginState requires a synchronous factory")
        self.factory = factory

    @overload
    def __get__(self, instance: None, owner: type | None = None) -> Self: ...

    @overload
    def __get__(self, instance: Plugin, owner: type | None = None) -> T: ...

    def __get__(self, instance: Plugin | None, owner: type | None = None) -> T | Self:
        if instance is None:
            return self
        if instance._mount_state is None:
            raise RuntimeError("PluginState is available only on a mounted plugin, not its recipe")
        return instance._mount_state[self]

    def __set__(self, instance: Plugin, value: T) -> None:
        if instance._mount_state is None:
            raise RuntimeError("PluginState is available only on a mounted plugin, not its recipe")
        instance._mount_state[self] = value
