"""Writes to Fusion's Text Commands window and keeps a ring buffer dev tooling reads over MCP
(see the fusion-addin skill, dev-loop.md). Safe from any thread: Fusion's API isn't, so lines logged
on a background thread go to the buffer at once and to the window with the next main-thread line."""
import threading, time, traceback
import adsk.core

BUFFER = []
MAX = 400
_MAIN = threading.get_ident()        # this module is imported on Fusion's main thread
_waiting = []


def _push(level, msg):
    line = '%s %s %s' % (time.strftime('%H:%M:%S'), level, msg)
    BUFFER.append(line)
    del BUFFER[:-MAX]
    _waiting.append(line)
    if threading.get_ident() != _MAIN:
        return
    while _waiting:
        try:
            adsk.core.Application.get().log('[Inkwell] ' + _waiting.pop(0))
        except Exception:
            pass


def debug(msg): _push('DEBUG', msg)
def info(msg): _push('INFO', msg)
def warn(msg): _push('WARN', msg)
def error(msg): _push('ERROR', msg + '\n' + traceback.format_exc())   # call inside except
