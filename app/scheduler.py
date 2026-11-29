"""Background scheduler (stub: later steps register jobs such as the IBKR sync)."""

from __future__ import annotations

from apscheduler.schedulers.background import BackgroundScheduler


def start_scheduler() -> BackgroundScheduler:
    sched = BackgroundScheduler(timezone="Europe/Zurich")
    sched.start()
    return sched


def stop_scheduler(sched: BackgroundScheduler) -> None:
    if sched.running:
        sched.shutdown(wait=False)
