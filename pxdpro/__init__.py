"""
pxdpro — higher-level helpers for Pixelmator Pro .pxd files (v3.x / v5.x).

`pxdlib` (alpha 0.0.4, ~2021) models the format as Pixelmator 2.x left it.
Since then two things changed that break it:

1. ``.pxd`` is now a flat ZIP archive (``ZIP_STORED``), not an on-disk folder
   bundle. ``PXDFile`` therefore cannot be pointed at a ``.pxd`` directly.
2. Several JSON sub-structures were bumped from version 1 to version 2
   (``styles-data`` fills/strokes, gradient colour stops, …), and a new layer
   type appeared (``type == 6``, adjustment layers). ``pxdlib`` raises
   ``VersionError`` / ``KeyError`` on those.

This package keeps ``pxdlib`` for the byte-level blob encoding and the SQLite
layer model, and adds:

* :func:`open_pxd` / :class:`PXDContainer` – open a ``.pxd`` whether it is a
  bundle folder or a ZIP archive, write changes back into the right shape;
* a tolerant reader for the version-2 ``styles-data`` / ``color-adjustments`` /
  ``effects-data`` JSON payloads;
* :func:`thumbnail` – pull the rendered preview Pixelmator stores in the file
  (the only cheap way to see what a document looks like without the app).
"""

from .container import PXDContainer, PXDZipFile, is_archive, app_version
from .doc import Document, LayerInfo, Styles, FillInfo, StrokeInfo, ShadowInfo
from .doc import Adjustment, ColorAdjustments, Effect, Color, Gradient
from .doc import thumbnail_bytes

__all__ = [
    'PXDContainer', 'PXDZipFile', 'is_archive', 'app_version',
    'Document', 'LayerInfo', 'Styles', 'FillInfo', 'StrokeInfo', 'ShadowInfo',
    'Adjustment', 'ColorAdjustments', 'Effect', 'Color', 'Gradient',
    'thumbnail_bytes',
]
