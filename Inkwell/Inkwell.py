"""Inkwell for Fusion: illustration renders of the current view via headless Blender.
Entry point only: modules/ start in order and stop in reverse.

  modules/   the add-in (Python, runs in Fusion): ui.py owns the command, palette and jobs
  blender/   runs inside Blender: render.py (scene, render, composite), psdwriter.py
  assets/    palette/ (the HTML page) and icons/ (toolbar icons)
  native/    colorpicker.swift (macOS colour panel helper, built on first run)"""
import adsk.core

from .modules import log, ui

MODULES = [ui]


def run(context):
    try:
        for m in MODULES:
            m.start()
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
