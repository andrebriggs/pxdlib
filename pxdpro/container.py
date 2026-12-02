"""
Container handling for ``.pxd`` files.

Historically a ``.pxd`` was a folder bundle (like ``.app``), which is what
``pxdlib.PXDFile`` expects. Since Pixelmator Pro 3.x the same payload is
shipped as a single **uncompressed** ZIP archive (``ZIP_STORED``, with the
same entry order: ``metadata.info``, then ``data/…``, then ``QuickLook/…``).

:class:`PXDZipFile` teaches :class:`pxdlib.PXDFile` about the ZIP form: the
archive is unpacked into a scratch directory, edited there in place (SQLite
runs with ``journal_mode=DELETE`` so no stray sidecar files appear), and the
archive is rebuilt on :meth:`save` / ``__exit__``.
"""

import os
import shutil
import struct
import sqlite3
import tempfile
import zipfile

from pxdlib import PXDFile
from pxdlib.structure import blob, blend_tag

_TMP_PREFIX = 'pxdpro-'

# Pixelmator blob layout: ASCII '4-tP', the four-character type stored
# byte-reversed, a uint32 payload length, then the payload at byte 12.
# Self-describing payloads (Strn, Arry, DcVr) start with an element count at
# byte 12 and carry their items from byte 16 onwards.
COUNT = 12
PAYLOAD = 12
ITEMS = 16


def blob_type(raw):
    '''The four-character type of a Pixelmator blob, de-reversed.'''
    if not raw or raw[:4] != b'4-tP' or len(raw) < PAYLOAD:
        return None
    return raw[4:8][::-1]


def blob_string(raw):
    '''Read a ``Strn`` blob, or a ``Blnd`` tag, as text.'''
    kind = blob_type(raw)
    if kind == b'Strn':
        n = int.from_bytes(raw[COUNT:COUNT + 4], 'little')
        return raw[ITEMS:ITEMS + n].decode('utf-8', 'replace')
    if kind == b'Blnd':
        # The byte order of a blend tag depends on whether it was padded, so
        # it has to be resolved against the known tag list.
        return blend_tag(raw[PAYLOAD:PAYLOAD + 4])
    return None


def blob_strings(raw):
    """
    Every ``Strn`` entry in a blob array (``Arry``, ``DcVr``, …).

    Array payloads are a small header, a table of uint32 byte offsets, and
    then the items. The header size differs by array flavour: a plain ``Arry``
    (what ``pxdlib.structure.array_unpack`` expects) puts the element count at
    byte 16, while the ``DcVr`` arrays Pixelmator 3.x+ write put a version
    uint16 at byte 12 and the count at byte 14. Both are handled by reading
    the table base per flavour and falling back to a sequential scan.
    """
    kind = blob_type(raw)
    if kind == b'Arry':
        base = ITEMS
    elif kind == b'DcVr':
        base = PAYLOAD + 4
    else:
        return []
    if len(raw) < base + 4:
        return []
    count = int.from_bytes(raw[base:base + 4], 'little')
    items = base + 4 * (count + 1)
    out = []
    if 0 < count < 64 and items <= len(raw):
        starts = [int.from_bytes(raw[base + 4 * i:base + 4 * i + 4], 'little')
                  for i in range(count)]
        starts.append(len(raw) - items)
        for i, start in enumerate(starts[:-1]):
            entry = raw[items + start:items + starts[i + 1]]
            out.append(
                blob_string(entry) if blob_type(entry) == b'Strn' else None)
        if all(x is not None for x in out) and out:
            return out
    # Sequential scan: entries back to back, each length-prefixed and padded
    # to four bytes.
    out, i = [], base + 4
    while i + ITEMS <= len(raw):
        if blob_type(raw[i:]) != b'Strn':
            break
        n = int.from_bytes(raw[i + COUNT:i + COUNT + 4], 'little')
        out.append(raw[i + ITEMS:i + ITEMS + n].decode('utf-8', 'replace'))
        i += ITEMS + n + (-n % 4)
    return out


def blob_point(raw):
    '''
    ``PTPt`` / ``PTSz`` payload: position or size, in big-endian doubles.

    The stored doubles are half the reported value — documents keep points at
    one scale and Pixelmator reports device pixels — hence the factor of two
    ``pxdlib.structure._bare(..., mul=2)`` applies.
    '''
    kind = blob_type(raw)
    if kind not in (b'PTPt', b'PTSz') or len(raw) < PAYLOAD + 16:
        return None
    x, y = struct.unpack('>2d', raw[PAYLOAD:PAYLOAD + 16])
    return (round(x * 2, 4), round(y * 2, 4))


def blob_angle(raw):
    '''``PTFl`` payload: rotation in degrees, a big-endian double.'''
    kind = blob_type(raw)
    if kind != b'PTFl' or len(raw) < PAYLOAD + 8:
        return None
    return struct.unpack('>d', raw[PAYLOAD:PAYLOAD + 8])[0]


def blob_canvas(raw):
    '''
    ``BDSz`` payload: canvas width and height as two little-endian uint64s.

    The type is easy to misread: byte-reversed ``zSDB`` is ``BDSz`` (document
    size), which looks a lot like the geometry types but is a little-endian
    integer pair, not the big-endian doubles the ``PT*`` blobs carry.
    '''
    if blob_type(raw) != b'BDSz' or len(raw) < PAYLOAD + 16:
        return None
    return (int.from_bytes(raw[PAYLOAD:PAYLOAD + 8], 'little'),
            int.from_bytes(raw[PAYLOAD + 8:PAYLOAD + 16], 'little'))


def blob_opacity(raw):
    '''``LOpc`` payload, a little-endian uint16 in the documented 0-100 range.'''
    if blob_type(raw) != b'LOpc' or len(raw) < PAYLOAD + 2:
        return None
    return int.from_bytes(raw[PAYLOAD:PAYLOAD + 2], 'little')


def blob_flags(raw):
    '''``UI64`` payload: the raw layer flag bitfield.'''
    if blob_type(raw) != b'UI64' or len(raw) < PAYLOAD + 8:
        return None
    return int.from_bytes(raw[PAYLOAD:PAYLOAD + 8], 'little')


# Bit assignments from pxdlib.enums.LayerFlag, confirmed against documents
# written by Pixelmator Pro 3.x and 5.x.
VISIBLE, LOCKED, CLIPPING, MASK, RASTER = 1, 2, 8, 16, 64


def blob_flag(raw, bit):
    '''True/False for one flag bit, or None if there is no flag blob.'''
    flags = blob_flags(raw)
    return None if flags is None else bool(flags & bit)


def is_archive(path):
    '''True if `path` is a .pxd saved in the modern single-file ZIP form.'''
    return zipfile.is_zipfile(path)


def app_version(db_path):
    '''
    Which Pixelmator Pro wrote this document, or None.

    ``document_info.version`` holds a version-tagged blob array whose entries
    are the app name, app version, app build, hardware model and OS version.
    ``pxdlib.structure.blob`` only knows ``Arry``; documents from 3.x on write
    ``DcVr``, so the entries are read straight out of the byte stream.
    '''
    con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    try:
        row = con.execute(
            "select value from document_info where key = 'version'"
        ).fetchone()
    finally:
        con.close()
    if row is None:
        return None
    items = blob_strings(bytes(row[0] or b''))
    keys = ('app', 'version', 'build', 'hardware', 'system')
    return dict(zip(keys, items)) or None


def _rank(name):
    '''Entry order used by Pixelmator itself when writing the archive.'''
    top = name.split('/')[0]
    if top == 'metadata.info':
        return 0
    if top == 'data':
        return 1
    if top == 'QuickLook':
        return 2
    return 3


class PXDZipFile(PXDFile):
    '''
    A :class:`pxdlib.PXDFile` that can read and write a ``.pxd`` in either
    its ZIP (Pixelmator 3+) or folder-bundle (Pixelmator 2) form.

    ``PXDZipFile(path)`` extracts the archive to a scratch directory when
    needed. All reads and writes go through ``pxdlib`` unchanged; call
    :meth:`save` (or leave the ``with`` block) to write the scratch directory
    back into the archive.
    '''

    def __init__(self, path, scratch_root=None):
        path = os.path.abspath(path)
        self.archive = is_archive(path)
        self._scratch_root = scratch_root
        self._tmp = None
        if self.archive:
            self._tmp = tempfile.mkdtemp(
                prefix=_TMP_PREFIX, dir=scratch_root
            )
            with zipfile.ZipFile(path) as z:
                z.extractall(self._tmp)
            target = self._tmp
        else:
            if not os.path.isdir(path):
                raise FileNotFoundError(path)
            target = path
        self._orig = path
        super().__init__(target)

    # -- plumbing -----------------------------------------------------------

    #: The ``.pxd`` this object was opened from (bundle or archive).
    pxd_path = None

    @property
    def workdir(self):
        '''Directory holding the editable copy of the document parts.'''
        return str(self.path)

    @property
    def source_version(self):
        '''Version info of the Pixelmator build that wrote this document.'''
        return app_version(os.path.join(self.workdir, 'metadata.info'))

    def save(self, dest=None):
        '''
        Write the (possibly edited) contents back to a file.

        ``dest`` defaults to the path the document was opened from. A document
        in ZIP form is rewritten as an uncompressed archive in Pixelmator's own
        entry order; a folder document is (re)written as a folder.
        '''
        dest = os.path.abspath(dest if dest is not None else self._orig)
        src = self.workdir
        if not self.archive and dest == self._orig:
            return                      # edited in place already
        if os.path.isdir(dest):
            if os.path.abspath(dest) != src:
                shutil.rmtree(dest)
                shutil.copytree(src, dest)
            return
        tmp = dest + '.pxd-tmp'
        if os.path.exists(tmp):
            os.remove(tmp)
        with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_STORED) as z:
            self.write_archive(z, src)
        os.replace(tmp, dest)

    @staticmethod
    def write_archive(z, src):
        '''
        Write `src` into open ZipFile `z` the way Pixelmator does:
        ``metadata.info`` first, then ``data/…``, then ``QuickLook/…``, stored
        uncompressed, with an entry for every directory (including empty ones)
        after the files.

        The entry set, not the entry order, is what matters: Pixelmator reads
        archive members by name. What this does get right is the members
        themselves — the directories are collected up front so that empty ones
        survive, and an extracted archive that had dropped them still writes a
        29-member archive identical to the app's for the documents sampled
        (``roundtrip_order.py`` checks that against the original file).
        '''
        files = []
        dirs = set()
        for root, dirnames, names in os.walk(src):
            rel_root = os.path.relpath(root, src)
            for n in names:
                rel = n if rel_root == '.' else os.path.join(rel_root, n)
                rel = rel.replace(os.sep, '/')
                if os.path.basename(rel).startswith('.'):
                    continue
                files.append(rel)
            if rel_root != '.' and not any(
                    x.startswith('.') for x in rel_root.split(os.sep)):
                dirs.add(rel_root.replace(os.sep, '/') + '/')
        files.sort(key=_rank)
        for rel in files:
            z.write(os.path.join(src, rel), rel)
        for d in sorted(dirs, key=_rank):
            info = zipfile.ZipInfo(d)
            info.external_attr = (0o40755 << 16) | 0x10
            z.writestr(info, b'')

    def close(self):
        super().close()
        if self.archive and self._tmp:
            self.save()

    def __del__(self):
        try:
            super().__del__()
        except Exception:
            pass
        tmp = getattr(self, '_tmp', None)
        if tmp and os.path.isdir(tmp) and self._scratch_root is None:
            shutil.rmtree(tmp, ignore_errors=True)


class PXDContainer:
    '''
    Read-only, dependency-light view of a ``.pxd`` archive.

    Useful for bulk inspection: it never invokes ``pxdlib``'s layer classes,
    so new/unfamiliar layer types simply come back as data rather than raising.
    '''

    #: ``document_layers.type`` values seen in the wild.
    TYPES = {
        1: 'raster', 2: 'text', 3: 'vector', 4: 'group', 6: 'adjustment',
    }

    def __init__(self, path):
        self.path = os.path.abspath(path)
        self._tmp = None
        if is_archive(self.path):
            self._tmp = tempfile.mkdtemp(prefix=_TMP_PREFIX)
            with zipfile.ZipFile(self.path) as z:
                z.extractall(self._tmp)
            self.root = self._tmp
        else:
            self.root = self.path
        self.db_path = os.path.join(self.root, 'metadata.info')

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None

    def db(self):
        con = sqlite3.connect(f'file:{self.db_path}?mode=ro', uri=True)
        con.row_factory = sqlite3.Row
        return con

    def layers(self, include_masks=True):
        '''
        All layers, parent-first, in Pixelmator's display order.

        Each entry is the raw row data: ``type`` is the numeric
        ``document_layers.type`` (``TYPES`` maps it to a name), and ``raw``
        maps every ``layer_info`` key to its stored bytes so nothing is lost
        to a parser that has not caught up with the format yet.
        '''
        con = self.db()
        try:
            rows = con.execute(
                'select id, identifier, parent_identifier, index_at_parent,'
                ' type from document_layers'
                ' order by parent_identifier is not null, index_at_parent, id'
            ).fetchall()
            info = {}
            for r in con.execute(
                'select layer_id, key, value from layer_info'
            ):
                info.setdefault(r['layer_id'], {})[r['key']] = bytes(
                    r['value'] or b''
                )
            tiles = {}
            for r in con.execute(
                'select layer_id, count(*) n from layer_tiles group by 1'
            ):
                tiles[r['layer_id']] = r['n']
        finally:
            con.close()
        out = []
        for r in rows:
            d = info.get(r['id'], {})
            if not include_masks and blob_flag(d.get('flags'), MASK):
                continue
            out.append({
                'id': r['id'],
                'uuid': r['identifier'],
                'parent': r['parent_identifier'],
                'index': r['index_at_parent'],
                'type': r['type'],
                'typeName': self.TYPES.get(r['type'], f'unknown:{r["type"]}'),
                'keys': sorted(d),
                'tiles': tiles.get(r['id'], 0),
                'raw': d,
                'isMask': bool(blob_flag(d.get('flags'), MASK)),
            })
        return out

    def document_info(self):
        con = self.db()
        try:
            return {
                r['key']: bytes(r['value'] or b'')
                for r in con.execute('select key, value from document_info')
            }
        finally:
            con.close()
