# `pxdlib` changelog

## Alpha

### 0.1.0

- Fixed blend modes: Pixelmator writes the tags byte-reversed (`norm` on disk as `mron`, `scrn` as `nrcs`, `mul ` as ` lum`), while `ssap` and `rloc` are stored as written. `structure.blend_tag()` resolves both spellings, so every blend mode in a 715-layer corpus decodes and round-trips.
- Added the blob types newer documents carry which previously raised `Unknown blob type`: `LDOp` (`opct-nrm`), `Dble` (`maskDensity`, `maskBackgroundValue`), `Trns` (`transform`) and `Date` (Core Data seconds since 2001-01-01 UTC).
- `structure.verb()` accepts `strict=False` to read past the version tag, since current documents write `styles-data` and `color-adjustments` at version 2 and 3 rather than 1.
- Created layers are now ones Pixelmator renders: `index_at_parent` no longer defaults to 0 (it follows its siblings), and a new layer is filed with the key set every real layer carries (`transform`, `opct-nrm`, `backingScale`, `content-rep-data`, `user-info-data`, and `anchorPoint`/`scale` the way the app writes them). Bit 0 of `flags` decides whether such a layer paints, and is now set by default.
- Added `AdjustmentLayer` for layer type 6, new in Pixelmator Pro 3.x, with a neutral `color-adjustments` payload shipped as package data in place of `[1,{}]`, which the app opened but could not show.
- Added `pxdpro`, a second package that leaves this one's API alone: a document API (`open` / `edit_to` / `save`) for the ZIP form, style/stroke/gradient/adjustment/effect objects, text editing that keeps font and paragraph attributes, a container writer matching Pixelmator's archive byte for byte, and a CLI. See `pxdpro/README.md`.
- Still unavailable: raster pixel data (tiles are HEIF/HEVC in a `PTBitmapBuffer__` container), created layers that repaint, and deleting layers. Colour adjustments are honoured per document, not per edit.

### 0.0.4

- Various bug fixes.
- Added `PixelmatorError`, and tightened up error raising, in particular with `layer.mask`.
- Improved `repr(layer)`.
- Allowed very limited creation of new layers eg `GroupLayer(parent)`. (It's a bit buggy though.)
- Added settable property `pxd.size`.
- Added `layer.delete` and `layer.copyto(parent)`, and thereby added the ability to set `layer.parent` to be in a different `PXDFile`.

### 0.0.3

- Added the `layer.styles` property, a list of `Fill`, `Stroke`, `Shadow` and `InnerShadow` objects, supported by the `RGBA` and `Gradient` structures.
- Tightened up data to avoid data redundancy when, say, multiple layers are being referenced.
- Add `layer.pxd`, `layer.mask` and `layer.parent` properties, the last of which may be modified.
- Fixed `layer.children` such that any masks are not shown.

### 0.0.2

- Various bug fixes.
- `PXDFile.guides` returns and accepts `([x...], [y...])` rather than `[(is_vertical, r)...]`

### 0.0.1

- First public release.
- Basic pxd opening and metadata.
- Basic layer attributes: name, position, opacity, flags.
- Unformatted text may be viewed but not changed.
