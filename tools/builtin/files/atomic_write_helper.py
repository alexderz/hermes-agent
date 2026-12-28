"""Remote Python helper for ShellFileOperations._atomic_write.

Exclusive 0600 temp creation (O_NOFOLLOW), parent (dev, ino) fingerprint re-verification, symlink
refusal, mode copy, atomic os.replace. Kept in its own module so ``operations.py`` stays under its
line cap.
"""
from __future__ import annotations

ATOMIC_WRITE_PY = r'''
import os, sys
d, t = sys.argv[1], sys.argv[2]
data = sys.stdin.buffer.read()
fd = tmp = None
for _ in range(100):
    cand = os.path.join(d, ".hermes-tmp." + os.urandom(8).hex())
    try:
        fd = os.open(cand, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
        tmp = cand
        break
    except FileExistsError:
        continue
if fd is None:
    sys.stderr.write("atomic write: could not create temp file\n")
    sys.exit(1)
try:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]
    os.close(fd)
    fd = None
    pin = os.environ.get("HERMES_PARENT_DEV_INO") or ""
    if pin:
        st = os.stat(d)
        if "%d:%d" % (st.st_dev, st.st_ino) != pin:
            raise RuntimeError("parent directory changed")
    if os.path.islink(t):
        raise RuntimeError("target became a symlink")
    if os.path.realpath(t) != os.path.normpath(t):
        raise RuntimeError("target canonical path changed")
    if os.path.exists(t):
        os.chmod(tmp, os.stat(t).st_mode & 0o7777)
    else:
        um = os.umask(0)
        os.umask(um)
        os.chmod(tmp, 0o666 & ~um)
    os.replace(tmp, t)
    tmp = None
except Exception as exc:
    sys.stderr.write(str(exc) + "\n")
    sys.exit(1)
finally:
    if fd is not None:
        try: os.close(fd)
        except OSError: pass
    if tmp is not None:
        try: os.unlink(tmp)
        except OSError: pass
'''

