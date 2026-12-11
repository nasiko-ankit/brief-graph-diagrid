"""Logs are exported over OTLP when the platform sets an endpoint, and flushed before a crash exit."""

import logging

import crash
import telemetry
from store import MEMORY


def test_logs_go_to_the_collector_and_reach_it_before_a_crash_exit(monkeypatch):
    exported = []

    class Exporter:
        def export(self, batch):
            exported.extend(batch)
            from opentelemetry.sdk._logs.export import LogExportResult
            return LogExportResult.SUCCESS

        def shutdown(self):
            pass

        def force_flush(self, timeout_millis=0):
            return True

    import opentelemetry.exporter.otlp.proto.grpc._log_exporter as grpc_logs
    from opentelemetry.sdk.resources import Resource

    monkeypatch.setattr(grpc_logs, "OTLPLogExporter", lambda **_: Exporter())
    root = logging.getLogger()
    handlers = list(root.handlers)
    try:
        telemetry._export_logs(Resource.create({"service.name": "t"}), "http://collector:4317")
        root.setLevel(logging.INFO)

        class Exited(Exception):
            pass

        def fake_exit(code):
            raise Exited(code)

        import asyncio
        try:
            asyncio.run(crash.maybe_crash(MEMORY, "job-log", "search", env={crash.CRASH_ENV: "search"},
                                          exit_process=fake_exit))
        except Exited:
            pass
        bodies = [str(r.log_record.body) for r in exported]
        assert any("CRASH_AT_STEP=search" in b for b in bodies), bodies
    finally:
        root.handlers[:] = handlers
        telemetry._log_provider = None
        MEMORY.clear()
