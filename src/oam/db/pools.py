"""Process-local PostgreSQL pools for long-lived OAM processes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from time import monotonic

from psycopg import Connection, Error, OperationalError
from psycopg_pool import ConnectionPool, PoolTimeout

from oam.config import OAMConfig


@dataclass
class WorkerPools:
    """The queue and content pools owned by one worker process."""

    queue: ConnectionPool
    content: ConnectionPool

    def close(self) -> None:
        """Return/close both pools, even if closing the first pool fails."""
        try:
            self.queue.close()
        finally:
            self.content.close()


@contextmanager
def direct_transaction(checkout: AbstractContextManager[Connection]) -> Iterator[Connection]:
    """Keep the explicit transaction on a fresh, unpooled worker connection."""
    with checkout as connection, connection.transaction():
        yield connection


@contextmanager
def worker_content_transaction(
    pool: ConnectionPool, *, timeout: float | None = None
) -> Iterator[Connection]:
    """Use the normal BEGIN to detect a stale session before handing it to the worker."""
    started = monotonic()
    for attempt in range(2):
        checkout = pool.connection() if timeout is None else pool.connection(timeout=timeout)
        with checkout as connection:
            transaction = ExitStack()
            try:
                transaction.enter_context(connection.transaction())
            except Error as error:
                retry = attempt == 0 and isinstance(error, OperationalError) and connection.broken
                # Failed transaction entry can leave client-side transaction state behind.
                connection.close()
                if not retry:
                    raise
            else:
                # Neither the caller's statements nor COMMIT may be replayed.
                with transaction:
                    yield connection
                return

        # A restart can invalidate every idle session, including the next one in line.
        pool.check()
        timeout = (pool.timeout if timeout is None else timeout) - (monotonic() - started)
        if timeout <= 0:
            raise PoolTimeout("worker content connection recovery timed out")


def create_worker_pools(config: OAMConfig, queue_dsn: str, content_dsn: str) -> WorkerPools:
    """Create and open the worker's bounded, process-local queue/content pools."""
    queue = None
    content = None
    try:
        queue = ConnectionPool(
            conninfo=queue_dsn,
            min_size=config.database.pool_min_size,
            max_size=config.database.worker_pool_max,
            open=False,
            timeout=config.database.pool_acquire_timeout_seconds,
            name="oam-worker-queue",
        )
        content = ConnectionPool(
            conninfo=content_dsn,
            min_size=config.database.pool_min_size,
            max_size=config.database.worker_pool_max,
            open=False,
            timeout=config.database.pool_acquire_timeout_seconds,
            name="oam-worker-content",
        )
        queue.open(wait=True, timeout=config.database.pool_acquire_timeout_seconds)
        content.open(wait=True, timeout=config.database.pool_acquire_timeout_seconds)
    except BaseException:
        try:
            if queue is not None:
                queue.close()
        finally:
            if content is not None:
                content.close()
        raise
    assert queue is not None and content is not None
    return WorkerPools(queue=queue, content=content)
