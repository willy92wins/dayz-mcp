"""Windows ownership helpers for the 688d daemon-authority tests.

An elevated token makes Windows give new (and repaired) objects
``BUILTIN\\Administrators`` as owner.  These helpers build such objects on a
non-elevated or elevated session alike, read back the owner SID of a path and
simulate the elevated default owner when a security descriptor does not name an
explicit ``O:`` owner.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
from ctypes import wintypes
from pathlib import Path
from typing import Iterator
from unittest import SkipTest, mock

_ADMINISTRATORS_SDDL = "O:BA"
_ADMINISTRATORS_DIRECTORY_SDDL = "O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;OW)"
_ADMINISTRATORS_FILE_SDDL = "O:BAD:P(A;;FA;;;SY)(A;;FA;;;OW)"

_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x00000001
_DACL_SECURITY_INFORMATION = 0x00000004
_GENERIC_WRITE = 0x40000000
_CREATE_ALWAYS = 2
_FILE_ATTRIBUTE_NORMAL = 0x80
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_ERROR_INVALID_OWNER = 1307


def _fixture_create_failed(path: Path) -> OSError:
    """An account that may not name Administrators as owner cannot build the fixture."""
    error = ctypes.get_last_error()
    if error == _ERROR_INVALID_OWNER:
        raise SkipTest(
            "this account may not create Administrators-owned objects "
            "(ERROR_INVALID_OWNER); the fixture runs on admin-group accounts"
        )
    return OSError(error, f"cannot create {path}")

if os.name == "nt":
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    )
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = (
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    )
    _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    _advapi32.GetNamedSecurityInfoW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    )
    _advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _kernel32.CreateDirectoryW.argtypes = (wintypes.LPCWSTR, ctypes.c_void_p)
    _kernel32.CreateDirectoryW.restype = wintypes.BOOL
    _kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.WriteFile.argtypes = (
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    )
    _kernel32.WriteFile.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = (wintypes.HLOCAL,)
    _kernel32.LocalFree.restype = wintypes.HLOCAL

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]


def _descriptor(sddl: str) -> ctypes.c_void_p:
    descriptor = ctypes.c_void_p()
    if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None
    ):
        raise OSError(ctypes.get_last_error(), f"cannot convert SDDL {sddl!r}")
    return descriptor


def create_directory_with_sddl(path: Path, sddl: str) -> Path:
    """Create ``path`` with ``sddl`` as its security descriptor."""
    if os.name != "nt":
        raise RuntimeError("Windows only")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = _descriptor(sddl)
    try:
        attributes = _SecurityAttributes(
            ctypes.sizeof(_SecurityAttributes), descriptor, False
        )
        if not _kernel32.CreateDirectoryW(str(path), ctypes.byref(attributes)):
            raise _fixture_create_failed(path)
    finally:
        _kernel32.LocalFree(descriptor)
    return path


def create_administrators_directory(path: Path) -> Path:
    """Create ``path`` owned by BUILTIN\\Administrators with the restricted DACL."""
    return create_directory_with_sddl(path, _ADMINISTRATORS_DIRECTORY_SDDL)


def create_administrators_file(path: Path, payload: bytes) -> Path:
    """Create ``path`` owned by BUILTIN\\Administrators with the restricted DACL."""
    if os.name != "nt":
        raise RuntimeError("Windows only")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = _descriptor(_ADMINISTRATORS_FILE_SDDL)
    try:
        attributes = _SecurityAttributes(
            ctypes.sizeof(_SecurityAttributes), descriptor, False
        )
        handle = _kernel32.CreateFileW(
            str(path),
            _GENERIC_WRITE,
            0,
            ctypes.byref(attributes),
            _CREATE_ALWAYS,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
    finally:
        _kernel32.LocalFree(descriptor)
    if handle == _INVALID_HANDLE_VALUE:
        raise _fixture_create_failed(path)
    try:
        written = wintypes.DWORD()
        if payload and not _kernel32.WriteFile(
            handle, payload, len(payload), ctypes.byref(written), None
        ):
            raise OSError(ctypes.get_last_error(), f"cannot write {path}")
    finally:
        _kernel32.CloseHandle(handle)
    return path


def owner_sid(path: Path) -> str:
    """The owner SID string (``S-1-...`` or well-known ``BA``) of ``path``."""
    if os.name != "nt":
        raise RuntimeError("Windows only")
    descriptor = ctypes.c_void_p()
    result = _advapi32.GetNamedSecurityInfoW(
        str(Path(path)),
        _SE_FILE_OBJECT,
        _OWNER_SECURITY_INFORMATION,
        None,
        None,
        None,
        None,
        ctypes.byref(descriptor),
    )
    if result != 0 or not descriptor.value:
        raise OSError(result, f"cannot read owner of {path}")
    try:
        text = ctypes.c_void_p()
        if not _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor,
            1,
            _OWNER_SECURITY_INFORMATION,
            ctypes.byref(text),
            None,
        ) or not text.value:
            raise OSError(ctypes.get_last_error(), f"cannot format SD of {path}")
        try:
            sddl = ctypes.wstring_at(text.value)
        finally:
            _kernel32.LocalFree(text)
    finally:
        _kernel32.LocalFree(descriptor)
    if not sddl.startswith("O:"):
        raise AssertionError(f"no owner in SDDL {sddl!r}")
    owner = sddl[2:]
    for delimiter in ("G:", "D:", "S:"):
        index = owner.find(delimiter)
        if index != -1:
            owner = owner[:index]
    # SDDL renders the built-in Administrator (RID 500) and Guest (RID 501)
    # as ``LA``/``LG``.  When that alias is the current user, report the
    # full SID so tests can compare against ``_windows_current_user_sid()``.
    from dayz_mcp import host_config

    if owner == host_config._windows_current_user_sddl_owner():
        current = host_config._windows_current_user_sid()
        if current:
            return current
    return owner


def security_sddl(path: Path) -> str:
    """Owner + DACL SDDL of ``path`` as Windows formats it."""
    if os.name != "nt":
        raise RuntimeError("Windows only")
    descriptor = ctypes.c_void_p()
    result = _advapi32.GetNamedSecurityInfoW(
        str(Path(path)),
        _SE_FILE_OBJECT,
        _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
        None,
        None,
        None,
        None,
        ctypes.byref(descriptor),
    )
    if result != 0 or not descriptor.value:
        raise OSError(result, f"cannot read security of {path}")
    try:
        text = ctypes.c_void_p()
        if not _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor,
            1,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(text),
            None,
        ) or not text.value:
            raise OSError(ctypes.get_last_error(), f"cannot format SD of {path}")
        try:
            return ctypes.wstring_at(text.value)
        finally:
            _kernel32.LocalFree(text)
    finally:
        _kernel32.LocalFree(descriptor)


def _elevated_default_convert(real):
    """Wrap ConvertStringSecurityDescriptorToSecurityDescriptorW.

    Simulates the elevated token default owner: an SDDL that does not name an
    explicit owner creates (or repairs) an object owned by
    BUILTIN\\Administrators.
    """

    def convert(sddl, revision, descriptor, length):
        if isinstance(sddl, str) and "O:" not in sddl:
            sddl = _ADMINISTRATORS_SDDL + sddl
        return real(sddl, revision, descriptor, length)

    return convert


def _host_config():
    from dayz_mcp import host_config

    return host_config


@contextlib.contextmanager
def elevated_default_owner() -> Iterator[None]:
    """Make every Windows SDDL without ``O:`` fall back to owner Administrators."""
    host_config = _host_config()
    if os.name != "nt":
        yield
        return
    name = "ConvertStringSecurityDescriptorToSecurityDescriptorW"
    with contextlib.ExitStack() as stack:
        for dll in (
            host_config._advapi32,
            host_config._authority_advapi32,
        ):
            real = getattr(dll, name)
            stack.enter_context(
                mock.patch.object(dll, name, new=_elevated_default_convert(real))
            )
        yield
