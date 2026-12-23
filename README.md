# Inkwell for Fusion

Illustration renders of the current Fusion view, made in headless [Blender](https://www.blender.org):
**true ambient occlusion** (Rhino Arctic style), **toon lines**, bold outlines, flat or Fusion-shaded
color, graphic highlights and emissive glow. It writes a PNG and, optionally, a **layered PSD**
with real blend modes, for finishing in Photoshop.

Made for technical and product illustration, slide-ready cutouts and inputs for image-generation
post-processing. (Formerly *NPRender*.)

## Requirements
- Autodesk Fusion (made and tested on a Mac; Windows is supported in the code but untested. *Pull look* from an open Photoshop document and the native color picker are Mac only)
- Blender 5.x (auto-detected in `/Applications` or `C:\Program Files\Blender Foundation`; set a path in Output > Settings otherwise).
  The first render with a new Blender version takes a few minutes while Blender prepares its GPU kernels.
- Optional, Mac: Xcode Command Line Tools for the fast native color picker (built automatically); Photoshop for *Pull look*

## Install
1. Clone this repo.
2. In Fusion: **Utilities > Add-Ins > Scripts and Add-Ins**, click **+** next to *My Add-Ins*, and pick the `Inkwell` folder inside the repo.
3. Run it, then click **Inkwell** in the Add-Ins panel to open the palette.

## Render and Update
| Button | What it does |
|---|---|
| **Render** | Exports the visible geometry and camera, builds the Blender scene and renders. |
| **Update** | Uses the last export with the current view, checkboxes and settings: no geometry export. It redoes only what the change affects: the image (light, AO strength, samples, denoise), the toon lines (widths, intersections, crease angle), both (a new view), or just the composite (shadow blend and color, highlight, glow, flat mix, colors, opacities, background, format). The button that fits is the solid one: a warning shows when the model has changed since the export, and Render takes over. After a cancelled or failed Render, Update does a full render. |

## The palette
Six tabs. The middle four match the per-part checkboxes on the Parts tab.

| Tab | Settings |
|---|---|
| **Parts** | The assembly tree with Toon / AO / Color / Bold checkboxes per component (the column headers jump to each tab). |
| **Toon** | Detail line width, silhouette weight (× heavier outlines), line color and opacity, intersection lines, crease angle; Fusion's visible edges (Fusion color source). |
| **AO** | Exposure, key light, AO strength, bounce light, mesh smoothing; ground shadow (auto or fixed height, ground bounce). |
| **Color** | Source: **Flat** appearance colors or **Fusion**'s shaded viewport, with *Flat color %* to mix the two. Looks (see below), shadow blend (Multiply / Linear Burn / Color Burn mix), shadow tint, local color and hue shift, the key-light **highlight** (size, softness, opacity, color), emissive glow. *Pull look* brings the look of an Inkwell PSD back (see PSD layers). |
| **Bold** | Bold outline width, color and opacity; the assembly stroke (outside outline of everything) with its own width, color and opacity. |
| **Output** | Aspect (Viewport, 16:9, 3:2, 4:3, 1:1, 4:5, 9:16: the viewport dims what's outside the frame), size (viewport × scale or custom width), format (PNG or PNG + PSD layers), background, samples, denoise; output folder, open when done, Blender path, clear cache. |

**Looks:** the built-in ones set the shadow blend and shadow color only. **Save as** stores everything that
shapes the picture (color source, shadows, lines, outlines, highlight, glow, light), the same settings a
PSD carries; not the framing, size, ground height or per-part checkboxes.

### Per-part flags
| Flag | On | Off |
|---|---|---|
| Toon | Toon lines | No lines; still hides lines behind it |
| AO | Ambient-occlusion shading | Flat, unlit |
| Color | Appearance color, textures and decals in the color layer | White |
| Bold | Bold outline around this component's subtree **as one shape** | — |

Toon / AO / Color cascade to children; Bold doesn't (bold on a subassembly outlines the group).
Flags are stored in the document (an `Inkwell` attribute on the root component; files from the
NPRender days are still read).

## PSD layers
Bottom to top: Background, Color, Shadow - Multiply, Shadow - Linear Burn, Shadow - Color Burn (the
blend mix values as opacities), Highlight, Emissive glow, Emissive, Toon lines, Translucent lines,
Bold outlines, Assembly stroke, and a hidden *Inkwell composite (reference)*. Photoshop stacks the
three shadow modes where Inkwell mixes them side by side, so the stack can differ slightly from the PNG (about 1% on average in tests, most
where shadows are deepest).
With the Fusion color source, Color is two layers: Fusion shading and Flat color.

Highlight, lines, outlines and the assembly stroke are **Solid Color fill layers** with a mask:
double-click the swatch to recolor them. The PSD also stores Inkwell's look settings (File Info >
Instructions).

**Pull look** (Color tab) restores that stored look, plus any opacities, fill colors and visibility
you changed in Photoshop. It reads the front Photoshop document, unsaved changes included; if there
isn't one it asks for a file, and the folder button always does. Files are read directly, without
Photoshop. Not read back: Color Overlay effects, adjustment layers and painted changes.

## How it works
- `modules/exporter.py` tessellates visible bodies (Fusion's own mesher, 20° normal deviation), mesh
  bodies, decals and appearance textures; writes `scene.json` / `scene.bin` and the camera.
- `blender/render.py` runs the job. `build.py` makes the scene (welded meshes, white AO shading, color /
  highlight / emissive AOVs) for Cycles (sky light only = true AO, plus a soft camera-relative key);
  `lines.py` renders the Line Art strokes in their own pass; `composite.py` puts the picture together in
  numpy, on every CPU core (`parallel.py`): color base, shadow blend, highlight, glow, lines, bold outlines and background; `psdwriter.py`
  writes the PSD. The image uses the GPU and the toon lines the CPU, so the lines run at the same time, in a
  second Blender. Both are kept, so an Update remakes only the half its changes affect.
- Framing: the render is a centered crop of the viewport with the chosen aspect, never anything
  beyond the screen edges. Orthographic frame height = `viewExtents`; perspective vertical FOV =
  `perspectiveAngle`.
- Fusion color: the viewport is captured in plain Shaded with Fusion's own AO switched off; Selection
  Filters are switched off while the cursor is over the palette so clicks can't highlight parts.

Settings, looks and caches live in `~/Library/Application Support/Autodesk/Inkwell`
(Windows: `%APPDATA%\Autodesk\Inkwell`); an old `NPRender` folder there is moved over once.

## Roadmap
- Separate passes (depth, normals, ID mask) for image-generation guidance
- magentai hand-off
- Sketchy / tapered line styles (in the code, `line_fx` in `blender/lines.py`, hidden: not good enough yet)
- Section analysis / clipping planes

## Development
- Logs: `[Inkwell]` lines in Fusion's Text Commands window; the last 400 are in `modules/log.py` `BUFFER` (readable over Fusion's MCP server).
- Debugging: `.vscode/launch.json` attaches to Fusion on port 9000.
- Tests: `python3 -m unittest discover tests` from the repo root (needs numpy): PSD write / read, Pull look, the Blender job.
- Structure follows the `fusion-addin` skill:
  ```
  Inkwell/
    Inkwell.py, Inkwell.manifest   entry point: starts and stops modules/
    modules/    the add-in (Python, runs in Fusion):
                ui (the palette and its actions), state (what it shows), toolbar (the button and its pin),
                bridge (messages to the palette, event handlers)
                renders (a render, click to picture), model, exporter, capture (Fusion shading), job (Blender)
                frame (framing overlay), picker (colors), pull + psdread (Pull look), prefs, selguard, log
    blender/    runs inside Blender: render.py (entry point), context (job, camera, color helpers),
                build (scene), lines, composite, parallel, psdwriter
    assets/     palette/ (the HTML page; weave.css holds every color token), icons/
    native/     colorpicker.swift (macOS color panel helper, built on first run)
  ```
