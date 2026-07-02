"""Shared mutable state for FLLMingo — breaks the engine ↔ main circular import.

Both engine.py and main.py import from this module instead of from each other.
"""

# Model catalog cache — populated by main.py's api_catalog(), read by engine.py's
# passthrough resolver. TTL is 300s (checked via "ts" timestamp).
catalog_cache: dict = {"data": [], "ts": 0}

# WebSocket subscriber set — managed by main.py, read by engine.py broadcasts
# (only if engine needs to broadcast directly, which it currently doesn't —
# main._broadcast_ws is used. Kept here for future decoupling.)
ws_subscribers: set = set()
