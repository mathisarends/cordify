# Cordify

Cordify runs typed, reversible plugins on Python 3.12 and later. Its runtime
uses the standard library. The application decides when to open scopes,
how to validate declarations and which operations to publish.

Run `uv sync --locked` and `uv run python -m examples.portable` from the
checkout. The [example](../examples/portable.py) sends two concurrent events
to one plugin with different caller identities.

## Bind a service to an activation

```python
from cordify import Plugin, Provider, Scope, Service, Inject, needs


class Store:
    def __init__(self, path: Inject[str]):
        self.path = path


class Reader(Plugin, provides=True):
    store = needs(Store)


async def read_path() -> str:
    async with Scope() as root:
        await root.install(
            [Reader(), Provider(Store, Store), Service(str, "notes.db")],
            strict=True,
        )
        return root[Reader].store.path
```

A configured plugin is a recipe. Cordify replays its constructor arguments
for each activation. Keep constructors free of I/O. Pass shared objects
explicitly and put activation-local state in `PluginState(factory)`.
A class with `provides=True` publishes its instance under its own type.
Use `provides=SomeProtocol` for an alternative key.

- `Service(T, value)` publishes an existing object. Its caller owns cleanup.
- `Provider(T, factory)` calls a class, function or async function once per
  activation. Mark required inputs with `Inject[Dependency]`. Ordinary
  parameters must have defaults. Optional injections are observed.
- `scope.provide(T, value)` publishes immediately and returns an async
  disposer. The newest visible binding wins. Calling the disposer reveals
  the previous one.

A key can also be a `Key[T]("label")`. Keep the key object. Two keys with the
same label are distinct. Use `Annotated[T, InjectMarker(key)]` for a named
parameter injection.

## Choose a lifetime

A root `Scope()` owns a service registry, plugin runtime and cleanup stack.

| Operation | Visibility | Who closes the child? |
| --- | --- | --- |
| `root.extend()` | Inherits services and listeners, shares plugin reconciliation and diagnostics | Parent, or caller for early disposal |
| `root.fork()` | Inherits services and listeners, keeps its own mounts, failures and diagnostics | Caller, before closing the parent |

Use a fork per independent invocation. Bind caller identity and transactions
inside that fork. Children can override parent bindings locally. Siblings
cannot see each other's local bindings.

`needs(T)` binds a read-only field for the activation. Missing requirements
keep a recipe waiting. `observes(T)` binds the service or `None` without
blocking setup. Replacing or removing a binding tears down affected
activations and rebuilds those whose requirements are satisfied. Mutating
an object in place does not replace its binding.

An `Inject[T]` hook parameter is resolved at dispatch from the calling
scope. It does not keep a plugin alive. An inherited listener can therefore
hold an application service in a field and receive a different caller on
each invocation.

## Own resources and registrations

```python
from cordify import Plugin, PluginScope


class Connection(Plugin):
    async def setup(self, scope: PluginScope) -> None:
        self.client = await scope.enter(open_client())
        scope.provide(Client, self.client)
```

Here `open_client()` is the application's async context manager for `Client`.
The supplied scope is also available as `self.scope`. Use `scope.effect(cleanup)`
for a sync or async callback. Register it immediately after acquisition.
Effects run once in reverse order, including when setup fails or is cancelled.
The returned disposer can release a resource early.

Cordify binds state and fields before setup. It connects declared hooks and
registrations after setup succeeds. Other plugins see the activation once
it is active. On shutdown, dependents stop before their providers.
`teardown` runs after successful setup, including when connecting a
registration subsequently fails. State remains accessible through cleanup.

Use `scope.register(install)` for a custom registry. The synchronous installer
receives a `RegistrationState` and returns cleanup. Check `state.active` at
use time and enter `with state.activate()` when invoking a callback on
behalf of its owner. An installer that raises must undo its partial work.

## Compose and inspect plugins

- `await scope.plugin(recipe)` retains one recipe and returns its
  `PluginHandle`. Calling `await handle.aclose()` removes it permanently.
- `await scope.install(recipes, strict=True, settle=True)` starts available
  providers first and rolls back the batch on failure. Strict installation
  rejects unresolved requirements. Dynamic providers can publish arbitrary
  keys during setup, so strict installation can execute setup before reporting
  a missing key.
- `await scope.install_available(recipes)` returns pending specifications
  for a later phase. Ordinary non-strict installation retains waiting recipes.
- After changing bindings, `await scope.settle()` waits for reconciliation
  and reports background failures in an `ExceptionGroup`.
- `scope.inspect_plugins()` snapshots mounts and visible bindings without
  service values. `scope.plugin_diagnostics()` explains waiting mounts.

## Dispatch typed events

Use `@hook(EventType)` on a plugin method or `scope.on(EventType, callback)`
for explicit registration. Lower priority numbers run first. Ties follow
registration order. `prepend=True` moves a listener ahead of local peers
of the same priority.

| Event base | Result of `await scope.dispatch(event)` |
| --- | --- |
| `Emit` | Sequentially await listeners |
| `Bail[T]` | First non-None answer, or `None` |
| `Waterfall[T]` | Middleware result with a single-use `Next[T]` and an optional `default=` terminal |
| `Parallel` | Run listeners in an asyncio task group |

## Build a framework on Cordify

Implement `PluginRecipe.plugin_spec()` to describe a plugin without starting
it. A `PluginSpec` factory receives the owning scope and yields exactly once.
Class plugins can extend `super().plugin_spec()` with `dataclasses.replace`
and wrap `async with super().lifecycle()` in an async context manager.

Attach a `Registration` using `@registration(recipe)`. Its `needs` contribute
to activation requirements. Its `mount(scope, callback)` receives a fresh
bound method per activation. Inspect `plugin.registration_entries()` before
startup to validate a framework's own declarations.

For a public handler, use `binding_plan(method).public_signature` for the
input schema and validate public arguments against it. Use the same plan's
`bind(call_scope, kwargs=arguments)` to inject services before invoking the
active callback. Pass named arguments when injections and caller parameters
are interleaved. Never accept service bindings from an untrusted caller.
The [extension test](../tests/test_extensions.py) exercises the whole sequence.

## Development

Run `uv sync --locked`, then `uv run prek install` to enable local Git hooks.
`uv run prek run --all-files` checks the lockfile, Smelt policy, Ruff,
Pylint, ty and Pyright. Run `uv run pytest` for the behavioral tests and
`uv build` for the source archive and wheel. Type contracts live in
`tests/typing`. The distributable package lives directly in `cordify/`.
