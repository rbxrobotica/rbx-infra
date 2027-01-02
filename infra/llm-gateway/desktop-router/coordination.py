"""Shared, expiring coordination leases for desktop bridge replicas.

The lease tables live in the same SQLite database as affinity and the request
ledger, so replicas that mount the same volume coordinate execution capacity
and conversation ownership through short transactions. Every lease carries an
expiry that is renewed by a per-instance heartbeat while the process is alive;
an abrupt process exit therefore releases capacity after at most one lease TTL
without any distributed consensus or a second network dependency.

SQLite with local file locking is sufficient for replicas on one node. Moving
to a shared transactional database is still required before replicas are
spread across independent nodes; this module deliberately exposes a small
lease API so that storage backend can be replaced without changing admission
or routing logic.
"""
import contextlib
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import weakref


class SharedCoordination:
    """Expiring execution-slot and conversation leases in SQLite."""

    def __init__(self, database=None, *, lease_seconds=None, clock=time.time,
                 auto_renew=True):
        self.database = database or None
        if lease_seconds is None:
            lease_seconds = os.environ.get('THALAMUS_LEASE_TTL_SECONDS', '30')
        self.lease_seconds = max(0.2, float(lease_seconds))
        self.clock = clock
        configured = os.environ.get('THALAMUS_INSTANCE_ID')
        if not configured:
            configured = f'{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(4)}'
        self.instance_id = re.sub(r'[^A-Za-z0-9_.:-]', '_', str(configured))[:128]
        self.busy_timeout_ms = max(0, int(os.environ.get(
            'THALAMUS_SQLITE_BUSY_TIMEOUT_MS', '15000')))
        # Even if an operator gives two replicas the same instance label, each
        # process owns only its own nonce-scoped leases: heartbeat renewal and
        # release must never touch another live process's tokens.
        self._prefix = f'{self.instance_id}:{secrets.token_hex(8)}:'
        self._lock = threading.RLock()
        self._live = set()
        self._live_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._memory = None
        if self.database is None:
            self._memory = sqlite3.connect(':memory:', check_same_thread=False)
            weakref.finalize(self, self._memory.close)
        else:
            try:
                with contextlib.closing(sqlite3.connect(self.database, timeout=5.0)) as conn:
                    conn.execute('PRAGMA journal_mode=WAL')
            except sqlite3.Error:
                pass
        with self._transaction() as conn:
            conn.execute(
                'CREATE TABLE IF NOT EXISTS shared_slots ('
                'token TEXT PRIMARY KEY, owner TEXT NOT NULL, tenant TEXT, user TEXT, '
                'acquired_at REAL NOT NULL, expires REAL NOT NULL)')
            conn.execute(
                'CREATE TABLE IF NOT EXISTS shared_conversations ('
                'scope TEXT PRIMARY KEY, owner TEXT NOT NULL, '
                'acquired_at REAL NOT NULL, expires REAL NOT NULL)')
        if auto_renew and self.database is not None:
            self._thread = threading.Thread(
                target=SharedCoordination._heartbeat,
                args=(weakref.ref(self), self._stop),
                name='thalamus-lease-heartbeat', daemon=True)
            self._thread.start()
            weakref.finalize(self, self._stop.set)

    @contextlib.contextmanager
    def _transaction(self):
        if self._memory is not None:
            with self._lock:
                conn = self._memory
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    yield conn
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            return
        conn = sqlite3.connect(self.database, timeout=self.busy_timeout_ms / 1000.0)
        try:
            conn.execute(f'PRAGMA busy_timeout={int(self.busy_timeout_ms)}')
            conn.execute('BEGIN IMMEDIATE')
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextlib.contextmanager
    def _read_transaction(self):
        if self._memory is not None:
            with self._lock:
                yield self._memory
            return
        conn = sqlite3.connect(self.database, timeout=self.busy_timeout_ms / 1000.0)
        try:
            conn.execute(f'PRAGMA busy_timeout={int(self.busy_timeout_ms)}')
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            yield conn
        finally:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            conn.close()

    def _new_token(self):
        return self._prefix + secrets.token_hex(8)

    def _track(self, token):
        with self._live_lock:
            self._live.add(token)

    def _untrack(self, token):
        with self._live_lock:
            self._live.discard(token)

    @staticmethod
    def _chunks(values, size=256):
        for index in range(0, len(values), size):
            yield values[index:index + size]

    def _owned_by_me(self, owner):
        return isinstance(owner, str) and owner.startswith(self._prefix)

    @staticmethod
    def _heartbeat(reference, stop):
        while True:
            owner = reference()
            if owner is None:
                return
            interval = owner._heartbeat_interval()
            del owner
            if stop.wait(interval):
                return
            owner = reference()
            if owner is None:
                return
            try:
                owner.renew()
            except sqlite3.Error:
                # A transient storage problem is surfaced by readiness and the
                # next lease operation; the heartbeat must keep trying.
                pass
            except Exception:
                pass

    def _heartbeat_interval(self):
        return max(0.05, min(self.lease_seconds / 3.0, 5.0))

    def renew(self, now=None):
        """Extend unexpired leases owned by this instance; called by heartbeat.

        Only tokens still tracked as live by this process are renewed. A row
        that escaped its request without being released (for example after a
        bug or interrupted cleanup) is therefore allowed to expire instead of
        being kept alive forever by the heartbeat as an orphan lock. An
        already-expired lease is never resurrected: after a pause longer than
        the TTL the instance must re-acquire capacity and fail closed on any
        in-flight fencing check instead of reviving stale ownership.
        """
        now = self.clock() if now is None else now
        expires = now + self.lease_seconds
        prefix_length = len(self._prefix)
        with self._live_lock:
            tokens = sorted(self._live)
        if not tokens:
            return 0
        slots = conversations = 0
        live = set()
        with self._transaction() as conn:
            for chunk in self._chunks(tokens):
                marks = ','.join('?' for _ in chunk)
                slots += conn.execute(
                    f'UPDATE shared_slots SET expires=? WHERE token IN ({marks}) '
                    'AND substr(owner,1,?)=? AND expires > ?',
                    (expires, *chunk, prefix_length, self._prefix, now)).rowcount
                conversations += conn.execute(
                    f'UPDATE shared_conversations SET expires=? WHERE owner IN ({marks}) '
                    'AND substr(owner,1,?)=? AND expires > ?',
                    (expires, *chunk, prefix_length, self._prefix, now)).rowcount
                live.update(row[0] for row in conn.execute(
                    f'SELECT token FROM shared_slots WHERE token IN ({marks}) '
                    'AND expires > ?', (*chunk, now)))
                live.update(row[0] for row in conn.execute(
                    f'SELECT owner FROM shared_conversations WHERE owner IN ({marks}) '
                    'AND expires > ?', (*chunk, now)))
        stale = set(tokens) - live
        if stale:
            with self._live_lock:
                self._live.difference_update(stale)
        return slots + conversations

    def owns_conversation(self, scope, token, now=None):
        """Fencing check: is this exact conversation lease still current?"""
        if not isinstance(scope, str) or not scope:
            return False
        if not isinstance(token, str) or not token:
            return False
        now = self.clock() if now is None else now
        try:
            with self._read_transaction() as conn:
                row = conn.execute(
                    'SELECT owner,expires FROM shared_conversations WHERE scope=?',
                    (scope,)).fetchone()
        except sqlite3.Error:
            return False
        return bool(row is not None and row[0] == token and row[1] > now)

    def acquire_slot(self, tenant, user, capacity, now=None):
        """Reserve one shared execution slot, or return None when full."""
        if type(capacity) is not int or capacity <= 0:
            return None
        now = self.clock() if now is None else now
        token = self._new_token()
        with self._transaction() as conn:
            conn.execute('DELETE FROM shared_slots WHERE expires <= ?', (now,))
            active = conn.execute('SELECT COUNT(*) FROM shared_slots').fetchone()[0]
            if active >= capacity:
                return None
            conn.execute(
                'INSERT INTO shared_slots(token,owner,tenant,user,acquired_at,expires) '
                'VALUES (?,?,?,?,?,?)',
                (token, self._prefix + 'slot', tenant, user, now,
                 now + self.lease_seconds))
        self._track(token)
        return token

    def release_slot(self, token, now=None):
        if not isinstance(token, str) or not token.startswith(self._prefix):
            return False
        with self._transaction() as conn:
            deleted = conn.execute(
                'DELETE FROM shared_slots WHERE token=? AND substr(owner,1,?)=?',
                (token, len(self._prefix), self._prefix)).rowcount
        self._untrack(token)
        return bool(deleted)

    def try_acquire_conversation(self, scope, now=None):
        """Reserve a conversation transition, or return None when held."""
        if not isinstance(scope, str) or not scope:
            return None
        now = self.clock() if now is None else now
        token = self._new_token()
        with self._transaction() as conn:
            conn.execute('DELETE FROM shared_conversations WHERE expires <= ?', (now,))
            existing = conn.execute(
                'SELECT owner,expires FROM shared_conversations WHERE scope=?',
                (scope,)).fetchone()
            if existing is not None:
                return None
            conn.execute(
                'INSERT INTO shared_conversations(scope,owner,acquired_at,expires) '
                'VALUES (?,?,?,?)',
                (scope, token, now, now + self.lease_seconds))
        self._track(token)
        return token

    def release_conversation(self, scope, token, now=None):
        if not isinstance(token, str) or not token.startswith(self._prefix):
            return False
        with self._transaction() as conn:
            deleted = conn.execute(
                'DELETE FROM shared_conversations WHERE scope=? AND owner=?',
                (scope, token)).rowcount
        self._untrack(token)
        return bool(deleted)

    def expire_stale(self, now=None):
        now = self.clock() if now is None else now
        with self._transaction() as conn:
            slots = conn.execute(
                'DELETE FROM shared_slots WHERE expires <= ?', (now,)).rowcount
            conversations = conn.execute(
                'DELETE FROM shared_conversations WHERE expires <= ?', (now,)).rowcount
        return {'slots': slots, 'conversations': conversations}

    def stats(self, now=None):
        now = self.clock() if now is None else now
        with self._read_transaction() as conn:
            active_slots = conn.execute(
                'SELECT COUNT(*) FROM shared_slots WHERE expires > ?', (now,)).fetchone()[0]
            expired_slots = conn.execute(
                'SELECT COUNT(*) FROM shared_slots WHERE expires <= ?', (now,)).fetchone()[0]
            active_conversations = conn.execute(
                'SELECT COUNT(*) FROM shared_conversations WHERE expires > ?',
                (now,)).fetchone()[0]
            expired_conversations = conn.execute(
                'SELECT COUNT(*) FROM shared_conversations WHERE expires <= ?',
                (now,)).fetchone()[0]
        return {
            'instance_id': self.instance_id,
            'lease_seconds': self.lease_seconds,
            'active_slots': int(active_slots),
            'expired_slots': int(expired_slots),
            'active_conversations': int(active_conversations),
            'expired_conversations': int(expired_conversations),
        }

    def close(self):
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=self._heartbeat_interval() + 1.0)
