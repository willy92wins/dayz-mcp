"""dayz-test-v1 on Windows without the compiled launcher.

A clone can build ``dayz-test-launcher.exe`` with MSVC and approve it in
``approved-launchers.json``. An installation from the wheel has neither. This module
is the same launcher in Python, as ``linux_launcher`` is outside Windows: ``install``
writes a bundle (the sealed ``app.pyz`` and the two policy documents) to
``%LOCALAPPDATA%\\DayZ_MCP\\windows-launchers\\dayz-test-v1``, ``load_verified_bundle``
checks all of it again on every open, and ``windows_relay`` starts and supervises the
sealed worker.

The compiled launcher always wins: the bundle is used only when no launcher registry
exists beside the package.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

LAUNCHER_ID = "dayz-test-v1"


def _invalid(reason: str = "invalid_windows_launcher_bundle") -> None:
    raise ValueError(reason)


@dataclass
class WindowsOpenedLauncher:
    """What ``launcher_registry`` opens for the installed Python bundle."""

    launcher_id: str
    root: Path

    def validate_native_pe(self) -> None:
        """No PE here; the bundle directory must still be private to this user."""
        raise NotImplementedError

    def revalidate(self) -> None:
        self.validate_native_pe()

    def close(self) -> None:
        pass

    def __enter__(self) -> "WindowsOpenedLauncher":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


@dataclass
class VerifiedWindowsBundle:
    """The bundle after every check, with the bytes the relay may run."""

    sealed_policies: tuple
    manifest_sha256: str
    app_sha256: str
    root: Path
    host_source: bytes = b""
    worker_runtime_document: object = None
    debug_image_authority: object = None
    _closed: bool = field(default=False, repr=False)

    def validated_worker_runtime(self, mod: str, dev_root: str):
        from dayz_mcp.dayz_test_worker import worker_runtime_from_document

        try:
            return worker_runtime_from_document(self.worker_runtime_document, mod, dev_root)
        except ValueError:
            _invalid()

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> "VerifiedWindowsBundle":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def install(policy_path: Path | str | None = None, launcher_id: str = LAUNCHER_ID) -> dict[str, object]:
    """Build the bundle from the launcher policy and replace the installed one.

    Returns ``launcher_id``, ``root``, ``policy_source``, ``manifest_sha256`` and
    ``projects`` (the ``mod`` names), as ``linux_launcher.install`` does.
    """
    raise NotImplementedError
