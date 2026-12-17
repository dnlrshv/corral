"""Store-backed cooldowns for HTTP quota reads."""

from __future__ import annotations

from abc import abstractmethod
from datetime import timedelta

from corral.quota.collectors.base import CollectorError, Provider
from corral.quota.schema import Diagnostic, QuotaError, iso, timestamp


class CachedProvider(Provider):
    interval: timedelta

    @property
    def spacing(self) -> timedelta:
        """Minimum time between reads the provider answered or rate limited."""
        return self.interval

    @abstractmethod
    def source(self) -> tuple:
        ...

    @abstractmethod
    def fetch(self) -> dict:
        """Return only normalized, credential-free readings."""
        ...

    @abstractmethod
    def render(self, data: dict, *, cached: bool, at) -> list[dict]:
        ...

    def collect(self, *, force: bool = False) -> list[dict]:
        assert self.store is not None
        source = self.source()
        claimed, sample = self.store.claim_poll(source, self.now, self.interval, force=force)
        if not claimed:
            # Another process may still be doing the network I/O. It owns the write.
            if sample is None:
                return []
            at = timestamp(sample["observed_at"])
            if sample["diagnostic"]:
                return self.failure(Diagnostic(sample["diagnostic"]), at=at)
            return self.render(sample["data"], cached=True, at=at)
        retry = self.spacing
        diagnostic = None
        try:
            data = self.fetch()
        except (QuotaError, CollectorError) as exc:
            data = None
            diagnostic = exc.code if isinstance(exc, CollectorError) else Diagnostic.PARSE_ERROR
            if diagnostic is not Diagnostic.RATE_LIMITED:
                retry = self.interval
            if isinstance(exc, CollectorError) and exc.retry_after is not None:
                retry = max(retry, exc.retry_after)
        self.store.finish_poll(source, self.now, retry, {
            "observed_at": iso(self.now), "diagnostic": diagnostic.value if diagnostic else None,
            "data": data,
        })
        if diagnostic is not None:
            return self.failure(diagnostic)
        return self.render(data, cached=False, at=self.now)
