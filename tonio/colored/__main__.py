import tonio.colored as tonio

from .._colored._repl import ColoredConsole, PyreplColoredConsole
from .._repl import main, namespace, use_pyrepl


console = PyreplColoredConsole if use_pyrepl() else ColoredConsole
main(console(namespace(tonio)), 'colored')
