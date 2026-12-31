from types import CoroutineType

from .._tonio import CancelledError, PyAsyncGenScope as _Scope, get_runtime


class Scope(_Scope):
    def spawn(self, coro):
        async def inner(waiter):
            try:
                await waiter
            except CancelledError:
                if isinstance(coro, CoroutineType):
                    coro.close()
                raise
            await coro

        async def wrapper(event, waiter):
            try:
                await inner(waiter)
            except CancelledError:
                pass
            except BaseException as exc:
                raise exc
            finally:
                event.set()

        if wrapped_coro := self._track(wrapper):
            get_runtime()._spawn_pyasyncgen(wrapped_coro)

    async def __aenter__(self):
        if not self._incr(0, False):
            raise RuntimeError('Cannot enter the same scope multiple times.')
        return self

    async def __aexit__(self, exc_type, exc_value, exc_tb):
        if exc_type is CancelledError:
            self.cancel()
        self._incr(1, exc_type is not None)
        waiter = self._exit()
        await waiter


def scope(cancel_on_exc: bool = False):
    return Scope(cancel_on_exc)
