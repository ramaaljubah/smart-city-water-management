"""Serialized periodic reconciliation for durable Water service work."""
from __future__ import annotations

import logging
import threading

log = logging.getLogger("water.scheduler")


class BackgroundScheduler:
    """Run bounded maintenance passes without overlapping or losing SQLite work."""

    def __init__(self, service, interval: float = 2.0) -> None:
        self.service = service
        self.interval = max(0.05, float(interval))
        self._stop = threading.Event()
        self._run_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.last_errors: dict[str, str] = {}

    def run_once(self) -> None:
        if not self._run_lock.acquire(blocking=False):
            return
        try:
            svc = self.service
            def assess_expiries() -> None:
                # These agent read paths apply exact <= now boundaries and do not
                # create new partner work or override the retry authorization rules.
                for zone in svc.world.zones():
                    svc.w3._allocation_fresh(zone)
                for row in svc.db.all("SELECT facility_id, asset_id FROM energy_status"):
                    svc.w3.energy_state(row["facility_id"], row["asset_id"])
                for row in svc.db.all("SELECT request_id FROM maintenance_requests"):
                    svc.w4.recovery(row["request_id"])

            # Existing transport/agent methods own idempotency and durable retry state.
            jobs = [("workflows", svc.adapter.work.resume),
                    ("timeouts", svc.adapter.sweep_timeouts),
                    ("road_states", svc.w4.apply_due_road_states),
                    ("closure_expiry", svc.w4.check_closure_expiry),
                    ("expiry_assessment", assess_expiries)]
            for name, action in jobs:
                try:
                    with svc.lock:
                        action()
                    self.last_errors.pop(name, None)
                except Exception as exc:  # keep later maintenance passes alive
                    self.last_errors[name] = type(exc).__name__
                    log.exception("Background maintenance pass %s failed", name)
        finally:
            self._run_lock.release()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="water-scheduler", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=12)
