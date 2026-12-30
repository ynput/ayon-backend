"""Find what still runs an addon version's code in this process.

Used when a version is unloaded while the server runs (hot unload): once its
routes and event handlers are removed and its teardown has run, nothing of it
may run any more. What these checks find keeps the version loaded until a
restart (AddonLibrary.still_running), so it never runs without the server
knowing.

Covered: asyncio tasks (background workers, requests and websockets in
progress, event handlers already dispatched), threads, callbacks scheduled on
the event loop or waiting on its sockets, and multiprocessing children.
Not covered: programs the addon started with subprocess, which this process
cannot tell apart; an addon that starts them must stop them in teardown.
"""

import asyncio
import functools
import os
import sys
import threading
import types
from collections.abc import Iterator
from typing import Any

MAX_DEPTH = 4  # how deep wrappers (partials, closures, bound methods) are searched


class AddonCode:
    """What belongs to one addon version: its instance, modules and files"""

    def __init__(self, addon: Any, namespace: str | None) -> None:
        self.addon = addon
        # its modules: "<namespace>" and "<namespace>.*" (helpers.modules)
        self.namespace = namespace or type(addon).__module__.split(".")[0]
        self.addon_dir = os.path.join(os.path.abspath(addon.addon_dir), "")

    def in_module(self, module_name: Any) -> bool:
        return isinstance(module_name, str) and (
            module_name == self.namespace
            or module_name.startswith(f"{self.namespace}.")
        )

    def in_frame(self, frame: types.FrameType) -> bool:
        """The frame runs the version's code"""
        return self.in_module(frame.f_globals.get("__name__")) or (
            os.path.abspath(frame.f_code.co_filename).startswith(self.addon_dir)
        )

    def owns(self, obj: Any, depth: int = 0) -> bool:
        """obj is the addon, comes from its modules, or is a callable wrapping it.

        Looks into bound methods, functools.partial (function and arguments),
        decorators (__wrapped__) and closures.
        """
        if obj is self.addon:
            return True
        if obj is None or depth > MAX_DEPTH:
            return False
        try:
            if self.in_module(getattr(obj, "__module__", None)):
                return True
        except Exception:
            return False  # an object whose attributes cannot be read
        if isinstance(obj, functools.partial):
            inner = [obj.func, *obj.args, *obj.keywords.values()]
            return any(self.owns(o, depth + 1) for o in inner)
        if not isinstance(
            obj,
            types.FunctionType
            | types.MethodType
            | types.BuiltinMethodType
            | types.MethodWrapperType,
        ):
            return False
        code = getattr(obj, "__code__", None)
        if code is not None and (
            os.path.abspath(code.co_filename).startswith(self.addon_dir)
        ):
            return True
        for attr in ("__self__", "__func__", "__wrapped__"):
            wrapped = getattr(obj, attr, None)
            if wrapped is not None and wrapped is not obj:
                if self.owns(wrapped, depth + 1):
                    return True
        for cell in getattr(obj, "__closure__", None) or ():
            try:
                content = cell.cell_contents
            except ValueError:  # empty cell
                continue
            if self.owns(content, depth + 1):
                return True
        return False


def _awaited_frames(coro: Any) -> Iterator[types.FrameType]:
    """The frames of a suspended coroutine and of what it awaits, in order"""
    for _ in range(200):
        if coro is None:
            return
        frame = (
            getattr(coro, "cr_frame", None)
            or getattr(coro, "gi_frame", None)
            or getattr(coro, "ag_frame", None)
        )
        if frame is not None:
            yield frame
        coro = (
            getattr(coro, "cr_await", None)
            or getattr(coro, "gi_yieldfrom", None)
            or getattr(coro, "ag_await", None)
        )


def _stack(frame: types.FrameType | None) -> Iterator[types.FrameType]:
    while frame is not None:
        yield frame
        frame = frame.f_back


def _where(frame: types.FrameType) -> str:
    code = frame.f_code
    return getattr(code, "co_qualname", code.co_name)


def _loop_callbacks(loop: asyncio.AbstractEventLoop) -> Iterator[asyncio.Handle]:
    """Callbacks waiting on the loop: ready, scheduled, and on its sockets.

    Reads the loop's private queues; a loop without them yields nothing.
    """
    yield from list(getattr(loop, "_ready", ()))
    yield from list(getattr(loop, "_scheduled", ()))
    selector = getattr(loop, "_selector", None)
    try:
        keys = list(selector.get_map().values()) if selector is not None else []
    except Exception:
        keys = []
    for key in keys:
        for handle in key.data if isinstance(key.data, tuple) else ():
            if isinstance(handle, asyncio.Handle):
                yield handle


def running_addon_code(code: AddonCode) -> list[str]:
    """Describe everything in this process that still runs the version's code"""
    found: list[str] = []

    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        current = asyncio.current_task()
    except RuntimeError:
        loop, current = None, None

    if loop is not None:
        for task in asyncio.all_tasks(loop):
            if task is current or task.done():
                continue
            for frame in _awaited_frames(task.get_coro()):
                if code.in_frame(frame):
                    found.append(f"task {task.get_name()} in {_where(frame)}")
                    break

        for handle in _loop_callbacks(loop):
            if handle.cancelled():
                continue
            callback = getattr(handle, "_callback", None)
            args = getattr(handle, "_args", None) or ()
            if any(code.owns(o) for o in (callback, *args)):
                found.append(f"scheduled callback {callback!r}")

    names = {t.ident: t.name for t in threading.enumerate()}
    me = threading.get_ident()
    for ident, top in sys._current_frames().items():
        if ident == me:
            continue
        for frame in _stack(top):
            if code.in_frame(frame):
                found.append(f"thread {names.get(ident, ident)} in {_where(frame)}")
                break

    if (mp := sys.modules.get("multiprocessing")) is not None:
        for process in mp.active_children():
            if code.owns(getattr(process, "_target", None)):
                found.append(f"process {process.name} (pid {process.pid})")

    return found


async def wait_until_stopped(code: AddonCode, timeout: float) -> list[str]:
    """Wait for the version's code to stop, return what still runs after timeout.

    Gives cancelled tasks, requests and websockets in progress and event
    handlers already dispatched the time to finish.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        running = running_addon_code(code)
        if not running or loop.time() >= deadline:
            return running
        await asyncio.sleep(0.05)
