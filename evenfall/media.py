"""Screenshots and other large base64 payloads, stored once.

Claude Code writes the same image into a transcript two or three times. Each distinct payload is kept as one binary file,
archive/<machine>/media/<xx>/<hash>, and the archived line holds "evenfall-media:<hash>" in its place. restore() gives back
the exact original line, so the archive stays verbatim.
"""
import base64
import binascii
import hashlib
import os
import re
import shutil
import threading
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from . import _compat, wal
from .redact import redact_line

DIR = "media"
_PAYLOAD = re.compile(r'("(?:data|base64)":\s*")([A-Za-z0-9+/]{2000,}={0,2})(?=")')
_REF = re.compile(r'(?<=")evenfall-media:([0-9a-f]{32})(?=")')


def _path(root, h: str) -> Path:
    return Path(root) / DIR / h[:2] / h


def _store(root, raw: bytes) -> str:
    """Write the payload unless it is already there. It is on disk before the caller archives the line that points to it."""
    h = hashlib.blake2b(raw, digest_size=16).hexdigest()
    p = _path(root, h)
    if p.exists():
        return h
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name("%s.%d.%d.tmp" % (h, os.getpid(), threading.get_ident()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _compat.O_BINARY, 0o600)
    try:
        view = memoryview(raw)
        while view:
            view = view[os.write(fd, view):]
        _compat.full_sync(fd)
    finally:
        os.close(fd)
    _compat.replace(tmp, p)
    _compat.sync_dir(str(p.parent))
    return h


def extract(line: str, root) -> str:
    """Swap each large base64 payload in a transcript line for a reference to its stored file."""
    def f(m):
        try:
            raw = base64.b64decode(m.group(2), validate=True)
        except (binascii.Error, ValueError):
            return m.group(0)
        if base64.b64encode(raw).decode() != m.group(2):          # only when decoding is exactly reversible
            return m.group(0)
        return m.group(1) + "evenfall-media:" + _store(root, raw)
    return _PAYLOAD.sub(f, line) if len(line) > 2000 else line


def refs(line: str) -> list:
    return _REF.findall(line)


def restore(line: str, root) -> str:
    """The line as Claude Code wrote it (secrets stay redacted). A reference with no stored file is left as it is."""
    def f(m):
        try:
            return base64.b64encode(_path(root, m.group(1)).read_bytes()).decode()
        except FileNotFoundError:
            return m.group(0)
    return _REF.sub(f, line)


def missing(root) -> list:
    """Problems with stored media: files referenced by the archive that are gone, or whose content no longer matches their name."""
    want = {h for seg in Path(root).glob("*/*.seg") for rec, _ in wal.scan(seg) for h in refs(rec["l"])}
    return sorted(h for h in want if not _path(root, h).exists() or hashlib.blake2b(_path(root, h).read_bytes(), digest_size=16).hexdigest() != h)


def compact_segment(seg: str, root: str, backup: str) -> dict:
    """Rewrite one segment with media moved out and today's redaction rules applied. The original is kept at `backup`,
    and the new file replaces it only after every record has been read back and compared."""
    tmp = seg + ".new"
    size = os.path.getsize(seg)
    if wal.valid_length(seg) != size:
        raise RuntimeError("damaged segment, not touched: " + seg)
    if os.path.exists(tmp):
        os.remove(tmp)                                             # left by an interrupted run
    out, n, redacted = wal.Segment(tmp), 0, 0
    for rec, _ in wal.scan(seg):
        out.append(dict(rec, l=redact_line(extract(rec["l"], root))))
        n += 1
        if n % 500 == 0:
            out.write_out()
    out.write_out(); out.sync(); out.close()
    seen = 0
    for (a, _), (b, _) in zip(wal.scan(seg), wal.scan(tmp)):
        seen += 1
        back = restore(b["l"], root)
        if back != restore(a["l"], root):
            redacted += 1
            if back != restore(redact_line(extract(a["l"], root)), root):
                raise RuntimeError("record %d does not read back: %s" % (seen, seg))
        if {k: v for k, v in a.items() if k != "l"} != {k: v for k, v in b.items() if k != "l"}:
            raise RuntimeError("record %d changed: %s" % (seen, seg))
    if seen != n or wal.valid_length(tmp) != os.path.getsize(tmp) or sum(1 for _ in wal.scan(tmp)) != n:
        raise RuntimeError("record count differs: " + seg)
    os.makedirs(os.path.dirname(backup), exist_ok=True)
    if not os.path.exists(backup):
        try:
            os.link(seg, backup)
        except OSError:
            shutil.copy2(seg, backup)
    _compat.replace(tmp, seg)
    _compat.sync_dir(os.path.dirname(seg))
    return {"records": n, "redacted": redacted, "before": size, "after": os.path.getsize(seg)}


def compact(root, backup_dir) -> dict:
    """Every segment of one machine's archive. The caller holds the ingest lock."""
    root = Path(root)
    segs = sorted(root.glob("*/*.seg"), key=lambda p: -p.stat().st_size)
    jobs = [(str(s), str(root), str(Path(backup_dir) / s.relative_to(root))) for s in segs]
    total = {"records": 0, "redacted": 0, "before": 0, "after": 0}
    if len(jobs) < 4:
        results = [compact_segment(*j) for j in jobs]
    else:
        with ProcessPoolExecutor(max_workers=max(1, min(4, (os.cpu_count() or 2) // 2))) as ex:
            results = list(ex.map(compact_segment, *zip(*jobs)))
    for r in results:
        for k in total:
            total[k] += r[k]
    total["media"] = sum(p.stat().st_size for p in (root / DIR).rglob("*") if p.is_file())
    return total
