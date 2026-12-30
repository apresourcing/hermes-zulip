"""Zulip platform plugin for Hermes Agent."""

__all__ = ["register"]


def register(ctx) -> None:
    from .adapter import register as register_adapter

    register_adapter(ctx)
