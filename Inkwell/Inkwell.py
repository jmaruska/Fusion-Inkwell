"""Inkwell for Fusion: illustration renders of the current view via headless Blender.
Entry point only: modules/ start in order and stop in reverse.

  modules/   the add-in (Python, runs in Fusion): ui.py is the palette, renders.py a render
  blender/   runs inside Blender: render.py is the entry point
  assets/    palette/ (the HTML page) and icons/ (toolbar icons)
  native/    colorpicker.swift (macOS color panel helper, built on first run)"""
import adsk.core

from .modules import bridge, capture, frame, log, picker, pull, renders, ui

MODULES = [frame, capture, picker, pull, renders, ui, bridge]     # bridge stops first: no more events


def run(context):
    try:
        for m in MODULES:
            m.start()
        log.info('started')
    except Exception:
        log.error('Inkwell failed to start')
        adsk.core.Application.get().userInterface.messageBox(
            'Inkwell failed to start. See the Text Commands window for details.')


def stop(context):
    for m in reversed(MODULES):
        try:
            m.stop()
        except Exception:
            log.error('stopping %s failed' % m.__name__)
    log.info('stopped')
