"""Abstract base classes for the broker system"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from typing import Any

# Called with a run_id when another replica asks for that run to be cancelled.
CancelHandler = Callable[[str], Any]


def is_end_event(payload: Any) -> bool:
    """True for the ("end", {...}) event that closes a run's stream."""
    return isinstance(payload, tuple) and len(payload) >= 1 and payload[0] == "end"


class BaseRunBroker(ABC):
    """Abstract base class for a run-specific event broker"""

    @abstractmethod
    async def put(self, event_id: str, payload: Any) -> None:
        """Put an event into the broker queue"""
        pass

    @abstractmethod
    def aiter(self) -> AsyncIterator[tuple[str, Any]]:
        """Async iterator yielding (event_id, payload) pairs"""
        # Abstract async generator method; must be implemented by subclass
        raise NotImplementedError("aiter method must be implemented by subclass")

    @abstractmethod
    async def mark_finished(self) -> None:
        """Mark this broker as finished"""
        pass

    @abstractmethod
    async def is_finished(self) -> bool:
        """Check if this broker is finished"""
        pass


class BaseBrokerManager(ABC):
    """Abstract base class for managing multiple RunBroker instances"""

    @abstractmethod
    def get_or_create_broker(self, run_id: str) -> BaseRunBroker:
        """Get or create a broker for a run"""
        pass

    @abstractmethod
    def get_broker(self, run_id: str) -> BaseRunBroker | None:
        """Get an existing broker or None"""
        pass

    @abstractmethod
    async def cleanup_broker(self, run_id: str) -> None:
        """Clean up a broker for a run"""
        pass

    @abstractmethod
    async def start(self, on_remote_cancel: CancelHandler) -> None:
        """Start background tasks (cleanup, cross-replica cancel listener)"""
        pass

    @abstractmethod
    async def stop(self) -> None:
        """Stop background tasks and release connections"""
        pass

    async def publish_cancel(self, run_id: str) -> None:
        """Ask every replica to cancel run_id. No-op when there is only this process."""
        return None

    async def wait_until_finished(self, run_id: str, timeout: float) -> None:
        """Wait for a run executing on another replica. No-op when there is only this process."""
        return None

    async def ping(self) -> str:
        """Short status string for the health endpoint"""
        return "in_memory"
