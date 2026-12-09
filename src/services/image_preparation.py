"""Bounded reference preparation. Only acknowledged assets may be reused."""
import asyncio
import time
from collections import OrderedDict
from contextlib import asynccontextmanager

from ..core.config import config


async def upload_ordered(images, upload, concurrency):
    """Keep input order; settle every worker before propagating failure/cancel."""
    if concurrency <= 1:
        # Preserve caller-local browser fingerprints in legacy adapters.
        return [await upload(image) for image in images]
    iterator = iter(enumerate(images))
    results = [None] * len(images)

    async def worker():
        for index, image in iterator:
            results[index] = await upload(image)

    workers = [asyncio.create_task(worker()) for _ in range(min(concurrency, len(images)))]
    try:
        await asyncio.gather(*workers)
        return results
    finally:
        for task in workers:
            if not task.done():
                task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


class ImageUploadCoordinator:
    """Shared account/global budgets and bounded, revision-scoped asset cache."""
    MAX_CACHE_ENTRIES = 512

    def __init__(self):
        self.cache = OrderedDict()
        self.inflight = {}
        self.waiters = {}
        self.active = 0
        self.accounts = {}
        self.condition = asyncio.Condition()

    @property
    def global_limit(self):
        return config.image_upload_global_concurrency

    @property
    def account_limit(self):
        return config.image_upload_concurrency

    @property
    def cache_ttl(self):
        return config.image_upload_cache_ttl_seconds

    @asynccontextmanager
    async def slot(self, account_id):
        async with self.condition:
            while (self.active >= self.global_limit
                   or self.accounts.get(account_id, 0) >= self.account_limit):
                try:
                    await asyncio.wait_for(self.condition.wait(), 0.5)
                except asyncio.TimeoutError:
                    pass  # Apply a hot-reloaded budget without replacing live semaphores.
            self.active += 1
            self.accounts[account_id] = self.accounts.get(account_id, 0) + 1
        try:
            yield
        finally:
            async with self.condition:
                self.active -= 1
                remaining = self.accounts[account_id] - 1
                if remaining:
                    self.accounts[account_id] = remaining
                else:
                    self.accounts.pop(account_id)
                self.condition.notify_all()

    async def get(self, key, upload):
        now = time.monotonic()
        ttl = self.cache_ttl
        for cached_key, (created, _) in list(self.cache.items()):
            if not ttl or now - created >= ttl:
                self.cache.pop(cached_key, None)
        cached = self.cache.get(key)
        if cached:
            self.cache.move_to_end(key)
            return cached[1]

        async def execute():
            async with self.slot(key[0]):
                media_id = await upload()
            if self.cache_ttl > 0:
                self.cache[key] = (time.monotonic(), media_id)
                self.cache.move_to_end(key)
                while len(self.cache) > self.MAX_CACHE_ENTRIES:
                    self.cache.popitem(last=False)
            return media_id

        task = self.inflight.get(key)
        if task is None:
            task = asyncio.create_task(execute())
            self.inflight[key] = task
        self.waiters[task] = self.waiters.get(task, 0) + 1
        try:
            return await asyncio.shield(task)
        finally:
            remaining = self.waiters[task] - 1
            if remaining:
                self.waiters[task] = remaining
            else:
                self.waiters.pop(task, None)
                if self.inflight.get(key) is task:
                    self.inflight.pop(key, None)
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)


class ImageDownloadCoordinator(ImageUploadCoordinator):
    """Merge simultaneous reads only; never retain downloaded bytes afterward."""

    @property
    def global_limit(self):
        return config.image_download_global_concurrency

    @property
    def account_limit(self):
        # Reference downloads precede account selection and use service routing.
        return self.global_limit

    @property
    def cache_ttl(self):
        return 0
