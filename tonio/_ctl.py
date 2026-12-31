import threading
from typing import Any, Callable, Iterable, ParamSpec, TypeVar

from ._events import Event, Waiter
from ._scope import Scope
from ._sync import Barrier
from ._tonio import CancelledError, Result, get_runtime
from ._types import Coro


_T = TypeVar('_T')
_Params = ParamSpec('_Params')
_Return = TypeVar('_Return')


class _Spawn:
    __slots__ = []

    @staticmethod
    def __call__(*coros: Coro[Any]) -> Coro[Any]:
        barrier = Barrier(len(coros) + 1)
        res = Result(len(coros))
        errs = []

        def wrapper(idx, coro, barrier):
            try:
                ret = yield coro
                res.store(ret, idx)
            except Exception as exc:
                errs.append(exc)
            finally:
                barrier.ack()

        for idx, coro in enumerate(coros):
            get_runtime()._spawn_pygen(wrapper(idx, coro, barrier))

        def join():
            yield barrier.wait()
            if errs:
                raise ExceptionGroup('SpawnExceptionGroup', errs)
            return res.fetch()

        return join()

    @staticmethod
    def without_results(*coros: Coro[Any]) -> Coro[None]:
        barrier = Barrier(len(coros) + 1)
        errs = []

        def wrapper(coro, barrier):
            try:
                yield coro
            except Exception as exc:
                errs.append(exc)
            finally:
                barrier.ack()

        for coro in coros:
            get_runtime()._spawn_pygen(wrapper(coro, barrier))

        def join():
            yield barrier.wait()
            if errs:
                raise ExceptionGroup('SpawnExceptionGroup', errs)

        return join()

    @staticmethod
    def without_tracking(*coros: Coro[Any]):
        for coro in coros:
            get_runtime()._spawn_pygen(coro)


spawn = _Spawn()


def select(*coros: Coro[Any] | Waiter) -> Coro[Any]:
    scope = Scope()
    sentinel = Event()
    res = Result()
    runtime = get_runtime()

    def tracked(coro):
        def inner(waiter):
            yield waiter
            return (yield coro)

        def wrapper(event, waiter):
            try:
                ret = yield inner(waiter)
                res.store((False, ret))
            except CancelledError:
                pass
            except Exception as exc:
                res.store((True, exc))
            finally:
                event.set()
                sentinel.set()

        return wrapper

    try:
        with scope:
            for coro in coros:
                runtime._spawn_pygen(scope._track(tracked(coro)))
            yield sentinel.waiter(None)
            is_err, ret = res.fetch()
            scope.cancel()
    finally:
        yield scope()

    if is_err:
        raise ret
    return ret


def spawn_blocking(fn: Callable[_Params, _Return], /, *args: _Params.args, **kwargs: _Params.kwargs) -> Coro[_Return]:
    ctl, event, res = get_runtime()._spawn_blocking(fn, *args, **kwargs)
    try:
        yield event.waiter(None)
    except CancelledError as exc:
        ctl.abort()
        err, val = res.fetch()
        if err is None:
            raise exc
        if err is True:
            raise val
        return val
    err, val = res.fetch()
    if err is None:
        ctl.abort()
        yield event.waiter(None)
        err, val = res.fetch()
    if err is True:
        raise val
    return val


def block_on(coro: Coro[_T]) -> _T:
    ev = threading.Event()
    res = Result()

    def wrapper():
        try:
            ret = yield coro
            res.store((False, ret))
        except Exception as exc:
            res.store((True, exc))
        finally:
            ev.set()

    spawn.without_tracking(wrapper())
    ev.wait()
    err, val = res.fetch()
    if err:
        raise val
    return val


def map(fn: Callable[[_T], _Return], /, xs: Iterable[_T]) -> Coro[list[_Return]]:
    tasks = [fn(x) for x in xs]
    ret = yield spawn(*tasks)
    if len(tasks) == 1:
        return [ret]
    return ret


def map_blocking(fn: Callable[[_T], _Return], /, xs: Iterable[_T]) -> Coro[list[_Return]]:
    tasks = [spawn_blocking(fn, x) for x in xs]
    ret = yield spawn(*tasks)
    if len(tasks) == 1:
        return [ret]
    return ret


def as_completed(*coros: Coro[Any]):
    targets = [(Event(), Result()) for _ in range(len(coros))]
    glues = list(reversed(targets))

    def wrapper(coro):
        ret = yield coro
        event, res = glues.pop()
        res.store(ret)
        event.set()

    def loader(event, res):
        yield event.waiter(None)
        return res.fetch()

    spawn.without_tracking(*[wrapper(coro) for coro in coros])

    for event, res in targets:
        yield loader(event, res)
