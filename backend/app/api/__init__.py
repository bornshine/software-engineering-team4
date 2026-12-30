from __future__ import annotations

import logging

from fastapi import Request

from app.config import Settings
from app.db import Database
from app.events import EventBus
from app.llm.client import LLMClient
from app.llm.pool import ModelPoolManager
from app.llm.transport import LLMTransport
from app.plugins.registry import PluginRegistry
from app.services.l1_engine import L1Engine
from app.services.l2_engine import L2Engine
from app.services.l3_engine import L3Engine
from app.services.locks import LockManager
from app.services.projects import ProjectService

logger = logging.getLogger(__name__)


class AppContainer:
    """Single-process dependency container wiring storage, LLM pool, plugins, and L1/L2/L3 engines."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        lock_dir = settings.data_dir / "locks"
        self.db = Database(settings.db_path, lock_dir=lock_dir)
        self.event_bus = EventBus(self.db)
        self.locks = LockManager(db=self.db, lock_dir=lock_dir)
        self.transport = LLMTransport(settings)
        self.pool = ModelPoolManager(settings, self.db, self.transport)
        self.llm_client = LLMClient(settings, self.pool, self.db, self.event_bus, self.transport)
        self.plugins = PluginRegistry(settings)
        self.projects = ProjectService(settings, self.db, self.event_bus, self.locks)
        self.l1_engine = L1Engine(
            settings,
            self.db,
            self.event_bus,
            self.locks,
            self.projects,
            self.llm_client,
        )
        self.l2_engine = L2Engine(
            settings,
            self.db,
            self.event_bus,
            self.locks,
            self.projects,
            self.llm_client,
            self.pool,
            self.plugins,
            self.l1_engine,
        )
        self.l3_engine = L3Engine(
            settings,
            self.db,
            self.event_bus,
            self.locks,
            self.projects,
            self.llm_client,
            self.pool,
            self.plugins,
            self.l2_engine,
        )
        self.l3_engine.recover_incomplete_transactions()
        # CON-07: after rollback journals are replayed, mark jobs that have no
        # executor left as interrupted and surface a recovery marker.
        try:
            self.projects.reconcile_startup()
        except Exception:  # pragma: no cover - defensive: startup must not crash
            logger.exception("startup reconciliation failed")

    def shutdown(self) -> None:
        """Release every writer lease held by this instance (clean shutdown)."""
        try:
            self.db.release_writers()
        except Exception:  # pragma: no cover - defensive
            logger.exception("failed to release writer leases")


def get_container(request: Request) -> AppContainer:
    return request.app.state.container
