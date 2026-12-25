"""build_app completes FastMCP's Settings model before FastMCP is built.

mcp 1.27.2 declares ``Settings.lifespan`` with a reference to ``FastMCP``,
defined later in its module. With pydantic-settings 2.16 every healthy start
wrote ``IncompleteFieldDefinitionWarning: Field 'lifespan' has an incomplete
definition...`` to stderr, which Claude Code keeps as a server error. The
remedy is the one the warning names: rebuild the model before building the
app. Nothing here depends on the installed pydantic-settings version.
"""
from __future__ import annotations

import sys
import unittest
import warnings
from unittest.mock import patch

from dayz_mcp import server
from tests._tiers import slow_test


def _settings_model():
    try:
        from mcp.server.fastmcp.server import Settings
    except Exception:
        return None
    return Settings


class SettingsRebuildOrderTest(unittest.TestCase):
    def test_build_app_rebuilds_the_settings_model_before_fastmcp(self) -> None:
        settings = _settings_model()
        if settings is None:
            self.skipTest("mcp.server.fastmcp.server.Settings is not importable")
        events: list[str] = []
        original_rebuild = settings.model_rebuild.__func__

        def rebuild_spy(cls, *args: object, **kwargs: object):
            events.append("Settings.model_rebuild")
            return original_rebuild(cls, *args, **kwargs)

        real_fastmcp = server.FastMCP

        class RecordingFastMCP(real_fastmcp):
            def __init__(self, *args: object, **kwargs: object) -> None:
                events.append("FastMCP")
                super().__init__(*args, **kwargs)

        with patch.object(
            settings, "model_rebuild", classmethod(rebuild_spy)
        ), patch.object(server, "FastMCP", RecordingFastMCP):
            server.build_app(
                server.ServerConfig(key="k", port=0, log_sink=lambda _m: None)
            )

        self.assertIn("FastMCP", events)
        self.assertIn("Settings.model_rebuild", events)
        self.assertLess(
            events.index("Settings.model_rebuild"), events.index("FastMCP")
        )


class BuildAppWarningsTest(unittest.TestCase):
    @slow_test
    def test_build_app_writes_no_incomplete_field_definition_warning(self) -> None:
        settings = _settings_model()
        if settings is None:
            self.skipTest("mcp.server.fastmcp.server.Settings is not importable")
        field = settings.model_fields.get("lifespan")
        if field is None or not hasattr(field, "_complete"):
            self.skipTest("Settings.lifespan is not an incomplete-able field")
        # The state of a fresh import, whatever earlier tests in this process
        # built: building an app completes the model, so reset it first.
        field._complete = False
        settings.__pydantic_complete__ = False
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                server.build_app(
                    server.ServerConfig(key="k", port=0, log_sink=lambda _m: None)
                )
        finally:
            settings.model_rebuild()
        incomplete = [
            f"{item.category.__name__}: {item.message}"
            for item in caught
            if "incomplete definition" in str(item.message)
        ]
        self.assertEqual([], incomplete)


class SettingsRebuildResilienceTest(unittest.TestCase):
    """A missing Settings or a failed rebuild leaves the start as it was."""

    def _config(self) -> server.ServerConfig:
        return server.ServerConfig(key="k", port=0, log_sink=lambda _m: None)

    def test_a_missing_settings_module_is_a_noop(self) -> None:
        with patch.dict(sys.modules, {"mcp.server.fastmcp.server": None}):
            self.assertIsNone(server._rebuild_fastmcp_settings())

    def test_a_rebuild_that_raises_is_a_noop(self) -> None:
        settings = _settings_model()
        if settings is None:
            self.skipTest("mcp.server.fastmcp.server.Settings is not importable")
        with patch.object(
            settings, "model_rebuild", side_effect=RuntimeError("boom")
        ):
            self.assertIsNone(server._rebuild_fastmcp_settings())

    def test_a_rebuild_that_raises_does_not_stop_the_build(self) -> None:
        settings = _settings_model()
        if settings is None:
            self.skipTest("mcp.server.fastmcp.server.Settings is not importable")
        original = settings.model_rebuild.__func__
        calls: list[int] = []

        def flaky(cls, *args: object, **kwargs: object):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("model_rebuild failed")
            return original(cls, *args, **kwargs)

        with patch.object(settings, "model_rebuild", classmethod(flaky)):
            app, _runtime = server.build_app(self._config())
        self.assertIsNotNone(app)


if __name__ == "__main__":
    unittest.main()
