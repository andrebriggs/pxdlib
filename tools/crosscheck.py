#!/usr/bin/env python3
"""
Cross-check the pxdpro readers against pxdlib's own layer model, over every
document in the Pixelmator Pro iCloud folder.

For each layer pxdlib can build, compare name / position / size / opacity /
visibility / lock / blend / rotation with what pxdpro's independent blob
readers report. Any disagreement is a format-interpretation bug in one of the
two, so this is the regression test for the reverse-engineering work.
"""

import glob
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pxdlib import PXDFile
from pxdpro import PXDContainer
from pxdpro.container import (blob_angle, blob_canvas, blob_flags,
                              blob_opacity, blob_point, blob_string)
from pxdpro.doc import LAYER_TYPES

DOCS = os.environ.get(
    'PXD_DIR',
    '/Users/andrebriggs/Library/Mobile Documents/'
    '4R6749AYRE~com~pixelmatorteam~pixelmator/Documents')

FIELDS = ('name', 'position', 'size', 'opacity', 'visible', 'locked',
          'blend', 'angle')


def norm_angle(v):
    '''355.4 and -4.576 are the same rotation; compare on one convention.'''
    return None if v is None else round(v % 360, 4)


def pxdlib_view(pxd, layer_id):
    '''What pxdlib reports for one layer.'''
    l = pxd._layer(layer_id)
    return {
        'name': l.name,
        'position': tuple(round(v, 4) for v in l.position),
        'size': tuple(round(v, 4) for v in l.size),
        'opacity': l.opacity,
        'visible': l.is_visible,
        'locked': l.is_locked,
        'blend': getattr(l.blendMode, 'value', l.blendMode),
        'angle': norm_angle(l.angle),
    }


def pxdpro_view(raw):
    '''What the standalone blob readers report for the same layer.'''
    def point(key):
        p = blob_point(raw.get(key))
        return None if p is None else tuple(round(v, 4) for v in p)
    flags = blob_flags(raw.get('flags')) or 0
    angle = blob_angle(raw.get('angle'))
    return {
        'name': blob_string(raw.get('name')),
        'position': point('position'),
        'size': point('size'),
        'opacity': blob_opacity(raw.get('opacity')),
        'visible': bool(flags & 1),
        'locked': bool(flags & 2),
        'blend': blob_string(raw.get('blendMode')),
        'angle': norm_angle(angle),
    }


def main():
    paths = sorted(glob.glob(os.path.join(DOCS, '*.pxd')))
    if not paths:
        sys.exit(f'no .pxd files under {DOCS}')
    totals = Counter()
    mismatches = []
    type_counts = Counter()
    canvases = {}

    for path in paths:
        with PXDContainer(path) as c:
            info = c.document_info()
            canvases[os.path.basename(path)] = blob_canvas(info.get('size'))
            rows = c.layers(include_masks=True)
            raws = {r['id']: r['raw'] for r in rows}
            for r in rows:
                type_counts[r['typeName']] += 1
            # pxdlib needs the unpacked bundle, which PXDContainer gives us.
            pxd = PXDFile(c.root)
            try:
                with pxd:
                    for r in rows:
                        totals['layers'] += 1
                        try:
                            a = pxdlib_view(pxd, r['id'])
                        except Exception as exc:
                            totals[f'pxdlib-error:{type(exc).__name__}'] += 1
                            mismatches.append(
                                (os.path.basename(path), r['id'],
                                 'pxdlib', str(exc), ''))
                            continue
                        b = pxdpro_view(raws[r['id']])
                        for f in FIELDS:
                            totals[f'checked:{f}'] += 1
                            if a[f] != b[f]:
                                totals[f'mismatch:{f}'] += 1
                                mismatches.append(
                                    (os.path.basename(path), r['id'], f,
                                     repr(a[f]), repr(b[f])))
            except Exception as exc:
                totals[f'open-error:{type(exc).__name__}'] += 1
                mismatches.append((os.path.basename(path), 0, 'open',
                                   str(exc), ''))

    print(f'documents: {len(paths)}   layers: {totals.pop("layers")}')
    print('layer types:', dict(type_counts))
    print()
    print(f'{"field":<10} {"checked":>8} {"mismatch":>9}')
    for f in FIELDS:
        print(f'{f:<10} {totals.pop(f"checked:{f}", 0):>8} '
              f'{totals.pop(f"mismatch:{f}", 0):>9}')
    for k, v in sorted(totals.items()):
        print(f'{k:<24} {v}')
    if mismatches:
        print('\nfirst 25 disagreements:')
        for row in mismatches[:25]:
            print('  ', ' | '.join(str(x) for x in row))
    bad_canvas = [k for k, v in canvases.items()
                  if not (isinstance(v, tuple) and all(v))]
    if bad_canvas:
        print(f'\ncanvas unreadable in {len(bad_canvas)} docs: {bad_canvas[:5]}')
    return 1 if mismatches or bad_canvas else 0


if __name__ == '__main__':
    sys.exit(main())
