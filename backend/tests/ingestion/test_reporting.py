"""`ingestion.reporting`: `ProgressReporter` wall-clock updates and heartbeats."""

from ingestion import reporting


def test_progress_reporter_heartbeat_runs_during_a_blocked_iterator(caplog, monkeypatch):
    import logging
    from threading import Event

    progress = reporting.ProgressReporter(
        "test", total=10, interval_s=0.1, message="blocked iterator progress"
    )
    progress.last_logged -= 1.0
    second_heartbeat = Event()
    pulses = 0

    def on_demand(_seconds):
        nonlocal pulses
        pulses += 1
        return pulses > 2

    original_heartbeat = reporting.ProgressReporter.heartbeat

    def heartbeat(self, snapshot, wait=None):
        def pulsing_snapshot():
            self.last_logged -= 1.0
            return snapshot()

        return original_heartbeat(self, pulsing_snapshot, wait=on_demand)

    monkeypatch.setattr(reporting.ProgressReporter, "heartbeat", heartbeat)

    class SecondHeartbeatHandler(logging.Handler):
        def __init__(self):
            super().__init__()
            self.count = 0

        def emit(self, record):
            if record.getMessage() == "blocked iterator progress":
                self.count += 1
                if self.count >= 2:
                    second_heartbeat.set()

    handler = SecondHeartbeatHandler()
    logger = logging.getLogger("aisen.ingest")
    logger.addHandler(handler)

    def blocked_items():
        assert second_heartbeat.wait(timeout=1), (
            "the background reporter did not emit two heartbeats while next() blocked"
        )
        yield "record"

    try:
        with caplog.at_level("INFO"):
            assert list(progress.iterate(
                blocked_items(), lambda: (0, {"kept": 0})
            )) == ["record"]
    finally:
        logger.removeHandler(handler)

    lines = [
        record for record in caplog.records
        if record.getMessage() == "blocked iterator progress"
    ]
    assert len(lines) >= 2
    assert all(record.extra_data["stage"] == "test" for record in lines)


def test_progress_reporter_emits_recurring_wall_clock_updates(monkeypatch, caplog):
    ticks = iter([0.0, 4.9, 5.0, 9.9, 10.0])
    monkeypatch.setattr(reporting.time, "monotonic", lambda: next(ticks))
    progress = reporting.ProgressReporter("test", total=10, interval_s=5)

    with caplog.at_level("INFO"):
        assert progress.report(1) is False
        assert progress.report(2) is True
        assert progress.report(3) is False
        assert progress.report(4) is True

    lines = [
        record for record in caplog.records
        if record.getMessage() == "test progress"
    ]
    assert len(lines) == 2
    assert all(record.event == "ingest_progress" for record in lines)
    assert [record.extra_data["done"] for record in lines] == [2, 4]
