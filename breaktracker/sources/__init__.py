from __future__ import annotations


def make_source(cfg: dict):
    kind = cfg["source"]["type"]
    identity = cfg["collector"].get("identity", "name")
    if kind == "mock":
        from .mock import MockSource
        return MockSource(cfg["mock"], cfg["shifts"].get("timezone", "America/New_York"), identity)
    if kind == "unifi":
        from .unifi import UnifiSource
        return UnifiSource(cfg["unifi"], identity)
    raise ValueError(f"unknown source.type {kind!r} (use 'mock' or 'unifi')")
