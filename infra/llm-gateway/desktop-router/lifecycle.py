"""Bounded admission, graceful drain and cancellation-safe request lifecycle."""
from collections import Counter, deque
import json
import signal
import threading
import time


def log_event(event, **fields):
    payload = {'event': event}
    payload.update({key: value for key, value in fields.items() if value is not None})
    print('audit_event', json.dumps(payload, sort_keys=True, separators=(',', ':')), flush=True)


class AdmissionOutcome:
    __slots__ = ('admitted', 'ticket', 'status', 'reason', 'category', 'retryable',
                 'retry_after', 'wait_ms', 'canceled')

    def __init__(self, admitted, *, ticket=None, status=200, reason=None,
                 category=None, retryable=False, retry_after=None, wait_ms=0.0,
                 canceled=False):
        self.admitted = admitted
        self.ticket = ticket
        self.status = status
        self.reason = reason
        self.category = category
        self.retryable = retryable
        self.retry_after = retry_after
        self.wait_ms = wait_ms
        self.canceled = canceled

    def __bool__(self):
        return self.admitted


class AdmissionTicket:
    __slots__ = ('drain', 'released', 'tenant', 'user', 'correlation_id', 'wait_ms')

    def __init__(self, drain, tenant, user, correlation_id, wait_ms):
        self.drain = drain
        self.released = False
        self.tenant = tenant
        self.user = user
        self.correlation_id = correlation_id
        self.wait_ms = wait_ms

    def release(self):
        if not self.released:
            self.released = True
            self.drain.release(self)


class _Waiter:
    __slots__ = ('tenant', 'user', 'path', 'correlation_id')

    def __init__(self, tenant, user, path, correlation_id):
        self.tenant = tenant
        self.user = user
        self.path = path
        self.correlation_id = correlation_id


class GracefulDrain:
    """Execution slots plus a bounded, tenant-aware FIFO admission queue.

    Queue wait is counted against the configurable admission deadline only;
    provider timeouts begin after admission. A rejected or cancelled queued
    request never dispatches paid inference.
    """

    def __init__(self, capacity, max_queue=32, admission_deadline=30.0,
                 max_per_tenant=8, max_per_user=4, clock=time.monotonic):
        self.capacity = capacity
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
            'canceled': 0,
            'draining': 0,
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

    def acquire(self, tenant='rbx', user='desktop', timeout=None,
                cancel_check=None, correlation_id=None, path=None):
        start = self.clock()
        if timeout is None:
            timeout = self.admission_deadline
        timeout = max(0.0, float(timeout))
        deadline = start + timeout
        outcome = None
        waiter = _Waiter(tenant, user, path, correlation_id)
        with self.condition:
            if not self.ready():
                self.stats['draining'] += 1
                outcome = AdmissionOutcome(
                    False, status=503, reason='local_service_draining',
                    category='capacity', retryable=True,
                )
                depth = len(self.waiters)
            elif self.active < self.capacity and not self.waiters:
                self.active += 1
                self.stats['admitted'] += 1
                self.stats['max_active'] = max(self.stats['max_active'], self.active)
                wait_ms = max(0.0, (self.clock() - start) * 1000)
                ticket = AdmissionTicket(self, tenant, user, correlation_id, wait_ms)
                outcome = AdmissionOutcome(True, ticket=ticket, wait_ms=wait_ms)
                depth = 0
            elif timeout <= 0:
                self.stats['deadline'] += 1
                outcome = AdmissionOutcome(
                    False, status=429, reason='local_admission_deadline_exceeded',
                    category='capacity', retryable=True,
                )
                depth = len(self.waiters)
            elif len(self.waiters) >= self.max_queue:
                self.stats['queue_full'] += 1
                outcome = AdmissionOutcome(
                    False, status=429, reason='local_admission_queue_full',
                    category='capacity', retryable=True,
                )
                depth = len(self.waiters)
            elif self.user_waiting[user] >= self.max_per_user:
                self.stats['user_limited'] += 1
                outcome = AdmissionOutcome(
                    False, status=429, reason='local_admission_user_limit',
                    category='capacity', retryable=True,
                )
                depth = len(self.waiters)
            elif self.tenant_waiting[tenant] >= self.max_per_tenant:
                self.stats['tenant_limited'] += 1
                outcome = AdmissionOutcome(
                    False, status=429, reason='local_admission_tenant_limit',
                    category='capacity', retryable=True,
                )
                depth = len(self.waiters)
            else:
                self.waiters.append(waiter)
                self.tenant_waiting[tenant] += 1
                self.user_waiting[user] += 1
                self.stats['queued'] += 1
                depth = len(self.waiters)
                self.stats['max_queued'] = max(self.stats['max_queued'], depth)
        if outcome is not None:
            if outcome.admitted:
                log_event(
                    'admission_admitted', correlation_id=correlation_id,
                    tenant=tenant, user=user, path=path,
                    queue_wait_ms=0, active=self.active, queue_depth=depth,
                    immediate=True,
                )
            else:
                log_event(
                    'admission_rejected', correlation_id=correlation_id, tenant=tenant,
                    user=user, path=path, reason=outcome.reason, source='local',
                    phase='admission', status=outcome.status,
                    retryable=outcome.retryable, retry_after=outcome.retry_after,
                    dispatch_occurred=False, queue_depth=depth, wait_ms=0,
                )
            return outcome
        log_event(
            'admission_queued', correlation_id=correlation_id, tenant=tenant,
            user=user, path=path, queue_depth=depth, active=self.active,
        )
        with self.condition:
            try:
                while True:
                    if not self.ready():
                        self._remove_waiter(waiter)
                        self.stats['draining'] += 1
                        wait_ms = max(0.0, (self.clock() - start) * 1000)
                        outcome = AdmissionOutcome(
                            False, status=503, reason='local_service_draining',
                            category='capacity', retryable=True,
                            wait_ms=wait_ms,
                        )
                        break
                    if cancel_check and cancel_check():
                        self._remove_waiter(waiter)
                        self.stats['canceled'] += 1
                        wait_ms = max(0.0, (self.clock() - start) * 1000)
                        outcome = AdmissionOutcome(
                            False, status=499, reason='client_cancelled',
                            category='cancelled', retryable=False,
                            wait_ms=wait_ms, canceled=True,
                        )
                        break
                    if self.waiters and self.waiters[0] is waiter and self.active < self.capacity:
                        self.waiters.popleft()
                        self.tenant_waiting[tenant] -= 1
                        if self.tenant_waiting[tenant] <= 0:
                            self.tenant_waiting.pop(tenant, None)
                        self.user_waiting[user] -= 1
                        if self.user_waiting[user] <= 0:
                            self.user_waiting.pop(user, None)
                        self.active += 1
                        self.stats['admitted'] += 1
                        self.stats['max_active'] = max(self.stats['max_active'], self.active)
                        wait_ms = max(0.0, (self.clock() - start) * 1000)
                        self.stats['wait_ms_total'] += wait_ms
                        self.stats['wait_ms_max'] = max(self.stats['wait_ms_max'], wait_ms)
                        ticket = AdmissionTicket(self, tenant, user, correlation_id, wait_ms)
                        outcome = AdmissionOutcome(True, ticket=ticket, wait_ms=wait_ms)
                        self.condition.notify_all()
                        break
                    remaining = deadline - self.clock()
                    if remaining <= 0:
                        self._remove_waiter(waiter)
                        self.stats['deadline'] += 1
                        wait_ms = max(0.0, (self.clock() - start) * 1000)
                        outcome = AdmissionOutcome(
                            False, status=429, reason='local_admission_deadline_exceeded',
                            category='capacity', retryable=True,
                            wait_ms=wait_ms,
                        )
                        break
                    self.condition.wait(min(remaining, 0.05 if cancel_check else remaining))
            except BaseException:
                if waiter in self.waiters:
                    self._remove_waiter(waiter)
                raise
            depth = len(self.waiters)
        if outcome.admitted:
            log_event(
                'admission_admitted', correlation_id=correlation_id,
                tenant=tenant, user=user, path=path,
                queue_wait_ms=round(outcome.wait_ms, 3), active=self.active,
                queue_depth=depth, immediate=False,
            )
        else:
            log_event(
                'admission_rejected', correlation_id=correlation_id, tenant=tenant,
                user=user, path=path, reason=outcome.reason, source='local',
                phase='admission', status=outcome.status,
                retryable=outcome.retryable, retry_after=outcome.retry_after,
                dispatch_occurred=False, queue_depth=depth,
                wait_ms=round(outcome.wait_ms, 3),
            )
        return outcome

    def _remove_waiter(self, waiter):
        try:
            self.waiters.remove(waiter)
        except ValueError:
            return
        self.tenant_waiting[waiter.tenant] -= 1
        if self.tenant_waiting[waiter.tenant] <= 0:
            self.tenant_waiting.pop(waiter.tenant, None)
        self.user_waiting[waiter.user] -= 1
        if self.user_waiting[waiter.user] <= 0:
            self.user_waiting.pop(waiter.user, None)
        self.condition.notify_all()

    def release(self, ticket=None):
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


def run_servers(front, back, drain, timeout=600):
    def stop(signum, frame):
        drain.begin()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    for server in (front, back):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    while drain.ready():
        time.sleep(0.1)
    print("desktop_drain_started", flush=True)
    completed = drain.wait(timeout)
    print("desktop_drain_finished", "completed" if completed else "deadline_elapsed", flush=True)
    for server in (front, back):
        server.shutdown()
        server.server_close()
