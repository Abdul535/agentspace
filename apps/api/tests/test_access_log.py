"""uvicorn's access log: health checks that pass are dropped, everything else is kept."""

import logging

import pytest

import agentspace.main  # noqa: F401  (importing the app installs the filter, as uvicorn does)


def access_line(caplog: pytest.LogCaptureFixture, path: str, status: int) -> bool:
    """Log one request the way uvicorn does; True when the line reached the log."""
    caplog.clear()
    # The same message and arguments uvicorn's HTTP protocols pass (uvicorn/protocols/http/*_impl.py).
    logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:50122", "GET", path, "1.1", status)
    return len(caplog.records) == 1


@pytest.fixture
def access_log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """Capture the `uvicorn.access` logger at INFO, as uvicorn configures it."""
    caplog.set_level(logging.INFO, logger="uvicorn.access")
    return caplog


def test_passing_health_check_is_not_logged(access_log: pytest.LogCaptureFixture) -> None:
    assert not access_line(access_log, "/health", 200)
    assert not access_line(access_log, "/health?probe=1", 200)


def test_failing_health_check_is_still_logged(access_log: pytest.LogCaptureFixture) -> None:
    assert access_line(access_log, "/health", 503)
    assert access_line(access_log, "/health", 400)


def test_other_paths_are_still_logged(access_log: pytest.LogCaptureFixture) -> None:
    assert access_line(access_log, "/healthz", 200)
    assert access_line(access_log, "/health/extra", 200)
    assert access_line(access_log, "/sessions/status", 200)


def test_other_loggers_are_not_filtered(access_log: pytest.LogCaptureFixture) -> None:
    access_log.set_level(logging.INFO, logger="agentspace")
    logging.getLogger("agentspace").info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:50122", "GET", "/health", "1.1", 200)
    assert len(access_log.records) == 1
