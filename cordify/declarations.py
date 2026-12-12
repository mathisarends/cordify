from __future__ import annotations

import inspect
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import asynccontextmanager
from functools import wraps
from typing import TYPE_CHECKING, Any, Protocol, Self, runtime_checkable

from .dependencies import ServiceView
from .di import Dependency, annotation_dependency, bind_injected, injections
from .effects import resolve
from .events import Event
from .keys import Key, ServiceKey
from .spec import PluginSpec, RegistrationName
from .state import PluginState

if TYPE_CHECKING:
    from .scope import PluginScope, Scope

type HookEntry = (  # smelt: ignore[TYP007] -- Callers pass plain hook tuples.
    tuple[type[Event], Callable] | tuple[type[Event], Callable, int]
)


def _hooks(entries: Iterable[HookEntry]):
    for entry in entries:
        if len(entry) == 2:
            yield (*entry, 0)
        else:
            event, callback, priority = entry
            yield event, callback, priority


class Registration(Protocol):
    @property
    def needs(self) -> tuple[ServiceKey[Any], ...]:
        """Declare services that must be available before this registration is mounted."""
        ...

    def mount(self, scope: PluginScope, callback: Callable) -> Any:
        """Register the bound callback, with cleanup owned by the supplied scope."""
        ...


def registration[F: Callable[..., Any]](recipe: Registration) -> Callable[[F], F]:
    """Attach an activation registration without wrapping the declared callable.

    Dependencies come from ``recipe.needs``. Each activation passes its freshly
    bound method to ``mount``; registrations own cleanup through the supplied Scope.
    Existing declarations are retained without mutating another callable's metadata.
    """

    def declare(callback: F) -> F:
        vars(callback)["_cordify_registrations"] = [
            *getattr(callback, "_cordify_registrations", ()),
            recipe,
        ]
        return callback

    return declare


class Bundle:
    def __init__(self, name: str, *, needs: Iterable[ServiceKey[Any]] = ()) -> None:
        self.name = name
        self.needs = tuple(needs)
        self._hooks: list[tuple] = []
        self._registrations: list[tuple[Registration, Callable]] = []

    def add_hook[F: Callable](
        self, event: type[Event], callback: F, *, prepend: bool = False, priority: int = 0
    ) -> F:
        if not isinstance(priority, int) or isinstance(priority, bool):
            raise TypeError("Listener priority must be an integer")
        self._hooks.append((event, callback, prepend, priority))
        return callback

    def on(
        self,
        event: type[Event],
        fn: Callable | None = None,
        *,
        prepend: bool = False,
        priority: int = 0,
    ) -> Callable:
        def register(callback):
            return self.add_hook(event, callback, prepend=prepend, priority=priority)

        return register(fn) if fn is not None else register

    def add_registration[F: Callable](self, registration: Registration, callback: F) -> F:
        self._registrations.append((registration, callback))
        return callback

    def plugin_spec(self) -> PluginSpec:
        hooks, registrations = tuple(self._hooks), tuple(self._registrations)
        needs = list(self.needs)
        needs.extend(key for registration, _ in registrations for key in registration.needs)

        async def mount(scope):
            for event, callback, prepend, priority in hooks:
                scope.on(event, callback, prepend=prepend, priority=priority)
            for registration, callback in registrations:
                await resolve(registration.mount(scope.plugin_scope, callback))
            yield

        return PluginSpec(
            self.name,
            mount,
            tuple(dict.fromkeys(needs)),
            (),
            {},
            registrations=_registration_names(registrations),
        )


class Plugin:
    """Reusable recipe reconstructed from explicit constructor inputs per activation.

    Constructors must only describe configuration and capabilities. Inputs retain
    their identity; constructor-created values and PluginState are fresh per mount.
    Acquire resources in setup and register their cleanup on its Scope.
    """

    hooks: tuple[HookEntry, ...] = ()
    registrations: tuple[tuple[Registration, Callable], ...] = ()
    needs: tuple[ServiceKey[Any], ...] = ()

    _recipe: Self | None = None

    slot: str | None = None

    _mount_state: dict[PluginState[Any], Any] | None = None

    _mount_injections: dict[str, Any] | None = None

    _mount_scope: Scope | None = None

    _provides: ServiceKey[Any] | None = None

    _constructor_args: tuple[Any, ...]
    _constructor_kwargs: dict[str, Any]

    def __init__(
        self,
        *,
        name: str | None = None,
        hooks: Iterable[HookEntry] = (),
        needs: Iterable[ServiceKey[Any]] | None = None,
        registrations: Iterable[tuple[Registration, Callable]] = (),
    ) -> None:
        if needs is not None:
            needs = tuple(needs)
        if "_constructor_args" not in vars(self):
            self._constructor_args = ()
            self._constructor_kwargs = {
                "name": name,
                "hooks": tuple(hooks),
                "needs": needs,
                "registrations": tuple(registrations),
            }
            hooks = self._constructor_kwargs["hooks"]
            registrations = self._constructor_kwargs["registrations"]
        self.name = type(self).__name__ if name is None or name == "" else name
        self.hooks = tuple(hooks)
        self.needs = tuple(self.needs if needs is None else needs)
        self.registrations = tuple(registrations)

    def __init_subclass__(
        cls,
        *,
        slot: str | None = None,
        needs: Iterable[ServiceKey[Any]] | None = None,
        provides: bool | ServiceKey[Any] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init_subclass__(**kwargs)
        if slot is not None:
            cls.slot = slot
        if needs is not None:
            cls.needs = tuple(needs)
        if provides is not None:
            cls._provides = _provided_key(cls, provides=provides)
        _reject_class_injections(cls)
        _record_constructor_inputs(cls)

    @property
    def is_active(self) -> bool:
        """Whether runtime values are available, including activation cleanup."""
        return self._mount_state is not None

    @property
    def recipe(self) -> Self:
        """The configured recipe which owns this activation, or this recipe itself."""
        return self._recipe if self._recipe is not None else self

    @property
    def scope(self) -> PluginScope:
        """The view ``setup`` receives, readable from callbacks.

        It stays available through teardown and owned cleanup. Each activation has
        its own view, so a recipe or finished activation raises ``RuntimeError``.
        """
        if self._mount_scope is None:
            raise RuntimeError(
                f"{type(self).__name__}.scope is available only on a mounted plugin, "
                "not its recipe (or a disposed activation)"
            )
        return self._mount_scope.plugin_scope

    async def setup(self, *args: Any, **kwargs: Any) -> None:
        """Acquire resources and register cleanup on the supplied PluginScope."""

    async def teardown(self, *args: Any, **kwargs: Any) -> None:
        """Finish a successful setup before owned effects are released."""

    def create_instance(self) -> Self:
        """Create an unmounted instance from this recipe.

        Replay the original constructor with its explicit inputs, without copying
        arbitrary attributes or resources. Custom factories must return a fresh
        instance of exactly this class. Constructors may run more than once.
        """
        return type(self)(*self._constructor_args, **self._constructor_kwargs)

    def registration_entries(self) -> tuple[tuple[Registration, Callable], ...]:
        """Inspect bound declarations without opening a scope or running callbacks."""
        entries = list(self.registrations)
        for name, member in _class_members(type(self)).items():
            for recipe in getattr(member, "_cordify_registrations", ()):
                entries.append((recipe, getattr(self, name)))
        return tuple(entries)

    def plugin_spec(self) -> PluginSpec:
        if self.is_active:
            raise TypeError("Cannot mount an already mounted instance; use its recipe")
        dependencies = _class_dependencies(type(self))
        members = _class_members(type(self))
        state_fields = tuple(
            dict.fromkeys(member for member in members.values() if isinstance(member, PluginState))
        )
        registrations = self.registration_entries()
        needs: list[ServiceKey[Any]] = list(self.needs)
        needs.extend(binding.key for binding in dependencies.values() if not binding.optional)
        needs.extend(key for registration, _ in registrations for key in registration.needs)

        async def mount(scope):
            instance = self.create_instance()
            if instance is self or type(instance) is not type(self):
                raise TypeError("create_instance must return a fresh instance of the recipe class")
            if instance._mount_state is not None:
                raise TypeError("create_instance returned an already mounted instance")
            instance._recipe = self

            def clear_state() -> None:
                instance._mount_state = None
                instance._mount_injections = None
                instance._mount_scope = None

            scope.effect(clear_state)
            instance._mount_state = {member: member.factory() for member in state_fields}
            instance._mount_injections = {
                name: dependency.resolve(scope) for name, dependency in dependencies.items()
            }
            instance._mount_scope = scope
            if self._provides is not None:
                scope.provide(self._provides, instance)
            async with instance.lifecycle():
                await _connect(instance, scope, members)
                yield instance

        return PluginSpec(
            getattr(self, "name", type(self).__name__),
            mount,
            tuple(dict.fromkeys(needs)),
            (),
            {},
            self.slot,
            () if self._provides is None else (self._provides,),
            tuple(binding.key for binding in dependencies.values() if binding.optional),
            registrations=_registration_names(registrations),
        )

    @asynccontextmanager
    async def lifecycle(self) -> AsyncGenerator[None, None]:
        """Frameworks can wrap this context to extend setup and teardown.

        The activation has its own state and bound dependencies before entry.
        Registrations are connected inside the context, after setup succeeds.
        """
        bound = _lifecycle_arguments(self.setup, self.scope)
        await resolve(self.setup(*bound.args, **bound.kwargs))
        try:
            yield
        finally:
            bound = _lifecycle_arguments(self.teardown, self.scope)
            await resolve(self.teardown(*bound.args, **bound.kwargs))


@runtime_checkable
class _NamedRegistration(Protocol):
    def registration_name(self, callback: Callable) -> str:
        """Resolve the public name from a declaration before activation."""
        ...


def _registration_names(
    entries: Iterable[tuple[Registration, Callable]],
) -> tuple[RegistrationName, ...]:
    return tuple(
        RegistrationName(type(recipe), recipe.registration_name(callback))
        for recipe, callback in entries
        if isinstance(recipe, _NamedRegistration)
    )


def _class_members(cls: type) -> dict[str, object]:
    members: dict[str, object] = {}
    for base in reversed(cls.__mro__):
        members.update(vars(base))
    return members


def _class_dependencies(cls: type[Plugin]) -> dict[str, Dependency]:
    return {
        name: member.binding
        for name, member in _class_members(cls).items()
        if isinstance(member, ServiceView)
    }


def _provided_key(cls: type[Plugin], *, provides: bool | ServiceKey[Any]) -> ServiceKey[Any] | None:
    if provides is True:
        return cls
    if provides is False:
        return None
    if not isinstance(provides, type | Key):
        raise TypeError("provides requires True, False, a service class or named Key")
    return provides


def _reject_class_injections(cls: type) -> None:
    try:
        annotations = inspect.get_annotations(cls)
    except NameError:
        # Python 3.14 defers ordinary annotations, including unresolved names.
        # They declare no dependencies and must not block class creation.
        annotations = {}
    for annotation in annotations.values():
        if (isinstance(annotation, str) and "Inject[" in annotation) or (
            not isinstance(annotation, str) and annotation_dependency(annotation) is not None
        ):
            raise TypeError(
                "Class-level Inject fields are invalid; use needs(key) or observes(key)"
            )


def _record_constructor_inputs(cls: type[Plugin]) -> None:
    """Wrap a class's own constructor so its recipe can replay the explicit inputs."""
    constructor = cls.__dict__.get("__init__")
    if constructor is None:
        return

    @wraps(constructor)
    def initialize(self: Plugin, *args: Any, **kwargs: Any) -> None:
        if "_constructor_args" not in vars(self):
            self._constructor_args = args
            self._constructor_kwargs = dict(kwargs)
        constructor(self, *args, **kwargs)

    type.__setattr__(cls, "__init__", initialize)


async def _connect(instance: Plugin, scope: Scope, members: dict[str, object]) -> None:
    """Subscribe an activation's hooks and mount its registrations in declaration order."""
    for event, callback, priority in _hooks(instance.hooks):
        scope.on(event, callback, priority=priority)
    for name, member in members.items():
        if not callable(member):
            continue
        callback = getattr(instance, name)
        for event, prepend, priority in getattr(member, "_cordify_hooks", ()):
            scope.on(event, callback, prepend=prepend, priority=priority)
    for registration, callback in instance.registration_entries():
        await resolve(registration.mount(scope.plugin_scope, callback))


def _lifecycle_arguments(callback: Callable, scope: PluginScope) -> inspect.BoundArguments:
    parameters = tuple(inspect.signature(callback).parameters)
    args = (scope,) if parameters and parameters[0] not in injections(callback) else ()
    return bind_injected(callback, scope, args)
