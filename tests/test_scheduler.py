from __future__ import annotations

import threading
import time

from water_app.scheduler import BackgroundScheduler


def test_scheduler_pass_runs_each_reconciliation_independently(svc, monkeypatch):
    scheduler = BackgroundScheduler(svc, interval=0.1)
    calls = []
    monkeypatch.setattr(svc.adapter.work, "resume", lambda **kwargs: calls.append("work"))

    def timeout():
        calls.append("timeout")
        raise RuntimeError("isolated failure")

    monkeypatch.setattr(svc.adapter, "sweep_timeouts", timeout)
    monkeypatch.setattr(svc.w4, "apply_due_road_states", lambda: calls.append("roads"))
    monkeypatch.setattr(svc.w4, "check_closure_expiry", lambda: calls.append("expiry"))
    scheduler.run_once()
    assert calls == ["work", "timeout", "roads", "expiry"]
    assert scheduler.last_errors == {"timeouts": "RuntimeError"}


def test_scheduler_prevents_overlapping_passes(svc, monkeypatch):
    scheduler = BackgroundScheduler(svc, interval=0.1)
    entered, release = threading.Event(), threading.Event()

    def blocked(**kwargs):
        entered.set()
        release.wait(1)

    monkeypatch.setattr(svc.adapter.work, "resume", blocked)
    first = threading.Thread(target=scheduler.run_once)
    first.start()
    assert entered.wait(1)
    scheduler.run_once()  # skipped while the first pass owns the guard
    release.set()
    first.join(1)
    assert not first.is_alive()


def test_scheduler_start_is_idempotent_and_stop_joins(svc, monkeypatch):
    scheduler = BackgroundScheduler(svc, interval=0.01)
    calls = []
    monkeypatch.setattr(scheduler, "run_once", lambda: calls.append(1))
    scheduler.start()
    thread = scheduler._thread
    scheduler.start()
    assert scheduler._thread is thread
    time.sleep(0.03)
    scheduler.stop()
    assert scheduler._thread is None
    count = len(calls)
    time.sleep(0.03)
    assert len(calls) == count


def test_fastapi_lifespan_does_not_start_scheduler_in_pytest(svc, monkeypatch):
    from fastapi.testclient import TestClient
    from water_app.main import create_app

    monkeypatch.setattr("water_app.main.BackgroundScheduler.start",
                        lambda self: (_ for _ in ()).throw(AssertionError("must stay deterministic")))
    with TestClient(create_app(svc)):
        assert svc.health()["status"] == "ok"
