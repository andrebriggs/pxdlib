"""
Editing binary plists that carry NSKeyedArchiver references.

Several Pixelmator payloads -- a text layer's characters, and every layer's
``user-info-data`` -- are stored as base64 ``NSKeyedArchiver`` archives,
which are binary plists.  Python can read those (``plistlib`` returns a
reference to another object as a ``plistlib.UID``), but it cannot write them
back: ``plistlib.UID`` is not an ``int`` subclass, so ``plistlib.dumps``
raises ``TypeError: unsupported type`` on any archive that uses references.
Editing one of those payloads therefore means handling the binary plist
format directly.

Rather than re-encode a whole document -- the object *order* Apple's archiver
chose is not something we can reproduce reliably, and the file is indexed by
that order -- this module rewrites one object in place and rebuilds the
offset table.  Every other object keeps its original bytes, so nothing else
can drift.  The scanner refuses to patch a document where its model of the
format does not hold, which is the safety net for that.

Format summary (as Apple documents it, plus the details this module needs):

``bplist00``                 magic, 8 bytes
object data                  one object per entry, in table order, packed
                             back to back with no padding
padding                      occasionally a few unused bytes
offset table                 ``num`` big-endian ints of ``intSize`` bytes,
                             giving each object's offset in the data
trailer                      the last 32 bytes: 5 unused, 1 unused,
                             ``intSize``, ``refSize``, ``num``,
                             ``topObject``, ``tableOffset``

The arithmetic that actually holds, and the one to validate a file with:
``tableOffset + num * intSize + 32 == len(data)``.  ``tableOffset`` is the
absolute byte where the table starts, the objects end exactly there, and the
table plus the trailer fill the rest of the file -- so whenever an edit
changes the size of the object data, the rewritten table offset has to move
with it.  Recomputing it from a length that does not include your own table
is how these files silently turn into ``InvalidFileException``.

An object starts with a type byte whose high nibble is the kind: 0x00 null,
0x08 false, 0x09 true, 0x0F fill, 0x1X int (2**X bytes, big-endian, two's
complement), 0x2X real, 0x3X date, 0x4X data, 0x5X ASCII string, 0x6X
UTF-16BE string, 0x80 UID (a reference, ``refSize`` bytes -- 0x6X is *not* a
reference, which is easy to guess wrong), 0xA0+X array, 0xC0+X set, 0xD0+X
dict (references, then values).  For the sized kinds the low nibble is the
element count, or 0xF when the count does not fit, in which case it is
followed by an int object holding the real count.
"""

import plistlib

MAGIC = b'bplist00'
TRAILER = 32

_FILL = 0x00
_INT = 0x10
_REAL = 0x20
_DATE = 0x30
_DATA = 0x40
_STRING_ASCII = 0x50
_STRING_UTF16 = 0x60
_UID_REF = 0x80
_ARRAY = 0xA0
_SET = 0xC0
_DICT = 0xD0


class BplistError(ValueError):
    """Raised when bytes are not a binary plist this module can rewrite."""


def read_trailer(data):
    """Return ``(int_size, ref_size, num_objects, top, table_offset)``."""
    if not data.startswith(MAGIC):
        raise BplistError('not a binary plist: %r' % (data[:8],))
    if len(data) < len(MAGIC) + TRAILER:
        raise BplistError('binary plist is too short')
    tail = data[-TRAILER:]
    int_size, ref_size = tail[6], tail[7]
    if int_size not in (1, 2, 4, 8) or ref_size not in (1, 2, 4, 8):
        raise BplistError('implausible sizes: %d/%d' % (int_size, ref_size))
    num = int.from_bytes(tail[8:16], 'big')
    top = int.from_bytes(tail[16:24], 'big')
    offset = int.from_bytes(tail[24:32], 'big')
    if offset + num * int_size + TRAILER > len(data):
        raise BplistError('table and trailer do not fit in the file: '
                          '%d + %d*%d + %d > %d'
                          % (offset, num, int_size, TRAILER, len(data)))
    if offset + num * int_size + TRAILER != len(data) and offset != len(data):
        raise BplistError('trailing bytes after the trailer at %d' % len(data))
    return int_size, ref_size, num, top, offset


def read_offsets(data, int_size, num, table_offset):
    """The byte offset of each object, in table order."""
    end = table_offset + num * int_size
    return [int.from_bytes(data[at:at + int_size], 'big')
            for at in range(table_offset, end, int_size)]


def object_end(data, start, ref_size):
    """
    The index just past the object beginning at ``start``.

    Walking the table with this function covers the data region exactly: the
    objects sit back to back, so the end of the last one is the start of any
    padding before the offset table.
    """
    marker = data[start]
    kind, low = marker & 0xF0, marker & 0x0F
    at = start + 1
    if kind == _UID_REF:
        return at + ref_size
    if kind == _FILL:
        # 0x00-0x0F carry no payload: null, false, true, fill, and the small
        # integers Apple writes as 1-byte ints.
        return at
    if kind in (_INT, _REAL):
        return at + (1 << low)
    if kind == _DATE:
        return at + (3 if low == 0x0B else 1 << (low - 0x0C))

    count = low
    if low == 0x0F:
        size_marker = data[at]
        if size_marker & 0xF0 != _INT:
            raise BplistError('bad length marker 0x%02x at %d'
                              % (size_marker, at))
        size = 1 << (size_marker & 0x0F)
        count = int.from_bytes(data[at + 1:at + 1 + size], 'big')
        at += 1 + size
    if kind in (_DATA, _STRING_ASCII):
        return at + count
    if kind == _STRING_UTF16:
        return at + 2 * count
    if kind in (_ARRAY, _SET, _DICT):
        step = ref_size * 2 if kind == _DICT else ref_size
        return at + count * step
    raise BplistError('unknown object type 0x%02x at %d' % (marker, start))


def scan(data):
    """
    Describe a document: every object offset and its length, plus the sizes
    needed to rewrite it.

    Raises :class:`BplistError` unless the objects turn out to be adjacent in
    table order and to stop at (or before) the offset table, which is what
    makes an in-place rewrite safe.
    """
    int_size, ref_size, num, top, table_offset = read_trailer(data)
    offsets = read_offsets(data, int_size, num, table_offset)
    lengths = {}
    for index, start in enumerate(offsets):
        end = object_end(data, start, ref_size)
        if start in lengths and lengths[start] != end - start:
            raise BplistError('offset %d is listed twice with two lengths'
                              % start)
        if index + 1 < num and end != offsets[index + 1]:
            raise BplistError('objects %d and %d are not adjacent '
                              '(%d..%d vs next %d)'
                              % (index, index + 1, start, end,
                                 offsets[index + 1]))
        lengths[start] = end - start
    objects_end = (max(lengths) + lengths[max(lengths)]) if lengths \
        else len(MAGIC)
    if objects_end != table_offset:
        raise BplistError('objects end at %d but the trailer says %d'
                          % (objects_end, table_offset))
    return {
        'offsets': offsets,
        'lengths': lengths,
        'ref_size': ref_size,
        'int_size': int_size,
        'top': top,
        'num': num,
        'table_offset': table_offset,
        'objects_end': objects_end,
    }


def string_at(data, start):
    """Decode the string object at ``start``, or ``None`` if it is not one."""
    marker = data[start]
    kind, low = marker & 0xF0, marker & 0x0F
    at = start + 1
    count = low
    if low == 0x0F:
        size_marker = data[at]
        size = 1 << (size_marker & 0x0F)
        count = int.from_bytes(data[at + 1:at + 1 + size], 'big')
        at += 1 + size
    if kind == _STRING_ASCII:
        return data[at:at + count].decode('ascii', 'replace')
    if kind == _STRING_UTF16:
        return data[at:at + 2 * count].decode('utf-16-be', 'replace')
    return None


def encode_string(value):
    """Object bytes for a string, choosing ASCII or UTF-16 the way Apple does."""
    try:
        body = value.encode('ascii')
        marker, count = _STRING_ASCII, len(body)
    except UnicodeEncodeError:
        body = value.encode('utf-16-be')
        marker, count = _STRING_UTF16, len(value)
    return _sized(marker, count) + body


def _sized(marker, count):
    """``marker | count``, escalating to an explicit int object when needed."""
    if count < 0x0F:
        return bytes([marker | count])
    for size in (1, 2, 4, 8):
        if count < 1 << (8 * size):
            return (bytes([marker | 0x0F, _INT | (size - 1)])
                    + count.to_bytes(size, 'big'))
    raise BplistError('count too large: %d' % count)


def replace_string(data, old, new):
    """
    Swap one string object's characters and return ``(bytes, decoded)``.

    ``old`` has to match exactly one string object, not merely one occurrence
    of those bytes -- attribute names and dictionary keys are strings too,
    and patching one of those by accident would silently rename it.  The
    result is re-read with ``plistlib`` and returned so the caller can assert
    what changed.
    """
    info = scan(data)
    offsets, lengths = info['offsets'], info['lengths']
    matches = [off for off in offsets if string_at(data, off) == old]
    if not matches:
        raise BplistError('no string object holds %r' % (old,))
    if len(matches) > 1:
        raise BplistError('%r is held by %d string objects'
                          % (old, len(matches)))
    target = matches[0]
    new_object = encode_string(new)

    # Copy the data region object by object.  The last gap must stop at the
    # end of the last object: the bytes between there and ``table_offset``
    # *are* the old offset table, and copying them would put two tables in
    # the output.
    original_end = max(lengths) + lengths[max(lengths)] if lengths \
        else len(MAGIC)
    pieces = []
    cursor = len(MAGIC)
    for start in sorted(lengths):
        pieces.append(data[cursor:start])
        pieces.append(new_object if start == target
                      else data[start:start + lengths[start]])
        cursor = start + lengths[start]
    pieces.append(data[cursor:original_end])

    # Rebuild the offset table: everything after the patched object moved.
    # Walking the offsets in table order yields the entries back in table
    # order, because Apple packs the objects out in that same order.
    object_data = b''.join(pieces)
    table = bytearray()
    at = len(MAGIC)
    for start in sorted(lengths):
        table.extend(at.to_bytes(info['int_size'], 'big'))
        at += len(new_object) if start == target else lengths[start]
    body = object_data + bytes(table)
    trailer = (b'\x00' * 5 + bytes([0, info['int_size'], info['ref_size']])
               + info['num'].to_bytes(8, 'big')
               + info['top'].to_bytes(8, 'big')
               # The table starts where the object data ends, and the trailer
               # has to say so: a stale offset here leaves the reader
               # ``num * int_size`` bytes short of the table it asked for.
               + (len(MAGIC) + len(object_data)).to_bytes(8, 'big'))
    out = MAGIC + body + trailer
    return out, plistlib.loads(out)


def roundtrips(data):
    """
    True when re-writing a document's first string object leaves both the
    decoded value and the bytes unchanged -- the smoke test for the writer.
    """
    info = scan(data)
    for off in info['offsets']:
        value = string_at(data, off)
        if value is not None:
            out, decoded = replace_string(data, value, value)
            return out == data and decoded == plistlib.loads(data)
    return True


def follow(decoded, path):
    """
    Walk ``path`` through a decoded archive, dereferencing references.

    Each step is a key (or a ``(key, subkey)`` pair); every value found is
    followed when it turns out to be a ``plistlib.UID``.  Used to name the
    string to patch instead of hoping a word is unique in the document.
    """
    node = decoded
    for step in path:
        node = node[step] if not isinstance(step, tuple) else node[step[0]][step[1]]
        while isinstance(node, plistlib.UID):
            node = decoded['$objects'][int(node)]
    return node


def replace_at(data, path, new):
    """
    Replace the string that ``follow(data, path)`` lands on.

    Same return value as :func:`replace_string`, and the same uniqueness
    requirement, but the caller says which object it means.
    """
    decoded = plistlib.loads(data)
    current = follow(decoded, path)
    if not isinstance(current, str):
        raise BplistError('path ends on %r, not a string' % (current,))
    return replace_string(data, current, new)
