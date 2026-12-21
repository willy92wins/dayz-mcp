"""Shared fakes for the stuck-box tests: Win32 and clock doubles."""

from __future__ import annotations

from dayz_mcp.stuck_box import StuckWin32Fns

FOREIGN_PID = 4242
MANAGED_PID = 5151
REPORTER_PID = 6363
GAME_PATH = r"C:\DayZ\DayZDiag_x64.exe"
SERVER_PATH = r"C:\DayZ\DayZServer_x64.exe"
OWNER_GAME_PATH = r"C:\DayZ\DayZ_x64.exe"
CREATE_TIME = 1_800_000_000.0
SERVER_CREATE_TIME = 1_800_000_100.0


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))



class FakeStuckWin32:
    """Injectable Win32: processes with identity, windows with classes/text."""

    def __init__(self) -> None:
        self.processes: dict[int, dict[str, object]] = {}
        self.windows: list[dict[str, object]] = []
        self.hung: set[int] = set()
        self.posts: list[tuple[int, int, int, int]] = []
        self.terminated: list[int] = []
        self.handles: dict[int, int] = {}
        self.identity_overrides: dict[int, dict[str, object]] = {}
        self.on_post: list = []
        self._next_handle = 100

    def add_process(
        self,
        pid: int,
        image_path: str,
        create_time: float,
        *,
        alive: bool = True,
        ppid: int | None = None,
    ) -> None:
        self.processes[pid] = {
            "image_path": image_path,
            "create_time": create_time,
            "alive": alive,
            "ppid": ppid,
        }

    def add_window(
        self,
        hwnd: int,
        pid: int,
        cls: str,
        *,
        text: str = "",
        visible: bool = True,
        children: list[tuple[int, str, str]] | None = None,
    ) -> None:
        self.windows.append(
            {
                "hwnd": hwnd,
                "pid": pid,
                "class": cls,
                "text": text,
                "visible": visible,
                "children": list(children or []),
            }
        )

    def add_dialog(
        self,
        pid: int,
        hwnd: int = 700,
        *,
        title: str = "Compile error",
        text: str = 'Can\'t compile "World" script module!',
        visible: bool = True,
        extra_static: tuple[str, ...] = (),
    ) -> None:
        children = [(hwnd * 10 + 1, "Static", text)]
        children.extend(
            (hwnd * 10 + 2 + index, "Static", value)
            for index, value in enumerate(extra_static)
        )
        children.append((hwnd * 10 + 99, "Button", "Abort"))
        self.add_window(
            hwnd, pid, "#32770", text=title, visible=visible, children=children
        )

    def _window(self, hwnd: int) -> dict[str, object] | None:
        for window in self.windows:
            if window["hwnd"] == hwnd:
                return window
        for window in self.windows:
            for child in window["children"]:
                if child[0] == hwnd:
                    return {"hwnd": hwnd, "pid": window["pid"], "class": child[1], "text": child[2], "visible": True}
        return None

    def _identity(self, pid: int) -> dict[str, object]:
        record = dict(self.processes.get(pid, {}))
        override = self.identity_overrides.get(pid)
        if override:
            record.update(override)
        return record

    def as_fns(self) -> StuckWin32Fns:
        def enum_windows(callback):
            for window in list(self.windows):
                if not window["visible"]:
                    continue
                if not callback(window["hwnd"]):
                    return False
            return True

        def window_pid(hwnd: int) -> int:
            window = self._window(hwnd)
            return int(window["pid"]) if window is not None else 0

        def is_visible(hwnd: int) -> bool:
            window = self._window(hwnd)
            return bool(window and window.get("visible", True))

        def class_name(hwnd: int) -> str:
            window = self._window(hwnd)
            return str(window["class"]) if window is not None else ""

        def window_text(hwnd: int) -> str:
            window = self._window(hwnd)
            return str(window["text"]) if window is not None else ""

        def enum_child_windows(hwnd: int) -> list[int]:
            window = self._window(hwnd)
            if window is None:
                return []
            return [int(child[0]) for child in window.get("children", [])]

        def is_hung(hwnd: int) -> bool:
            return hwnd in self.hung

        def post_message(hwnd: int, msg: int, wparam: int, lparam: int) -> bool:
            self.posts.append((hwnd, msg, wparam, lparam))
            for callback in list(self.on_post):
                callback(hwnd, msg, wparam, lparam)
            return True

        def open_process(pid: int) -> int | None:
            record = self.processes.get(pid)
            if record is None or not record.get("alive"):
                return None
            handle = self._next_handle
            self._next_handle += 1
            self.handles[handle] = pid
            return handle

        def process_create_time(handle: int) -> float | None:
            pid = self.handles.get(handle)
            if pid is None:
                return None
            return float(self._identity(pid).get("create_time", 0.0))

        def process_image_path(handle: int) -> str | None:
            pid = self.handles.get(handle)
            if pid is None:
                return None
            return str(self._identity(pid).get("image_path", ""))

        def process_parent_pid(handle: int) -> int | None:
            pid = self.handles.get(handle)
            if pid is None:
                return None
            ppid = self._identity(pid).get("ppid")
            if isinstance(ppid, int) and not isinstance(ppid, bool) and ppid > 0:
                return ppid
            return None

        def terminate_process(handle: int) -> bool:
            pid = self.handles.get(handle)
            if pid is None or pid not in self.processes:
                return False
            self.terminated.append(pid)
            self.processes[pid]["alive"] = False
            return True

        def close_handle(handle: int) -> None:
            self.handles.pop(handle, None)

        def process_alive(pid: int) -> bool:
            record = self.processes.get(pid)
            return bool(record and record.get("alive"))

        kwargs: dict[str, object] = {
            "enum_windows": enum_windows,
            "window_pid": window_pid,
            "is_visible": is_visible,
            "class_name": class_name,
            "window_text": window_text,
            "enum_child_windows": enum_child_windows,
            "is_hung": is_hung,
            "post_message": post_message,
            "open_process": open_process,
            "process_create_time": process_create_time,
            "process_image_path": process_image_path,
            "terminate_process": terminate_process,
            "close_handle": close_handle,
            "process_alive": process_alive,
        }
        fields = getattr(StuckWin32Fns, "__dataclass_fields__", {})
        if "process_parent_pid" in fields:
            kwargs["process_parent_pid"] = process_parent_pid
        return StuckWin32Fns(**kwargs)  # type: ignore[arg-type]

