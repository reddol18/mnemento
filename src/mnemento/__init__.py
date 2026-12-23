"""Mnemento — a shared, structured record book for LLM agents."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .ledger import Ledger
    from .schema import SchemaDef, SchemaRegistry
    from .storage import EntityState, Event, SQLiteStorage, Storage

__all__ = [
    "Ledger",
    "SchemaDef",
    "SchemaRegistry",
    "EntityState",
    "Event",
    "SQLiteStorage",
    "Storage",
]
__version__ = "0.1.0"

_HOME = {"Ledger": "ledger", "SchemaDef": "schema", "SchemaRegistry": "schema"}


def __getattr__(name: str):
    """Loaded on first use: the shared server must open its port before anything slow (ADR-0032)."""
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(f".{_HOME.get(name, 'storage')}", __name__), name)
