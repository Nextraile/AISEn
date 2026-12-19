"""Log-frame tests for `service.watch.notify`."""

from datetime import datetime, timezone

import pytest

from service.watch import notify


def test_log_frame_uses_local_time_with_an_offset(monkeypatch, capsys):
    frozen = datetime(2026, 12, 11, 6, 44, 45, 815000, tzinfo=timezone.utc)

    class FrozenDatetime:
        @staticmethod
        def now(tz=None):
            return frozen

    monkeypatch.setattr(notify.datetime, "datetime", FrozenDatetime)
    notify._log("initial state      healthy")

    line = capsys.readouterr().out.strip()
    head, message = line.split("] ", 1)
    wall, offset = head[1:].rsplit(" ", 1)
    stamp = datetime.fromisoformat(f"{wall}{offset}")

    # Same instant as `common.log`, rendered in the machine's zone: the stamp
    # round-trips and names its offset instead of assuming `Z`.
    assert stamp.timestamp() == pytest.approx(frozen.timestamp(), abs=0.0005)
    assert stamp.microsecond == 815_000
    assert stamp.utcoffset() is not None
    assert message == "[INFO] [watch]: initial state      healthy"
