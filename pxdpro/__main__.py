"""
Command-line inspector for Pixelmator Pro documents.

    python -m pxdpro inspect "Some File.pxd" [--json] [--masks]
    python -m pxdpro thumbnail "Some File.pxd" out.png
    python -m pxdpro versions "Some File.pxd" [...]

Accepts both the modern single-file ``.pxd`` archives and the older folder
bundles. ``inspect`` is read-only and never touches the file on disk.
"""

import argparse
import json
import os
import sys
import zipfile

from .container import (MASK, PXDContainer, app_version, blob_angle,
                        blob_canvas, blob_flag, blob_flags, blob_opacity,
                        blob_point, blob_string, blob_strings, is_archive)
from .doc import LAYER_TYPES, Styles, ColorAdjustments, Effect, unwrap, _json


def _brief(layer):
    raw = layer['raw']
    out = {
        'type': layer['typeName'],
        'name': _text(raw.get('name')),
        'position': _point(raw.get('position')),
        'size': _point(raw.get('size')),
        'opacity': _opacity(raw.get('opacity')),
        'angle': _angle(raw.get('angle')),
        'visible': _visible(raw.get('flags')),
        'locked': _locked(raw.get('flags')),
        'isMask': bool(blob_flag(raw.get('flags'), MASK)),
        'blend': _text(raw.get('blendMode')),
        'tiles': layer['tiles'],
    }
    styles = _json(raw.get('styles-data'))
    if styles is not None:
        s = Styles(raw['styles-data'])
        out['styles'] = {
            'fills': [_style_repr(f) for f in s.fills],
            'strokes': [_style_repr(x) for x in s.strokes],
            'shadows': [_style_repr(x) for x in s.shadows],
            'versions': s.versions,
        }
    if raw.get('color-adjustments') is not None:
        ca = ColorAdjustments(raw['color-adjustments'])
        out['adjustments'] = [
            {'name': a.name, 'tag': a.tag, 'enabled': a.enabled,
             'knobs': _plain(a.parameters)}
            for a in ca.items
        ]
    if raw.get('effects-data') is not None:
        payload = _json(raw['effects-data'])
        body = unwrap(payload)
        entries = body if isinstance(body, list) else [payload]
        out['effects'] = [Effect(e).names for e in entries]
    if raw.get('text-stringData') is not None:
        out['text'] = _text_string(raw['text-stringData'])
    return out


def _style_repr(s):
    g = s.gradient
    solid = s.color.hex if s.color else None
    # A fill or stroke always carries both a solid colour and a gradient. For
    # a fill ``fT`` says which one is live; a stroke has no such flag, and
    # stops that differ from the solid colour are the default black-to-white
    # scaffold Pixelmator leaves behind, so they are not reported as live.
    live_gradient = getattr(s, 'fill_type', None) == 'gradient'
    if (not live_gradient and g and g.stops and solid
            and getattr(s, 'fill_type', None) is not None):
        live_gradient = all(x.color.hex == solid for x in g.stops)
    gradient_live = bool(g) and live_gradient
    return {
        'enabled': s.enabled,
        'opacity': s.opacity,
        'blend': s.blend_mode,
        'fillType': s.fill_type,
        'color': solid,
        'alpha': round(s.color.alpha, 3) if s.color else None,
        'gradient': (
            {'kind': g.kind,
             'stops': [{'color': x.color.hex, 'at': round(x.position, 3)}
                       for x in g.stops]}
            if g and gradient_live else None
        ),
        'gradientAvailable': bool(g),
        'width': getattr(s, 'width', None),
        'strokeType': getattr(s, 'stroke_type', None),
        'strokePosition': getattr(s, 'stroke_position', None),
        'blur': getattr(s, 'blur', None),
        'version': s.version,
    }


def _gradient_text(g):
    stops = ' '.join(f"{x['color']}@{x['at']:g}" for x in g['stops'])
    return f"{g['kind']}[{stops}]"


def _fill_line(f):
    if f['fillType'] == 'gradient' and f['gradient']:
        text = f"gradient {_gradient_text(f['gradient'])}"
    else:
        text = f"color    {f['color']} a={f['alpha']}"
        if f['fillType'] == 'color' and f.get('gradientAvailable'):
            text += ' (gradient also stored; set fT=1 to switch on)'
    if not f['enabled']:
        text += ' [off]'
    return text + f" blend={f['blend']} op={f['opacity']}"


def _stroke_line(s):
    text = f"{s['color']} width={s['width']}"
    if s.get('strokeType'):
        text += f" {s['strokeType']}/{s['strokePosition']}"
    if not s['enabled']:
        text += ' [off]'
    return text + f" op={s['opacity']}"


def _adjustment_line(a):
    knobs = a['knobs']
    if not isinstance(knobs, dict):
        return f"{a['name']} = {knobs}"
    scalars = [f"{k}={v:g}" if isinstance(v, float) else f"{k}={v}"
               for k, v in sorted(knobs.items())
               if isinstance(v, (int, float, str, bool))]
    nested = ','.join(sorted(k for k in knobs
                             if not isinstance(knobs[k],
                                               (int, float, str, bool))))
    text = f"{a['name']} " + (' '.join(scalars) if scalars else '')
    if nested:
        text += f" [{nested}: see --json]"
    return text.strip()


def _plain(obj):
    try:
        return json.loads(json.dumps(obj, default=str))
    except Exception:
        return str(obj)


# --- minimal blob readers (so `inspect` works without pxdlib's layer model) --

def _blob_bytes(raw):
    if raw is None:
        return None
    return raw if isinstance(raw, bytes) else bytes(raw)


_text = blob_string
_point = blob_point
_opacity = blob_opacity
_flag = blob_flags
_canvas = blob_canvas
_strings = blob_strings
_angle = blob_angle


def _visible(raw):
    f = _flag(raw)
    return None if f is None else bool(f & 1)


def _locked(raw):
    f = _flag(raw)
    return None if f is None else bool(f & 2)


def _text_string(raw):
    import plistlib
    raw = _blob_bytes(raw)
    try:
        top = plistlib.loads(raw)
    except Exception:
        return None
    for obj in top.get('$objects', []):
        if isinstance(obj, dict) and 'NS.string' in obj:
            return obj['NS.string']
    return None


def cmd_inspect(args):
    docs = []
    for path in args.paths:
        with PXDContainer(path) as c:
            layers = c.layers(include_masks=args.all)
            info = c.document_info()
            payload = {
                'file': path,
                'container': 'zip' if is_archive(path) else 'bundle',
                'writtenBy': app_version(c.db_path),
                'size': _canvas(info.get('size')),
                'layers': [_brief(l) for l in layers],
                'layerCount': len(layers),
            }
            docs.append(payload)
    if args.json:
        out = docs[0] if len(docs) == 1 else docs
        print(json.dumps(out, indent=1, default=str))
        return
    for d in docs:
        v = d['writtenBy'] or {}
        print(f"== {d['file']}")
        print(f"   container={d['container']}  canvas={d['size']}  "
              f"layers={d['layerCount']}  "
              f"written by {v.get('app')} {v.get('version')} "
              f"({v.get('system')})")
        for l in d['layers']:
            name = l['name'] + (' (mask)' if l['isMask'] else '')
            print(f"   {l['type']:<10} {str(name)!r:<26} pos={l['position']} "
                  f"size={l['size']} op={l['opacity']} "
                  f"vis={l['visible']} lock={l['locked']} "
                  f"rot={l['angle']}")
            st = l.get('styles')
            if st:
                for f in st['fills']:
                    print(f"        fill  {_fill_line(f)}")
                for s in st['strokes']:
                    print(f"        stroke {_stroke_line(s)}")
            for a in l.get('adjustments') or []:
                if a['enabled']:
                    print(f"        adj   {_adjustment_line(a)}")
            for e in l.get('effects') or []:
                print(f"        fx    {e}")
            if l.get('text') is not None:
                print(f"        text  {l['text'][:70]!r}")


def cmd_thumbnail(args):
    import shutil
    import tempfile
    src = args.path
    tmp = tempfile.mkdtemp(prefix='pxdpro-thumb-')
    if is_archive(src):
        with zipfile.ZipFile(src) as z:
            z.extractall(tmp)
        root = tmp
    else:
        root = src
    for name in ('Thumbnail.webp', 'Thumbnail.tiff', 'Thumbnail.png'):
        p = os.path.join(root, 'QuickLook', name)
        if os.path.exists(p):
            shutil.copy(p, args.dest)
            print(args.dest)
            break
    else:
        sys.exit('no QuickLook preview found')
    shutil.rmtree(tmp, ignore_errors=True)


def cmd_versions(args):
    from .container import app_version
    for path in args.paths:
        if is_archive(path):
            with zipfile.ZipFile(path) as z:
                z.extract('metadata.info', '/tmp')
                p = '/tmp/metadata.info'
        else:
            p = os.path.join(path, 'metadata.info')
        print(path, app_version(p))
        if is_archive(path):
            os.remove(p)


def main(argv=None):
    ap = argparse.ArgumentParser(prog='pxdpro', description=__doc__)
    sub = ap.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('inspect', help='dump layers, styles, adjustments, fx')
    p.add_argument('paths', nargs='+')
    p.add_argument('--json', action='store_true')
    p.add_argument('--masks', '--all', dest='all', action='store_true',
                   help='also list mask layers (hidden by default)')
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser('thumbnail', help='extract the stored preview image')
    p.add_argument('path')
    p.add_argument('dest')
    p.set_defaults(func=cmd_thumbnail)

    p = sub.add_parser('versions', help='which Pixelmator wrote each file')
    p.add_argument('paths', nargs='+')
    p.set_defaults(func=cmd_versions)

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == '__main__':
    main()
