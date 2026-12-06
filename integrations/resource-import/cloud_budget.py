"""Small shared request/output budget for one owner-side acquisition."""

from dataclasses import dataclass, field
from time import monotonic

import httpx


class BudgetExceeded(ValueError):
    pass


@dataclass
class AcquisitionBudget:
    max_bytes: int = 16 * 1024 * 1024
    max_items: int = 100_000
    max_requests: int = 1000
    seconds: float = 300
    bytes_read: int = 0
    items: int = 0
    requests: int = 0
    started: float = field(default_factory=monotonic)

    def remaining(self):
        left = self.seconds - (monotonic() - self.started)
        if left <= 0:
            raise BudgetExceeded("cloud acquisition deadline exceeded")
        return left

    def consume_items(self, count):
        self.items += count
        if self.items > self.max_items:
            raise BudgetExceeded("cloud acquisition item limit exceeded")
        self.remaining()


def read_response(client, method, url, *, budget, **kwargs):
    budget.requests += 1
    if budget.requests > budget.max_requests:
        raise BudgetExceeded("cloud acquisition request limit exceeded")
    data = bytearray()
    with client.stream(
        method, url, timeout=min(60, budget.remaining()), follow_redirects=False, **kwargs
    ) as response:
        for chunk in response.iter_bytes(chunk_size=65536):
            budget.remaining()
            budget.bytes_read += len(chunk)
            if budget.bytes_read > budget.max_bytes:
                raise BudgetExceeded("cloud acquisition byte limit exceeded")
            data.extend(chunk)
        return httpx.Response(response.status_code, content=bytes(data))
