# pxdlib (Alpha 0.0.4)

A (reverse-engineered) library intended for deciphering and manipulating the `.pxd` files used by the image editor [Pixelmator Pro].

Grab Python 3.6 or above and `pip install pxdlib`!

Documentation exists for the [API], and a much longer set of documentation exists for the [reverse-engineering] of the `.pxd` format.

[Pixelmator Pro]: https://pixelmator.com/pro/
[API]: https://github.com/yunruse/pxdlib/blob/production/docs/api/readme.md
[reverse-engineering]: https://github.com/yunruse/pxdlib/blob/production/docs/pxd/readme.md

`pxdlib` can be used for a variety of purposes. For example, its first use case was to automagically manipulate coordinates, a little like:

```python
from csv import reader
from pxdlib import PXDFile

x0, y0 = 50, 100

COORDS = dict()
with open('data.csv') as f:
    for name, x, y in reader(f):
        COORDS[name] = x0 + float(x), y0 + float(y)

with PXDFile('graph.pxd') as pxd:
    for l in pxd.all_layers():
        if l.name in COORDS:
            l.position = COORDS[l.name]

# The file is now saved and modified!
```

## What it can and can't do today

`pxdpro` (the second package in this repository) was written against 100 real
Pixelmator Pro 3.x–5.x documents, and every claim below was checked by editing
a document, reopening it headlessly in Pixelmator Pro 5.0, exporting to PNG and
diffing pixels against the export of the unedited file. An untouched round-trip
exports **0** differing pixels, and any file the app itself re-saves carries a
fixed **708**-pixel HEVC tile re-encode — so anything above 708 is a real visual
change, and 0 means the edit did not render.

| | works? | measured |
| --- | :--: | --- |
| Read every layer: geometry, opacity, blend, flags, styles, gradients, strokes, masks, text, adjustments, effects | ✅ | 727 layers across 100 documents, 0 mismatches vs pxdlib's reader |
| Modify a layer: position, size, rotation, opacity, blend mode, visible, locked, name | ✅ | render-verified |
| Vector fill (solid, linear/radial gradient), stroke width/type/position, shape geometry, `cornerRadius` | ✅ | moved vector: 1,405,840 px (18% of canvas) |
| Text content, preserving font and paragraph attributes | ✅ | 67,924 px (0.9%) |
| Colour adjustments on an existing layer | ✅* | Black & White off: 3,536,655 px of 14,745,600; back on: 2,595,503 |
| Masks: toggle an existing mask on and off | ✅ | render-verified |
| Masks: create one from a vector shape layer | ✅ | 0 px at flags 144/145/272 → 525,612 px at 273, 826,632 at 337 |
| Masks: create one from a raster image layer | ✅ | 525,650 px at 337; the same file with the mask row deleted exports 0 px |
| Duplicate a layer of any type | ✅ | raster duplicate moved: 3,328,709 px (43%) |
| Groups | ✅ | rows created and accepted by the app |
| Inspect: canvas, writing app, thumbnail, tile list, guides, versions | ✅ | — |
| Raster pixels (read or write) | ❌ | tiles are HEIF/HEVC in a `PTBitmapBuffer__` container with an embedded ICC profile |
| Create a raster or vector layer | ❌ | the row loads, but no pixel payload can be produced from scratch |
| Create an adjustment layer | ⚠️ | the app accepts and lists the row, and it reads back with its knobs set — but it never repaints (0 px) |
| Delete a layer | ❌ | not exposed yet |

\* honoured per document, not per edit: the same Fade write renders in one file
and does nothing in another, so a batch run needs a per-document render check.

A mask is an ordinary layer carrying the mask flag, parented to the layer it
clips and filed at the `index_at_parent` sentinel 32767 (a handful of the
sampled masks sit at 32768-32771). Measured across the corpus: **80 mask rows
in 34 documents, 66 of them vectors** (14 rasters), attached to raster layers
78 times and to groups twice. Two things decide whether one of those rows
actually clips:

- **the flag word.** Bit 4 is the mask flag; bit 8 is a companion bit that
  every mask in the corpus sets and that no other row in the corpus sets; bit 0
  is visibility.
  The app ignores a mask that is missing bit 8 or the visible bit: on a copy of
  one test document flags 144, 145 and 272 exported **pixel-identical** to the
  unmasked baseline. The words that do clip were each exported twice: a vector
  mask on a raster layer moved 525,612 px at 273 and 826,632 px at 337, and a
  raster mask moved 525,650 px at 337 — whose control, the same file with the
  mask row deleted, exported exactly 0 px, so the row alone is the difference.
  Real masks are 273 (49), 337 (22), 336 (6) or 272 (3); left alone,
  `mask_with` writes the word that matches the kind of the new row — 273, the
  commonest vector word, or 337 (273 plus the raster bit) for a raster mask.
- **the shape payload.** A fresh vector mask has to carry `shape-shapeData` and
  `styles-data` the way 66 of the 80 real ones do, plus `maskType` — whose
  bytes pxdlib's `SI16` entry already reproduces exactly. `Document.mask_with`
  copies all of that from the source layer.

Four pxdlib bugs stood in the way, all fixed here:

- `is_mask = True` raised `AttributeError` on a parentless layer, because the
  setter read `self.parent.mask` while `.mask` is a `Layer` property;
- the same setter referenced an undefined `val` instead of its `masked`
  parameter, so any call that got that far died anyway;
- `copyto(parent, asmask=True)` could not set the flag at all: it forwarded
  `asmask` positionally into `_copyto`'s third parameter, so it landed in
  `keep_index`;
- and the type and parent rules contradicted the format: the setter allowed only
  `RasterLayer` masks hiding under a group, where in reality a mask clips a
  raster layer almost every time and is a vector layer in most cases.

There is no invert flag in the file. The app's own scripting offers `mask …
from: file` with a scale mode and a mask mode, plus `unmask`, which is the
practical route for masking from an image.

One note on the counts quoted above and in `pxdpro/README.md`: the sample corpus
is a live set of documents that get opened and re-saved in Pixelmator Pro while
this work continues, so a re-run of the census moves the totals by a layer or
two. The shape of the data is the stable part — which rows carry which keys and
which flags — and that is what the code and the claims are built on.

## Development

As `pxdlib` is available on PyPI, it will be updated in `production` only when a new version is available.

The reverse-engineering document, however, will be kept up-to-date in `production` as behaviour is confirmed.

## What can't pxdlib do?

The following are future goals:

- a much better file API, which doesn't just operate in-place,
- raster layers are accessible in a format which is compatible with a good raster-manipulating API;
- vector layers are fully modifiable;
- text layers can be modified, at least with the common formatting capabilities;
- all effects and filters are documented and available;
- layers can be created and destroyed;
- the above is all formally tested;
- actually being kept 100% up-to-date;
- backwards compatibility

For the last three years of the format, see [`pxdpro/`](pxdpro/README.md): a
document-level API written against 100 real Pixelmator Pro 3.x–5.x documents and
verified by exporting them with Pixelmator Pro 5.0 and diffing the PNGs. It
closes most of the list above (styles, strokes, masks, shape geometry, text
content, colour adjustments, the new blob kinds and payload versions, ZIP
containers, duplication), and it records where the format still refuses to
cooperate — raster pixel data, and layers that load correctly but never
repaint. The table above is the short version; `pxdpro/README.md` has the
measurements behind each line.

Thankfully Pixelmator is pretty backwards-compatible, so the basic automation tools – toggling visibility, moving items around – should probably work forever. Maybe.

A changelog is available [here](https://github.com/yunruse/pxdlib/blob/production/docs/changelog.md).
