"""
Background jobs for answers that can outlast a Databricks App request (a Claude analysis can make
several model and warehouse calls). A request starts the job and waits up to a few seconds; if it
is not done the browser polls with the job id. Jobs live in this process's memory: a restart loses
unfinished ones (the browser then shows an error and the user can ask again).

A job can only be read by the user who started it (the X-Forwarded-Email header Databricks Apps adds).
"""
from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any, Callable

JOB_TTL_SECONDS = 15 * 60
MAX_JOBS = 200


@dataclass
class _Job:
    owner: str
    created: float
    future: Future


class JobStore:
    def __init__(self, workers: int = 4):
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ai-job")
        self._jobs: dict[str, _Job] = {}
        self._lock = threading.Lock()

    def submit(self, owner: str, fn: Callable[[], Any]) -> str:
        job_id = uuid.uuid4().hex
        with self._lock:
            self._purge()
            if len(self._jobs) >= MAX_JOBS:
                raise RuntimeError("Too many questions are being answered right now. Try again in a minute.")
            self._jobs[job_id] = _Job(owner, time.monotonic(), self._pool.submit(fn))
        return job_id

    def wait(self, job_id: str, owner: str, seconds: float) -> tuple[bool, Any]:
        """(done, result) after waiting up to `seconds`. Re-raises the job's exception.
        KeyError if the job is unknown, expired or someone else's."""
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None or job.owner != owner:
            raise KeyError(job_id)
        wait([job.future], timeout=seconds)
        if not job.future.done():
            return False, None
        with self._lock:
            self._jobs.pop(job_id, None)
        return True, job.future.result()

    def _purge(self) -> None:
        cutoff = time.monotonic() - JOB_TTL_SECONDS
        for job_id in [j for j, job in self._jobs.items() if job.created < cutoff]:
            self._jobs.pop(job_id).future.cancel()

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
