import os
import threading

from .._streams import _Stream
from .._sync import Lock
from .._tonio import Fd as _Fd, ProcFd as _ProcFd, Waiter, WouldBlock, get_runtime
from .._types import Coro
from ..exceptions import ResourceBroken


class _FdImpl:
    @property
    def closed(self) -> bool:
        return self.fd == -1

    def close(self) -> None:
        if self.closed:
            return
        fd = self._drop()
        self._io_close()
        if fd != -1:
            os.close(fd)

    def __del__(self) -> None:
        self.close()


class Fd(_FdImpl, _Fd):
    __slots__ = []


class ProcFd(_FdImpl, _ProcFd):
    __slots__ = []


class FdStreamWatcher:
    __slots__ = ['_lock', '_arm', '_handoff']

    def __init__(self, lock, arm):
        self._lock = lock
        self._arm = arm
        self._handoff = None

    def __enter__(self):
        self._handoff = self._lock.acquire()
        return self

    def waiter(self, timeout: int | None = None) -> Waiter | None:
        if self._handoff is not None:
            return self._handoff.waiter(timeout)
        return self._arm(timeout)

    def ready(self) -> bool:
        return self._handoff is None and self._arm() is None

    def __exit__(self, *args):
        if self._handoff is None or not self._handoff.set():
            self._lock.release()


class FdStream(_Stream):
    def __init__(self, fd: int):
        self._fd = Fd(fd)
        self._lock_r = Lock()
        self._lock_w = Lock()
        self._lock_io = threading.Lock()

    def fileno(self) -> int:
        return self._fd.fd

    def send_all(self, data: bytes | bytearray | memoryview) -> Coro[None]:
        if self._fd.closed:
            raise RuntimeError('file closed')

        with self._lock_w.or_raise():
            with memoryview(data) as data:
                if not data:
                    return

                sent = 0
                while sent < len(data):
                    with data[sent:] as remaining:
                        while True:
                            if (waiter := self._fd._io_arm_w()) is not None:
                                yield waiter
                                continue

                            try:
                                with self._lock_io:
                                    sent += os.write(self._fd.fd, remaining)
                            except InterruptedError:
                                pass
                            except BlockingIOError:
                                self._fd._io_clear_w()
                            except BrokenPipeError as exc:
                                raise ResourceBroken from exc
                            except BaseException as exc:
                                raise exc
                            else:
                                break

    def receive_some(self, max_bytes: int | None = None) -> Coro[bytes]:
        max_bytes = max_bytes or 65536
        if self._fd.closed:
            raise RuntimeError('file closed')

        with self._lock_r.or_raise():
            while True:
                if (waiter := self._fd._io_arm_r()) is not None:
                    yield waiter
                    continue

                try:
                    with self._lock_io:
                        data = os.read(self._fd.fd, max_bytes)
                except InterruptedError:
                    pass
                except BlockingIOError:
                    self._fd._io_clear_r()
                except BaseException as exc:
                    raise exc
                else:
                    break

        return data

    def wait_readable(self, timeout: int | float | None = None) -> Coro[bool]:
        if timeout is None:
            while True:
                with self.watch_readable() as watcher:
                    if (waiter := watcher.waiter()) is None:
                        return True
                    yield waiter
        runtime = get_runtime()
        remaining = round(max(timeout, 0) * 1_000_000)
        deadline = runtime._clock + remaining
        while True:
            with self.watch_readable() as watcher:
                if (waiter := watcher.waiter(remaining)) is None:
                    return True
                if remaining == 0:
                    return False
                yield waiter
            remaining = max(deadline - runtime._clock, 0)

    def wait_writable(self, timeout: int | float | None = None) -> Coro[bool]:
        if timeout is None:
            while True:
                with self.watch_writable() as watcher:
                    if (waiter := watcher.waiter()) is None:
                        return True
                    yield waiter
        runtime = get_runtime()
        remaining = round(max(timeout, 0) * 1_000_000)
        deadline = runtime._clock + remaining
        while True:
            with self.watch_writable() as watcher:
                if (waiter := watcher.waiter(remaining)) is None:
                    return True
                if remaining == 0:
                    return False
                yield waiter
            remaining = max(deadline - runtime._clock, 0)

    def watch_readable(self) -> FdStreamWatcher:
        return FdStreamWatcher(self._lock_r, self._fd._io_arm_r)

    def watch_writable(self) -> FdStreamWatcher:
        return FdStreamWatcher(self._lock_w, self._fd._io_arm_w)

    def receive_some_nowait(self, max_bytes: int | None = None) -> bytes | type[_Stream.NotReady]:
        try:
            lock = self._lock_r.or_raise()
        except WouldBlock:
            return self.NotReady
        with lock:
            try:
                with self._lock_io:
                    return os.read(self._fd.fd, max_bytes or 65536)
            except BlockingIOError:
                self._fd._io_clear_r()
                return self.NotReady

    def try_receive_some(self, max_bytes: int | None = None) -> bytes:
        if (ret := self.receive_some_nowait(max_bytes)) is self.NotReady:
            raise WouldBlock('Not ready')
        return ret

    def close(self):
        with self._lock_io:
            self._fd.close()


def open_proc_fd(pid: int) -> ProcFd | None:
    try:
        return ProcFd(pid)
    except ProcessLookupError:
        return None
