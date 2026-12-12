from __future__ import annotations

import inspect
import types
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    TypeAliasType,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)
from weakref import WeakKeyDictionary

from .keys import Key, ServiceKey

if TYPE_CHECKING:
    from .scope import PluginScope, Scope


@dataclass(frozen=True)
class InjectMarker:
    """Mark an injected value, optionally selecting a named service key."""

    key: ServiceKey[Any] | None = None


type Inject[T] = Annotated[T, InjectMarker()]


@dataclass(frozen=True)
class Dependency:
    key: ServiceKey[Any]
    optional: bool = False

    def resolve(self, scope: Scope | PluginScope) -> Any:
        if self.optional and self.key not in scope:
            return None
        return scope[self.key]


def annotation_dependency(annotation: object) -> Dependency | None:
    if get_origin(annotation) is Inject:
        return _marked(get_args(annotation)[0], InjectMarker())
    if isinstance(annotation, TypeAliasType):
        return annotation_dependency(annotation.__value__)
    if get_origin(annotation) is Annotated:
        base, *metadata = get_args(annotation)
        for marker in metadata:
            if isinstance(marker, InjectMarker):
                return _marked(base, marker)
    return None


def _marked(annotation: object, marker: InjectMarker) -> Dependency:
    optional = False
    if get_origin(annotation) in (types.UnionType, Union):
        args = get_args(annotation)
        if len(args) == 2 and type(None) in args:
            optional = True
            annotation = next(arg for arg in args if arg is not type(None))
    key = marker.key if marker.key is not None else annotation
    if not isinstance(key, type | Key):
        raise TypeError(f"Inject requires a service class, Protocol or named Key, got {key!r}")
    return Dependency(key, optional)


@dataclass(frozen=True)
class BindingPlan:
    """A callable's signature and DI markers, compiled once without holding its owner."""

    signature: inspect.Signature
    hints: Mapping[str, Any]
    dependencies: Mapping[str, Dependency]

    @property
    def public_signature(self) -> inspect.Signature:
        """Return the resolved caller-facing signature, omitting all injections."""
        public = [
            param.replace(annotation=self.hints.get(name, param.annotation))
            for name, param in self.signature.parameters.items()
            if name not in self.dependencies
        ]
        return self.signature.replace(
            parameters=public,
            return_annotation=self.hints.get("return", self.signature.return_annotation),
        )

    def bind(
        self,
        scope: Scope | PluginScope,
        args: tuple[object, ...] = (),
        kwargs: Mapping[str, Any] | None = None,
        *,
        extra: Mapping[ServiceKey[Any], Any] | None = None,
    ) -> inspect.BoundArguments:
        supplied = kwargs if kwargs is not None else {}
        bound = self.signature.bind_partial(*args, **supplied)
        extra = extra if extra is not None else {}
        for name, dependency in self.dependencies.items():
            if name in bound.arguments:
                raise TypeError(f"Injected parameter {name!r} cannot be supplied by the caller")
            key = dependency.key
            if key in extra:
                bound.arguments[name] = extra[key]
            else:
                bound.arguments[name] = dependency.resolve(scope)
        return bound


_plans: WeakKeyDictionary[Callable, BindingPlan] = WeakKeyDictionary()


def binding_plan(callback: Callable) -> BindingPlan:
    """Compile reflection once; weak keys do not retain disposed plugin instances."""
    try:
        cached = _plans.get(callback)
    except TypeError:
        cached = None
    if cached is not None:
        return cached
    signature = inspect.signature(callback)
    if isinstance(callback, type):
        hints = get_type_hints(callback.__init__, include_extras=True)
        hints["return"] = callback
    else:
        hints = get_type_hints(callback, include_extras=True)
    dependencies = {
        name: dependency
        for name, annotation in hints.items()
        if name in signature.parameters
        and (dependency := annotation_dependency(annotation)) is not None
    }
    for name in dependencies:
        param = signature.parameters[name]
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            raise TypeError(f"Cannot inject variadic parameter {name!r}")
    plan = BindingPlan(signature, MappingProxyType(hints), MappingProxyType(dependencies))
    # Unhashable or non-weakref callables can retain the returned plan themselves.
    with suppress(TypeError):
        _plans[callback] = plan
    return plan


def injections(callback: Callable) -> dict[str, ServiceKey[Any]]:
    return {
        name: dependency.key for name, dependency in binding_plan(callback).dependencies.items()
    }


def bind_injected(
    callback: Callable,
    scope: Scope | PluginScope,
    args: tuple[object, ...] = (),
    *,
    kwargs: Mapping[str, Any] | None = None,
    extra: Mapping[ServiceKey[Any], Any] | None = None,
) -> inspect.BoundArguments:
    return binding_plan(callback).bind(scope, args, kwargs, extra=extra)
