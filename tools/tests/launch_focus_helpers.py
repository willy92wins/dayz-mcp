"""Fakes for the launch_focus guard: a desktop, its foreground and a clock (inbox 5c8e).

Shared by the launch-focus tests so that no test module imports another.
"""
from __future__ import annotations

from dayz_mcp.launch_focus import FocusFns

PERSON = 7  # the window a person works in
OTHER = 8  # a window of another application
CLIENT = 101  # the run's DayZ client window
SERVER = 202  # the run's DayZ server window
PERSON_PID = 900
OTHER_PID = 901
CLIENT_PID = 5001
SERVER_PID = 5002


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += max(0.0, float(seconds))


class FakeDesktop:
    """Top-level windows, the foreground, the cursor, and what Windows does on
    SW_MINIMIZE (activate the next visible window in the Z order that is not
    minimized), SW_SHOWNOACTIVATE and when the window in front goes away:
    minimized, the next visible window of the Z order that is not minimized
    gets the front; closed or hidden, the window that had it before."""

    def __init__(self) -> None:
        self.pids = {
            PERSON: PERSON_PID,
            OTHER: OTHER_PID,
            CLIENT: CLIENT_PID,
            SERVER: SERVER_PID,
        }
        self.front = PERSON
        self.z = [PERSON, OTHER]
        self.minimized: set[int] = set()
        # A window its own program hid: still a window, no longer visible.
        self.hidden: set[int] = set()
        # The windows that had the foreground before, most recent last.
        self.history: list[int] = []
        self.calls: list[tuple[str, int]] = []
        self.owners_at_show: list[int] = []
        self.idle = 1.0
        self.mouse = False
        self.keys = False
        self.cursor = PERSON
        # The pointer the 62f0 measurement reads: the clip rectangle Windows
        # imposes on the cursor, the virtual screen, the rectangles of the
        # windows and the GetCursorInfo flags. By default nothing is clipped.
        self.screen = (0, 0, 1920, 1080)
        self.clip = self.screen
        self.rects = {
            PERSON: (100, 100, 900, 700),
            OTHER: (900, 100, 1800, 700),
            CLIENT: (200, 120, 1000, 720),
            SERVER: (300, 300, 700, 600),
        }
        self.flags = 1  # CURSOR_SHOWING
        # The recenter measurement (inbox 62f0): the cursor position, the
        # client rectangles (screen coordinates), the hwndCapture of each
        # window's GUI thread and the deactivation posts.
        self.pos = (0, 0)
        self.client_rects: dict[int, tuple[int, int, int, int] | None] = {}
        self.captures: dict[int, int] = {}
        self.posts: list[tuple[int, bool]] = []
        self.messages: list[tuple[int, int]] = []
        self.post_answer = True
        self.post_raises = False
        self.on_post = None
        # release_clip: how many times it was asked, whether the clip stays,
        # and what the clip is left at (None: the whole virtual screen).
        self.releases = 0
        self.release_keeps = False
        self.release_raises = False
        self.release_sets = None
        self.pointer_raises = False
        self.activates_next = True
        # A minimize that has not taken effect yet (ShowWindowAsync only posts it).
        self.minimize_pending = False
        self._pending: list[int] = []
        # What show_no_activate answers, per call, then True.
        self.show_answers: list[bool] = []
        self.restores = True
        self.restore_activates = False
        self.on_minimize = None
        self.on_show = None

    def steal(self, hwnd: int) -> None:
        self._set_front(hwnd)
        if hwnd in self.z:
            self.z.remove(hwnd)
        self.z.insert(0, hwnd)

    def _set_front(self, hwnd: int, remember: bool = True) -> None:
        old, self.front = self.front, hwnd
        if remember and old and old != hwnd:
            if old in self.history:
                self.history.remove(old)
            self.history.append(old)

    def _up(self, hwnd: int) -> bool:
        return (
            hwnd in self.pids
            and hwnd not in self.minimized
            and hwnd not in self.hidden
        )

    def _next_visible(self, excluding: int) -> int:
        for hwnd in self.z:
            if hwnd != excluding and self._up(hwnd):
                return hwnd
        return 0

    def _front_before(self) -> int:
        for hwnd in reversed(self.history):
            if self._up(hwnd):
                return hwnd
        return 0

    def deliver_pending(self) -> None:
        for hwnd in self._pending:
            self._apply_minimize(hwnd)
        self._pending = []

    def _apply_minimize(self, hwnd: int) -> None:
        self.minimized.add(hwnd)
        if self.front == hwnd and self.activates_next:
            self._set_front(self._next_visible(hwnd))

    def person_minimizes(self, hwnd: int) -> None:
        """The person minimizes that window: the next visible window of the Z
        order that is not minimized gets the front."""
        self._apply_minimize(hwnd)

    def person_closes(self, hwnd: int) -> None:
        """The person closes that window: the front goes to the window that had
        it before, wherever it is in the Z order."""
        self.pids.pop(hwnd, None)
        if hwnd in self.z:
            self.z.remove(hwnd)
        self.minimized.discard(hwnd)
        self.hidden.discard(hwnd)
        if hwnd in self.history:
            self.history.remove(hwnd)
        if self.front == hwnd:
            self._set_front(self._front_before(), remember=False)

    def program_hides(self, hwnd: int) -> None:
        """The program hides its own window: the front goes to the window that
        had it before."""
        self.hidden.add(hwnd)
        if self.front == hwnd:
            self._set_front(self._front_before(), remember=False)

    def foreground(self) -> int:
        return self.front

    def window_pid(self, hwnd: int) -> int:
        return self.pids.get(hwnd, 0)

    def is_window(self, hwnd: int) -> bool:
        return hwnd in self.pids

    def is_iconic(self, hwnd: int) -> bool:
        return hwnd in self.minimized

    def is_visible(self, hwnd: int) -> bool:
        return hwnd in self.pids and hwnd not in self.hidden

    def minimize(self, hwnd: int) -> bool:
        self.calls.append(("minimize", hwnd))
        if self.on_minimize is not None:
            self.on_minimize(hwnd)
        if self.minimize_pending:
            self._pending.append(hwnd)
        else:
            self._apply_minimize(hwnd)
        return True

    def show_no_activate(self, hwnd: int) -> bool:
        self.calls.append(("show_no_activate", hwnd))
        self.owners_at_show.append(self.pids.get(hwnd, 0))
        if self.on_show is not None:
            self.on_show(hwnd)
        answer = self.show_answers.pop(0) if self.show_answers else True
        if answer and self.restores:
            self.minimized.discard(hwnd)
            if self.restore_activates:
                self.steal(hwnd)
        return answer

    def idle_s(self) -> float:
        return self.idle

    def mouse_down(self) -> bool:
        return self.mouse

    def switch_keys_down(self) -> bool:
        return self.keys

    def cursor_window(self) -> int:
        return self.cursor

    def clip_rect(self) -> tuple[int, int, int, int]:
        if self.pointer_raises:
            raise OSError("GetClipCursor failed")
        return self.clip

    def virtual_screen_rect(self) -> tuple[int, int, int, int]:
        if self.pointer_raises:
            raise OSError("GetSystemMetrics failed")
        return self.screen

    def window_rect(self, hwnd: int) -> tuple[int, int, int, int] | None:
        if self.pointer_raises:
            raise OSError("GetWindowRect failed")
        return self.rects.get(hwnd)

    def cursor_flags(self) -> int:
        if self.pointer_raises:
            raise OSError("GetCursorInfo failed")
        return self.flags

    def release_clip(self) -> bool:
        self.releases += 1
        if self.release_raises:
            raise OSError("ClipCursor failed")
        if not self.release_keeps:
            self.clip = self.screen if self.release_sets is None else self.release_sets
        return True

    def cursor_pos(self) -> tuple[int, int]:
        return self.pos

    def client_rect(self, hwnd: int) -> tuple[int, int, int, int] | None:
        if hwnd in self.client_rects:
            return self.client_rects[hwnd]
        return self.rects.get(hwnd)

    def thread_capture(self, hwnd: int) -> int:
        if self.pointer_raises:
            raise OSError("GetGUIThreadInfo failed")
        return self.captures.get(hwnd, 0)

    def post_deactivate(
        self, hwnd: int, capture: bool, still_outside=None
    ) -> str:
        self.posts.append((hwnd, capture))
        if self.post_raises:
            raise OSError("PostMessage failed")
        if not self.post_answer:
            return "failed"
        count = 4 if capture else 3
        for index in range(count):
            if still_outside is not None and not still_outside():
                return "aborted"
            self.messages.append((hwnd, index))
            if self.on_post is not None:
                self.on_post(hwnd)
        return "sent"

    def fns(self) -> FocusFns:
        return FocusFns(
            foreground=self.foreground,
            window_pid=self.window_pid,
            is_window=self.is_window,
            is_iconic=self.is_iconic,
            minimize=self.minimize,
            show_no_activate=self.show_no_activate,
            idle_s=self.idle_s,
            mouse_down=self.mouse_down,
            switch_keys_down=self.switch_keys_down,
            cursor_window=self.cursor_window,
            is_visible=self.is_visible,
            clip_rect=self.clip_rect,
            virtual_screen_rect=self.virtual_screen_rect,
            window_rect=self.window_rect,
            cursor_flags=self.cursor_flags,
            release_clip=self.release_clip,
            cursor_pos=self.cursor_pos,
            client_rect=self.client_rect,
            thread_capture=self.thread_capture,
            post_deactivate=self.post_deactivate,
        )

    def minimizes(self) -> list[int]:
        return [hwnd for name, hwnd in self.calls if name == "minimize"]

    def shows(self) -> list[int]:
        return [hwnd for name, hwnd in self.calls if name == "show_no_activate"]
