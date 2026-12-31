import os
import sys

import pytest

import tonio.colored as tonio
from tonio.colored.io import FdStream


pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='Unix file descriptors')

_SIZE = 1024 * 1024


def test_fd_readiness(run):
    async def main():
        rfd, wfd = os.pipe()
        with FdStream(rfd) as reader, FdStream(wfd) as writer:
            done = tonio.Event()
            go = tonio.Event()
            res = []

            async def read():
                blocked = False
                try:
                    reader.try_receive_some()
                except tonio.exceptions.WouldBlock:
                    blocked = True
                timed_out = not await reader.wait_readable(0.1)
                ready = tonio.Event()
                ready.set()
                with reader.watch_readable() as watcher:
                    await (watcher.waiter() | ready.waiter(None))
                    event_won = not watcher.ready()
                go.set()
                buf = b''
                while len(buf) < _SIZE:
                    while (data := reader.receive_some_nowait()) is reader.NotReady:
                        await reader.wait_readable()
                    buf += data
                res.append((blocked, timed_out, event_won, buf))
                done.set()

            async def write():
                await go.wait()
                await writer.wait_writable()
                await writer.send_all(b'a' * _SIZE)

            async with tonio.scope() as scope:
                scope.spawn(read())
                scope.spawn(write())
                await done.wait()
                scope.cancel()
            return res[0]

    blocked, timed_out, event_won, data = run(main())
    assert blocked
    assert timed_out
    assert event_won
    assert data == b'a' * _SIZE


def test_fd_readiness_lock_held(run):
    async def main():
        rfd, wfd = os.pipe()
        with FdStream(rfd) as reader, FdStream(wfd) as writer:
            await writer.send_all(b'x')
            reader._lock_r.try_acquire()
            nowait = reader.receive_some_nowait()
            blocked = False
            try:
                reader.try_receive_some()
            except tonio.exceptions.WouldBlock:
                blocked = True
            timed_out = not await reader.wait_readable(0)
            with reader.watch_readable() as watcher:
                has_waiter = watcher.waiter(0) is not None
                watcher_ready = watcher.ready()
            reader._lock_r.release()
            data = reader.receive_some_nowait()
            return nowait is reader.NotReady, blocked, timed_out, has_waiter, watcher_ready, data

    nowait, blocked, timed_out, has_waiter, watcher_ready, data = run(main())
    assert nowait
    assert blocked
    assert timed_out
    assert has_waiter
    assert not watcher_ready
    assert data == b'x'
