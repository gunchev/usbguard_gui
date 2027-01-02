"""Log what each screen locker on the session bus says about itself, and logind's LockedHint."""

from __future__ import annotations

import asyncio
import time

from dbus_fast import BusType, Message, MessageType
from dbus_fast.aio import MessageBus

LOCKERS = ("org.freedesktop.ScreenSaver", "org.gnome.ScreenSaver", "org.xfce.ScreenSaver")


def log(*words: object) -> None:
    with open("/tmp/vmtest-session.log", "a") as out:
        print(f"{time.time():.3f} session", *words, file=out)


async def ask(bus: MessageBus, name: str, path: str, interface: str, member: str, signature: str = "",
              *body: object) -> object:
    question = Message(destination=name, path=path, interface=interface, member=member, signature=signature,
                       body=list(body))
    try:
        reply = await asyncio.wait_for(bus.call(question), 2)
    except TimeoutError:
        return "no answer"
    if reply is None or reply.message_type is not MessageType.METHOD_RETURN:
        return "error"
    return getattr(reply.body[0], "value", reply.body[0])


async def main() -> None:
    session = await MessageBus().connect()
    system = await MessageBus(bus_type=BusType.SYSTEM).connect()
    last: dict[str, object] = {}
    while True:
        now = {}
        for name in LOCKERS:
            dbus = ("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus")
            if await ask(session, *dbus, "NameHasOwner", "s", name) is True:
                now[name] = await ask(session, name, "/" + name.replace(".", "/"), name, "GetActive")
        now["LockedHint"] = await ask(system, "org.freedesktop.login1", "/org/freedesktop/login1/session/auto",
                                      "org.freedesktop.DBus.Properties", "Get", "ss",
                                      "org.freedesktop.login1.Session", "LockedHint")
        for name in now.keys() | last.keys():
            if now.get(name) != last.get(name):
                log(name, last.get(name), "->", now.get(name))
        last = now
        await asyncio.sleep(0.1)


asyncio.run(main())
