"""Decoupled replay response blob storage for the Phase 1 coordination API.

The ledger stores only a small response_ref/size/expires_at metadata tuple; the
encrypted ciphertext is stored through one of:
- postgres: response_blobs.ciphertext BYTEA (local/test fallback; WAL cost paid
  by PostgreSQL);
- filesystem: content-addressed files under THALAMUS_BLOB_DIR, atomic
  write+fsync+rename, with metadata in response_blobs (single-node shared PVC
  during transition; not multi-node HA);
- object-store-ready interface: the same put/get/delete/purge contract can be
  implemented with an S3-compatible client without changing the ledger schema.

Compression must happen before encryption (ciphertext is incompressible); this
module stores opaque bytes and never logs ciphertext or plaintext.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import secrets
import tempfile


class BlobStoreError(Exception):
    pass


class BlobStore:
    def __init__(self, backend="postgres", directory=None):
        if backend not in ("postgres", "filesystem"):
            raise ValueError("blob backend must be postgres or filesystem")
        self.backend = backend
        self.directory = Path(directory).expanduser() if directory else None
        if backend == "filesystem":
            if self.directory is None:
                raise ValueError("filesystem blob backend requires directory")
            (self.directory / "objects").mkdir(parents=True, exist_ok=True)
        self.created_files = set()
        self._pending_deletions = set()

    def _path(self, digest):
        if not digest or any(ch not in "0123456789abcdef" for ch in digest):
            raise BlobStoreError("invalid blob digest")
        return self.directory / "objects" / digest[:2] / digest

    def put(self, conn, request_id, data, expires_at, now=None):
        if not isinstance(data, (bytes, bytearray)):
            raise BlobStoreError("blob must be bytes")
        data = bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        # Scope the object key by request_id as well as content so two tenants
        # or retries with identical ciphertext never share an expiry/deletion
        # lifecycle. The stored sha256 still verifies the payload itself.
        object_key = hashlib.sha256(
            f"{request_id}\0".encode("utf-8") + data).hexdigest()
        ref = f"{self.backend}:{object_key}"
        row = conn.execute(
            "SELECT ref,bytes,sha256 FROM response_blobs WHERE ref=%s", (ref,)).fetchone()
        if row is None:
            if self.backend == "postgres":
                conn.execute(
                    "INSERT INTO response_blobs(ref,request_id,backend,ciphertext,bytes,sha256,created_at,expires_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (ref, request_id, "postgres", data, len(data), digest,
                     now if now is not None else 0.0, expires_at))
            else:
                path = self._path(object_key)
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix=".blob-", dir=str(path.parent))
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp_name, path)
                    dir_fd = os.open(path.parent, os.O_DIRECTORY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                except BaseException:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                    raise
                conn.execute(
                    "INSERT INTO response_blobs(ref,request_id,backend,ciphertext,bytes,sha256,created_at,expires_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (ref, request_id, "filesystem", None, len(data), digest,
                     now if now is not None else 0.0, expires_at))
                self.created_files.add(ref)
        return ref, len(data), digest

    def get(self, conn, ref):
        row = conn.execute(
            "SELECT backend,ciphertext,bytes,sha256 FROM response_blobs WHERE ref=%s",
            (ref,)).fetchone()
        if row is None:
            raise BlobStoreError("blob not found")
        backend, ciphertext, size, digest = (
            row["backend"], row["ciphertext"], row["bytes"], row["sha256"])
        object_key = str(ref).split(":", 1)[1]
        if backend == "postgres":
            data = bytes(ciphertext or b"")
        elif backend == "filesystem":
            path = self._path(object_key)
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise BlobStoreError("blob file unavailable") from exc
        else:
            raise BlobStoreError("unsupported blob backend")
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise BlobStoreError("blob integrity check failed")
        return data

    def delete(self, conn, ref):
        row = conn.execute(
            "SELECT backend,sha256,bytes FROM response_blobs WHERE ref=%s", (ref,)).fetchone()
        if row is None:
            return 0
        backend, digest, size = row["backend"], row["sha256"], row["bytes"]
        conn.execute("DELETE FROM response_blobs WHERE ref=%s", (ref,))
        if backend == "filesystem":
            # Defer unlink until the surrounding DB transaction commits; a
            # rollback must leave the file available for its restored row.
            self._pending_deletions.add(digest)
        self.created_files.discard(ref)
        return int(size or 0)

    def purge_expired(self, conn, now, limit=16):
        rows = conn.execute(
            "SELECT ref,bytes FROM response_blobs WHERE expires_at <= %s "
            "ORDER BY expires_at, ref LIMIT %s", (now, max(1, int(limit)))).fetchall()
        removed = 0
        total = 0
        for row in rows:
            ref, size = row["ref"], row["bytes"]
            conn.execute("DELETE FROM response_blobs WHERE ref=%s", (ref,))
            if self.backend == "filesystem" or str(ref).startswith("filesystem:"):
                self._pending_deletions.add(str(ref).split(":", 1)[1])
            removed += 1
            total += int(size or 0)
        return removed, total

    def flush_deletions(self):
        removed = 0
        for digest in sorted(self._pending_deletions):
            path = self._path(digest)
            try:
                path.unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except (OSError, BlobStoreError):
                pass
        self._pending_deletions.clear()
        return removed

    def discard_deletions(self):
        self._pending_deletions.clear()

    def cleanup_created(self):
        """Remove files written before a rolled-back transaction (migration)."""
        removed = 0
        for ref in list(self.created_files):
            if not str(ref).startswith("filesystem:"):
                continue
            object_key = str(ref).split(":", 1)[1]
            try:
                self._path(object_key).unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except (OSError, BlobStoreError):
                pass
        self.created_files.clear()
        return removed

    def mark_committed(self):
        self.created_files.clear()

    def schedule_orphan_files(self, known_objects):
        if self.backend != "filesystem" or self.directory is None:
            return 0
        objects = self.directory / "objects"
        known = set(known_objects)
        orphans = []
        if objects.exists():
            for path in objects.rglob("*"):
                if path.is_file() and path.name not in known:
                    orphans.append(path.name)
        for digest in orphans:
            self._pending_deletions.add(digest)
        return len(orphans)

    def stored_bytes(self, conn):
        row = conn.execute(
            "SELECT COALESCE(SUM(bytes),0) AS total FROM response_blobs").fetchone()
        return int(row["total"] or 0)

    def stats(self, conn):
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(bytes),0) AS b FROM response_blobs").fetchone()
        return {"count": int(row["n"] or 0), "bytes": int(row["b"] or 0),
                "backend": self.backend}
