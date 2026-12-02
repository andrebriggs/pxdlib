"""Rebuild a .pxd archive from an extracted tree and compare with the original.

Prints the entry list that ``PXDZipFile.write_archive`` produces next to the
list Pixelmator itself wrote, so any difference in entry set or order is
visible.
"""
import os
import shutil
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pxdpro.container import PXDZipFile          # noqa: E402

real_path = sys.argv[1] if len(sys.argv) > 1 else \
    '/Users/andrebriggs/Library/Mobile Documents/' \
    '4R6749AYRE~com~pixelmatorteam~pixelmator/Documents/Belgrade.pxd'
src = '/tmp/pxwork/roundtrip-check'

if os.path.isdir(src):
    shutil.rmtree(src)
os.makedirs(src)
with zipfile.ZipFile(real_path) as z:
    z.extractall(src)

out = '/tmp/pxwork/roundtrip-order.pxd'
with zipfile.ZipFile(out, 'w', zipfile.ZIP_STORED) as z:
    PXDZipFile.write_archive(z, src)

real = zipfile.ZipFile(real_path).namelist()
mine = zipfile.ZipFile(out).namelist()
print('entries mine/real: %d %d | identical order: %s'
      % (len(mine), len(real), mine == real))
for i, (x, y) in enumerate(zip(mine, real)):
    if x != y:
        print('  first diff at %d: %r vs %r' % (i, x, y))
        break
print('only in real:', [x for x in real if x not in mine])
print('only in mine:', [x for x in mine if x not in real])

# The tree on disk, for reference: which directories exist at all?
dirs = []
for root, names, _ in os.walk(src):
    rel = os.path.relpath(root, src)
    if rel != '.':
        dirs.append(rel.replace(os.sep, '/') + '/')
print('directories on disk:', len(dirs))
print('  sample:', dirs[:8])
