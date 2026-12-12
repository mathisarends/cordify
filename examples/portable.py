"""Run with python -m examples.portable."""

import asyncio
from dataclasses import dataclass

from cordify import Bail, Inject, Plugin, Scope, Service, hook, needs


@dataclass(frozen=True)
class Visitor:
    name: str


@dataclass(frozen=True)
class Greeting:
    prefix: str


class Welcome(Bail[str]):
    pass


class Greeter(Plugin):
    greeting = needs(Greeting)

    @hook(Welcome)
    def welcome(self, _event: Welcome, visitor: Inject[Visitor]) -> str:
        return f"{self.greeting.prefix}, {visitor.name}!"


async def greet(host: Scope, name: str) -> str:
    async with host.fork() as call:
        call.provide(Visitor, Visitor(name))
        result = await call.dispatch(Welcome())
        if result is None:
            raise RuntimeError("No greeter installed")
        return result


async def main() -> None:
    async with Scope() as host:
        await host.install([Greeter(), Service(Greeting, Greeting("Hello"))], strict=True)
        replies = await asyncio.gather(greet(host, "Ada"), greet(host, "Max"))
        for reply in replies:
            print(reply)


if __name__ == "__main__":
    asyncio.run(main())
