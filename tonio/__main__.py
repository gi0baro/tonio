import tonio

from ._repl import PyreplYieldConsole, YieldConsole, main, namespace, use_pyrepl


console = PyreplYieldConsole if use_pyrepl() else YieldConsole
main(console(namespace(tonio)), 'yield')
