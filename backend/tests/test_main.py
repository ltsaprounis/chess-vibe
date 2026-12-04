"""Tests for the main application factory."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from backend.main import (
    _json_safe,  # type: ignore[reportPrivateUsage]
    create_app,
)
from fastapi.testclient import TestClient


class TestJsonSafe:
    """Tests for `_json_safe`, the non-finite-float guard for 422 bodies."""

    def test_leaves_finite_values_unchanged(self) -> None:
        assert _json_safe({"a": 1, "b": [1.5, "x", None, True]}) == {
            "a": 1,
            "b": [1.5, "x", None, True],
        }

    def test_stringifies_non_finite_floats_anywhere_in_the_tree(self) -> None:
        value: dict[str, Any] = {
            "nan": float("nan"),
            "inf": float("inf"),
            "neg_inf": float("-inf"),
            "nested": {"list": [float("nan"), 1.0, {"deep": float("inf")}]},
        }
        result = _json_safe(value)
        assert result["nan"] == "nan"
        assert result["inf"] == "inf"
        assert result["neg_inf"] == "-inf"
        assert result["nested"]["list"][0] == "nan"
        assert result["nested"]["list"][1] == 1.0
        assert result["nested"]["list"][2]["deep"] == "inf"
        # Non-finite floats are gone; everything else is untouched.
        assert not any(
            isinstance(v, float) and not math.isfinite(v)
            for v in [result["nan"], result["inf"], result["neg_inf"]]
        )


class TestCreateApp:
    """Tests for the application factory."""

    def test_creates_app(self, tmp_path: Path) -> None:
        app = create_app(data_dir=tmp_path)
        assert app.title == "chess-vibe"

    def test_cors_configured(self, tmp_path: Path) -> None:
        app = create_app(data_dir=tmp_path, cors_origins=["http://localhost:3000"])
        # Just verify the app was created successfully
        assert app is not None

    def test_routes_registered(self, tmp_path: Path) -> None:
        app = create_app(data_dir=tmp_path)
        routes = [r.path for r in app.routes if hasattr(r, "path")]  # type: ignore[reportUnknownMemberType,union-attr]
        assert "/api/engines" in routes
        assert "/api/games" in routes
        assert "/api/games/{game_id}" in routes
        assert "/api/sprt/tests" in routes
        assert "/api/sprt/tests/{test_id}" in routes
        assert "/api/openings/books" in routes
        assert "/ws/play" in routes
        assert "/ws/sprt/{test_id}" in routes

    def test_health_check_via_games(self, tmp_path: Path) -> None:
        client = TestClient(create_app(data_dir=tmp_path), raise_server_exceptions=False)
        resp = client.get("/api/games")
        assert resp.status_code == 200

    def test_validation_error_on_unrelated_route_keeps_default_shape(self, tmp_path: Path) -> None:
        """The app-wide `_validation_exception_handler` (added for SPRT's
        NaN/Infinity guard) must not change FastAPI's default 422 body
        shape for routes that have nothing to do with SPRT.
        """
        client = TestClient(create_app(data_dir=tmp_path), raise_server_exceptions=False)
        # POST /api/openings/books requires a `file` field; omitting it
        # triggers FastAPI's own request validation, independent of any
        # SPRT-specific model.
        resp = client.post("/api/openings/books")
        assert resp.status_code == 422
        body = resp.json()
        errors = body["detail"]
        assert errors
        for error in errors:
            assert set(error.keys()) >= {"type", "loc", "msg", "input"}


_RUNNER_LOGGER = "backend.services.sprt_service.runner"


@contextmanager
def _bare_root_logger() -> Iterator[logging.Logger]:
    """Clear the root logger's handlers, as in a process with no logging set up.

    pytest's own handlers would otherwise make the setup a no-op. On exit,
    within the test, the root logger's handlers and level are restored, so
    pytest's log capture is left as it was, and so is the level of the
    logger the SPRT runner's log is relayed to, which the setup also sets.
    """
    root = logging.getLogger()
    runner_logger = logging.getLogger(_RUNNER_LOGGER)
    handlers = root.handlers[:]
    level = root.level
    runner_level = runner_logger.level
    for handler in handlers:
        root.removeHandler(handler)
    try:
        yield root
    finally:
        for handler in root.handlers[:]:
            root.removeHandler(handler)
            handler.close()
        for handler in handlers:
            root.addHandler(handler)
        root.setLevel(level)
        runner_logger.setLevel(runner_level)


@contextmanager
def _uvicorn_loggers() -> Iterator[list[logging.Logger]]:
    """Set uvicorn's loggers up as its default logging config does.

    "uvicorn" and "uvicorn.access" get handlers of their own and don't
    propagate; "uvicorn.error" propagates only as far as "uvicorn". They
    are restored on exit.
    """
    loggers = [logging.getLogger(name) for name in ("uvicorn", "uvicorn.error", "uvicorn.access")]
    saved = [(lg.handlers, lg.level, lg.propagate) for lg in loggers]
    try:
        for lg in loggers:
            lg.handlers = []
            lg.setLevel(logging.INFO)
        for lg in (loggers[0], loggers[2]):
            lg.addHandler(logging.NullHandler())
            lg.propagate = False
        yield loggers
    finally:
        for lg, (handlers, level, propagate) in zip(loggers, saved, strict=True):
            lg.handlers = handlers
            lg.setLevel(level)
            lg.propagate = propagate


class TestLoggingSetup:
    """`create_app` sends INFO and above to stderr, unless logging is set up already.

    uvicorn configures only its own loggers, so without this the backend's
    records, and the SPRT runner's log relayed through them, went nowhere
    below WARNING.
    """

    def test_logs_info_and_above_to_stderr_with_time_level_and_logger(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with _bare_root_logger() as root:
            create_app(data_dir=tmp_path)
            assert len(root.handlers) == 1
            service_logger = logging.getLogger("backend.services.sprt_service")
            service_logger.info("an info record")
            service_logger.debug("a debug record")

        err = capsys.readouterr().err
        assert re.search(
            r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} INFO backend\.services\.sprt_service: "
            r"an info record$",
            err,
            re.MULTILINE,
        ), err
        assert "a debug record" not in err

    def test_shows_the_sprt_runners_log_from_warning(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The runner logs its engines starting and stopping at INFO, lines every game.

        Its warnings and errors still show, a failed build's whole record
        and a crash's traceback among them.
        """
        runner_logger = logging.getLogger(_RUNNER_LOGGER)
        with _bare_root_logger():
            create_app(data_dir=tmp_path)
            assert runner_logger.level == logging.WARNING
            runner_logger.info("an engine started")
            runner_logger.warning("a runner warning")

        err = capsys.readouterr().err
        assert "an engine started" not in err
        assert re.search(
            r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} WARNING "
            r"backend\.services\.sprt_service\.runner: a runner warning$",
            err,
            re.MULTILINE,
        ), err

    def test_leaves_logging_alone_when_the_root_logger_has_a_handler(self, tmp_path: Path) -> None:
        """Such as pytest's log capture, or a logging config given to uvicorn.

        Such a config stays in charge of the SPRT runner's log too, and can
        show its INFO lines.
        """
        runner_logger = logging.getLogger(_RUNNER_LOGGER)
        with _bare_root_logger() as root:
            handler = logging.NullHandler()
            root.addHandler(handler)
            root.setLevel(logging.ERROR)
            runner_logger.setLevel(logging.INFO)

            create_app(data_dir=tmp_path)

            assert root.handlers == [handler]
            assert root.level == logging.ERROR
            assert runner_logger.level == logging.INFO

    def test_leaves_uvicorns_loggers_alone(self, tmp_path: Path) -> None:
        """uvicorn's loggers keep their own handlers, and don't propagate to the root logger."""
        with _bare_root_logger(), _uvicorn_loggers() as loggers:

            def _state() -> list[tuple[list[logging.Handler], int, bool, bool]]:
                return [(lg.handlers[:], lg.level, lg.propagate, lg.disabled) for lg in loggers]

            before = _state()
            create_app(data_dir=tmp_path)
            assert _state() == before
