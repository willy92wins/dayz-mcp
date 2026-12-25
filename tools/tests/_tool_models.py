"""Make FastMCP's models of the tools once per test process, not once per app.

Over a thousand tests build the whole MCP app, and nearly all of that time went
into FastMCP deriving the argument models and JSON schemas of its tools, the
same ones in every app. install_tool_model_cache(), which the package calls on
import, puts a func_metadata that remembers them in the place of the real one.
Which tools exist, their names and descriptions, and what build_app does to
them after registering them still run in every app.

The key is what func_metadata reads: the handler's name, its evaluated
signature, skip_names and structured_output. The handler's code is not enough:
build_app creates the handlers, and their defaults and annotations read module
constants, so two apps can need different models for the same code. The values
in the signature are not compared by == or by repr, which hide differences that
pydantic sees: int | str == str | int, 1 == True, and the repr of a class is
only its name.

Each app gets its own FuncMetadata and its own schemas, because build_app wraps
methods of the first and edits the second in place. The model classes are
shared; nothing changes those.

A test that says something about the registry as a whole (which tools exist, a
catalog or a tool pack, a census over every tool, the published schemas) gets
the real function with @real_tool_models. A test about one tool keeps the cache.
"""

from __future__ import annotations

import copy
import dataclasses
import inspect
import typing
from unittest import mock

from mcp.server.fastmcp.tools import base
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined

_real_func_metadata = base.func_metadata
_remembered = {}


class _NotDescribable(Exception):
    pass


def _describe(value):
    """A hashable stand-in for a default or an annotation, equal only for the same one."""
    if value is None or value is PydanticUndefined or isinstance(value, type):
        return value
    if type(value) in (bool, int, float, str, bytes):
        return type(value), repr(value)
    origin = typing.get_origin(value)
    if origin is not None:
        return (
            type(value),
            origin,
            tuple(_describe(arg) for arg in typing.get_args(value)),
        )
    if type(value) in (list, tuple):
        return type(value), tuple(_describe(item) for item in value)
    if type(value) is dict:
        return dict, tuple(
            (_describe(key), _describe(item)) for key, item in value.items()
        )
    if type(value) in (set, frozenset):
        return type(value), frozenset(_describe(item) for item in value)
    if isinstance(value, FieldInfo):
        return FieldInfo, tuple(
            _describe(getattr(value, slot, None)) for slot in FieldInfo.__slots__
        )
    if dataclasses.is_dataclass(value):
        return type(value), tuple(
            _describe(getattr(value, field.name))
            for field in dataclasses.fields(value)
        )
    raise _NotDescribable(repr(value))


def _key(func, skip_names=(), structured_output=None):
    signature = inspect.signature(func, eval_str=True)
    return (
        func.__name__,
        tuple(
            (param.name, param.kind, _describe(param.default), _describe(param.annotation))
            for param in signature.parameters.values()
        ),
        _describe(signature.return_annotation),
        tuple(skip_names),
        structured_output,
    )


def _freeze_schema(arg_model):
    """Make one argument model answer its published schema with a fresh copy."""
    real = arg_model.model_json_schema
    published = real(by_alias=True)

    def model_json_schema(*args, **kwargs):
        if not args and kwargs == {"by_alias": True}:
            return copy.deepcopy(published)
        return real(*args, **kwargs)

    arg_model.model_json_schema = model_json_schema


def _cached_func_metadata(func, skip_names=(), structured_output=None):
    options = {"skip_names": skip_names, "structured_output": structured_output}
    try:
        key = _key(func, **options)
        kept = _remembered.get(key)
    except Exception:  # a value _describe does not know, or a signature it cannot read
        return _real_func_metadata(func, **options)
    if kept is None:
        kept = _remembered[key] = _real_func_metadata(func, **options)
        _freeze_schema(kept.arg_model)
    return kept.model_copy(update={"output_schema": copy.deepcopy(kept.output_schema)})


def install_tool_model_cache() -> None:
    base.func_metadata = _cached_func_metadata


def real_tool_models(target):
    """Give a function, or a test class with its fixtures, the real func_metadata."""

    def real():
        return mock.patch.object(base, "func_metadata", _real_func_metadata)

    if not isinstance(target, type):
        return real()(target)
    set_up = target.setUpClass.__func__

    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(real())
        set_up(cls)

    target.setUpClass = setUpClass
    return target
