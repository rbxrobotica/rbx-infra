"""Bounded admission, graceful drain and cancellation-safe request lifecycle."""
from collections import Counter, deque
import json
import signal
import sqlite3
import threading
import time


def log_event(event, **fields):
    payload = {'event': event}
    payload.update({key: value for key, value in fields.items() if value is not None})
    print('audit_event', json.dumps(payload, sort_keys=True, separators=(',', ':')), flush=True)



class RuntimeMetrics:
    """Process-local operational counters and histograms exposed on /metrics.

    These complement the durable ledger gauges: the ledger records request
    outcomes/storage across restarts, while this registry exposes live
    admission/latency/delivery/replay signals that are not persisted in SQLite.
    All labels are bounded operational identifiers (no prompts, responses,
    headers, tokens or user identifiers).
    """
    DURATION_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0,
                        60.0, 120.0, 210.0)
    HELP = {
        'thalamus_responses_total': 'Mediated Responses API results by outcome and status.',
        'thalamus_inference_completed_total': 'Inference results completed by a provider (not yet proof of client delivery).',
        'thalamus_request_errors_total': 'Mediated errors by status, reason, source, phase and dispatch flag.',
        'thalamus_replay_served_total': 'Idempotent retries served from encrypted replay without dispatch.',
        'thalamus_replay_served_bytes_total': 'Response bytes served from encrypted replay.',
        'thalamus_replay_estimated_avoided_micros_total': 'Estimated monitored cost avoided by replay (ledger tariff estimate; not billed cost).',
        'thalamus_response_delivery_total': 'Response write outcomes (delivered/interrupted) by replay flag.',
        'thalamus_request_duration_seconds': 'Mediated request wall latency from begin through result handling.',
    }

    def __init__(self):
        self.lock = threading.Lock()
        self.counters = {}
        self.histograms = {}

    @staticmethod
    def _key(labels):
        return tuple(sorted((str(k), str(v)) for k, v in (labels or {}).items()))

    @staticmethod
    def _render_labels(labels, extra=None):
        items = list(labels or [])
        if extra:
            items.append(extra)
        if not items:
            return ''
        rendered = []
        for key, value in items:
            escaped = json.dumps(str(value))[1:-1]
            rendered.append(str(key) + '="' + escaped + '"')
        return '{' + ','.join(rendered) + '}'

    def inc(self, name, labels=None, amount=1):
        key = (name, self._key(labels))
        with self.lock:
            self.counters[key] = self.counters.get(key, 0) + amount

    def observe(self, name, value, labels=None):
        value = float(value)
        key = (name, self._key(labels))
        with self.lock:
            item = self.histograms.setdefault(key, {
                'buckets': [0] * len(self.DURATION_BUCKETS),
                'sum': 0.0, 'count': 0,
            })
            item['count'] += 1
            item['sum'] += value
            for index, bound in enumerate(self.DURATION_BUCKETS):
                if value <= bound:
                    item['buckets'][index] += 1

    def record_request(self, result, duration_seconds, avoided_micros=0,
                       replay_bytes=0):
        status = int(result[0])
        replayed = bool(getattr(result, 'idempotency_replayed', False))
        outcome = 'replay' if replayed else ('success' if status == 200 else 'error')
        self.inc('thalamus_responses_total',
                 {'outcome': outcome, 'status': str(status)})
        self.observe('thalamus_request_duration_seconds', duration_seconds,
                     {'outcome': outcome})
        if status == 200 and not replayed:
            self.inc('thalamus_inference_completed_total')
        if status != 200:
            reason = str(getattr(result, 'reason', None)
                         or ('ok' if status == 200 else 'failed'))[:96]
            source = str(getattr(result, 'source', None) or 'unknown')
            phase = str(getattr(result, 'phase', None) or 'unknown')
            dispatch = 'true' if getattr(result, 'dispatch_occurred', False) else 'false'
            self.inc('thalamus_request_errors_total', {
                'status': str(status), 'reason': reason, 'source': source,
                'phase': phase, 'dispatch': dispatch,
            })
        if replayed:
            self.inc('thalamus_replay_served_total')
            if replay_bytes:
                self.inc('thalamus_replay_served_bytes_total', amount=int(replay_bytes))
            if avoided_micros:
                self.inc('thalamus_replay_estimated_avoided_micros_total',
                         amount=int(avoided_micros))

    def record_exception(self, exc, duration_seconds):
        status = int(getattr(exc, 'status', 500) or 500)
        reason = str(getattr(exc, 'reason_code', None) or type(exc).__name__)[:96]
        source = str(getattr(exc, 'source', 'local') or 'local')
        phase = str(getattr(exc, 'phase', 'request') or 'request')
        self.inc('thalamus_responses_total',
                 {'outcome': 'error', 'status': str(status)})
        self.inc('thalamus_request_errors_total', {
            'status': str(status), 'reason': reason, 'source': source,
            'phase': phase, 'dispatch': 'false',
        })
        self.observe('thalamus_request_duration_seconds', duration_seconds,
                     {'outcome': 'error'})

    def record_delivery(self, delivered, replayed):
        self.inc('thalamus_response_delivery_total', {
            'delivered': 'true' if delivered else 'false',
            'replayed': 'true' if replayed else 'false',
        })

    def render_prometheus(self):
        with self.lock:
            counters = dict(self.counters)
            histograms = {key: {
                'buckets': list(value['buckets']),
                'sum': value['sum'], 'count': value['count'],
            } for key, value in self.histograms.items()}
        lines = []
        by_metric = {}
        for (name, labels), value in counters.items():
            by_metric.setdefault(name, []).append((labels, value))
        for name in sorted(by_metric):
            lines.append('# HELP ' + name + ' ' + self.HELP.get(name, name))
            lines.append('# TYPE ' + name + ' counter')
            for labels, value in sorted(by_metric[name]):
                lines.append(name + self._render_labels(labels) + ' ' + str(value))
        by_hist = {}
        for (name, labels), value in histograms.items():
            by_hist.setdefault(name, []).append((labels, value))
        for name in sorted(by_hist):
            lines.append('# HELP ' + name + ' ' + self.HELP.get(name, name))
            lines.append('# TYPE ' + name + ' histogram')
            for labels, value in sorted(by_hist[name]):
                cumulative = 0
                for index, bound in enumerate(self.DURATION_BUCKETS):
                    cumulative += value['buckets'][index]
                    lines.append(name + '_bucket' + self._render_labels(
                        labels, ('le', format(bound, 'g'))) + ' ' + str(cumulative))
                lines.append(name + '_bucket' + self._render_labels(
                    labels, ('le', '+Inf')) + ' ' + str(value['count']))
                lines.append(name + '_sum' + self._render_labels(labels) + ' '
                             + format(value['sum'], '.6f'))
                lines.append(name + '_count' + self._render_labels(labels) + ' '
                             + str(value['count']))
        return lines

_REJECTION_META = {
    'local_service_draining': (503, 'capacity', True, 'draining', False),
    'local_admission_queue_full': (429, 'capacity', True, 'queue_full', False),
    'local_admission_tenant_limit': (429, 'capacity', True, 'tenant_limited', False),
    'local_admission_user_limit': (429, 'capacity', True, 'user_limited', False),
    'local_admission_deadline_exceeded': (429, 'capacity', True, 'deadline', False),
    'session_reservation_conflict': (429, 'session_conflict', True, 'reservation_conflict', False),
    'client_cancelled': (499, 'cancelled', False, 'canceled', True),
    'local_storage_unavailable': (503, 'gateway', True, 'storage_unavailable', False),
}


class AdmissionOutcome:
    __slots__ = ('admitted', 'ticket', 'status', 'reason', 'category', 'retryable',
                 'retry_after', 'wait_ms', 'canceled', 'phase')

    def __init__(self, admitted, *, ticket=None, status=200, reason=None,
                 category=None, retryable=False, retry_after=None, wait_ms=0.0,
                 canceled=False, phase='admission'):
        self.admitted = admitted
        self.ticket = ticket
        self.status = status
        self.reason = reason
        self.category = category
        self.retryable = retryable
        self.retry_after = retry_after
        self.wait_ms = wait_ms
        self.canceled = canceled
        self.phase = phase

    def __bool__(self):
        return self.admitted


class AdmissionTicket:
    __slots__ = ('drain', 'released', 'tenant', 'user', 'correlation_id', 'wait_ms',
                 'slot_token')

    def __init__(self, drain, tenant, user, correlation_id, wait_ms, slot_token=None):
        self.drain = drain
        self.released = False
        self.tenant = tenant
        self.user = user
        self.correlation_id = correlation_id
        self.wait_ms = wait_ms
        self.slot_token = slot_token

    def release(self):
        if not self.released:
            self.released = True
            self.drain.release(self)


class _Waiter:
    __slots__ = ('tenant', 'user', 'path', 'correlation_id', 'state', 'started')

    def __init__(self, tenant, user, path, correlation_id, state, started):
        self.tenant = tenant
        self.user = user
        self.path = path
        self.correlation_id = correlation_id
        self.state = state
        self.started = started


class PendingLease:
    """One request already counted in the bounded pending queue."""
    __slots__ = ('drain', 'waiter', 'released', 'promoted')

    def __init__(self, drain, waiter):
        self.drain = drain
        self.waiter = waiter
        self.released = False
        self.promoted = False

    def __bool__(self):
        return self.waiter is not None and not self.released and not self.promoted

    def release(self):
        if self.released or self.promoted or self.waiter is None:
            return
        self.released = True
        self.drain._discard_waiter(self.waiter)


class PendingRegistration:
    __slots__ = ('accepted', 'lease', 'outcome')

    def __init__(self, accepted, lease=None, outcome=None):
        self.accepted = accepted
        self.lease = lease
        self.outcome = outcome

    def __bool__(self):
        return self.accepted


class GracefulDrain:
    """Execution slots plus a bounded, tenant-aware FIFO pending queue.

    All pending requests, including those waiting for a conversation
    reservation, occupy pending limits. Only admitted requests consume one of
    the execution slots. Pending time is bounded by one monotonic admission
    deadline; provider timeouts begin only after dispatch starts. A rejected or
    cancelled request never dispatches paid inference.
    """

    def __init__(self, capacity, max_queue=32, admission_deadline=30.0,
                 max_per_tenant=8, max_per_user=4, clock=time.monotonic, shared=None):
        self.capacity = capacity
        self.shared = shared
        self.max_queue = max(0, max_queue)
        self.admission_deadline = admission_deadline
        self.max_per_tenant = max_per_tenant
        self.max_per_user = max_per_user
        self.clock = clock
        self.stopping = False
        self.condition = threading.Condition()
        self.active = 0
        self.waiters = deque()
        self.tenant_waiting = Counter()
        self.user_waiting = Counter()
        self.stats = {
            'admitted': 0,
            'completed': 0,
            'queued': 0,
            'queue_full': 0,
            'tenant_limited': 0,
            'user_limited': 0,
            'deadline': 0,
            'reservation_conflict': 0,
            'canceled': 0,
            'draining': 0,
            'storage_unavailable': 0,
            'wait_ms_total': 0.0,
            'wait_ms_max': 0.0,
            'max_active': 0,
            'max_queued': 0,
        }

    def ready(self):
        return not self.stopping

    def snapshot(self):
        with self.condition:
            result = dict(self.stats)
            result.update({
                'active': self.active,
                'queued': len(self.waiters),
                'reservation_queued': sum(1 for w in self.waiters if w.state == 'reservation'),
                'capacity_queued': sum(1 for w in self.waiters if w.state == 'slot'),
                'capacity': self.capacity,
                'max_queue': self.max_queue,
                'tenant_waiting': dict(self.tenant_waiting),
                'user_waiting': dict(self.user_waiting),
            })
            return result

    def admit(self):
        """Legacy nonblocking admission used by direct callers/tests."""
        with self.condition:
            if not self.ready():
                return 503
            if self.active >= self.capacity:
                return 429
            self.active += 1
            self.stats['admitted'] += 1
            self.stats['max_active'] = max(self.stats['max_active'], self.active)
            return 200

    def _validate_locked(self, deadline, cancel_check):
        if not self.ready():
            return 'local_service_draining'
        if cancel_check and cancel_check():
            return 'client_cancelled'
        if deadline is not None and self.clock() >= deadline:
            return 'local_admission_deadline_exceeded'
        return None

    @staticmethod
    def _user_key(tenant, user):
        return (tenant, user)

    def _limits_locked(self, tenant, user):
        if len(self.waiters) >= self.max_queue:
            return 'local_admission_queue_full'
        if self.user_waiting[self._user_key(tenant, user)] >= self.max_per_user:
            return 'local_admission_user_limit'
        if self.tenant_waiting[tenant] >= self.max_per_tenant:
            return 'local_admission_tenant_limit'
        return None

    def _record_failure_locked(self, reason, wait_ms, phase='admission'):
        status, category, retryable, counter, canceled = _REJECTION_META[reason]
        self.stats[counter] += 1
        return AdmissionOutcome(
            False, status=status, reason=reason, category=category,
            retryable=retryable, wait_ms=max(0.0, wait_ms), canceled=canceled,
            phase=phase,
        )

    def _append_locked(self, waiter):
        self.waiters.append(waiter)
        self.tenant_waiting[waiter.tenant] += 1
        self.user_waiting[self._user_key(waiter.tenant, waiter.user)] += 1
        self.stats['queued'] += 1
        self.stats['max_queued'] = max(self.stats['max_queued'], len(self.waiters))
        return len(self.waiters)

    def _remove_locked(self, waiter):
        try:
            self.waiters.remove(waiter)
        except ValueError:
            return False
        self.tenant_waiting[waiter.tenant] -= 1
        if self.tenant_waiting[waiter.tenant] <= 0:
            self.tenant_waiting.pop(waiter.tenant, None)
        user_key = self._user_key(waiter.tenant, waiter.user)
        self.user_waiting[user_key] -= 1
        if self.user_waiting[user_key] <= 0:
            self.user_waiting.pop(user_key, None)
        return True

    def _first_slot_locked(self):
        for waiter in self.waiters:
            if waiter.state == 'slot':
                return waiter
        return None

    def _promote_locked(self, waiter, slot_token=None):
        self._remove_locked(waiter)
        self.active += 1
        self.stats['admitted'] += 1
        self.stats['max_active'] = max(self.stats['max_active'], self.active)
        wait_ms = max(0.0, (self.clock() - waiter.started) * 1000)
        self.stats['wait_ms_total'] += wait_ms
        self.stats['wait_ms_max'] = max(self.stats['wait_ms_max'], wait_ms)
        ticket = AdmissionTicket(self, waiter.tenant, waiter.user,
                                 waiter.correlation_id, wait_ms, slot_token=slot_token)
        return AdmissionOutcome(True, ticket=ticket, wait_ms=wait_ms, phase='admission')

    def _log_admitted(self, outcome, tenant, user, path, correlation_id, phase, immediate):
        with self.condition:
            active = self.active
            depth = len(self.waiters)
        log_event(
            'admission_admitted', correlation_id=correlation_id, tenant=tenant,
            user=user, path=path, phase=phase,
            queue_wait_ms=round(outcome.wait_ms, 3), active=active,
            queue_depth=depth, immediate=immediate,
        )

    def _log_rejected(self, outcome, tenant, user, path, correlation_id, phase=None):
        with self.condition:
            depth = len(self.waiters)
        log_event(
            'admission_rejected', correlation_id=correlation_id, tenant=tenant,
            user=user, path=path, phase=phase or outcome.phase, reason=outcome.reason,
            source='local', category=outcome.category, status=outcome.status,
            retryable=outcome.retryable, retry_after=outcome.retry_after,
            dispatch_occurred=False, queue_depth=depth,
            wait_ms=round(outcome.wait_ms, 3),
        )

    def _log_queued(self, tenant, user, path, correlation_id, state, phase):
        with self.condition:
            active = self.active
            depth = len(self.waiters)
        log_event(
            'admission_queued', correlation_id=correlation_id, tenant=tenant,
            user=user, path=path, phase=phase, state=state,
            queue_depth=depth, active=active,
        )

    def precheck(self, tenant, user, *, deadline, cancel_check=None,
                 correlation_id=None, path=None, phase='reservation', started=None):
        """Validate admission before granting a conversation reservation."""
        start = self.clock() if started is None else started
        with self.condition:
            reason = self._validate_locked(deadline, cancel_check)
            if reason is None:
                return None
            wait_ms = max(0.0, (self.clock() - start) * 1000)
            outcome = self._record_failure_locked(reason, wait_ms, phase=phase)
        self._log_rejected(outcome, tenant, user, path, correlation_id, phase=phase)
        return outcome

    def reject(self, tenant, user, reason, *, correlation_id=None, path=None,
               phase='reservation', started=None):
        """Record a failure detected before or while claiming a reservation."""
        with self.condition:
            start = self.clock() if started is None else started
            wait_ms = max(0.0, (self.clock() - start) * 1000)
            outcome = self._record_failure_locked(reason, wait_ms, phase=phase)
        self._log_rejected(outcome, tenant, user, path, correlation_id, phase=phase)
        return outcome

    def register_pending(self, tenant='rbx', user='desktop', *, deadline=None,
                         cancel_check=None, correlation_id=None, path=None,
                         state='reservation', phase='reservation', started=None):
        """Reserve one bounded pending position (conversation or capacity wait)."""
        start = self.clock() if started is None else started
        if deadline is None:
            deadline = start + self.admission_deadline
        with self.condition:
            reason = self._validate_locked(deadline, cancel_check) or self._limits_locked(tenant, user)
            if reason is not None:
                wait_ms = max(0.0, (self.clock() - start) * 1000)
                outcome = self._record_failure_locked(reason, wait_ms, phase=phase)
                rejection = outcome
                registration = PendingRegistration(False, outcome=outcome)
            else:
                waiter = _Waiter(tenant, user, path, correlation_id, state, start)
                self._append_locked(waiter)
                registration = PendingRegistration(True, lease=PendingLease(self, waiter))
                rejection = None
        if rejection is not None:
            self._log_rejected(rejection, tenant, user, path, correlation_id, phase=phase)
        else:
            self._log_queued(tenant, user, path, correlation_id, state, phase)
        return registration

    def mark_ready(self, lease):
        """Transition a conversation waiter to the execution-slot queue."""
        with self.condition:
            waiter = lease.waiter
            if waiter is None or lease.released or lease.promoted or waiter not in self.waiters:
                return False
            waiter.state = 'slot'
            self.condition.notify_all()
            return True

    def _discard_waiter(self, waiter):
        with self.condition:
            if self._remove_locked(waiter):
                self.condition.notify_all()

    def _wait_waiter(self, waiter, deadline, cancel_check, phase='admission'):
        with self.condition:
            try:
                while True:
                    reason = self._validate_locked(deadline, cancel_check)
                    if reason is not None:
                        removed = self._remove_locked(waiter)
                        wait_ms = max(0.0, (self.clock() - waiter.started) * 1000)
                        outcome = self._record_failure_locked(reason, wait_ms, phase=phase)
                        if removed:
                            self.condition.notify_all()
                        break
                    if (waiter.state == 'slot' and self._first_slot_locked() is waiter
                            and self.active < self.capacity):
                        slot_token = None
                        if self.shared is not None:
                            try:
                                slot_token = self.shared.acquire_slot(
                                    waiter.tenant, waiter.user, self.capacity)
                            except sqlite3.Error:
                                self._remove_locked(waiter)
                                wait_ms = max(0.0, (self.clock() - waiter.started) * 1000)
                                outcome = self._record_failure_locked(
                                    'local_storage_unavailable', wait_ms, phase=phase)
                                self.condition.notify_all()
                                break
                            if slot_token is None:
                                # Another replica holds the shared capacity; poll
                                # until it releases or this request's deadline ends.
                                remaining = deadline - self.clock()
                                if remaining <= 0:
                                    self._remove_locked(waiter)
                                    wait_ms = max(0.0,
                                                  (self.clock() - waiter.started) * 1000)
                                    outcome = self._record_failure_locked(
                                        'local_admission_deadline_exceeded',
                                        wait_ms, phase=phase)
                                    self.condition.notify_all()
                                    break
                                self.condition.wait(max(0.0, min(remaining, 0.05)))
                                continue
                        outcome = self._promote_locked(waiter, slot_token=slot_token)
                        self.condition.notify_all()
                        break
                    remaining = deadline - self.clock()
                    if remaining <= 0:
                        self._remove_locked(waiter)
                        wait_ms = max(0.0, (self.clock() - waiter.started) * 1000)
                        outcome = self._record_failure_locked(
                            'local_admission_deadline_exceeded', wait_ms, phase=phase)
                        self.condition.notify_all()
                        break
                    timeout = min(remaining, 0.05) if (cancel_check or self.shared) else remaining
                    self.condition.wait(max(0.0, timeout))
            except BaseException:
                if self._remove_locked(waiter):
                    self.condition.notify_all()
                raise
        tenant, user = waiter.tenant, waiter.user
        path, correlation_id = waiter.path, waiter.correlation_id
        outcome.phase = phase
        if outcome.admitted:
            self._log_admitted(outcome, tenant, user, path, correlation_id, phase, False)
        else:
            self._log_rejected(outcome, tenant, user, path, correlation_id, phase=phase)
        return outcome

    def wait_pending(self, lease, *, deadline=None, cancel_check=None):
        """Wait for execution capacity using an existing pending position."""
        with self.condition:
            waiter = lease.waiter
            if waiter is None or lease.released or lease.promoted or waiter not in self.waiters:
                outcome = self._record_failure_locked('client_cancelled', 0.0, phase='admission')
                lease.released = True
                return outcome
            waiter.state = 'slot'
            self.condition.notify_all()
        if deadline is None:
            deadline = waiter.started + self.admission_deadline
        outcome = self._wait_waiter(waiter, deadline, cancel_check, phase='admission')
        if outcome.admitted:
            lease.promoted = True
        else:
            lease.released = True
        return outcome

    def drop_pending(self, lease, reason, phase='reservation'):
        """Remove a pending waiter after a reservation/deadline/cancel outcome."""
        with self.condition:
            waiter = lease.waiter
            if waiter is None or lease.released or lease.promoted:
                outcome = self._record_failure_locked(reason, 0.0, phase=phase)
                lease.released = True
                return outcome
            self._remove_locked(waiter)
            wait_ms = max(0.0, (self.clock() - waiter.started) * 1000)
            outcome = self._record_failure_locked(reason, wait_ms, phase=phase)
            lease.released = True
            self.condition.notify_all()
        self._log_rejected(outcome, waiter.tenant, waiter.user, waiter.path,
                           waiter.correlation_id, phase=phase)
        return outcome

    def try_admit(self, tenant='rbx', user='desktop', *, deadline=None,
                  cancel_check=None, correlation_id=None, path=None, started=None):
        """Try immediate execution admission without queueing.

        Returns None when waiting for capacity/a slot is required; otherwise
        returns an admitted or rejected AdmissionOutcome. The explicit deadline
        remains authoritative, so timeout=0 / an expired deadline cannot admit.
        """
        now = self.clock()
        start = now if started is None else started
        if deadline is None:
            deadline = start + self.admission_deadline
        with self.condition:
            reason = self._validate_locked(deadline, cancel_check)
            if reason is not None:
                wait_ms = max(0.0, (self.clock() - start) * 1000)
                outcome = self._record_failure_locked(reason, wait_ms, phase='admission')
                depth = len(self.waiters)
            elif self.active < self.capacity and self._first_slot_locked() is None:
                wait_ms = max(0.0, (self.clock() - start) * 1000)
                slot_token = None
                if self.shared is not None:
                    try:
                        slot_token = self.shared.acquire_slot(tenant, user, self.capacity)
                    except sqlite3.Error:
                        outcome = self._record_failure_locked(
                            'local_storage_unavailable', wait_ms, phase='admission')
                        depth = len(self.waiters)
                    else:
                        if slot_token is None:
                            return None
                        self.active += 1
                        self.stats['admitted'] += 1
                        self.stats['max_active'] = max(self.stats['max_active'], self.active)
                        ticket = AdmissionTicket(self, tenant, user, correlation_id, wait_ms,
                                                 slot_token=slot_token)
                        outcome = AdmissionOutcome(True, ticket=ticket, wait_ms=wait_ms,
                                                   phase='admission')
                        depth = len(self.waiters)
                else:
                    self.active += 1
                    self.stats['admitted'] += 1
                    self.stats['max_active'] = max(self.stats['max_active'], self.active)
                    ticket = AdmissionTicket(self, tenant, user, correlation_id, wait_ms)
                    outcome = AdmissionOutcome(True, ticket=ticket, wait_ms=wait_ms,
                                               phase='admission')
                    depth = len(self.waiters)
            else:
                return None
        if outcome.admitted:
            log_event(
                'admission_admitted', correlation_id=correlation_id,
                tenant=tenant, user=user, path=path, phase='admission',
                queue_wait_ms=round(outcome.wait_ms, 3), active=self.active,
                queue_depth=depth, immediate=True,
            )
        else:
            self._log_rejected(outcome, tenant, user, path, correlation_id, phase='admission')
        return outcome

    def acquire(self, tenant='rbx', user='desktop', timeout=None,
                cancel_check=None, correlation_id=None, path=None,
                deadline=None, started=None):
        now = self.clock()
        start = now if started is None else started
        if deadline is None:
            seconds = self.admission_deadline if timeout is None else timeout
            deadline = start + max(0.0, float(seconds))
        outcome = self.try_admit(tenant, user, deadline=deadline,
                                 cancel_check=cancel_check,
                                 correlation_id=correlation_id, path=path,
                                 started=start)
        if outcome is not None:
            return outcome
        registration = self.register_pending(
            tenant, user, deadline=deadline, cancel_check=cancel_check,
            correlation_id=correlation_id, path=path, state='slot',
            phase='admission', started=start,
        )
        if not registration:
            return registration.outcome
        return self.wait_pending(registration.lease, deadline=deadline,
                                 cancel_check=cancel_check)

    def release(self, ticket=None):
        slot_token = getattr(ticket, 'slot_token', None)
        if slot_token is not None and self.shared is not None:
            try:
                self.shared.release_slot(slot_token)
            except sqlite3.Error:
                # The lease expires after its TTL; local capacity is still
                # released so this process can continue serving.
                pass
        with self.condition:
            if self.active > 0:
                self.active -= 1
                self.stats['completed'] += 1
            self.condition.notify_all()

    def begin(self):
        with self.condition:
            self.stopping = True
            self.condition.notify_all()

    def wait(self, timeout):
        with self.condition:
            return self.condition.wait_for(lambda: self.active == 0, timeout)


def run_servers(front, back, drain, timeout=600, summary=None, maintenance=None,
                maintenance_interval=30.0, storage_probe=None,
                storage_probe_interval=10.0):
    def stop(signum, frame):
        drain.begin()

    maintenance_stop = threading.Event()

    def maintenance_loop():
        interval = max(1.0, float(maintenance_interval))
        while not maintenance_stop.wait(interval):
            try:
                maintenance()
            except Exception as exc:
                log_event("desktop_maintenance_failed",
                          error=type(exc).__name__, detail=str(exc)[:200])

    probe_stop = threading.Event()

    def storage_probe_loop():
        interval = max(0.5, float(storage_probe_interval))
        previous = None
        while not probe_stop.wait(interval):
            try:
                result = storage_probe()
                degraded = bool(result.get("degraded"))
                if previous is not None and degraded != previous:
                    log_event("storage_probe_state", degraded=degraded,
                              probe_ok=result.get("probe_ok"),
                              consecutive_failures=result.get("consecutive_failures"),
                              latency_ms=result.get("latency_ms"),
                              error=result.get("error"), detail=result.get("error_detail"))
                previous = degraded
            except Exception as exc:
                log_event("desktop_storage_probe_failed",
                          error=type(exc).__name__, detail=str(exc)[:200])

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    for server in (front, back):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    if maintenance is not None:
        # Run one cycle immediately so expired ciphertext is purged after a
        # restart even before new traffic arrives.
        try:
            maintenance()
        except Exception as exc:
            log_event("desktop_maintenance_failed", error=type(exc).__name__,
                      detail=str(exc)[:200])
        threading.Thread(target=maintenance_loop, daemon=True).start()
    if storage_probe is not None:
        try:
            storage_probe()
        except Exception as exc:
            log_event("desktop_storage_probe_failed",
                      error=type(exc).__name__, detail=str(exc)[:200])
        threading.Thread(target=storage_probe_loop, daemon=True).start()
    while drain.ready():
        time.sleep(0.1)
    maintenance_stop.set()
    probe_stop.set()
    snapshot = drain.snapshot()
    log_event("desktop_drain_started", active=snapshot.get("active"),
              queued=snapshot.get("queued"), timeout_seconds=timeout)
    completed = drain.wait(timeout)
    report = {}
    if summary is not None:
        try:
            value = summary()
            if isinstance(value, dict):
                report = value
        except Exception as exc:
            report = {"summary_error": type(exc).__name__}
    log_event("desktop_drain_finished",
              outcome="completed" if completed else "deadline_elapsed",
              active=drain.snapshot().get("active"),
              unresolved_requests=sum(
                  int((report.get("requests") or {}).get(state, 0))
                  for state in ("active", "outcome_unknown", "reconciled_unavailable")),
              exposure_micros=report.get("exposure_micros"),
              requests=report.get("requests"))
    for server in (front, back):
        server.shutdown()
        server.server_close()
