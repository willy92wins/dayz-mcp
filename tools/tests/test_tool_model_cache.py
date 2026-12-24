"""An app built from remembered tool models is the app it would be without them."""

import asyncio
import json
import unittest
from contextlib import nullcontext
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal
from unittest.mock import patch

from mcp.server.fastmcp.tools import base
from pydantic import Field, StrictInt, create_model

from dayz_mcp import server
from tests import _tool_models
from tests._tiers import slow_test
from tests._tool_models import real_tool_models
from tests.camera_tool_helpers import _FakeClientRuntime


def _models(metadata):
    output_model = metadata.output_model
    return (
        metadata.arg_model.__name__,
        json.dumps(metadata.arg_model.model_json_schema(by_alias=True)),
        repr(metadata.arg_model.model_fields),
        json.dumps(metadata.output_schema),
        None if output_model is None else repr(output_model.model_fields),
        metadata.wrap_output,
    )


def _side(signature, *, name="handler", options=None, **names):
    """One handler of a pair, as a function from a func_metadata to the models it makes."""
    scope = {
        "Annotated": Annotated,
        "Any": Any,
        "Field": Field,
        "Literal": Literal,
        "StrictInt": StrictInt,
        **names,
    }
    exec(f"from __future__ import annotations\ndef {name}{signature}: ...", scope)
    return lambda func_metadata: _models(func_metadata(scope[name], **(options or {})))


_THING_A = create_model("Thing", x=(int, ...))
_THING_B = create_model("Thing", y=(str, ...))

PAIRS = {
    "function name": (
        _side("(a: int) -> str", name="alpha"), _side("(a: int) -> str", name="beta")
    ),
    "parameter order": (_side("(x: int, y: str)"), _side("(y: str, x: int)")),
    "parameter name": (_side("(a: int)"), _side("(b: int)")),
    "no default and None": (_side("(a: int)"), _side("(a: int = None)")),
    "1 and True": (_side("(a: Any = 1)"), _side("(a: Any = True)")),
    "1 and 1.0": (_side("(a: Any = 1)"), _side("(a: Any = 1.0)")),
    "0.0 and -0.0": (_side("(a: Any = 0.0)"), _side("(a: Any = -0.0)")),
    "None and string None": (_side("(a: Any = None)"), _side('(a: Any = "None")')),
    "int and StrictInt": (_side("(a: T)", T=int), _side("(a: T)", T=StrictInt)),
    "union order": (_side("(a: int | str)"), _side("(a: str | int)")),
    "literal order": (
        _side('(a: Literal["a", "b"])'), _side('(a: Literal["b", "a"])')
    ),
    "Field max_length": (
        _side("(a: str = Field(max_length=5))"), _side("(a: str = Field(max_length=6))")
    ),
    "Field json_schema_extra": (
        _side('(a: str = Field(json_schema_extra={"maximum": 5}))'),
        _side('(a: str = Field(json_schema_extra={"maximum": 6}))'),
    ),
    "FieldInfo slot hidden from repr": (
        _side("(a: Annotated[str, Field(description='x')] = D)", D=Field(description=None)),
        _side("(a: Annotated[str, Field(description='x')] = D)", D=Field()),
    ),
    "two classes called Thing": (_side("(a: T)", T=_THING_A), _side("(a: T)", T=_THING_B)),
    "return annotation": (
        _side("(a: int) -> dict[str, Any]"), _side("(a: int) -> str")
    ),
    "structured_output None and False": (
        _side("(a: int) -> str"),
        _side("(a: int) -> str", options={"structured_output": False}),
    ),
    "skip_names": (
        _side("(a: int, ctx: Any) -> str"),
        _side("(a: int, ctx: Any) -> str", options={"skip_names": ("ctx",)}),
    ),
    "values the key does not know": (
        _side("(a: Any = D)", D=PurePosixPath("a")),
        _side("(a: Any = D)", D=PurePosixPath("b")),
    ),
}


@slow_test
class WholeAppModelCacheTest(unittest.TestCase):
    def _config(self, **overrides):
        fields = {"key": "k", "port": 0, "log_sink": lambda _message: None}
        return server.ServerConfig(**{**fields, **overrides})

    def _surface(self, app):
        return [
            (
                tool.name,
                tool.title,
                tool.description,
                json.dumps(tool.parameters),
                _models(tool.fn_metadata),
            )
            for tool in app._tool_manager._tools.values()
        ]

    def _build(self, config, *, real=False, client=False):
        context = (
            patch.object(server, "ClientRuntime", _FakeClientRuntime)
            if client
            else nullcontext()
        )
        with context:
            if real:
                with patch.object(
                    base, "func_metadata", _tool_models._real_func_metadata
                ):
                    app, _runtime = server.build_app(config)
            else:
                app, _runtime = server.build_app(config)
        return self._surface(app)

    def _assert_cached_matches(self, config, expected, *, client=False):
        self.assertEqual(self._build(config, client=client), expected)
        with patch.object(
            _tool_models,
            "_real_func_metadata",
            side_effect=AssertionError("cache miss on a warmed cache"),
        ) as real:
            self.assertEqual(self._build(config, client=client), expected)
        real.assert_not_called()

    def test_every_tool_is_published_the_same(self):
        cases = [
            ("usual", {}, False),
            ("exec_enforce", {"enable_exec_enforce": True}, False),
            ("admin", {"tool_pack": "admin"}, False),
            ("local8b", {"tool_pack": "local8b"}, False),
            ("session_ttl", {"session_ttl_s": 77.0}, False),
            ("client", {"mode": "client", "port": 12345}, True),
        ]
        for label, overrides, client in cases:
            with self.subTest(label):
                config = self._config(**overrides)
                expected = self._build(config, real=True, client=client)
                self._assert_cached_matches(config, expected, client=client)

    def test_an_app_with_other_constants_gets_its_own_models(self):
        usual_config = self._config()
        usual = self._build(usual_config, real=True)
        self.assertEqual(self._build(usual_config), usual)
        for name, value in (
            ("DEFAULT_TOOL_TIMEOUT_S", 7.0),
            ("OBJECT_AT_RADIUS_MAX_M", 9.0),
        ):
            with self.subTest(name):
                with patch.object(server, name, value):
                    expected = self._build(usual_config, real=True)
                    self.assertNotEqual(expected, usual)
                    self._assert_cached_matches(usual_config, expected)


class ToolModelKeyTest(unittest.TestCase):
    def test_pairs_are_kept_apart(self):
        for label, (first, second) in PAIRS.items():
            with self.subTest(label):
                real_first = first(_tool_models._real_func_metadata)
                real_second = second(_tool_models._real_func_metadata)
                self.assertNotEqual(real_first, real_second, "the pair shows nothing")
                self.assertEqual(first(base.func_metadata), real_first)
                self.assertEqual(second(base.func_metadata), real_second)


class ToolModelCopiesAndDecoratorTest(unittest.TestCase):
    def _run(self, target):
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(target).run(result)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.assertGreater(result.testsRun, 0)

    def test_install_puts_the_cache_in_place(self):
        self.assertIsNot(base.func_metadata, _tool_models._real_func_metadata)

    def test_each_call_gets_its_own_metadata_and_schema(self):
        def copy_handler(a: int) -> str:
            return ""

        first = base.func_metadata(copy_handler)
        self.assertIsNotNone(first.output_schema)
        object.__setattr__(first, "_marker", object())
        first.output_schema.clear()
        first.arg_model.model_json_schema(by_alias=True).clear()

        second = base.func_metadata(copy_handler)
        self.assertFalse(hasattr(second, "_marker"))
        self.assertEqual(
            _models(second), _models(_tool_models._real_func_metadata(copy_handler))
        )

    def test_decorator_covers_the_class_and_its_fixtures(self):
        class Sample(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                if base.func_metadata is not _tool_models._real_func_metadata:
                    raise AssertionError("setUpClass saw the cache")

            def setUp(self):
                self.assertIs(base.func_metadata, _tool_models._real_func_metadata)

            def test_one(self):
                self.assertIs(base.func_metadata, _tool_models._real_func_metadata)

        self._run(real_tool_models(Sample))

        class Inherited(unittest.TestCase):
            def test_one(self):
                self.assertIs(base.func_metadata, _tool_models._real_func_metadata)

        self._run(real_tool_models(Inherited))

        class Plain(unittest.TestCase):
            def test_one(self):
                self.assertIsNot(base.func_metadata, _tool_models._real_func_metadata)

        self._run(Plain)

    def test_decorator_covers_async_setup(self):
        class AsyncSample(unittest.IsolatedAsyncioTestCase):
            async def asyncSetUp(self):
                if base.func_metadata is not _tool_models._real_func_metadata:
                    raise AssertionError("asyncSetUp saw the cache")

            async def test_one(self):
                self.assertIs(base.func_metadata, _tool_models._real_func_metadata)

        self._run(real_tool_models(AsyncSample))

    def test_decorator_setup_class_receives_the_subclass(self):
        class Base(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                cls.where = cls.__name__

        Base = real_tool_models(Base)

        class Child(Base):
            def test_one(self):
                self.assertEqual(self.where, "Child")
                self.assertIn("where", vars(Child))
                self.assertIs(base.func_metadata, _tool_models._real_func_metadata)

        self._run(Child)

    def test_decorator_covers_functions(self):
        @real_tool_models
        def sync_check():
            return base.func_metadata is _tool_models._real_func_metadata

        @real_tool_models
        async def async_check():
            return base.func_metadata is _tool_models._real_func_metadata

        self.assertTrue(sync_check())
        self.assertTrue(asyncio.run(async_check()))
