"""Tests for the shared logging setup in lib/logs.py, independent of any service."""

import logging
import threading

import pytest

from lib import logs

logger = logging.getLogger(__name__)


def access_record(method, path, status=200):
    """Return a record shaped like the line uvicorn writes on its access logger."""
    return logging.LogRecord(
        logs.ACCESS_LOGGER,
        logging.INFO,
        __file__,
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", method, path, "1.1", status),
        None,
    )


@pytest.fixture
def restore_logging():
    """Restore the root handlers, root level and access filters changed by configure_logging."""
    root = logging.getLogger()
    access = logging.getLogger(logs.ACCESS_LOGGER)
    saved = (root.handlers[:], root.level, access.filters[:])
    yield
    root.handlers[:], access.filters[:] = saved[0], saved[2]
    root.setLevel(saved[1])


@pytest.mark.parametrize(
    ("method", "path", "kept"),
    [
        ("GET", "/health", False),
        ("GET", "/health?probe=1", False),
        ("POST", "/acme/pixel", True),
        ("GET", "/healthz", True),
        ("POST", "/health", True),
    ],
)
def test_access_filter_drops_only_get_health(method, path, kept):
    """The access filter drops GET /health lines and keeps every other request."""
    assert logs.skip_health_access(access_record(method, path)) is kept


def test_access_filter_keeps_records_without_access_args():
    """A record that is not shaped like an access line is kept."""
    record = logging.LogRecord(logs.ACCESS_LOGGER, logging.INFO, __file__, 0, "plain", None, None)
    assert logs.skip_health_access(record) is True


@pytest.mark.parametrize("incoming", ["abc.DEF-1_2", "a" * 128])
def test_request_id_from_keeps_safe_header(incoming):
    """A short token of letters, digits, dot, underscore or dash is kept as the request id."""
    assert logs.request_id_from(incoming) == incoming


@pytest.mark.parametrize("incoming", [None, "", "has space", "a" * 129, "a/b;c", "new\nline"])
def test_request_id_from_replaces_missing_or_unsafe_header(incoming):
    """A missing, empty, too long or unsafe header gets a fresh, valid request id."""
    request_id = logs.request_id_from(incoming)
    assert request_id != incoming
    assert logs.REQUEST_ID_PATTERN.fullmatch(request_id)
    assert logs.request_id_from(incoming) != request_id


def test_request_id_context_sets_and_restores():
    """request_id_context makes the id current inside the block and restores the previous one."""
    assert logs.request_id_var.get() == logs.NO_REQUEST_ID
    with logs.request_id_context("outer"):
        with logs.request_id_context("inner"):
            assert logs.request_id_var.get() == "inner"
        assert logs.request_id_var.get() == "outer"
    assert logs.request_id_var.get() == logs.NO_REQUEST_ID


def test_request_id_context_restores_after_error():
    """The previous request id comes back even when the block raises."""
    with pytest.raises(RuntimeError), logs.request_id_context("failing"):
        raise RuntimeError("boom")
    assert logs.request_id_var.get() == logs.NO_REQUEST_ID


def test_formatter_prints_defaults_without_filter():
    """A record never stamped by the filter still formats, with the service and request_id -."""
    record = logging.LogRecord("some.module", logging.WARNING, __file__, 0, "hello key=%s", ("v",), None)
    line = logs.log_formatter("svc").format(record)
    assert line.endswith(" WARNING some.module hello key=v service=svc request_id=-")


def test_configure_logging_formats_utc_lines_and_silences_health(restore_logging, capsys):
    """configure_logging writes UTC lines with logger, service and request_id, without GET /health."""
    logs.configure_logging("svc", "debug")
    access = logging.getLogger(logs.ACCESS_LOGGER)
    access.handle(access_record("GET", "/health"))
    access.handle(access_record("POST", "/acme/pixel"))
    with logs.request_id_context("req-xyz"):
        logger.info("receipt stored receipt_id=%s", "r-1")
    lines = capsys.readouterr().err.splitlines()
    assert logging.getLogger().level == logging.DEBUG
    assert not any("/health" in line for line in lines)
    assert any(
        '"POST /acme/pixel HTTP/1.1" 200 service=svc request_id=-' in line for line in lines
    )
    [stored] = [line for line in lines if "receipt stored" in line]
    timestamp, level, name, message = stored.split(" ", 3)
    assert timestamp.endswith("Z") and "T" in timestamp
    assert (level, name) == ("INFO", __name__)
    assert message == "receipt stored receipt_id=r-1 service=svc request_id=req-xyz"


def test_configure_logging_reads_log_level_env(restore_logging, monkeypatch):
    """Without an explicit level, LOG_LEVEL sets the root level."""
    monkeypatch.setenv("LOG_LEVEL", "warning")
    logs.configure_logging("svc")
    assert logging.getLogger().level == logging.WARNING


def test_configure_logging_defaults_to_info(restore_logging, monkeypatch):
    """Without LOG_LEVEL the root level is INFO."""
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    logs.configure_logging("svc")
    assert logging.getLogger().level == logging.INFO


def test_configure_logging_rejects_unknown_level(restore_logging):
    """An unknown LOG_LEVEL fails with a message naming the valid levels."""
    with pytest.raises(ValueError, match="LOG_LEVEL='loud' is not a logging level"):
        logs.configure_logging("svc", "loud")


def test_request_id_is_per_thread_context():
    """A request id set in one thread's context is not seen by another thread."""
    seen = []
    with logs.request_id_context("main-thread"):
        worker = threading.Thread(target=lambda: seen.append(logs.request_id_var.get()))
        worker.start()
        worker.join()
    assert seen == [logs.NO_REQUEST_ID]
