"""Writes to Fusion's Text Commands window and keeps a ring buffer dev tooling reads over MCP
(see the fusion-addin skill, dev-loop.md)."""
import time, traceback
import adsk.core

BUFFER = []
MAX = 400


def _push(level, msg):
    line = '%s %s %s' % (time.strftime('%H:%M:%S'), level, msg)
    BUFFER.append(line)
    del BUFFER[:-MAX]
    try:
        adsk.core.Application.get().log('[Inkwell] ' + line)
    except Exception:
        pass


def debug(msg): _push('DEBUG', msg)
def info(msg): _push('INFO', msg)
def warn(msg): _push('WARN', msg)
def error(msg): _push('ERROR', msg + '\n' + traceback.format_exc())   # call inside except
