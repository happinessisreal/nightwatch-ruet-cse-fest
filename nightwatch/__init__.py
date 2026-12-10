"""Night Watch — a real-time fraud rule engine for Byte City Bank.

Public entry points:
    nightwatch.engine.NightWatchEngine  — per-session state and decision pipeline
    nightwatch.server.create_server      — the HTTP service (GET /health, POST /decide)
    nightwatch.server.main               — run the HTTP service
    nightwatch.cli.main                  — replay a night file
"""

__all__ = ["__version__"]

__version__ = "1.0.0"
