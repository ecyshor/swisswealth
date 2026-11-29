"""Background scheduler (daily IBKR sync)."""

from __future__ import annotations

import os

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger


def _ibkr_job() -> None:
    from app.services.ibkr_sync import sync_all

    sync_all()


def start_scheduler() -> BackgroundScheduler:
    sched = BackgroundScheduler(timezone="Europe/Zurich")
    if os.environ.get("SWISSWEALTH_DISABLE_SCHEDULER") != "1":
        sched.add_job(
            _ibkr_job, CronTrigger(hour=7, minute=0, timezone="Europe/Zurich"),
            id="ibkr_sync", replace_existing=True, coalesce=True, misfire_grace_time=3600,
        )
        sched.start()
    return sched


def stop_scheduler(sched: BackgroundScheduler) -> None:
    if sched.running:
        sched.shutdown(wait=False)
