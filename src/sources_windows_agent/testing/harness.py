"""Connect simulated agents to the real consumer in tests.

Everything that touches the channel layer runs on the bridge's event loop
(:data:`sources_windows_agent.bridge.LOOP`): the consumer, the simulated
agent and the bridge calls of the adapter under test. Test code stays
synchronous and calls the adapter like a Celery task would; meanwhile the
agent serves the requests on the loop thread. The consumer reaches the
database through ``database_sync_to_async``, i.e. from another thread, so
tests that connect agents need ``transactional_db``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

from asgiref.sync import SyncToAsync
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.db import connections
from django.db.backends.base.base import BaseDatabaseWrapper

from sources_windows_agent import bridge
from sources_windows_agent.conf import SUBPROTOCOL
from sources_windows_agent.conf import WS_PATH
from sources_windows_agent.testing.sim_agent import CommunicatorTransport
from sources_windows_agent.testing.sim_agent import SimAgent
from sources_windows_agent.testing.sim_agent import SimShare

if TYPE_CHECKING:
    from collections.abc import Coroutine


def application() -> Any:
    from sources_windows_agent.routing import websocket_urlpatterns

    return URLRouter(websocket_urlpatterns)


def run(coro: Coroutine[Any, Any, Any], timeout: float = 30) -> Any:
    """Run ``coro`` on the bridge loop and wait for its result."""
    return bridge.LOOP.run(coro, timeout=timeout)


def close_db_connections() -> None:
    """Close the connections the consumer opened in asgiref's shared thread.

    Outside ``async_to_sync``, ``database_sync_to_async`` runs on asgiref's
    process-wide single-thread executor. A connection left open there
    outlives the test, and the next async test without database access fails
    in Channels' ``close_old_connections``. The executor is addressed
    directly: a ``sync_to_async`` call from the test may pick another thread.
    """
    SyncToAsync.single_thread_executor.submit(_close_thread_connections).result(
        timeout=10,
    )


def _close_thread_connections() -> None:
    for conn in connections.all(initialized_only=True):
        conn.close()
        if conn.connection is not None:
            # SQLite ignores close() for in-memory databases (the test
            # database). The test thread keeps the shared in-memory database
            # alive, so closing this thread's handle loses no data.
            BaseDatabaseWrapper.close(conn)


def communicator(
    token: str | None,
    *,
    subprotocols: list[str] | None = None,
    headers: list[tuple[bytes, bytes]] | None = None,
    scheme: str = "wss",
    client: tuple[str, int] = ("203.0.113.7", 50000),
) -> WebsocketCommunicator:
    """A communicator for the agent endpoint (create it on the bridge loop)."""
    all_headers = list(headers or [])
    if token is not None:
        all_headers.append((b"authorization", f"Bearer {token}".encode()))
    comm = WebsocketCommunicator(
        application(),
        WS_PATH,
        headers=all_headers,
        subprotocols=[SUBPROTOCOL] if subprotocols is None else subprotocols,
    )
    comm.scope["scheme"] = scheme
    comm.scope["client"] = client
    return comm


async def connect_agent(
    token: str,
    shares: list[SimShare],
    *,
    start: bool = True,
    **kwargs: Any,
) -> SimAgent:
    """Open a connection with ``token`` and run the handshake."""
    comm = communicator(token)
    connected, _ = await comm.connect(timeout=10)
    if not connected:
        msg = "handshake refused"
        raise ConnectionError(msg)
    agent = SimAgent(CommunicatorTransport(comm), shares, **kwargs)
    if start:
        await agent.start()
        if agent.welcomed.is_set():
            await agent.settle()
    return agent


def connect(token: str, shares: list[SimShare], **kwargs: Any) -> SimAgent:
    """Synchronous :func:`connect_agent`."""
    return run(connect_agent(token, shares, **kwargs))
