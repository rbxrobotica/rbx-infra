"""Keep admitted requests and their policy callbacks alive during termination."""
import signal
import threading
import time


class GracefulDrain:
    def __init__(self, capacity):
        self.capacity = capacity
        self.stopping = False
        self.condition = threading.Condition()
        self.active = 0

    def ready(self):
        return not self.stopping

    def admit(self):
        with self.condition:
            if not self.ready():
                return 503
            if self.active >= self.capacity:
                return 429
            self.active += 1
            return 200

    def release(self):
        with self.condition:
            self.active -= 1
            self.condition.notify_all()

    def begin(self):
        self.stopping = True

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
