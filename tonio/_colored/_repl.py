import ast
import inspect
import types
from _pyrepl.console import InteractiveColoredConsole

from .._repl import Console, PyreplConsole
from .._tonio import get_runtime
from ._ctl import spawn_blocking


class ColoredConsole(Console):
    def __init__(self, locals):
        super().__init__(locals)
        self.compile.compiler.flags |= ast.PyCF_ALLOW_TOP_LEVEL_AWAIT

    def runcode(self, code):
        func = types.FunctionType(code, self.locals)

        def make_task(done, out, checkpoint):
            async def glue():
                await checkpoint
                ret = await spawn_blocking(func)
                if inspect.iscoroutine(ret):
                    await ret

            async def wrapper():
                try:
                    await glue()
                except BaseException as exc:
                    out.append(exc)
                finally:
                    done.set()

            return wrapper(), checkpoint.abort

        return self._runstatement(make_task, get_runtime()._spawn_pyasyncgen)


class PyreplColoredConsole(PyreplConsole, ColoredConsole, InteractiveColoredConsole):
    pass
