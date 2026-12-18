"""telemetry: OTel spans per coupler event; OTLP/JSON export (OTEL-001, v0.2 slice A).

Import side-effect free: no env reads, no I/O at import time. All telemetry code
paths are gated behind ``HOLON_OTEL_ENABLED`` (default off) — see exporter.py.
"""
