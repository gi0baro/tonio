import ast
import code
import inspect
import linecache
import os
import signal
import sys
import threading
import types
from _pyrepl.console import InteractiveColoredConsole
from _pyrepl.main import CAN_USE_PYREPL
from _pyrepl.simple_interact import _get_reader, run_multiline_interactive_console

from ._ctl import spawn_blocking
from ._runtime import run
from ._scope import scope
from ._tonio import CancelledError, Waiter, get_runtime
from .signals import signal_receiver


_TOPLEVEL_YIELD_ERRORS = {"'yield' outside function", "'yield from' outside function"}


class Console(code.InteractiveConsole):
    STATEMENT_FAILED = object()

    def __init__(self, locals):
        super().__init__(locals, '<stdin>')
        self.interrupt = None

    def interrupt_reader(self):
        pass

    def _register(self, code):
        pass

    def _runstatement(self, make_task, spawn):
        done = threading.Event()
        out = []
        checkpoint = Waiter.checkpoint()
        task, cancel = make_task(done, out, checkpoint)
        self.interrupt = cancel
        try:
            spawn(task)
            done.wait()
        finally:
            self.interrupt = None
        if out:
            self._report(out[0])
            return self.STATEMENT_FAILED

    def _report(self, exc):
        if isinstance(exc, CancelledError):
            self.write('KeyboardInterrupt\n')
            return
        if isinstance(exc, SystemExit):
            raise exc
        tb = exc.__traceback__
        while tb is not None and tb.tb_frame.f_code.co_filename != self.filename:
            tb = tb.tb_next
        try:
            raise exc.with_traceback(tb)
        except BaseException:
            self.showtraceback()


class YieldConsole(Console):
    def __init__(self, locals):
        super().__init__(locals)
        self.compile.compiler.flags |= ast.PyCF_ONLY_AST

    def _wrap(self, tree, names):
        body = []
        for stmt in tree.body:
            if isinstance(stmt, ast.Expr):
                displayhook = ast.Attribute(
                    ast.Call(ast.Name('__import__', ast.Load()), [ast.Constant('sys')], []),
                    'displayhook',
                    ast.Load(),
                )
                stmt = ast.copy_location(ast.Expr(ast.Call(displayhook, [stmt.value], [])), stmt)
            body.append(stmt)
        if names:
            body.insert(0, ast.Global(names))
        fn = ast.FunctionDef(
            name='__tonio_repl__',
            args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
            body=body,
            decorator_list=[],
        )
        if tree.body:
            fn = ast.copy_location(fn, tree.body[0])
        module = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
        ns = {}
        exec(compile(module, self.filename, 'exec'), self.locals, ns)  # noqa: S102
        return ns['__tonio_repl__']

    def runcode(self, tree):
        try:
            try:
                symbol = 'exec' if isinstance(tree, ast.Module) else 'single'
                func = types.FunctionType(compile(tree, self.filename, symbol), self.locals)
            except SyntaxError as exc:
                if exc.msg not in _TOPLEVEL_YIELD_ERRORS:
                    raise
                probe = self._wrap(tree, [])
                names = [*probe.__code__.co_varnames, *probe.__code__.co_cellvars]
                func = self._wrap(tree, names)
                func.__code__ = func.__code__.replace(co_name='<module>', co_qualname='<module>')
        except SyntaxError, ValueError, OverflowError:
            self.showsyntaxerror(self.filename, source='\n'.join(self.buffer))
            return self.STATEMENT_FAILED

        self._register(func.__code__)

        def make_task(done, out, checkpoint):
            def glue():
                yield checkpoint
                ret = yield spawn_blocking(func)
                if inspect.isgenerator(ret):
                    yield ret

            def wrapper():
                try:
                    yield glue()
                except BaseException as exc:
                    out.append(exc)
                finally:
                    done.set()

            return wrapper(), checkpoint.unwind

        return self._runstatement(make_task, get_runtime()._spawn_pygen)


def use_pyrepl():
    if not CAN_USE_PYREPL or os.getenv('PYTHON_BASIC_REPL'):
        return False
    _get_reader()
    return True


class PyreplConsole:
    def interact(self, banner=None, exitmsg=None):
        if banner:
            self.write(f'{banner}\n')
        try:
            run_multiline_interactive_console(self)
        finally:
            if exitmsg:
                self.write(f'{exitmsg}\n')

    def interrupt_reader(self):
        reader = _get_reader()
        if reader.threading_hook is not None:
            reader.threading_hook.add('')

    def _register(self, code):
        linecache._register_code(code, '\n'.join(self.buffer), self.filename)

    def runsource(self, source, filename='<input>', symbol='single'):
        self.filename = filename
        try:
            tree = self.compile.compiler(
                source,
                filename,
                'exec',
                ast.PyCF_ONLY_AST,
                incomplete_input=False,
            )
        except SyntaxError, OverflowError, ValueError:
            self.showsyntaxerror(filename, source=source)
            return False
        if tree.body:
            *_, last_stmt = tree.body
        for stmt in tree.body:
            wrapper = ast.Interactive if stmt is last_stmt else ast.Module
            the_symbol = symbol if stmt is last_stmt else 'exec'
            item = wrapper([stmt])
            try:
                code = self.compile.compiler(item, filename, the_symbol)
            except SyntaxError, OverflowError, ValueError:
                self.showsyntaxerror(filename, source=source)
                return False
            if code is None:
                return True
            if not isinstance(code, ast.AST):
                self._register(code)
            result = self.runcode(code)
            if result is self.STATEMENT_FAILED:
                break
        return False


class PyreplYieldConsole(PyreplConsole, YieldConsole, InteractiveColoredConsole):
    pass


def namespace(module):
    return {'tonio': module, '__name__': '__main__', '__builtins__': __builtins__}


def repl(console, banner):
    def on_sigint():
        with signal_receiver(signal.SIGINT) as sigs:
            for ev in sigs:
                yield ev
                if (interrupt := console.interrupt) is not None:
                    interrupt()
                else:
                    console.interrupt_reader()

    def interact():
        try:
            console.interact(banner=banner, exitmsg='exiting tonio REPL...')
        except SystemExit as exc:
            return exc.code

    with scope() as session:
        session.spawn(on_sigint())
        status = yield spawn_blocking(interact)
        session.cancel()
    yield session()
    return status


def main(console, flavour):
    instructions = {
        'yield': ('yield', 'import tonio'),
        'colored': ('await', 'import tonio.colored as tonio'),
    }
    instruction, import_statement = instructions[flavour]
    banner = (
        f'tonio REPL {sys.version} on {sys.platform}\n'
        f'Use "{instruction}" directly instead of "tonio.run()".\n'
        'Type "help", "copyright", "credits" or "license" for more information.\n'
        f'>>> {import_statement}'
    )
    status = run(
        repl(console, banner),
        signals=[signal.SIGINT],
        blocking_threadpool_idle_ttl=3600,
    )
    sys.exit(status)
