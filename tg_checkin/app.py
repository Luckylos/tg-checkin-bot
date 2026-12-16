from __future__ import annotations

import asyncio
import logging
import signal
from dataclasses import asdict
from pathlib import Path
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .config import load_config, parse_accounts, parse_jobs
from .models import AppSettings, JobConfig
from .runtime import AccountRuntime
from .scheduler import cron_trigger


class CheckinApp:
    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.scheduler = AsyncIOScheduler()
        self.logger = logging.getLogger("tg-checkin")
        self._config_version: tuple[int, int, int] | None = None
        self._started_jobs: set[str] = set()
        self._stop_event = asyncio.Event()
        self.runtimes: dict[str, AccountRuntime] = {}

    async def start_clients(self) -> None:
        config = load_config(self.settings.config_path)
        accounts = parse_accounts(config)
        self.runtimes = {account.name: AccountRuntime(self, account) for account in accounts}
        for runtime in self.runtimes.values():
            await runtime.start_client()

    async def send_job(self, job: JobConfig, *, apply_stagger: bool = False) -> None:
        runtime = self.runtimes.get(job.account_name)
        if runtime is None:
            raise RuntimeError(f"job {job.name}: account runtime is not available: {job.account_name}")
        await runtime.send_job(job, apply_stagger=apply_stagger)

    async def reload_config(self) -> None:
        path = Path(self.settings.config_path)
        stat = path.stat()
        version = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        if self._config_version == version:
            return
        config = load_config(self.settings.config_path)
        timezone = str(config.get("timezone") or "Asia/Shanghai")
        jobs = parse_jobs(config)
        missing_accounts = sorted({job.account_name for job in jobs if job.enabled and job.account_name not in self.runtimes})
        if missing_accounts:
            raise RuntimeError(f"enabled jobs reference accounts that are not connected: {', '.join(missing_accounts)}")
        triggers = {job.name: cron_trigger(job.cron, timezone) for job in jobs}
        active = {job.name: job for job in jobs if job.enabled and not (job.flow and job.flow.is_noop)}
        existing = {item.id: item for item in self.scheduler.get_jobs()}
        changed = []
        try:
            for name, job in active.items():
                old = existing.get(name)
                trigger = triggers[name]
                if old and old.args[0] == job and old.trigger.timezone == trigger.timezone:
                    continue
                # Pending jobs do not support replace_existing until the scheduler starts.
                if old and old.pending:
                    self.scheduler.remove_job(name)
                    changed.append(name)
                self.scheduler.add_job(
                    self.send_job, trigger=trigger, args=[job], kwargs={"apply_stagger": True},
                    id=name, replace_existing=True, coalesce=True, max_instances=1,
                    misfire_grace_time=max(60, job.stagger_seconds + 300),
                )
                if not old or not old.pending:
                    changed.append(name)
            for name in existing.keys() - active.keys():
                self.scheduler.remove_job(name)
                changed.append(name)
        except Exception:
            for name in reversed(changed):
                old = existing.get(name)
                if not old:
                    self.scheduler.remove_job(name)
                    continue
                if old.pending and self.scheduler.get_job(name):
                    self.scheduler.remove_job(name)
                options = {} if old.pending else {"next_run_time": old.next_run_time}
                self.scheduler.add_job(
                    old.func, trigger=old.trigger, args=old.args, kwargs=old.kwargs, id=name,
                    replace_existing=True, coalesce=old.coalesce, max_instances=old.max_instances,
                    misfire_grace_time=old.misfire_grace_time, **options,
                )
            raise

        for job in active.values():
            start_key = f"{job.account_name}:{job.name}:{job.cron}:{job.chat_id}:{job.message}:{len(job.flow)}"
            if not job.run_on_start or start_key in self._started_jobs:
                continue
            self._started_jobs.add(start_key)
            # /add moves the original job to a default child without changing its settings.
            if job.name.endswith("/default"):
                parent = job.name.removesuffix("/default")
                previous = existing.get(parent)
                if previous and parent not in active and asdict(previous.args[0]) == dict(asdict(job), name=parent):
                    continue
            asyncio.create_task(self.send_job(job))
        self._config_version = version
        self.logger.info("config loaded: %s enabled jobs", len(active))

    async def force_reload_after_write(self) -> None:
        self._config_version = None
        await self.reload_config()

    async def reload_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.reload_config()
            except Exception:
                self.logger.exception("failed to reload config")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.settings.reload_seconds)
            except asyncio.TimeoutError:
                pass

    def extract_account_config(self, full: dict[str, Any], account_name: str) -> dict[str, Any]:
        accounts = full.get("accounts")
        if not isinstance(accounts, list):
            raise ValueError("config accounts must be a list")
        for account in accounts:
            if isinstance(account, dict) and str(account.get("name")) == account_name:
                sub = self._account_subconfig(full, account)
                sub["groups"] = account.get("groups", [])
                return sub
        raise ValueError(f"account not found: {account_name}")

    def replace_account_config(self, full: dict[str, Any], account_name: str, account_config: dict[str, Any]) -> dict[str, Any]:
        accounts = full.get("accounts")
        if not isinstance(accounts, list):
            raise ValueError("config accounts must be a list")
        for account in accounts:
            if isinstance(account, dict) and str(account.get("name")) == account_name:
                groups = account_config.get("groups", [])
                if not isinstance(groups, list):
                    raise ValueError("groups must be a list")
                account["groups"] = groups
                return full
        raise ValueError(f"account not found: {account_name}")

    def _account_subconfig(self, full: dict[str, Any], account: dict[str, Any]) -> dict[str, Any]:
        sub = {
            key: value
            for key, value in full.items()
            if key
            in {
                "timezone",
                "default_delay_seconds",
                "default_cron",
                "default_stagger_seconds",
                "default_stagger_mode",
            }
        }
        sub["groups"] = account.get("groups", [])
        return sub

    async def run(self) -> None:
        await self.start_clients()
        await self.reload_config()
        self.scheduler.start()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._stop_event.set)
        self.logger.info("scheduler started accounts=%s", ",".join(sorted(self.runtimes)))
        await self.reload_loop()
        self.scheduler.shutdown(wait=False)
        for runtime in self.runtimes.values():
            await runtime.disconnect()
