"""
Page2PDF — Render worker pool
Extraction and PDF rendering are CPU-bound Python, so threads can't run them in
parallel (the GIL). Several sources are converted at once by handing each one to
a separate worker process.

RENDER_WORKERS sets the number of processes (default: 2, capped by the CPU count).
A worker can use 300–550 MB while converting a long, heavy page, so on small hosts
(512 MB of RAM) set it to 0 to convert inside the server process instead (one at a
time, as before). Workers are replaced after RENDER_WORKER_MAX_TASKS pages so memory
held from a big page is given back.
"""

import asyncio
import logging
import multiprocessing
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_pool: Optional[ProcessPoolExecutor] = None


def worker_count() -> int:
    try:
        wanted = int(os.getenv("RENDER_WORKERS", "2"))
    except ValueError:
        wanted = 2
    return max(0, min(wanted, os.cpu_count() or 1))


def _get_pool() -> ProcessPoolExecutor:
    global _pool
    if _pool is None:
        try:
            max_tasks = max(1, int(os.getenv("RENDER_WORKER_MAX_TASKS", "10")))
        except ValueError:
            max_tasks = 10
        # "spawn" works the same on every OS and allows max_tasks_per_child (Python 3.11+).
        extra = {"max_tasks_per_child": max_tasks} if sys.version_info >= (3, 11) else {}
        _pool = ProcessPoolExecutor(
            max_workers=worker_count(),
            mp_context=multiprocessing.get_context("spawn"),
            **extra,
        )
        logger.info(f"Started render pool with {worker_count()} worker process(es)")
    return _pool


def shutdown() -> None:
    global _pool
    if _pool is not None:
        _pool.shutdown(wait=False, cancel_futures=True)
        _pool = None


async def run(fn: Callable[..., Any], *args: Any) -> Any:
    """Run fn(*args) in a worker process (or a thread when RENDER_WORKERS=0)."""
    if worker_count() <= 0:
        return await asyncio.to_thread(fn, *args)
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(_get_pool(), fn, *args)
    except BrokenProcessPool:
        # A worker died (for example, killed for using too much memory). Start a fresh
        # pool for the next job and report this one as failed.
        logger.error("A render worker crashed; restarting the pool")
        shutdown()
        raise RuntimeError("The converter ran out of resources on this page.")
