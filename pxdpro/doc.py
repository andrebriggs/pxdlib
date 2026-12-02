"""
Document-level reading and editing that survives Pixelmator Pro 3.x/5.x.

``pxdlib`` decodes ``styles-data`` (and friends) only for version 1 JSON
structures. Pixelmator 3.x writes version 2 in places — gradient colour stops
and individual fill/stroke entries became version-tagged lists — so
``layer.styles`` raises ``VersionError`` on many real documents (plus a
``NameError`` because ``pxdlib.styles`` never imports the error class).

The readers here walk the JSON by hand, accept either version, and expose the
bits that matter for automation: fill/stroke colours, gradient stops, opacity,
colour adjustments and the CIFilter payloads behind effects.
"""

import json
import os
import plistlib
import re
import sqlite3
import zipfile
from uuid import uuid4 as _uuid4
import sys
import base64
from contextlib import contextmanager

from pxdlib import PXDFile
from pxdlib.layer import (GroupLayer, Layer, RasterLayer, TextLayer,
                           VectorLayer)
from pxdlib.structure import blob, make_blob

from . import bplist
from .container import MASK, PXDContainer, PXDZipFile, blob_flag

#: ``document_layers.type`` as of Pixelmator Pro 5.0.
LAYER_TYPES = {
    1: 'raster',
    2: 'text',
    3: 'vector',
    4: 'group',
    6: 'adjustment',   # added after pxdlib was written
}

_PXMAGIC = re.compile(rb'\x00\x00\x00\x10ftyp')


@contextmanager
def _file_writing(pxd):
    """
    Nesting-safe counterpart of ``with pxd:`` for a bare pxdlib file.

    Entering a bare ``PXDFile`` is fine the first time, but leaving it
    *commits and closes*: inside an outer ``Document.edit()`` block that would
    end the transaction half way through the script and every later write
    would raise ``not writable``. This joins an open transaction instead.
    """
    depth = getattr(pxd, '_writing_depth', 0)
    began = False
    if depth == 0:
        if not pxd._db.in_transaction:
            pxd._db.execute('begin exclusive')
            began = True
        pxd._closed = False
    pxd._writing_depth = depth + 1
    try:
        yield pxd
    finally:
        pxd._writing_depth = depth
        if depth == 0 and (began or pxd._db.in_transaction):
            pxd.close()


def _writing_for(layer):
    '''
    Nesting-safe write transaction for whatever object holds a layer:
    a :class:`LayerInfo` (which knows its document) or a bare pxdlib layer
    (whose ``pxd`` attribute is the file itself).
    '''
    if hasattr(layer, 'writing'):
        return layer.writing()
    return _file_writing(layer.pxd)



def _uid_value(value):
    """Plain value for a plist UID, or the value itself."""
    return value.data if isinstance(value, plistlib.UID) else value


def _resolve(node, objects, depth=0):
    """Flatten an NSKeyedArchiver object graph into plain Python."""
    if isinstance(node, plistlib.UID):
        if depth > 24:
            return '<deep>'
        return _resolve(objects[node.data], objects, depth + 1)
    if isinstance(node, dict):
        if 'NS.keys' in node and 'NS.objects' in node:
            keys = node['NS.keys']
            if isinstance(keys, plistlib.UID):
                keys = _uid_value(keys)
            vals = node['NS.objects']
            if isinstance(vals, plistlib.UID):
                vals = _uid_value(vals)
            if isinstance(keys, list) and isinstance(vals, list):
                return {
                    _resolve(k, objects, depth + 1): _resolve(v, objects, depth + 1)
                    for k, v in zip(keys, vals)
                }
        if 'NS.objects' in node and '$classes' in node:      # NSArray
            items = node['NS.objects']
            if isinstance(items, plistlib.UID):
                items = _uid_value(items)
            return [_resolve(v, objects, depth + 1) for v in items]
        if 'NS.string' in node:
            return node['NS.string']
        if 'NSComponents' in node:
            return node['NSComponents']
        return {k: _resolve(v, objects, depth + 1)
                for k, v in node.items() if k not in ('$classes', '$classname')}
    if isinstance(node, list):
        return [_resolve(v, objects, depth + 1) for v in node]
    if isinstance(node, bytes):
        try:
            return node.decode('utf-8')
        except UnicodeDecodeError:
            return node
    return node


# The path through a decoded text-string archive that names the characters:
# $top -> root (an attributed string) -> NSString (a mutable string) ->
# NS.string.  Naming the path matters because the archive also holds the
# font name, the colour components and the attribute keys, all of them
# strings, and any of those would do as a search target.
_TEXT_PATH = [('$top', 'root'), 'NSString', 'NS.string']


def _restring(coded, new_string):
    """
    Swap the characters inside an archived attributed string.

    ``coded`` is the base64 NSKeyedArchiver blob Pixelmator stores.  The
    archive is a binary plist full of references, which ``plistlib`` can read
    but never write back, so the rewrite happens on the bytes: one string
    object is replaced in place and the offset table is rebuilt, leaving the
    font, colour, tracking and paragraph styles untouched.  Pass ``None`` to
    ask for a pure round-trip, which the tests use to prove the writer is
    faithful.
    """
    data = base64.b64decode(coded)
    if new_string is None:
        out = bplist.replace_at(data, _TEXT_PATH, bplist.follow(
            plistlib.loads(data), _TEXT_PATH))
    else:
        out = bplist.replace_at(data, _TEXT_PATH, new_string)
    return base64.b64encode(out[0]).decode('ascii')


def unwrap(value):
    '''Strip a vercon / verstruct / verlist wrapper, whatever its version.'''
    if isinstance(value, list) and len(value) == 2:
        head, body = value
        if isinstance(head, int) and isinstance(body, (dict, list)):
            return body
    if isinstance(value, dict):
        for key in ('versionSpecificInfo', 'versionSpecifiContainer'):
            if key in value:
                return value[key]
    return value


def version_of(value):
    '''The version tag carried by a vercon / verstruct / verlist, if any.'''
    if isinstance(value, list) and len(value) == 2 and isinstance(value[0], int):
        return value[0]
    if isinstance(value, dict):
        for key in ('version', 'structureVersion'):
            if key in value:
                return value[key]
    return None


def _json(raw):
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8')
    return json.loads(raw)


def _components(rgba):
    if isinstance(rgba, str):
        s = rgba.lstrip('#')
        if len(s) == 6:
            s += 'ff'
        if len(s) != 8:
            raise ValueError('hex colour must be #RRGGBB or #RRGGBBAA')
        return [int(s[i:i + 2], 16) / 255 for i in (0, 2, 4, 6)]
    if isinstance(rgba, GradientStop):
        return list(rgba.color.components)
    if isinstance(rgba, Color):
        return list(rgba.components)
    if isinstance(rgba, dict) and 'color' in rgba:
        return _components(rgba['color'])
    comps = [float(c) for c in rgba]
    if len(comps) not in (3, 4):
        raise ValueError('colour needs 3 or 4 components')
    # pxdlib's JSON stores components in 0-1; accept the 0-255 integers people
    # reach for first, but only when they really are whole numbers (a mix such
    # as (0.5, 255, 0.1) is ambiguous and stays an error).
    if any(c > 1.0 for c in comps):
        if any(c != int(c) for c in comps) or any(c > 255 or c < 0 for c in comps):
            raise ValueError(
                'components must all be 0-1 floats or all 0-255 integers: %r'
                % (rgba,))
        comps = [c / 255 for c in comps]
    if len(comps) == 3:
        comps.append(1.0)
    return comps


def _recolour(node, rgba):
    '''
    A new colour node for ``rgba``, keeping the scale and version tag of the
    node it replaces. Pixelmator reads either scale, but writing a document
    back in the form the original author used keeps the file indistinguishable
    from one Pixelmator saved.
    '''
    comps = _components(rgba)
    old = unwrap(node) or {}
    if any(float(c) > 1.0 for c in old.get('c', [])[:3]):
        # keep the author's scale for the channels that used it; alpha stays 0-1
        comps = [c * 255 if c > 1.0 / 255 else c for c in comps[:3]] + comps[3:]
    if isinstance(node, list):
        return [version_of(node) or 1, dict(old, c=comps)]
    if isinstance(node, dict):
        return dict(old, c=comps)
    return node


def _stops(stops):
    """Normalise stop specs (colour, or (colour, position)) to pairs."""
    out = []
    for n, stop in enumerate(stops):
        spec, at = stop, None
        if isinstance(stop, tuple) and len(stop) == 2:
            spec, at = stop
        elif isinstance(stop, GradientStop):
            spec, at = stop.color.components, stop.position
        elif isinstance(stop, dict) and 'color' in stop:
            spec, at = stop['color'], stop.get('position')
        if at is not None and not 0.0 <= float(at) <= 1.0:
            raise ValueError('gradient stop positions must be within [0, 1]')
        out.append((spec, float(at) if at is not None else
                    (n / max(1, len(stops) - 1) if len(stops) > 1 else 0.0)))
    return out


def normalise(comps, alpha=None):
    '''
    Components as ``0.0-1.0`` floats, whichever scale the node uses.

    Pixelmator mixes scales inside one document: gradient stops are 0-1,
    while the solid-colour node (``c``) of a simple fill can be written 0-255
    by the 3.x line. Each channel is therefore scaled on its own, and only a
    value above 1 is treated as 0-255, which leaves a 0-1 alpha in a 0-255
    node intact. A node whose components are all ``<= 1`` is ambiguous -- a
    0-255 node with those values *is* almost black -- and is read as 0-1,
    which matches every node in documents saved by Pixelmator itself.

    ``alpha`` is a fifth, separate value: ``c[3]`` is the alpha unless it is
    still 0-1 *and* the colours were given as floats, in which case it is a
    gradient-stop position and the fill is opaque.
    '''
    comps = [float(c) for c in comps]
    out = [c / 255 if c > 1.0 else c for c in comps]
    if len(out) < 4:
        out.append(1.0)
    elif not any(c > 1.0 for c in comps[:3]):
        # A stop list packs [r,g,b,a,position]: five floats, not four.
        if alpha is not None:
            out[3] = min(1.0, max(0.0, float(alpha)))
        elif len(comps) == 5:
            out[3] = 1.0
    return out[:4]


class Color:
    '''An RGBA colour plus the colour-space metadata Pixelmator attaches.'''

    def __init__(self, node):
        body = unwrap(node) or {}
        raw = list(body.get('c', [0, 0, 0, 1]))
        self.raw_components = raw
        #: Components as 0-1 floats, whatever scale the node was written in.
        self.components = normalise(raw)
        self.model = body.get('m')
        self.space = body.get('csr')
        self.node = node

    @property
    def scaled(self):
        '''``True`` when this node stores its colours in 0-255.'''
        return any(float(c) > 1.0 for c in self.raw_components[:3])

    @property
    def hex(self):
        return '#%02x%02x%02x' % tuple(
            int(round(max(0.0, min(1.0, c)) * 255)) for c in self.components[:3]
        )

    @property
    def alpha(self):
        return self.components[3] if len(self.components) > 3 else 1.0

    def __repr__(self):
        extra = '' if self.alpha == 1 else f' a={self.alpha:.2f}'
        return f'<Color {self.hex}{extra}>'


class GradientStop:
    def __init__(self, node):
        body = unwrap(node)
        # v1: [[r,g,b,a], position]   v3: [ [r,g,b,a], position ] (same) but
        # may also arrive as a dict with 'c'/'p' in future versions.
        if isinstance(body, list) and len(body) == 2 and isinstance(body[0], list):
            # a stop's colour is stored as [r, g, b, a, position]
            self.color = Color([1, {'c': body[0][:4], 'm': 2, 'csr': 0}])
            self.position = float(body[1])
        else:
            self.color = Color(body)
            self.position = float(body.get('p', 0))
        self.node = node

    def __repr__(self):
        return f'<Stop {self.color.hex} @ {self.position:.2f}>'


class Gradient:
    def __init__(self, node):
        body = unwrap(node) or {}
        self.kind = {0: 'linear', 1: 'radial', 2: 'angular'}.get(
            body.get('t'), f'unknown:{body.get("t")}'
        )
        self.stops = [GradientStop(s) for s in body.get('s', [])]
        self.midpoints = body.get('m')
        self.node = node

    def __repr__(self):
        return f'<Gradient {self.kind} {self.stops}>'


class _StyleBase:
    _kind = '?'

    def __init__(self, node):
        self.node = node
        self.version = version_of(node)
        self.body = unwrap(node) or {}

    @property
    def enabled(self):
        return bool(self.body.get('E', 1))

    @property
    def opacity(self):
        return self.body.get('o', 1)

    @property
    def blend_mode(self):
        return self.body.get('B', 'sourceOver')

    @property
    def id(self):
        # Fills and shadows use 'id'; strokes use 'i'.
        return self.body.get('id', self.body.get('i'))

    @property
    def color(self):
        if 'c' not in self.body:
            return None
        return Color(self.body['c'])

    @property
    def gradient(self):
        if 'g' not in self.body:
            return None
        return Gradient(self.body['g'])

    @property
    def fill_type(self):
        '''``fT`` is a fill-only switch; strokes and shadows have none.'''
        return None

    def __repr__(self):
        bits = [self._kind]
        c = self.color
        if self.fill_type == 'gradient' and self.gradient:
            bits.append(repr(self.gradient))
        elif c is not None:
            bits.append(repr(c))
        if not self.enabled:
            bits.append('disabled')
        return '<' + ' '.join(bits) + '>'


class FillInfo(_StyleBase):
    _kind = 'fill'

    @property
    def fill_type(self):
        '''``'color'`` or ``'gradient'`` — the ``fT`` switch.'''
        return 'color' if self.body.get('fT', 0) == 0 else 'gradient'

    @fill_type.setter
    def fill_type(self, value):
        self.body['fT'] = {'color': 0, 'gradient': 1}[value]

    def set_color(self, rgba):
        '''
        Replace the solid fill colour and switch the fill over to it.

        Accepts ``#RRGGBB(AA)`` or a 0-1 list. Leaves the rest of the JSON
        structure (and its version tags) untouched, which is what keeps older
        documents readable by newer Pixelmator.
        '''
        self.body['c'] = _recolour(self.body.get('c'), rgba)
        self.body['fT'] = 0
        return self

    def set_gradient(self, stops, kind='linear'):
        '''
        Switch the fill over to a gradient.

        ``stops`` is a list of colours, or of ``(colour, position)`` pairs with
        positions in ``[0, 1]`` — where a colour is ``#RRGGBB(AA)``, a 0-1
        tuple, or a :class:`GradientStop`. With no position given the stops are
        spread evenly. Only stop colours, positions and the gradient type are
        rewritten; the geometry keys Pixelmator generated
        (``gEP``/``gSP``/``a``/``m``) are kept and so is the payload's version
        tag, which keeps the document loadable by the version that wrote it.
        '''
        node = self.body.get('g')
        body = unwrap(node) or {}
        version = version_of(node) or 1
        old = body.get('s') or []
        if not old:
            raise ValueError('this style component has no gradient to switch to')
        spec = _stops(stops)
        template = unwrap(old[-1])
        items = []
        for n, (rgba, at) in enumerate(spec):
            item = old[n] if n < len(old) else old[-1]
            inner = unwrap(item)
            if not isinstance(inner, list) or len(inner) != 2:
                inner = [list(template[0]) if isinstance(template, list) else [0, 0, 0, 1], at]
            items.append([version_of(item) or 1,
                          [[*_components(rgba), 1.0 if len(_components(rgba)) < 4
                            else _components(rgba)[3]], at]])
        new = [version, dict(body, s=items,
                             t={'linear': 0, 'radial': 1,
                                'angular': 2}[kind])]
        self.body['g'] = new
        self.body['fT'] = 1
        return self


class StrokeInfo(_StyleBase):
    _kind = 'stroke'

    # Stroke payloads use single-character tags that differ from the ones
    # pxdlib.styles declares: the width lives in ``W`` (``sW`` is what
    # pxdlib looks for, and no document in the corpus carries it), the stroke
    # type in ``T`` and the position in ``C``. Census over 99 documents:
    # ``W`` is always a pixel count, ``T`` is always 0 (regular), ``C`` is
    # always 1 (centred).
    @property
    def width(self):
        return self.body.get('W', self.body.get('sW'))

    @property
    def stroke_type(self):
        from pxdlib.enums import StrokeType
        return StrokeType(self.body.get('T', 0)).name

    @property
    def stroke_position(self):
        from pxdlib.enums import StrokePosition
        return StrokePosition(self.body.get('C', 1)).name

    @width.setter
    def width(self, value):
        self.body['W'] = value

    def set_color(self, rgba):
        '''
        Replace the stroke colour.

        Strokes carry a gradient node too, but Pixelmator treats it as
        scaffolding for the fill's gradient picker -- it has no live switch
        like the fill's ``fT`` -- so a stroke draws its ``c`` colour. A stroke
        that only has a gradient (no solid colour to write) is refused rather
        than guessed at.
        '''
        if 'c' not in self.body:
            raise ValueError('this stroke has no solid colour to replace')
        self.body['c'] = _recolour(self.body.get('c'), rgba)
        return self


class ShadowInfo(_StyleBase):
    _kind = 'shadow'

    @property
    def blur(self):
        return self.body.get('b')

    @property
    def distance(self):
        return self.body.get('d')

    @property
    def angle(self):
        return self.body.get('a')


class Styles:
    '''The ``styles-data`` payload, tolerant of version 1 and version 2.'''

    _CLASSES = {'f': FillInfo, 's': StrokeInfo, 'S': ShadowInfo,
                'i': ShadowInfo}

    def __init__(self, raw, layer=None):
        self.raw = raw
        self.layer = layer
        data = unwrap(_json(raw)) or {}
        self.data = data
        self.color_context = data.get('ctx')
        self.fills = [FillInfo(x) for x in data.get('f', [])]
        self.strokes = [StrokeInfo(x) for x in data.get('s', [])]
        self.shadows = [ShadowInfo(x) for x in data.get('S', [])]
        self.inner_shadows = [ShadowInfo(x) for x in data.get('i', [])]

    @property
    def raw_payload(self):
        return _json(self.raw) if self.raw is not None else None

    @property
    def versions(self):
        '''Which JSON versions this payload uses — useful when triaging.'''
        return {
            'root': version_of(self.raw_payload),
            'fills': [f.version for f in self.fills],
            'strokes': [s.version for s in self.strokes],
        }

    def encode(self):
        '''Serialise back to bytes, preserving the original outer version.'''
        payload = self.raw_payload
        if payload is None:
            payload = [1, {'csr': 0}]
        for tag, items in (('f', self.fills), ('s', self.strokes),
                           ('S', self.shadows), ('i', self.inner_shadows)):
            payload[1][tag] = [i.node for i in items]
        return json.dumps(payload).encode('utf-8')

    def save(self):
        '''Write the (possibly edited) styles back into the layer row.'''
        if self.layer is None:
            raise RuntimeError('these Styles are read-only')
        with _writing_for(self.layer):
            data = self.encode()
            self._saved_encode = data
            self.layer._setinfo('styles-data', data, create=True)

    # Fills, strokes, shadows: one object per style component, in the order
    # Pixelmator's Styles panel lists them.
    @property
    def items(self):
        return self.fills + self.strokes + self.shadows + self.inner_shadows

    def __len__(self):
        return len(self.items)

    def __iter__(self):
        return iter(self.items)

    def __getitem__(self, n):
        return self.items[n]

    def __repr__(self):
        return f'<Styles {self.items}>'


_ADJUSTMENT_NAMES = {
    # Tags used by the ``color-adjustments`` payload. The panel names are
    # inferred from the parameter shapes (a census over the 24 documents in
    # the corpus that carry one, which all carry the identical tag set) plus
    # the Pixelmator Pro 5.0 scripting dictionary; tags whose meaning is a
    # guess are marked.
    'w': 'White Balance', 'l': 'Levels', 'L': 'Levels (auto)',
    'hS': 'Hue & Saturation', 'cl': 'Colour', 'S': 'Saturation',
    's': 'Sepia', 'B': 'Color Balance', 'ca': 'Selective Color',
    'C': 'Curves', 'R': 'Replace Color', 'b': 'Black & White',
    'M': 'Color Monochrome', 'f': 'Fade', 'm': 'Vibrance',
    'i': 'Invert', 'v': 'Vignette', 'g': 'Grain', 'cL': 'Clarity',
    'r': 'Sharpness', 'u': 'Unknown (u)',
    'e': 'Unknown (e, scalar)', 'in': 'Unknown (in, scalar)',
    'li': 'Unknown (li, scalar)', 'av': 'Unknown (av, scalar)',
    'csr': 'Colour space', 'ctx': 'Colour context',
}

#: Keys of the ``color-adjustments`` body that are not adjustments.
_NON_ADJUSTMENT_TAGS = {'csr', 'ctx', 'in', 'e', 'li', 'av'}


class Adjustment:
    '''
    One entry of a ``color-adjustments`` payload.

    Every entry is a version-wrapped dict except a handful of document-level
    scalars (``e``, ``in``, ``li``, ``av``), which are exposed through
    :attr:`parameters` as their bare value.
    '''

    def __init__(self, tag, node):
        self.tag = tag
        self.node = node
        self.version = version_of(node)
        body = unwrap(node)
        self.body = body if isinstance(body, dict) else {}
        self.scalar = None if isinstance(body, dict) else body

    @property
    def name(self):
        return _ADJUSTMENT_NAMES.get(self.tag, self.tag)

    @property
    def enabled(self):
        if self.scalar is not None:
            return bool(self.scalar)
        return bool(self.body.get('E', 0))

    @enabled.setter
    def enabled(self, value):
        '''
        Switch the adjustment on or off, in place.

        ``body`` is a live reference into the parsed payload, so this is picked
        up by :meth:`ColorAdjustments.save` — no re-wrapping needed, and the
        version tag and colour-space context stay as Pixelmator wrote them.
        '''
        if self.scalar is not None:
            self.scalar = 1 if value else 0
            self.body = {'E': self.scalar}
            if isinstance(self.node, list) and len(self.node) > 1:
                self.node[1] = self.scalar
        else:
            self.body['E'] = 1 if value else 0
        return self

    @property
    def parameters(self):
        '''The knob values, or the bare value for a scalar entry.'''
        if self.scalar is not None:
            return self.scalar
        return {k: v for k, v in self.body.items() if k not in ('E', 'V')}

    knobs = parameters

    def set(self, knob, value, enable=True):
        '''
        Set one knob, switching the adjustment on.

        Only ``E``/``V`` and the knob are touched; the version wrapper and the
        colour-space context stay exactly as Pixelmator wrote them.
        '''
        if self.scalar is not None:
            raise TypeError(f'{self.name} holds a scalar, not knobs')
        self.body[knob] = value
        if enable:
            self.body['E'] = 1
        return self

    def __repr__(self):
        state = 'on' if self.enabled else 'off'
        return f'<Adjustment {self.name} [{self.tag}] {state} {self.parameters}>'


class ColorAdjustments:
    '''
    The ``color-adjustments`` payload.

    Unlike the other JSON payloads this is not a verlist: it is a
    vercon-wrapped **dict** keyed by adjustment tag, each value its own
    version-wrapped struct, all at payload version 3 in documents from the
    3.x line.
    '''

    def __init__(self, raw, layer=None):
        self.raw = raw
        self.layer = layer
        self.payload = _json(raw)
        self.body = unwrap(self.payload) or {}

    def _cached(self, tag, node):
        '''
        One :class:`Adjustment` per tag, kept on this payload object.

        Mutating a knob edits the parsed JSON in place, so an edit made
        through ``adjustments.get('f')`` survives as long as you go back
        through the same payload object to save it; the cache is what makes
        that ergonomic rather than a silent trap.
        '''
        cache = self.__dict__.setdefault('_cache', {})
        if tag not in cache:
            cache[tag] = Adjustment(tag, node)
        return cache[tag]

    def __len__(self):
        return len(self.items)

    def __iter__(self):
        return iter(self.items)

    def __contains__(self, tag):
        return isinstance(self.body, dict) and tag in self.body

    def __getitem__(self, tag):
        found = self.get(tag)
        if found is None:
            raise KeyError(tag)
        return found

    @property
    def keys(self):
        '''The raw tag -> entry mapping, adjustment or not.'''
        return self.body if isinstance(self.body, dict) else {}

    @property
    def items(self):
        if not isinstance(self.body, dict):
            return []
        return [
            self._cached(tag, node)
            for tag, node in self.body.items()
            if tag not in _NON_ADJUSTMENT_TAGS
        ]

    def get(self, tag):
        '''The adjustment with this tag (e.g. ``'f'`` for Fade), or None.'''
        node = self.body.get(tag) if isinstance(self.body, dict) else None
        return None if node is None else self._cached(tag, node)

    @property
    def enabled(self):
        return [a for a in self.items if a.enabled]

    def encode(self):
        '''Serialise back to bytes, preserving the outer version wrapper.'''
        return json.dumps(self.payload).encode('utf-8')

    def save(self):
        '''Write the (possibly edited) adjustments back into the layer row.'''
        if self.layer is None:
            raise RuntimeError('these adjustments are read-only')
        with _writing_for(self.layer):
            data = self.encode()
            self._saved_encode = data
            self.layer._setinfo('color-adjustments', data, create=True)

    def __repr__(self):
        return f'<ColorAdjustments {self.enabled or "none active"}>'


class Effect:
    '''
    One entry of an ``effects-data`` payload.

    The interesting part is ``CIFilterNSCodingData``: base64 binary plist
    holding the Core Image filter (and its parameters) Pixelmator applies.
    '''

    def __init__(self, node):
        self.node = node
        self.version = version_of(node)
        body = unwrap(node)
        if isinstance(body, dict):
            self.body = body
            entries = unwrap(body.get('w'))
        else:
            self.body = {}
            entries = body
        if not isinstance(entries, list):
            entries = [entries]
        self.entries = []
        for entry in entries:
            entry = unwrap(entry)
            if isinstance(entry, dict):
                self.entries.append(entry)
            elif entry is not None:
                self.entries.append({'identifier': str(entry)})

    @property
    def names(self):
        out = []
        for e in self.entries:
            ident = e.get('identifier')
            ci = e.get('CIFilterNSCodingData')
            out.append(_ci_name(ci) or ident or 'effect')
        return out

    @property
    def ci_plists(self):
        out = []
        for e in self.entries:
            ci = e.get('CIFilterNSCodingData')
            if not ci:
                continue
            try:
                out.append(plistlib.loads(b64decode(ci)))
            except Exception:
                out.append(None)
        return out

    def __repr__(self):
        return f'<Effect {self.names}>'


def _ci_name(b64):
    if not b64:
        return None
    try:
        data = plistlib.loads(b64decode(b64))
    except Exception:
        return None
    text = plistlib.dumps(data)
    m = re.search(rb'([A-Z][A-Za-z0-9]{3,}(Filter|Effect))', text)
    if m:
        return m.group(1).decode()
    if isinstance(data, dict):
        for k in data:
            if isinstance(k, bytes) and b'ilter' in k:
                return k.decode(errors='replace')
    return None


class LayerInfo:
    '''A layer, read from a :class:`Document`, with v2/v5-aware helpers.'''

    def __init__(self, doc, row):
        self.doc = doc
        self.pxd = doc.pxd
        self.id = row['id']
        self.uuid = row['uuid']
        self.parent = row['parent']
        self.index = row['index']
        self.type = row['type']
        self._raw = row['raw']
        self._layer = doc.pxd._layer(self.id)

    def writing(self):
        '''Write transaction for this layer's document (nesting-safe).'''
        return self.doc._writing()

    def discard(self):
        '''
        Drop the parsed payload objects held for this layer, so the next read
        re-parses what is in the file. ``refresh()`` does the same for the
        blob rows; use ``refresh()`` unless you only changed a payload.
        '''
        getattr(self._layer, '_live', {}).clear()

    def refresh(self):
        '''
        Re-read this layer's ``layer_info`` rows from the database.

        The payload properties (``styles``, ``adjustments``, ``effects``) read
        from the snapshot taken when the layer was listed, which keeps bulk
        reads cheap. Call this after saving an edited payload if you want to
        read the new values back through the same object; it also drops the
        parsed payload objects, so the next read reflects the file.
        '''
        self.discard()
        self._raw = {
            key: bytes(value or b'')
            for key, value in self.pxd._db.execute(
                'select key, value from layer_info where layer_id = ?',
                (self.id,)
            )
        }
        return self

    # -- basics -----------------------------------------------------------
    #
    # These live on pxdlib's own layer object. The accessors are re-declared
    # here rather than relying on ``__getattr__``, because that only ever
    # covers reads: ``layer.name = 'x'`` on a proxy would otherwise land on
    # the proxy itself and be thrown away (which is exactly how it fails
    # silently).

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self._layer, name)

    @property
    def layer(self):
        '''The underlying :class:`pxdlib.layer.Layer`.'''
        return self._layer

    @property
    def typeName(self):
        '''``'raster'``, ``'text'``, ``'vector'``, ``'group'``, ``'adjustment'``.'''
        return LAYER_TYPES.get(self.type, f'unknown:{self.type}')

    kind = typeName

    @property
    def isMask(self):
        return bool(blob_flag(self._raw.get('flags'), MASK))

    @property
    def label(self):
        return f'[{self.typeName}] {self.name!r}'

    # -- payloads pxdlib cannot parse on 3.x/5.x documents ----------------

    def _payload(self, key):
        '''
        A ``layer_info`` payload.

        Bulk listing snapshots every layer's rows once (cheap for a 80-layer
        document), but that snapshot goes stale the moment a payload is
        written back, so while the document is open for writing this reads the
        live row instead.
        '''
        if self.doc.writable:
            row = self.pxd._db.execute(
                'select value from layer_info where layer_id = ? and key = ?',
                (self.id, key)).fetchone()
            if row is None:
                self._raw.pop(key, None)
                return None
            self._raw[key] = bytes(row[0] or b'')
            return self._raw[key]
        return self._raw.get(key)

    def _payload_obj(self, key, cls):
        '''
        The parsed form of a payload, kept alive while the layer is edited.

        ``None`` when the layer has no such payload at all: a layer without a
        ``styles-data`` row has no styles, and there is no documented empty
        shape to invent for it, so the caller is expected to check.

        While the document is writable the same object is returned on every
        access, so a script can accumulate edits over several statements and
        one :meth:`Styles.save` at the end writes all of them. Without that,
        ``layer.styles`` would re-parse the row each time and an edit made on a
        previous access would be silently dropped.
        '''
        live = getattr(self._layer, '_live', None)
        if live is None:
            live = self._layer._live = {}
        if key in live:
            return live[key]
        raw = self._payload(key)
        if raw is None:
            return None
        live[key] = obj = cls(raw, layer=self._layer)
        # Remember what this layer was handed, so leaving an edit block with a
        # changed-but-unsaved payload can be reported instead of lost.
        handed = getattr(self._layer, '_handed', None)
        if handed is None:
            handed = self._layer._handed = {}
        handed[key] = obj
        try:
            obj._saved_encode = obj.encode()
        except Exception:
            pass          # a payload that cannot be re-encoded is not guardable
        return obj

    def _check_unsaved(self):
        '''
        Raise if a payload object handed out by this layer was edited but never
        saved. Fills and strokes live inside ``styles-data``, so forgetting
        ``styles.save()`` used to be a silent no-op.
        '''
        for key, obj in getattr(self._layer, '_handed', {}).items():
            encode = getattr(obj, 'encode', None)
            if encode is None:
                continue
            if encode() != getattr(obj, '_saved_encode', None):
                attr = {'styles-data': 'styles',
                        'color-adjustments': 'adjustments'}.get(key, key)
                raise RuntimeError(
                    f'{self.label}: {key} was edited but not saved — call '
                    f'layer.{attr}.save() (or assign it back) before the '
                    f'edit block ends')

    @property
    def styles(self):
        return self._payload_obj('styles-data', Styles)

    @styles.setter
    def styles(self, value):
        # save() encodes the object handed in, not a freshly parsed one, so the
        # edits made on it are what land on disk.
        value.save()

    @property
    def adjustments(self):
        return self._payload_obj('color-adjustments', ColorAdjustments)

    @property
    def effects(self):
        raw = self._payload('effects-data')
        if raw is None:
            return None
        payload = _json(raw)
        body = unwrap(payload)
        if isinstance(body, list):
            return [Effect(e) for e in body]
        return [Effect(payload)]

    @property
    def text(self):
        if not isinstance(self._layer, TextLayer):
            return None
        return self._layer.getText()

    @text.setter
    def text(self, value):
        '''
        Replace the characters of a text layer.

        The payload is JSON wrapping a base64 NSKeyedArchiver of an
        ``NSMutableAttributedString``; only ``NS.string`` inside it is
        touched, so the character attributes stay exactly as Pixelmator wrote
        them (font, size, colour, tracking and so on -- see
        :attr:`text_attributes`). One attribute does *not* follow the new
        string: ``glyph-info`` caches per-character layout, so a replacement
        of different length renders with the old glyph runs until Pixelmator
        next opens and saves the document.
        '''
        if not isinstance(self._layer, TextLayer):
            raise TypeError('not a text layer')
        live = getattr(self._layer, '_live', None)
        if live is None:
            live = self._layer._live = {}
        data = live.get('text-stringData')
        if data is None:
            raw = self._payload('text-stringData')
            if raw is None:
                raise LookupError('this text layer has no text-stringData')
            data = json.loads(bytes(raw))
        body = unwrap(data)
        coded = body['stringNSCodingData']
        if isinstance(coded, list):          # version-wrapped
            coded[1] = _restring(coded[1], str(value))
        else:
            body['stringNSCodingData'] = _restring(coded, str(value))
        with self.writing():
            self._layer._setinfo('text-stringData',
                                 json.dumps(data).encode('utf-8'),
                                 create=True)
        live['text-stringData'] = data

    @property
    def text_attributes(self):
        '''
        The archived character attributes of a text layer, as a plain dict.

        Keys are Pixelmator's ``com.pixelmatorteam.textkit.attribute.*``
        names; reading is safe, and ``font-style-data`` carries the font as a
        compact JSON string (``[1,{"b":1,"n":"Impact","s":262}]``).
        '''
        if not isinstance(self._layer, TextLayer):
            return None
        raw = self._payload('text-stringData')
        if raw is None:
            return None
        coded = unwrap(json.loads(bytes(raw)))['stringNSCodingData']
        if isinstance(coded, list):
            coded = coded[1]
        arch = plistlib.loads(base64.b64decode(coded))
        objects = arch['$objects']
        string = objects[_uid_value(objects[1]['NSString'])]
        attrs = _resolve(objects[_uid_value(objects[1]['NSAttributes'])], objects)
        del string
        return attrs

    @property
    def has_pixels(self):
        return self._raw.get('flags', b'') != b'' and 'content-rep-data' in self._raw

    @property
    def shape(self):
        '''
        A vector layer's geometry, as parsed JSON.

        ``shape-shapeData`` is one of the few payloads stored as plain JSON
        rather than wrapped in a ``Strn`` blob or the vercon/verstruct version
        tags, so it can be read and written back verbatim. The interesting
        parts are ``versionSpecifiContainer.geometry`` (the bounds as centre
        plus size, in layer-local pixels) and ``pathCodableWrappers``, which
        describes the path by type (``roundedRectangle``, ``path`` ...) and
        also caches a base64 CoreGraphics path blob.
        '''
        raw = self._payload('shape-shapeData')
        if not raw:
            return None
        try:
            return json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            return None

    @shape.setter
    def shape(self, value):
        raw = value if isinstance(value, bytes) else json.dumps(value).encode('utf-8')
        with self.writing():
            self.pxd._db.execute(
                'insert into layer_info (layer_id, key, value) values (?, ?, ?)'
                ' on conflict (layer_id, key) do update set value = excluded.value',
                (self.id, 'shape-shapeData', raw))
        self._raw['shape-shapeData'] = raw

    def __repr__(self):
        extra = []
        s = self.styles
        if s and s.fills:
            extra.append(repr(s.fills[0]))
        if self.effects:
            extra.append('effects=' + str([e.names for e in self.effects]))
        return '<LayerInfo ' + self.label + (' ' + ' '.join(extra) if extra else '') + '>'


def _blend(value):
    '''Accept a ``BlendMode``, a 4-char tag, or a friendly mode name.'''
    from pxdlib.enums import BlendMode
    if isinstance(value, BlendMode):
        return value
    if not isinstance(value, str):
        raise TypeError('blend mode must be a name or a BlendMode')
    try:
        return BlendMode[value]
    except KeyError:
        pass
    lowered = value.lower().replace(' ', '').replace('_', '')
    for member in BlendMode:
        if member.name.lower() == lowered or member.value.strip().lower() == lowered:
            return member
    try:
        return BlendMode(value)
    except ValueError:
        raise ValueError('unknown blend mode %r' % value) from None


def _delegate(name, writable=True):
    '''
    Install accessors forwarding to the underlying pxdlib layer object.

    Names this class already implements itself (``text``, ``is_mask``) are
    left alone: ``Layer`` has no such attribute, so forwarding would only
    turn a working property into an ``AttributeError``.
    '''
    if name in LayerInfo.__dict__:
        return

    def get(self):
        value = getattr(self._layer, name)
        if name == 'mask' and isinstance(value, Layer):
            # Hand back the same kind of object every other accessor returns.
            return self.doc._layer_info(value._id)
        return value

    def set_(self, value):
        if name == 'blendMode':
            value = _blend(value)
        if name == 'mask' and isinstance(value, LayerInfo):
            # pxdlib's setter works on its own layer objects; a LayerInfo is a
            # thin wrapper around one, so hand over the object underneath.
            value = value._layer
        setattr(self._layer, name, value)

    docs = getattr(getattr(Layer, name, None), '__doc__', None)
    setattr(LayerInfo, name, property(get, set_ if writable else None, doc=docs))


for _name in ('name', 'position', 'size', 'angle', 'opacity', 'blendMode',
              'is_visible', 'is_locked', 'is_clipping'):
    _delegate(_name)
for _name in ('text', 'tag'):
    _delegate(_name, writable=False)
# ``is_mask`` and ``mask`` are writable: assigning to them is how a mask is
# created, because the format has no other way -- Pixelmator itself writes the
# same row shape, with the mask flag set and the row filed at index 32767.
for _name in ('is_mask', 'mask'):
    _delegate(_name)


@property
def _masked_by(self):
    '''The layer this one masks, or ``None``.

    A mask is a child row of the layer it clips, so this is the parent for a
    row that carries the mask flag and ``None`` for anything else.
    '''
    if not _is_mask(self._raw):
        return None
    # A mask row hangs off the layer it clips, so the parent *is* the answer.
    parent = self._layer.parent
    return self.doc._layer_info(parent._id) if isinstance(parent, Layer) else None


LayerInfo.masked_by = _masked_by
del _masked_by


@property
def _blend_name(self):
    '''The blend mode as pxdlib names it, e.g. ``'multiply'``.'''
    return getattr(self._layer.blendMode, 'name', self._layer.blendMode)


@_blend_name.setter
def _blend_name(self, value):
    self._layer.blendMode = _blend(value)


LayerInfo.blend = _blend_name
del _blend_name, _name


class Document:
    '''
    A Pixelmator Pro document, opened whatever its container form.

        with Document.open(path) as doc:                # read-only
            for layer in doc.layers():
                print(layer.label)

        with Document.edit_to(path, dest=out) as doc:  # writable
            with doc.edit():
                doc.layers()[0].position = (0, 0)
            doc.save()          # rebuilds `out`; the source is left alone
    '''

    def __init__(self, pxd, workdir, writable=False):
        self.pxd = pxd
        self.workdir = workdir
        self.writable = writable
        self.edited = False
        self._saved = None

    # -- opening ----------------------------------------------------------

    @classmethod
    def open(cls, path):
        '''Open a document **read-only** (see :meth:`edit_to`).'''
        pxd, workdir = cls._pair(path, readonly=True)
        return cls(pxd, workdir, writable=False)

    @classmethod
    def edit_to(cls, path, dest=None):
        '''
        Open a document for editing.

        Reads and writes happen in a scratch copy; :meth:`save` writes the
        result to ``dest`` (default: back to ``path``). Nothing is written to
        the original until :meth:`save` is called, which is what makes it safe
        to point this at somebody else's real documents. Once ``dest`` is
        given it becomes the file this document writes to for the rest of its
        life, including the implicit save performed when the file is closed,
        so a named destination cannot leak edits back into the document it was
        opened from.
        '''
        pxd, workdir = cls._pair(path, readonly=False)
        self = cls(pxd, workdir, writable=True)
        self.dest = os.path.abspath(dest or pxd._orig)
        if isinstance(pxd, PXDZipFile):
            pxd._orig = self.dest
        return self

    @staticmethod
    def _pair(path, readonly):
        pxd = PXDZipFile(path)
        if readonly:
            pxd._db.close()
            uri = 'file:' + str(pxd.path / 'metadata.info') + '?mode=ro'
            pxd._db = sqlite3.connect(uri, uri=True)
        workdir = pxd.workdir if isinstance(pxd, PXDZipFile) else str(pxd.path)
        return pxd, workdir

    def close(self):
        if self.writable and self.edited and not self._saved:
            self.save()
        try:
            self.pxd.close()
        finally:
            if isinstance(self.pxd, PXDZipFile):
                self.pxd._tmp = None       # keep the scratch copy for save()
                try:
                    self.pxd.__del__()
                except Exception:
                    pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- reading ----------------------------------------------------------

    @property
    def size(self):
        return self.pxd.size

    @property
    def version(self):
        '''Which Pixelmator build wrote this file (name, version, OS, ...).'''
        return getattr(self.pxd, 'source_version', None)

    @property
    def guides(self):
        return self.pxd.guides

    def _layer_info(self, layer_id):
        """Wrap a ``document_layers.id`` in the LayerInfo for this document."""
        for row in rows_src(self.pxd):
            if row[0] == layer_id:
                info = {}
                for key, value in self.pxd._db.execute(
                    'select key, value from layer_info where layer_id = ?',
                    (layer_id,)
                ):
                    info[key] = bytes(value or b'')
                return LayerInfo(self, {
                    'id': row[0], 'uuid': row[1], 'parent': row[2],
                    'index': row[3], 'type': row[4], 'raw': info,
                })
        return None

    def _resolve(self, layer):
        """Accept a :class:`LayerInfo`, a row id or a layer name."""
        if isinstance(layer, LayerInfo):
            return layer
        if isinstance(layer, int):
            found = self._layer_info(layer)
            if found is None:
                raise LookupError(layer)
            return found
        return self.find(layer)

    def layers(self, include_masks=True):
        info = {}
        for lid, key, value in self.pxd._db.execute(
            'select layer_id, key, value from layer_info'
        ):
            info.setdefault(lid, {})[key] = bytes(value or b'')
        out = []
        for lid, identifier, parent, index, type_ in rows_src(self.pxd):
            raw = info.get(lid, {})
            if not include_masks and _is_mask(raw):
                continue
            out.append(LayerInfo(self, {
                'id': lid, 'uuid': identifier, 'parent': parent,
                'index': index, 'type': type_, 'raw': raw,
            }))
        return out

    def find(self, name, include_masks=False):
        '''
        The single layer called ``name``.

        Pixelmator happily keeps several layers under one name ("Image Layer"
        appears three times in one of the test documents), so an ambiguous
        search is an error rather than a coin toss — use :meth:`find_all` when
        names repeat, or match on ``layer.id``. Masks are skipped unless you
        ask for them; they normally go by ``layer.mask``.
        '''
        found = self.find_all(name, include_masks=include_masks)
        if not found:
            raise LookupError(name)
        if len(found) > 1:
            raise LookupError(
                f'{name!r} matches {len(found)} layers '
                f'(ids {", ".join(str(l.id) for l in found)}); '
                f'use find_all()')
        return found[0]

    def find_all(self, name, include_masks=False):
        '''Every layer called ``name``, in document order.'''
        return [l for l in self.layers(include_masks=include_masks)
                if l.name == name]

    def duplicate(self, layer, parent=None, index=None, name=None,
                  position=None, user_info=None):
        '''
        Copy a layer, pxdlib-style: a new row in ``document_layers`` plus a
        copy of every ``layer_info`` row it owns.

        Raster tiles are shared rather than copied: a tile is a row in
        ``layer_tiles`` whose ``identifier`` names a file in ``data/``, and
        nothing keys that file off the layer's own UUID, so the copy points at
        the same pixels (which is also what Pixelmator's own duplicate does for
        a freshly copied layer).

        ``position`` overrides the centre as ``document_layers`` stores it,
        i.e. layer-local pixels at the document's backing scale (the value
        ``LayerInfo.position`` reports is half of it, see
        :mod:`pxdlib.structure`). Returns the fresh layer.

        ``user_info`` replaces the ``user-info-data`` plist (app-side
        bookkeeping, an empty dictionary in documents saved by Pixelmator);
        leave it unset to copy the source layer's verbatim.
        '''
        if not self.writable:
            raise TypeError(
                'this document was opened read-only; '
                'use Document.edit_to() to edit one')
        db = self.pxd._db
        with self._writing():
            old_id = layer.id if isinstance(layer, LayerInfo) else int(layer)
            row = db.execute(
                'select id, identifier, parent_identifier, index_at_parent,'
                ' type from document_layers where id = ?', (old_id,)
            ).fetchone()
            if row is None:
                raise LookupError('no such layer: %r' % (layer,))
            _id, uuid_, parent_uuid, index_at_parent, type_ = row

            if parent is None:
                parent_uuid = None
                new_index = (int(index_at_parent) if index is None
                             else int(index))
            elif isinstance(parent, LayerInfo):
                parent_uuid, new_index = parent.uuid, int(index or 0)
            else:
                parent_uuid, new_index = str(parent), int(index or 0)
            if index is None:
                top = db.execute(
                    'select max(index_at_parent) from document_layers'
                    ' where parent_identifier is ? or'
                    ' (? is null and parent_identifier is null)',
                    (parent_uuid, parent_uuid)).fetchone()[0]
                new_index = int(top or 0) + 1

            new_uuid = str(_uuid4())
            db.execute(
                'insert into document_layers'
                ' (identifier, parent_identifier, index_at_parent, type)'
                ' values (?, ?, ?, ?)',
                (new_uuid, parent_uuid, new_index, type_))
            new_id = db.execute('select last_insert_rowid()').fetchone()[0]

            db.execute(
                'insert into layer_info (layer_id, key, value)'
                ' select ?, key, value from layer_info where layer_id = ?',
                (new_id, old_id))
            db.execute(
                'insert or ignore into layer_tiles'
                ' (layer_id, identifier, timestamp, size, format, metadata)'
                ' select ?, identifier, timestamp, size, format, metadata'
                ' from layer_tiles where layer_id = ?', (new_id, old_id))
            db.execute(
                'insert or ignore into storable_info'
                ' (identifier, timestamp, content_uti, layer_identifier,'
                ' user_data, options)'
                ' select identifier, timestamp, content_uti, ?, user_data,'
                ' options from storable_info where layer_identifier = ?',
                (new_uuid, uuid_))

            def setinfo(key, value):
                db.execute(
                    'insert into layer_info (layer_id, key, value)'
                    ' values (?, ?, ?)'
                    ' on conflict (layer_id, key) do update'
                    ' set value = excluded.value',
                    (new_id, key, value))

            if name is not None:
                setinfo('name', make_blob(b'Strn', str(name)))
            if position is not None:
                # stored doubled, which is what pxdlib's `position` undoes
                setinfo('position', make_blob(b'PTPt', *position))
            if user_info:
                setinfo('user-info-data', plistlib.dumps(user_info))

            self.pxd._layer_cache.pop(new_id, None)

        fresh = [x for x in self.layers() if x.id == new_id]
        return fresh[0] if fresh else None

    # -- editing ----------------------------------------------------------

    class _Writing:
        """Outermost write block: opens the transaction, and commits it."""

        def __init__(self, doc):
            self.doc = doc
            self._gen = None

        def __enter__(self):
            if not self.doc.writable:
                raise TypeError(
                    'this document was opened read-only; '
                    'use Document.edit_to() to edit one')
            # Go through _writing() rather than pxdlib's own __enter__ so the
            # depth counter starts here: anything the block calls in turn
            # (duplicate(), a payload save()) joins this transaction instead
            # of committing one of its own.
            self._gen = self.doc._writing()
            self._gen.__enter__()
            return self.doc

        def __exit__(self, *exc):
            self._gen.__exit__(*exc)
            self.doc.edited = True

    def edit(self):
        """Context manager opening the document for writing."""
        return Document._Writing(self)

    def mask_with(self, layer, source, density=1.0, background=0.0,
                  flags=None):
        '''
        Clip ``layer`` with a copy of ``source``, the way Pixelmator does it.

        Either layer may be given as a :class:`LayerInfo`, a row id or a name.

        The app has no command for this on the file level: drawing a shape and
        pressing *Mask* simply adds a second row that carries the mask flag.
        That row shape is measured, not guessed -- across the sample corpus all
        80 masks set ``maskType`` to 10 for a vector (66 of them) or 1 for a
        raster (13 of the 14), ``maskDensity`` to 1.0 and ``maskBackgroundValue``
        to 0.0,
        and every one of them is a child of the layer it clips, filed at the
        sentinel ``index_at_parent`` 32767. A vector mask also carries the
        shape and style of the shape it came from, so those keys are copied
        from ``source``; a raster mask shares its source's tiles, as a real one
        does.

        ``flags`` is the row's flag word and it decides whether the mask does
        anything. Bit 4 is the mask flag, and bit 8 is a second bit every one
        of the 80 masks in the sample corpus sets and that no other row sets;
        bit 0 is visibility. The app ignores a mask that is missing either of
        the last two: on a copy of one test document flags 144 and 145 (mask
        bit with visibility, no bit 8) and flags 272 (mask bit with bit 8, not
        visible) exported **pixel-identical** to the unmasked baseline, while
        273 and 337 changed 525,612 and 826,632 pixels. A raster mask was
        exported at 337 too (525,650 pixels), and its control -- the same file
        with the mask row deleted -- exported 0, so the row alone is the
        difference. Left at ``None`` the word follows the kind of the new row:
        273, the commonest word among real vector masks (49 of the 80), or 337
        for a raster mask, which adds the raster bit every raster mask in the
        corpus carries.

        Returns the new mask layer.
        '''
        source = self._resolve(source)
        target = self._resolve(layer)
        src_id = source.id
        db = self.pxd._db
        # One transaction for the whole operation. `duplicate()` opens and
        # joins one itself, but pxdlib's `mask`/`is_mask` setters assert that a
        # transaction is open, and they run between the duplicate below and the
        # metadata writes -- outside a block the commit inside `duplicate()`
        # leaves the setters with nothing to write in.
        with self._writing():
            copy = self.duplicate(source)
            if flags is None:
                flags = 273 if copy.type == 3 else 337
            target.mask = copy
            for key in ('shape-shapeData', 'styles-data'):
                row = db.execute(
                    'select value from layer_info where layer_id = ? and key = ?',
                    (src_id, key)
                ).fetchone()
                if row is not None:
                    db.execute(
                        'insert or replace into layer_info (layer_id, key, value)'
                        ' values (?, ?, ?)',
                        (copy.id, key, row[0])
                    )
            # `maskType` is a padded 16-bit int, and the four kind bytes are
            # written byte-reversed on disk: pxdlib's `SI16` entry reproduces
            # those bytes exactly. The value follows the kind of the row --
            # 10 for all 66 vector masks, 1 for 13 of the 14 raster ones (one
            # oddball is 3). Prefer a mask of the same kind that the document
            # already carries, so a file stays internally consistent.
            row = db.execute(
                "select li.value from layer_info li"
                " join document_layers dl on dl.id = li.layer_id"
                " where li.key = 'maskType' and dl.type = ? limit 1",
                (copy.type,)
            ).fetchone()
            exemplar = row[0] if row else None
            mask_type = (bytes(exemplar) if exemplar is not None
                         else bytes(make_blob(
                             b'SI16', 10 if copy.type == 3 else 1)))
            for key, value in (('flags', make_blob(b'UI64', int(flags))),
                               ('maskType', mask_type),
                               ('maskDensity', make_blob(b'Dble', density)),
                               ('maskBackgroundValue',
                                make_blob(b'Dble', background))):
                db.execute(
                    'insert or replace into layer_info (layer_id, key, value)'
                    ' values (?, ?, ?)',
                    (copy.id, key, value)
                )
        return copy

    def save(self, dest=None):
        '''
        Rebuild the ``.pxd`` from the scratch copy.

        Call this after a :meth:`edit` block. ``dest`` defaults to the path
        given to :meth:`edit_to` (or the original file), so you can write the
        result somewhere else and leave the source untouched.
        '''
        if not self.writable:
            raise TypeError(
                'this document was opened read-only; use Document.edit_to()')
        pxd = self.pxd
        if getattr(pxd, '_writing_depth', 0):
            raise RuntimeError(
                'save() inside an edit() block: close the block first, the '
                'transaction it holds is where your edits live')
        if self._db_open():
            pxd.close()          # commit the transaction edit() left open
        dest = os.path.abspath(dest or getattr(self, 'dest', pxd._orig))
        self._saved = dest
        self.edited = False
        with zipfile.ZipFile(dest + '.tmp', 'w', zipfile.ZIP_STORED) as z:
            pxd.write_archive(z, self.workdir)
        os.replace(dest + '.tmp', dest)
        return self

    @contextmanager
    def _writing(self):
        '''
        Open a write transaction, or join the one already open.

        pxdlib's ``__enter__``/``__exit__`` are not reentrant, and its
        ``begin exclusive`` is a plain SQLite transaction that does not
        nest: an inner block that committed would leave an outer
        ``edit()`` block with no transaction to write in, and the next
        ``PXDFile.close()`` would raise ``cannot commit - no transaction
        is active``. A depth counter on the file object means the
        outermost block owns the transaction and only it commits.
        '''
        pxd = self.pxd
        depth = getattr(pxd, '_writing_depth', 0)
        began = False
        if depth == 0:
            if not pxd._db.in_transaction:
                # ``begin exclusive`` inside an implicit transaction raises,
                # so only ask for one when the connection is idle.
                pxd._db.execute('begin exclusive')
                began = True
            pxd._closed = False
        pxd._writing_depth = depth + 1
        try:
            yield pxd
        finally:
            pxd._writing_depth = depth
            if depth == 0 and sys.exc_info()[0] is None:
                # A payload object the script edited but never saved used to be
                # dropped in silence; refuse to commit instead.
                for layer in self.layers():
                    layer._check_unsaved()
            if depth == 0 and (began or pxd._db.in_transaction):
                pxd.close()      # commits; nothing may write after this

    def _db_open(self):
        try:
            self.pxd._db.execute('select 1')
        except Exception:
            return False
        return True

    def thumbnail(self, dest=None):
        '''
        Write the rendered preview Pixelmator stores in ``QuickLook/``.

        Returns the path written. Note this is a *stale* snapshot from the last
        time the document was saved in Pixelmator, so it shows the document as
        its author last saw it — handy for knowing what you are about to edit,
        but it does not reflect programmatic changes.
        '''
        data = thumbnail_bytes(self.workdir)
        if data is None:
            raise FileNotFoundError('no QuickLook thumbnail in document')
        if dest is None:
            return data
        with open(dest, 'wb') as f:
            f.write(data)
        return dest

    def tiles(self):
        '''Raster tile records: (layer_id, tile uuid, stored format header).'''
        out = []
        for lid, ident, fmt in self.pxd._db.execute(
            'select layer_id, identifier, format from layer_tiles'
        ):
            tile_uuid = None
            try:
                tile_uuid = blob(ident)[0]
                if isinstance(tile_uuid, bytes):
                    tile_uuid = tile_uuid.decode()
            except Exception:
                pass
            head = bytes(fmt or b'')[:32]
            m = _PXMAGIC.search(bytes(fmt or b''))
            out.append({
                'layer_id': lid,
                'uuid': tile_uuid,
                'container': 'Fmrt',
                'heif': bool(m),
                'head': head,
            })
        return out


def rows_src(pxd):
    return pxd._db.execute(
        'select id, identifier, parent_identifier, index_at_parent, type'
        ' from document_layers'
        ' order by parent_identifier is not null, index_at_parent, id'
    ).fetchall()


def _is_mask(info):
    flags = info.get('flags')
    if not flags:
        return False
    try:
        n = blob(flags)
        n = n[0] if isinstance(n, (list, tuple)) else n
    except Exception:
        return False
    return bool(int(n) & (1 << 4))


def thumbnail_bytes(workdir):
    import os
    for name in ('Thumbnail.webp', 'Thumbnail.tiff', 'Thumbnail.png'):
        p = os.path.join(workdir, 'QuickLook', name)
        if os.path.exists(p):
            with open(p, 'rb') as f:
                return f.read()
    return None


def app_version(workdir):
    from .container import app_version as _av
    import os
    return _av(os.path.join(workdir, 'metadata.info'))
