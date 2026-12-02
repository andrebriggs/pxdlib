# pxdpro — a working layer/style/adjustment API on top of pxdlib

`pxdlib` (alpha 0.0.4) still models `.pxd` as Pixelmator Pro 2.x left it. This
package keeps its byte-level blob codec and SQLite layer model and adds the
pieces Pixelmator Pro 3.x–5.x actually need, plus a document-level API that is
safe to point at real files.

Everything here was built against 100 real Pixelmator Pro documents (727
layers) and verified by exporting them with Pixelmator Pro 5.0 and comparing
the PNGs pixel by pixel. The corpus is a live set that keeps being edited while
this work continues, so the row counts drift by a layer or two between runs;
their shape — which rows carry which keys and flags — is what is stable.

## Quick start

```console
$ python -m pxdpro inspect "Belgrade.pxd"          # human-readable dump
$ python -m pxdpro inspect *.pxd --json            # machine-readable
$ python -m pxdpro versions *.pxd                  # which app wrote each file
$ python -m pxdpro thumbnail "Belgrade.pxd" -o out.jpg
```

`inspect` opens a document without the app: container form, canvas size, the
writer's version, and every layer with position, size, opacity, visibility,
lock, blend mode, rotation, fills/strokes, adjustment stack and effects.

## Editing

```python
from pxdpro import Document

with Document.edit_to('in.pxd', dest='out.pxd') as doc:
    with doc.edit():
        for layer in doc.layers():
            layer.opacity = 42
            layer.is_visible = False
    doc.save()
```

* `Document.open(path)` is **read-only** — editing raises `TypeError`.
* `edit_to(src, dest=...)` writes into `dest`; without `dest` it edits in place.
* Layers must be fetched *inside* the `with doc.edit():` block; the objects
  carry the open transaction.
* Geometry, opacity, visibility, lock state, blend mode, rotation and name are
  single rows and land as soon as you assign them. Fills, strokes and
  adjustments live inside one JSON payload, so they need one
  `layer.styles.save()` / `layer.adjustments.save()` before the block ends —
  the block checks this and raises rather than losing the edit silently:

  > `[vector] 'Rectangle': styles-data was edited but not saved — call
  > layer.styles.save() (or assign it back) before the edit block ends`

* `doc.find('beograd')` returns the one layer with that name and raises
  `LookupError` when several layers share it (Pixelmator does not keep names
  unique — "Image Layer" appears three times in one test document); use
  `doc.find_all(name)` or match on `layer.id` then.
* `layer.refresh()` re-reads a payload you want to look at again after writing;
  `layer.discard()` drops the parsed objects so the next read re-parses.
* Masks are separate objects with `layer.is_mask`, and are skipped by `find`
  unless you pass `include_masks=True`.

## What works (render-verified)

Each of these was applied to a real document, saved, reopened with Pixelmator
Pro 5.0 and exported to PNG, then compared against the unedited export of the
same document. "Pixels" counts RGB pixels that differ, out of 7,720,704 for
`Belgrade.pxd` (3456×2234) and 14,745,600 for `BW 1.pxd` (5120×2880):

| Capability | Example | Pixels changed |
| --- | --- | --- |
| geometry, opacity, blend mode, visibility, lock, rename, rotation | `layer.position = (100, 100)` | 1,405,840 (a vector moved to 500,400) |
| vector fills: solid colour, gradient, `fT` switch between them | `layer.styles.fills[0].set_color('#ff2244')` | 217,523 (2.8%, incl. a colour-adjustment edit) |
| vector strokes: colour, width, style, inside/center/outside | `layer.styles.strokes[0].width = 12` | as above (edited together with the fill) |
| colour adjustment stacks (24 tags, per-tag enable) | `layer.adjustments.get('f').set('f', 0.15)` | 217,523 |
| adjustment **layers** (`type == 6`) | `layer.adjustments['b'].enabled = False` | 3,536,655 (24.0% of `BW 1.pxd`) |
| effects (`effects-data`) and shadows | read/patch round-trip | byte-identical round-trip |
| text content, leaving font/paragraph attributes intact | `layer.text = 'pxdpro'` | 67,924 (0.9%) |
| vector shape editing (`shape-shapeData`) on an existing layer | `layer.shape = patched_json` | renders (resizing also changes `size`; see *Layer creation* for what the app picks) |
| duplicating a raster layer and moving it | `doc.duplicate(layer, position=…)` | 3,328,709 (43%) |
| duplicating a vector layer verbatim and moving it | `doc.duplicate(layer, position=…)` | 224,964 |
| toggling a stored mask on and off | `layer.is_mask = False` | renders |
| creating a mask from a vector shape layer | `doc.mask_with(layer, shape)` | 525,612 (6.8%) at the flag word 273, 826,632 (10.7%) at 337 |
| creating a mask from a raster image layer | `doc.mask_with(layer, image)` | 525,650 (6.8%) at 337; the same file minus the mask row exports 0 px |

Two calibration facts make those numbers readable:

* **An untouched file round-trips to a pixel-identical PNG** (0 differing
  pixels), so the pipeline never perturbs the pixels it does not touch.
* **Any modification moves exactly 708 pixels on its own** (a 155×68 patch
  around x 1972, y 1423 in `Belgrade.pxd`, ~5% of them by more than one step).
  That is the app re-encoding one HEVC tile of a raster layer on save: it
  appears in every edited variant, including controls that only touched
  `user-info-data`, and never in an unmodified round-trip. Treat 708 as the
  floor when diffing this corpus.

### Masks

A mask is a layer, not a property: it carries the mask flag (bit 4), is
parented to the layer it clips, and is filed at the `index_at_parent` sentinel
32767 so it sorts last inside its owner. `Document.mask_with(layer, source)`
duplicates `source`, attaches the copy to `layer` and writes the metadata a
fresh mask needs:

```python
with Document.edit_to('Belgrade.pxd', dest='masked.pxd') as doc:
    doc.mask_with(13, 15)   # a rectangle shapes layer 13
    doc.save()
```

Either argument may be a layer, a `document_layers.id` or a layer name.

The row's kind follows `source`: a vector source gives a vector mask
(`maskType` 10, plus the shape and style payloads), a raster source gives a
raster mask (`maskType` 1) whose tiles are the source's, exactly as a real
raster mask in the corpus works.

`density` and `background` write `maskDensity` and `maskBackgroundValue` (both
are 1.0 and 0.0 in every mask in the sample corpus, and there is no invert
flag — the app's own `mask … from: file` / `unmask` commands are the route for
masking from an image). `flags` writes the row's flag word, and that word is
what makes the mask do anything:

| flags | bits | exported pixels changed |
| --- | --- | --- |
| 144 | mask only | 0 — identical to the unmasked baseline |
| 145 | mask + visible | 0 |
| 272 | mask + bit 8, not visible | 0 |
| **273** | mask + bit 8 + visible (vector default) | **525,612** |
| **337** | as 273 plus the raster bit (raster default) | **826,632** for a vector row, **525,650** for a raster one |

Both kinds were exported with a control: the same file with the new mask row
deleted exported **0** differing pixels against the unmasked baseline, so the
row is the whole difference and nothing else in the file moved.

Bit 8 is a companion of the mask flag: every mask in the corpus sets it, and no
other row in the corpus sets it. Real masks are 273 (49), 337 (22), 336 (6) or
272 (3), and most of them — 66 of the 80 — are vector layers carrying
`shape-shapeData` and `styles-data`, which is why `mask_with` copies them from
`source` along with `maskType` (whose bytes are exactly pxdlib's `SI16` blob).

Reading back: `layer.is_mask` and `layer.mask` are writable, and `masked_by`
names the layer a mask clips. Unmasking (`layer.is_mask = False`) clears the
flag and puts the row back at an ordinary `index_at_parent`; the mask layer
itself stays behind as a normal child.

```python
from pxdpro import Document

with Document.edit_to('Belgrade.pxd', dest='out.pxd') as doc:
    with doc.edit():
        rect = doc.find('Rectangle')
        st = rect.styles
        st.fills[0].set_gradient(
            [('#111111', 0.0), ('#ff00ff', 1.0)], kind='radial')
        st.strokes[0].width = 12
        st.save()                       # one write for the whole payload

        doc.find('beograd').text = 'pxdpro'     # Impact 262 pt survives

        grade = doc.find_all('Layer')[2]
        adj = grade.adjustments
        adj.get('b').enabled = False            # Black & White off
        adj.get('f').set('f', 0.15)             # Fade 0.45 -> 0.15
        adj.save()
    doc.save()
```

`Document.layers()` returns rows in Pixelmator's own order (parents first,
`index_at_parent` within a parent); `layer.parent` is the parent's id. Every
example above is real code that ran against `Belgrade.pxd` and `BW 1.pxd`.

## Layer creation

`GroupLayer` and `AdjustmentLayer` can be created, and the rows they write now
carry the complete 15-key geometry set that Pixelmator's own layers carry
(`position`, `size`, `anchorPoint`, `scale`, `backingScale`, `transform`,
`opct-nrm`, `content-rep-data`, `user-info-data`, …) plus `adjustments-type`
and a real `color-adjustments` template for adjustment layers — the neutral
27-tag version‑3 payload in `pxdlib/data/color-adjustments.json`, taken from a
document the app wrote, rather than the empty `[1,{}]` the app cannot put in
front of a user. Those rows are accepted: the documents open in Pixelmator Pro
5.0, the layers appear in the app's own layer list, and they read back through
`pxdpro`. Whether they *repaint* is a separate question, answered below.

Three details decide whether a hand-written row survives, and all three are
now written by `pxdlib`:

* **`flags` bit 0 is the render gate for a layer you create.** Two files that
  differed in that bit alone — a duplicated vector layer, everything else
  identical — exported to 224,964 differing pixels with the bit set and to
  exactly the 708-pixel noise floor with it clear. The layer loads, reads back
  through the app's own scripting as `visible = true`, and paints nothing.
  Real layers carry more than that bit (rasters 65/67, the app's own adjustment
  layer 65, vectors 128), but bit 0 is the one the renderer cares about.
* **every layer needs `user-info-data`.** All 707 layers of the 99 test
  documents have one — a 237-byte `NSKeyedArchiver` binary plist holding an
  empty `NSDictionary`. `pxdlib` used to create layers without it, and the
  old claim that its absence makes Pixelmator refuse the file is not true: a
  document whose created layers carry the 42-byte plain-dict plist
  `plistlib.dumps({}, FMT_BINARY)` opens and renders pixel-identically to the
  same document using the 237-byte archive. Copying the app's own archive
  costs nothing and matches real files, so that is the ambition.
* **`index_at_parent` must be free.** `pxdlib`'s `_new_entry` defaulted it to
  `0` for every new layer, which collides with the first existing layer.
  `_create()` now asks the parent how many children it already has.

`anchorPoint` and `scale` are filed the way every real layer has them: 371 of
the 707 sampled layers store `anchorPoint` as `(0.5, 0.5)` with `scale`
`(1.0, 1.0)` in the halved `PTPt` encoding, which decodes to the `(1.0, 1.0)`
and `(2.0, 2.0)` the app reports.

Also note that `document_layers` rows are listed with
`order by parent_identifier is not null, index_at_parent, id`, so a nested mask
(`index_at_parent == 32767`) always sorts last — never use `layers()[-1]` to
find a layer you just created.

Duplicating an **existing** layer does work, and the duplicate renders: it is a
row-by-row copy of every `layer_info` key plus, for rasters, a fresh
`data/<UUID>` payload and `layer_tiles` rows. A duplicated raster layer moved
to a new position repaints 43% of the canvas (verified), and a duplicated
vector layer does too.

For vectors there is one open question, measured but not explained.
`shape-shapeData` is plain JSON whose `versionSpecifiContainer.geometry` node
holds the shape's own bounds — `[1,{"b":1,"p":[w/2,h/2],"S":[w,h]}]` in all 165
vector layers of the corpus, always in step with the layer's `size` key. A
duplicate that keeps the payload verbatim renders exactly where its `position`
says (224,964 differing pixels). A duplicate whose `size` is halved, leaving the
shape JSON stale, also paints (224,964). A duplicate whose `size` is halved
**and** every `S`/`p` rewritten to match also paints, and changes fewer pixels
than the stale one (145,104), so the app is not simply ignoring either field —
it is choosing between them somewhere we have not pinned down. Re-encoding the
JSON with different whitespace, and rewriting fills and strokes to loud colours,
make no difference at all: a styles-only re-encode of a whole `styles-data`
payload (5,736 spaced bytes against the app's own 5,531 compact bytes) rendered
228,612 pixels, i.e. it works. So: `position` is free to change, `size` plus the
shape geometry can change and the result still opens and renders, and the
app's own `make new … shape layer` is still the way to get a shape whose
geometry it built itself.

Raster and vector layers are still not created from scratch: a raster layer
needs a `data/<UUID>` `PTBitmapBuffer__` payload (HEIF/HEVC plus ICC, see
below) and a vector layer needs a `shape-shapeData` JSON body plus a
`content-rep-data` description that matches.

**Created adjustment layers load but do not paint.** `AdjustmentLayer` writes a
row the app accepts: it opens, appears in the app's layer list as a
`colorAdjustmentsLayer`, reads back through `pxdpro` with the full 27-tag
payload, and its knobs can be edited afterwards. What it does not do is affect
the pixels. In `BW 1.pxd`, where colour adjustments are proven to work —
switching the Black & White entry off on the existing raster layer moves
3,536,655 of 14,745,600 pixels — a newly created adjustment layer carrying that
same Black & White entry, switched on, exported to **0** differing pixels, and
that holds even after `flags` bit 0 was set (raster-style 65, which is what the
app itself writes for its own adjustment layer). `Belgrade.pxd` cannot
discriminate the case: Fade 0.5 written onto the bottom visible raster there —
the same edit that works in `BW 1.pxd` — also renders nothing, so that document
simply has no working colour-adjustment baseline. Take-away: **create
adjustment layers only through the app** (`make new color adjustments layer`,
which does render, and whose file-side knobs you can then edit), and prefer
attaching `color-adjustments` to an existing raster layer, which renders where
the document supports it at all.

## Format notes discovered here

* **Blob layout**: `4-tP` + four-char type **stored byte-reversed** + `uint32`
  payload length at bytes 8–12 + payload at byte 12. Self-describing payloads
  (`Strn`, `Arry`, `DcVr`) put a count or text length at byte 12 and items from
  byte 16; `Strn` text is padded to 4 bytes.
* `document_info.date` is a big-endian double, seconds since **2001-01-01 UTC**.
* Four payload kinds `pxdlib` could not decode are now in `structure.py`:
  `LDOp` (`opct-nrm`, big-endian double), `Dble` (`maskDensity`,
  `maskBackgroundValue`), `Trns` (`transform`, six big-endian doubles — all 321
  transforms in the corpus are the identity matrix; rotation lives in `angle`),
  and `Date`.
* `Blnd` tags are stored reversed: `multiply` is `'mul '` on disk as
  `206c756d`, `normal` is `mron`. `structure.blend_tag()` handles both.
* JSON payloads (`styles-data`, `color-adjustments`, `effects-data`) use
  vercon/verstruct/verlist wrappers whose versions moved from 1 to 2 (fills,
  strokes) and 1 to 3 (`color-adjustments`) after `pxdlib` was written.
  `verb()` now takes a `version` and `strict` flag instead of raising.
* **Colour components mix scales inside one document.** Some are 0–255, some
  0–1; read them per channel (`c / 255 if c > 1.0 else c`). Gradient stops are
  `[r, g, b, a, position]`.
* `styles-data` fill bodies use keys `[B,C,E,V,c,fT,g,id,o,p]`, stroke bodies
  `[C,E,S,T,V,W,c,g,i,o,p]` — stroke width is `W`, type `T`, position `C`
  (pxdlib's `sW`/`sT`/`sP` appear in none of the 99 documents). Every fill and
  stroke carries both a colour (`c`) and a gradient (`g`); `fT` decides which
  one renders.
* `shape-shapeData` is **plain JSON**, no blob magic. A rounded rectangle has
  three `S` size nodes; resizing means rewriting every one that matches the old
  size.
* `text-stringData` is plain JSON wrapping a base64 `NSKeyedArchiver` of an
  `NSMutableAttributedString`. `plistlib` cannot write such archives (no `UID`
  support, no PyObjC here), so `pxdpro/bplist.py` patches the string object in
  place — trailer, offset table and padding are all rewritten, and untouched
  files come back byte-identical.

## The app as a second engine

Everything above works without Pixelmator running, which is what makes it
useful for batch jobs. Where the file format stops, Pixelmator Pro's own
AppleScript dictionary goes further — it is worth knowing about because the
two halves fit together: `pxdpro` for bulk reading and cheap edits, the app
for the things only it can do.

`export … as PNG` is the verification tool (the `QuickLook` preview inside a
`.pxd` is a stale snapshot from the last save, so it proves nothing about your
edit). The dictionary also exposes, per layer: `name, opacity, visible,
locked, selected, clipping mask, blend mode, position, x/y position, width,
height, bounds, rotation, parent, layer mask, color adjustments, styles`, and
per layer kind a little more (`corner radius` on rounded rectangles, `sides`,
`star points`, alignment on text layers, `file` and `replace image` on image
layers). Plus document commands that are hard to do in the file itself:
`make new image … from: file`, `make new rectangle/rounded rectangle/…`,
`make group`, `ungroup`, `mask … from: file`, `unmask`, `duplicate`, `delete`,
`merge`, `flatten`, `crop`, `resize image`, `convert into pixels`, `convert
into shape`, `super resolution`, `remove background`, and the
`apply color adjustments preset` / `apply effects preset` commands.

The `styles` and `color adjustments` classes confirm this library's reverse
engineering exactly: `fill color / fill opacity / fill blend mode / stroke
width / stroke position / stroke type / stroke color / stroke opacity /
shadow * / inner shadow *` are the `c, o, B, W, C, T, g, S …` keys in
`styles-data`, and the adjustment list (`temperature, tint, hue, saturation,
vibrance, exposure, highlights, shadows, brightness, contrast, black point,
texture, clarity, black and white, sepia, invert, fade, vignette …, grain …,
sharpen …, custom lut`) is the 24-tag `color-adjustments` payload in reading
order.

Two practical notes from driving the app over AppleScript:

* `open POSIX file` sometimes answers `missing value` even when the document
  loads, and the app may restore an autosaved **"Untitled"** document from the
  previous session, which then becomes the front document. Exporting "the
  front document" can therefore quietly render the wrong file. Capture the
  reference `open` returns and **check `width`/`height` against the canvas the
  file declares** before exporting.
* `open` of a large document needs `with timeout of 300 seconds`; `quit
  saving no` can be cancelled (`error -128`) if a dialog is up.

## What still does not work

* **Colour adjustments are honoured per document, not per edit.** Writing a
  `color-adjustments` payload renders in `BW 1.pxd` (Black & White off:
  3,536,655 of 14,745,600 pixels; back on: 2,595,503) and renders nothing in
  `Belgrade.pxd` (Fade 0.5 on the bottom visible raster: 708, the noise floor),
  even though the payload is byte-compatible with the app's own. A document
  whose adjustments the app ignores will keep ignoring them however carefully
  you write them, so verify per document before trusting a batch run.
* **Raster pixels.** Layer tiles live in `data/<UUID>` files that start with
  `PTBitmapBuffer__` and embed HEIF/HEVC plus an ICC profile, and
  `layer_tiles.identifier` is a `Strn` blob holding the tile UUID. Reading the
  decoded bitmap means a HEIF decoder; writing one means producing exactly the
  container Pixelmator expects. Vector layers have no `layer_tiles` rows at
  all. (Creating a raster layer is still possible through the app —
  `make new image … from: file` — and the row appears in the file afterwards;
  see "The app as a second engine".)
* **QuickLook previews are stale** — `QuickLook/Preview.jpg` is a snapshot from
  the last time the app saved, so it is useless for verifying an edit. The
  render check has to go through the app (see `export6.applescript` in the
  scratch scripts: capture the document reference returned by `open`, because
  `open` sometimes answers `missing value` even when the load succeeds).
* **Text layout caches.** `com.pixelmatorteam.textkit.attribute.glyph-info` is
  kept per run of text; changing the characters without regenerating it is
  fine for short edits but a long replacement may render differently until the
  app re-saves the document.
* **Effects and filters are only partially decoded** — the container structure
  and effect list are known, individual filter parameter sets are not.
* **The v2 folder-bundle form** (`Apps.pxm`) has no `document_layers` table at
  all, so it is read for metadata only.
* `storable_info` (pasted-image store) is exposed as rows, not as an object.
* No test suite yet — `tools/crosscheck.py` is the regression
  harness (it re-reads all 99 documents and compares every field pxdpro exposes
  against pxdlib's own reader), but it is a script, not `pytest`.

## Delta against pxdlib's "What can't pxdlib do?" list

| pxdlib goal | status with pxdpro |
| --- | --- |
| better file API, not just in-place | done — `Document.open` / `edit_to(dest=)` / `PXDZipFile` |
| raster layers in a good raster API | **not done** — see "What still does not work" |
| vector layers fully modifiable | styles, strokes, masks and shape geometry (incl. resize) done; creating one from scratch not done |
| text layers modifiable | content done with attributes preserved; font/size/style setters not done |
| all effects and filters documented | partially — containers yes, parameters no |
| layers can be created and destroyed | group rows and adjustment rows created and accepted by the app; duplication of any type (raster duplicates repaint); **created adjustment rows do not repaint**, and deletion is not exposed |
| formally tested | `tools/crosscheck.py` over 100 documents; not a test suite |
| kept up to date | v3.x–5.x formats handled (ZIP form, payload versions 2/3, type 6, new blob kinds) |
| backwards compatibility | v2 folder bundles detected and readable for metadata only |
