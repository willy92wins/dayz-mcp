"""action_use answers started for an action that ran inside its start (204e).

fb-20261009-122149-204e: action_use(ActionTogglePlaceObject) answered
setup_failed every time. The action is local and instant: ActionStart runs its
Start and then OnActionEnd at once (actionmanagerclient.c:719-721 in 1.30,
:677-679 in 1.29), so GetRunningAction() is null when PerformActionStart
returns, as after a start that SetupAction refused. DispatchActionUse watches
the action it starts and the ActionTarget it made for that start
(MCPActionUseWatch), and the addon's ActionBase.Start, on entry and before
super.Start, counts a Start of that action whose m_Target is that target.
Ends are not counted: an end can follow no Start, as another mod's cleanup
after a refused start, and the ActionBase is one instance another mod can run
for another target. An action left running or pending answers started, as
before 204e, whoever started it.

DispatchActionUse from its action_in_progress check to its end (without the
action_hold branch, as built for 1.29 and for 1.30), the addon's
PerformActionStart and Start, and IsWatched run as Python
(enforce_subset_helpers) against a manager that does what vanilla's
ActionStart does, with other mods' Starts loaded before or after the addon's,
and with empty hands or an item in them, which must reach the action's Can
and vanilla's PerformActionStart; an action that needs an item, as the toggle
does, answers condition_failed with empty hands, without a start, and the
start gets the item Can was asked with also when Can takes it out of the
hands or puts another item there. Begin, End and NoteStart are read as text,
with comments blanked and the whitespace outside string literals removed, and
Watch below does what they say, so a layout change keeps these tests green and
a change of what they do turns them red. The addon declares no other
ActionStart, SetupAction, Start or PerformActionStart of the start path, and
no Can or CanBeStarted, which the flows run as the Python Action's.

DeployRefusalDispatchTest (inbox 204e, the 9/11 round's deploy) runs the same
tail with the addon's ApplyDeployRefusal translated, on the Hologram fake of
deploy_hologram_helpers: a deploy refused for its hologram says why and starts
nothing, and every answer says whether the player is placing.
"""
from __future__ import annotations

import re
import unittest
from types import SimpleNamespace

from tests._addon_paths import addon_root
from tests.deploy_hologram_helpers import Deploy, Hologram, checks_of, model
from tests.enforce_subset_helpers import clean, method_body, translate
from tests._tiers import slow_test

BRIDGE_PATH = addon_root() / "scripts" / "5_Mission" / "MCPClientBridge.c"
HOLD_PATH = addon_root() / "scripts" / "4_World" / "MCP_ActionHold.c"
DISPATCH = "protected bool DispatchActionUse(MCPCommand command, MCPResult result)"
RUNNING_CHECK = re.compile(r"\bif\s*\(\s*amc\s*\.\s*GetRunningAction\s*\(\s*\)\s*!=\s*null\s*\)")
HOLD_BRANCH = re.compile(r'\bif\s*\(\s*command\s*\.\s*cmd\s*==\s*"action_hold"\s*\)')
# 1.29 has no CanBeStarted(), so the bridge asks it only where DAYZ_1_29 is
# not defined.
NOT_1_29 = re.compile(r"^[ \t]*#ifndef DAYZ_1_29[ \t]*\n(.*?)^[ \t]*#endif[ \t]*\n", re.M | re.S)
VERSIONS = ("1.29", "1.30")
# DispatchActionUse from its action_in_progress check runs as the body of
# this method.
TAIL = (
    "bool DispatchTail(ActionBase action, ActionTarget actionTarget, "
    "ActionManagerClient amc, PlayerBase player, MCPResult result)"
)
START = "override void Start(ActionData action_data)"
WRAPPER = (
    "override void PerformActionStart(ActionBase action, ActionTarget target, "
    "ItemBase item, Param extra_data = NULL)"
)
# The wrapper's body runs as the body of this method, which has no default.
WRAPPER_RUN = (
    "void PerformActionStart(ActionBase action, ActionTarget target, "
    "ItemBase item, Param extra_data)"
)
IS_WATCHED = "protected static bool IsWatched(ActionBase action, ActionData action_data)"
WATCH_BODIES = {
    "static void Begin(ActionBase action, ActionTarget target)": """
        s_Watched = action;
        s_WatchedTarget = target;
        s_Starts = 0;
    """,
    "static int End()": """
        int starts = s_Starts;
        s_Watched = null;
        s_WatchedTarget = null;
        s_Starts = 0;
        return starts;
    """,
    "static void NoteStart(ActionBase action, ActionData action_data)": """
        if (IsWatched(action, action_data))
        {
            s_Starts++;
        }
    """,
}
WATCH_DECLARATIONS = (
    "protected static ActionBase s_Watched;",
    "protected static ref ActionTarget s_WatchedTarget;",
    "protected static int s_Starts;",
    f"modded class ActionBase {{ {START} {{",
)
# How often each name occurs in each addon file, declarations included, so
# any other read or write of the watch, by &= or an out parameter too, is red.
NAMES = {
    "MCPActionUseWatch": {HOLD_PATH: 2, BRIDGE_PATH: 2},
    "s_Watched": {HOLD_PATH: 4},
    "s_WatchedTarget": {HOLD_PATH: 4},
    "s_Starts": {HOLD_PATH: 5},
    "NoteStart": {HOLD_PATH: 2},
    "IsWatched": {HOLD_PATH: 2},
}
# How often each addon file declares a method of the start path, which the
# flows run only as the addon's Start and PerformActionStart, so that another
# override there, such as a Start of the toggle's own class, is red (Codex
# review of #257, R3). Can and CanBeStarted, which the tail asks of the
# action, run as the Python Action's, so an override of them in the addon is
# red too (Q2).
DECLARED = {
    r"\bPerformActionStart\s*\(\s*ActionBase\b": {HOLD_PATH: 1},
    r"\bActionStart\s*\(\s*ActionBase\b": {},
    r"\bSetupAction\s*\(\s*PlayerBase\b": {},
    r"\bStart\s*\(\s*ActionData\b": {HOLD_PATH: 1},
    r"\bCan\s*\(\s*PlayerBase\b": {},
    r"\bbool\s+CanBeStarted\s*\(": {},
}

_STRING = re.compile(r'("(?:\\.|[^"\\])*")')


def _bare(text: str) -> str:
    """`text` without the whitespace outside its string literals."""
    parts = _STRING.split(text)
    return "".join(
        part if index % 2 else re.sub(r"\s+", "", part) for index, part in enumerate(parts)
    )


def _body(source: str, signature: str) -> str:
    """Body of `signature` in `source`, both without comments and whitespace."""
    return method_body(_bare(clean(source)), _bare(signature))


def _mutant(source: str, old: str, new: str) -> str:
    """`source` with comments blanked and its one `old` replaced by `new`,
    whatever the whitespace between the tokens of `old`."""
    tokens = re.findall(r'"(?:\\.|[^"\\])*"|\w+|\S', old)
    pattern = re.compile(
        r"\s*".join(
            rf"\b{re.escape(token)}\b" if re.fullmatch(r"\w+", token) else re.escape(token)
            for token in tokens
        )
    )
    text = clean(source)
    found = pattern.findall(text)
    if len(found) != 1:
        raise RuntimeError(f"{len(found)} matches of {old!r}")
    return pattern.sub(lambda _match: new, text)


def verify_watch(source: str) -> None:
    for signature, body in WATCH_BODIES.items():
        if _body(source, signature) != _bare(body):
            raise AssertionError(f"{signature} does not do what 204e needs")
    code = _bare(clean(source))
    for declaration in WATCH_DECLARATIONS:
        if code.count(_bare(declaration)) != 1:
            raise AssertionError(f"not declared once: {declaration.strip()}")


def verify_names(sources: dict) -> None:
    for name, expected in NAMES.items():
        for path, source in sources.items():
            count = len(re.findall(rf"\b{name}\b", clean(source)))
            if count != expected.get(path, 0):
                raise AssertionError(f"{name} occurs {count} times in {path.name}")
    for pattern, expected in DECLARED.items():
        for path, source in sources.items():
            count = len(re.findall(pattern, clean(source)))
            if count != expected.get(path, 0):
                raise AssertionError(f"{pattern} is declared {count} times in {path.name}")


class Target:
    """An ActionTarget; Enforce compares objects by identity, as Python does here."""


class Data:
    def __init__(self, action: "Action", target: Target) -> None:
        self.m_Action = action
        self.m_Target = target


class Watch:
    """MCPActionUseWatch: Begin, End and NoteStart do what verify_watch reads;
    IsWatched is the addon's, translated, reading the watch's statics."""

    def __init__(self, source: str) -> None:
        self.statics: dict = {"s_Watched": None, "s_WatchedTarget": None}
        self.is_watched = translate(source, IS_WATCHED, self.statics)
        self.starts = 0

    def Begin(self, action: object, target: object) -> None:
        self.statics["s_Watched"] = action
        self.statics["s_WatchedTarget"] = target
        self.starts = 0

    def End(self) -> int:
        starts = self.starts
        self.statics["s_Watched"] = None
        self.statics["s_WatchedTarget"] = None
        self.starts = 0
        return starts

    def NoteStart(self, action: object, data: Data) -> None:
        if self.is_watched(action, data):
            self.starts += 1


class Link:
    """One Start of the ActionBase.Start chain."""

    def __init__(self, start) -> None:
        self.Start = start


def retarget(*, before: bool):
    """Another mod's ActionBase.Start, which puts another ActionTarget in
    m_Target before or after its super.Start."""

    def wrap(inner: Link) -> Link:
        def start(data: Data) -> None:
            if before:
                data.m_Target = Target()
            inner.Start(data)
            if not before:
                data.m_Target = Target()

        return Link(start)

    return wrap


# The addon's Start among the `mods` of an Action.
ADDON = "addon"
# An item in hands, as the ticket's FenceKit (Codex review of #257, K1).
KIT = SimpleNamespace(name="FenceKit")
# Another item, which a Can may put in the hands instead (U1).
RAG = SimpleNamespace(name="Rag")


class Action:
    """An ActionBase. Its Start reaches the ActionBase.Start chain unless it
    does not call super.Start, as vanilla's ActionDebug (actiondebug.c:98).
    The chain is `mods`, the last loaded first (ADDON is the addon's Start,
    translated), then vanilla's ActionBase.Start."""

    def __init__(
        self,
        watch: Watch,
        hold: str,
        *,
        instant: bool = True,
        calls_super: bool = True,
        mods: tuple = (ADDON,),
        needs_item: bool = False,
        empties_hands: bool = False,
        swaps_hands_for: object = None,
    ) -> None:
        self.instant = instant
        self.calls_super = calls_super
        self.needs_item = needs_item
        self.empties_hands = empties_hands
        self.swaps_hands_for = swaps_hands_for
        self.asked: list = []
        self.chain = Link(lambda data: None)
        for mod in reversed(mods):
            if mod == ADDON:
                namespace = {"MCPActionUseWatch": watch, "this": self, "super": self.chain}
                self.chain = Link(translate(hold, START, namespace))
            else:
                self.chain = mod(self.chain)

    def IsInstant(self) -> bool:
        return self.instant

    def Can(self, player: object, target: Target, item: object) -> bool:
        # An action that needs an item refuses empty hands, as the toggle's
        # item condition, CCINonRuined, does (Codex review of #257, L2).
        self.asked.append(item)
        if self.empties_hands:
            # A Can that takes the item out of the hands (Codex review of
            # #257, Q3).
            player.item = None
        if self.swaps_hands_for is not None:
            # A Can that puts another item in the hands (Codex review of
            # #257, U1).
            player.item = self.swaps_hands_for
        return item is not None or not self.needs_item

    def CanBeStarted(self) -> bool:
        return True

    def Start(self, data: Data) -> None:
        if self.calls_super:
            self.chain.Start(data)


class Manager:
    """ActionManagerClient in multiplayer. PerformActionStart is the addon's,
    translated; its super.PerformActionStart runs `perform`, by default
    ActionStart as vanilla's runs (1.30 actionmanagerclient.c:628-721, 1.29
    :600-679): no data when SetupAction refuses; SetupAction keeps the target
    in m_Target, unless the action puts another one there (retarget); a
    non-local action that uses an acknowledgment stays pending without Start;
    otherwise Start runs, and OnActionEnd right after it for an instant
    action. No hold is active, so MCPHoldControl.AfterStart does nothing."""

    def __init__(self, hold: str) -> None:
        self.current: Data | None = None
        self.perform = self.ActionStart
        self.performed = 0
        self.item = None
        namespace = {
            "super": SimpleNamespace(PerformActionStart=self._vanilla),
            "this": self,
            "MCPHoldControl": SimpleNamespace(
                BeforeStartCapture=lambda manager, action: None,
                AfterStartCapture=lambda manager, action: None,
                AfterStart=lambda manager: None,
            ),
        }
        self.PerformActionStart = translate(
            f"{WRAPPER_RUN}\n{{{method_body(hold, WRAPPER)}}}\n", WRAPPER_RUN, namespace
        )

    def _vanilla(self, action: Action, target: Target, item: object, extra: object) -> None:
        self.performed += 1
        self.item = item
        self.perform(action, target)

    def ActionStart(
        self,
        action: Action,
        target: Target,
        *,
        setup: bool = True,
        local: bool = True,
        acknowledged: bool = False,
        retarget: bool = False,
    ) -> None:
        if not setup:
            return
        self.current = Data(action, Target() if retarget else target)
        if not local and acknowledged:
            return
        action.Start(self.current)
        if action.IsInstant():
            self.OnActionEnd()

    def OnActionEnd(self) -> None:
        self.current = None

    def ActionPossibilityCheck(self, command_id: int) -> bool:
        return True

    def GetRunningAction(self) -> object:
        return None if self.current is None else self.current.m_Action


class Player:
    def __init__(self, item: object) -> None:
        self.item = item
        # 204e: the tail reads IsPlacingLocal once the start ran.
        self.placing = False

    def GetCurrentCommandID(self) -> int:
        return 0

    def GetItemInHands(self) -> object:
        return self.item

    def IsPlacingLocal(self) -> bool:
        return self.placing


class Result:
    def __init__(self) -> None:
        self.started = False
        self.ok = True
        self.error = None
        self.placing = False


def dispatch(source: str, watch: Watch, version: str, extra: dict | None = None):
    """DispatchActionUse from its action_in_progress check to its end, without
    the action_hold branch, as Python, as `version` builds it. A refused Can
    calls ApplyDeployRefusal, which does nothing here unless `extra` gives it
    (tests/test_204e_deploy_hologram.py runs the addon's)."""
    body = method_body(source, DISPATCH)
    checks = list(RUNNING_CHECK.finditer(body))
    branches = list(HOLD_BRANCH.finditer(body))
    if len(checks) != 1 or len(branches) != 1 or checks[0].start() > branches[0].start():
        raise AssertionError(
            f"{len(checks)} action_in_progress checks and {len(branches)} action_hold "
            "branches in DispatchActionUse, or the branch first"
        )
    depth = 0
    for match in re.finditer(r'"(?:\\.|[^"\\])*"|[{}]', body[branches[0].end() :]):
        if match.group() == "{":
            depth += 1
        elif match.group() == "}":
            depth -= 1
            if depth == 0:
                rest = body[branches[0].end() + match.end() :]
                break
    else:
        raise AssertionError("the action_hold branch does not close")
    region = body[checks[0].start() : branches[0].start()] + rest
    region = NOT_1_29.sub("" if version == "1.29" else r"\1", region)
    if re.search(r"^[ \t]*#", region, re.M):
        raise AssertionError("a directive this test does not build")
    namespace = {
        "MCPActionUseWatch": watch,
        "MCPHoldControl": SimpleNamespace(
            ArmStart=lambda manager, action: None,
            DisarmStart=lambda: None,
        ),
        "NULL": None,
        "ScriptInputUserData": SimpleNamespace(CanStoreInputUserData=lambda: True),
        "ApplyDeployRefusal": lambda action, player, result: None,
    }
    namespace.update(extra or {})
    return translate(f"{TAIL}\n{{{region}}}\n", TAIL, namespace, class_types=("ItemBase",))


def answer(tail, manager: Manager, action: Action, target: Target, item: object = None) -> str:
    result = Result()
    performed, asked = manager.performed, len(action.asked)
    if tail(action, target, manager, Player(item), result) is not True:
        raise AssertionError("the tail does not return true")
    if len(action.asked) != asked + 1 or action.asked[-1] is not item:
        raise AssertionError("the action's Can did not run once with the item in hands")
    if manager.performed != performed + 1:
        raise AssertionError(f"vanilla's PerformActionStart ran {manager.performed - performed} times")
    if manager.item is not item:
        raise AssertionError(
            "vanilla's PerformActionStart had another item than the one the action's Can was asked with"
        )
    if result.started and result.ok:
        return "started"
    if not result.started and not result.ok and result.error is not None:
        return result.error.text
    raise AssertionError(f"started {result.started!r}, ok {result.ok!r}, error {result.error!r}")


def verify_flows(bridge: str, hold: str) -> None:
    watch = Watch(hold)
    ran = []
    action = Action(watch, hold, mods=(ADDON, lambda inner: Link(ran.append)))
    data = Data(action, Target())
    action.Start(data)
    if ran != [data]:
        raise AssertionError(f"the addon's Start ran super.Start {len(ran)} times or with other data")
    wrong = []
    for version in VERSIONS:
        tail = dispatch(bridge, watch, version)
        manager = Manager(hold)
        other = Action(watch, hold)
        continuous = Action(watch, hold, instant=False)

        def refused_then(after):
            def perform(action: Action, target: Target) -> None:
                manager.ActionStart(action, target, setup=False)
                after(action, target)

            return perform

        def pending_then_ended(action: Action, target: Target) -> None:
            manager.ActionStart(action, target, local=False, acknowledged=True)
            manager.OnActionEnd()

        flows = {
            "a local instant action": ({}, manager.ActionStart, "started"),
            "a non-local instant action without acknowledgment": (
                {}, lambda a, t: manager.ActionStart(a, t, local=False), "started"
            ),
            "a continuous action": ({"instant": False}, manager.ActionStart, "started"),
            "an action waiting for the server": (
                {}, lambda a, t: manager.ActionStart(a, t, local=False, acknowledged=True), "started"
            ),
            "a start SetupAction refused": (
                {}, lambda a, t: manager.ActionStart(a, t, setup=False), "setup_failed"
            ),
            "another mod's cleanup after a refused start": (
                {}, refused_then(lambda a, t: manager.OnActionEnd()), "setup_failed"
            ),
            "another mod starting this action for another target": (
                {}, refused_then(lambda a, t: manager.ActionStart(a, Target())), "setup_failed"
            ),
            "another mod starting another action for this target": (
                {}, refused_then(lambda a, t: manager.ActionStart(other, t)), "setup_failed"
            ),
            "a pending action another mod ends without its Start": (
                {}, pending_then_ended, "setup_failed"
            ),
            # Codex review of #257, R2: m_Target is read on entry.
            "a Start of a mod loaded later that retargets after super.Start": (
                {"mods": (retarget(before=False), ADDON)}, manager.ActionStart, "started"
            ),
            "a Start of a mod loaded earlier that retargets after super.Start": (
                {"mods": (ADDON, retarget(before=False))}, manager.ActionStart, "started"
            ),
            "a Start of a mod loaded earlier that retargets before super.Start": (
                {"mods": (ADDON, retarget(before=True))}, manager.ActionStart, "started"
            ),
            # Not seen, as the CHANGELOG says.
            "an action that puts another target in m_Target before Start": (
                {}, lambda a, t: manager.ActionStart(a, t, retarget=True), "setup_failed"
            ),
            "a Start of a mod loaded later that retargets before super.Start": (
                {"mods": (retarget(before=True), ADDON)}, manager.ActionStart, "setup_failed"
            ),
            "an instant action whose Start does not call super.Start": (
                {"calls_super": False}, manager.ActionStart, "setup_failed"
            ),
            # As before 204e, whoever started it (Codex review of #257, R1).
            "another mod leaving this action pending for another target": (
                {},
                refused_then(lambda a, t: manager.ActionStart(a, Target(), local=False, acknowledged=True)),
                "started",
            ),
            "another mod leaving another action running": (
                {}, refused_then(lambda a, t: manager.ActionStart(continuous, t)), "started"
            ),
        }
        for name, (kind, perform, expected) in flows.items():
            for item in (None, KIT):
                # The bridge refuses a call while an action is running.
                manager.current = None
                manager.perform = perform
                got = answer(tail, manager, Action(watch, hold, **kind), Target(), item)
                if got != expected:
                    hands = "empty hands" if item is None else "an item in hands"
                    wrong.append(f"{version}, {name}, {hands}: {got}, expected {expected}")
    if wrong:
        raise AssertionError("; ".join(wrong))


def verify_condition(bridge: str, hold: str) -> None:
    """An action that needs an item starts with the item in hands and answers
    condition_failed with empty hands, without a start (Codex review of #257,
    L2); when its Can takes the item out of the hands or puts another one
    there, the start gets the item Can was asked with (Q3, U1), for an
    instant and a continuous action alike (Codex reviews of #259, V1 and
    W1)."""
    for version in VERSIONS:
        watch = Watch(hold)
        tail = dispatch(bridge, watch, version)
        manager = Manager(hold)
        toggle = Action(watch, hold, needs_item=True)
        if answer(tail, manager, toggle, Target(), KIT) != "started":
            raise AssertionError(f"{version}: an action that needs an item did not start with one")
        result = Result()
        if tail(toggle, Target(), manager, Player(None), result) is not True:
            raise AssertionError("the tail does not return true")
        error = None if result.error is None else result.error.text
        if (result.started, result.ok, error) != (False, False, "condition_failed"):
            raise AssertionError(
                f"{version}, empty hands: started {result.started!r}, ok {result.ok!r}, error {error!r}"
            )
        if manager.performed != 1 or toggle.asked != [KIT, None]:
            raise AssertionError(f"{version}, empty hands: a start, or Can had another item")
        for instant in (True, False):
            # A continuous action stays running, so each start here has its
            # own manager.
            emptying = Action(watch, hold, needs_item=True, empties_hands=True, instant=instant)
            if answer(tail, Manager(hold), emptying, Target(), KIT) != "started":
                kind = "an instant" if instant else "a continuous"
                raise AssertionError(
                    f"{version}: {kind} action whose Can empties the hands did not start"
                )
        for instant in (True, False):
            swapping = Action(watch, hold, needs_item=True, swaps_hands_for=RAG, instant=instant)
            if answer(tail, manager, swapping, Target(), KIT) != "started":
                kind = "an instant" if instant else "a continuous"
                raise AssertionError(
                    f"{version}: {kind} action whose Can swaps the item in hands did not start"
                )


def verify_is_watched(source: str) -> None:
    watch = Watch(source)
    action, other, target = object(), object(), Target()
    cases = (
        ("nothing watched", None, None, Data(action, target), False),
        ("the watched action and target", action, target, Data(action, target), True),
        ("another action", action, target, Data(other, target), False),
        ("another target", action, target, Data(action, Target()), False),
    )
    for name, watched, watched_target, data, expected in cases:
        watch.statics["s_Watched"] = watched
        watch.statics["s_WatchedTarget"] = watched_target
        got = watch.is_watched(data.m_Action, data)
        if got is not expected:
            raise AssertionError(f"{name}: {got!r}, expected {expected!r}")


class InstantActionStartTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bridge = BRIDGE_PATH.read_text(encoding="utf-8")
        self.hold = HOLD_PATH.read_text(encoding="utf-8")
        self.sources = {
            path: path.read_text(encoding="utf-8")
            for path in sorted(addon_root().glob("scripts/**/*.c"))
        }

    def test_the_watch_does_what_204e_needs(self) -> None:
        verify_watch(self.hold)

    def test_a_start_counts_only_for_the_watched_action_and_target(self) -> None:
        verify_is_watched(self.hold)

    @slow_test
    def test_the_names_occur_only_where_they_are_read(self) -> None:
        self.assertIn(HOLD_PATH, self.sources)
        self.assertIn(BRIDGE_PATH, self.sources)
        verify_names(self.sources)

    def test_only_a_start_of_this_command_answers_started(self) -> None:
        verify_flows(self.bridge, self.hold)

    def test_a_second_toggle_answers_started_again(self) -> None:
        for version in VERSIONS:
            for item in (None, KIT):
                watch = Watch(self.hold)
                tail = dispatch(self.bridge, watch, version)
                manager = Manager(self.hold)
                toggle = Action(watch, self.hold)
                for attempt in (1, 2):
                    with self.subTest(version=version, item=item, attempt=attempt):
                        self.assertEqual(answer(tail, manager, toggle, Target(), item), "started")
                        self.assertIsNone(watch.statics["s_WatchedTarget"])

    def test_an_action_that_needs_an_item_reads_the_one_in_hands(self) -> None:
        verify_condition(self.bridge, self.hold)

    def test_a_start_after_the_call_counts_for_no_command(self) -> None:
        for version in VERSIONS:
            with self.subTest(version=version):
                watch = Watch(self.hold)
                tail = dispatch(self.bridge, watch, version)
                manager = Manager(self.hold)
                action, first = Action(watch, self.hold), Target()
                manager.perform = lambda a, t: manager.ActionStart(
                    a, t, local=False, acknowledged=True
                )
                self.assertEqual(answer(tail, manager, action, first), "started")
                # The server accepts later, in Update: Start with the first target.
                action.Start(manager.current)
                manager.OnActionEnd()
                manager.perform = lambda a, t: manager.ActionStart(a, t, setup=False)
                self.assertEqual(answer(tail, manager, action, Target()), "setup_failed")

    @slow_test
    def test_mutants_are_red(self) -> None:
        begin = "MCPActionUseWatch.Begin(action, actionTarget);"
        start = "amc.PerformActionStart(action, actionTarget, heldItem, NULL);"
        end = "int starts = MCPActionUseWatch.End();"
        ran = "if (starts > 0) { result.started = true; result.ok = true;"
        reject = 'if (action.IsInstant()) { result.ok = false; result.error = "setup_failed"; return true; }'
        hold_branch = '#endif if (command.cmd == "action_hold")'
        noted = "MCPActionUseWatch.NoteStart(this, action_data);"
        vanilla = "super.Start(action_data);"
        hold_start = "super.PerformActionStart(action, target, item, extra_data);"
        held = "ItemBase heldItem = player.GetItemInHands();"
        condition = "if (!action.Can(player, actionTarget, heldItem))"
        refused = (
            f'{condition} {{ result.ok = false; result.error = "condition_failed"; '
            "ApplyDeployRefusal(action, player, result); return true; }"
        )
        mutants = {
            "begin_after_the_start": (
                verify_flows, BRIDGE_PATH, f"{begin} {start}", f"{start} {begin}"
            ),
            "end_before_the_start": (
                verify_flows, BRIDGE_PATH, f"{start} {end}", f"{end} {start}"
            ),
            "watch_no_target": (
                verify_flows, BRIDGE_PATH, begin, "MCPActionUseWatch.Begin(action, null);"
            ),
            "no_start_reads_as_ran": (verify_flows, BRIDGE_PATH, "starts > 0", "starts >= 0"),
            "ran_answers_not_started": (
                verify_flows, BRIDGE_PATH, ran, ran.replace("started = true", "started = false")
            ),
            "ran_answers_not_ok": (
                verify_flows, BRIDGE_PATH, ran, ran.replace("ok = true", "ok = false")
            ),
            # Codex reviews of #257, A2: a rejection of instant actions before
            # the start, also before the action_hold branch.
            "instants_rejected_before_the_start": (
                verify_flows, BRIDGE_PATH, begin, f"{reject} {begin}"
            ),
            "instants_rejected_before_the_action_hold_branch": (
                verify_flows, BRIDGE_PATH, hold_branch, hold_branch.replace("#endif ", f"#endif\n{reject}\n")
            ),
            # Codex review of #257, K1: an item in hands rejected, or not
            # passed to the start.
            "an_item_in_hands_rejected_before_the_start": (
                verify_flows, BRIDGE_PATH, begin,
                f'if (heldItem != null) {{ result.ok = false; result.error = "setup_failed"; '
                f"return true; }} {begin}",
            ),
            "the_start_without_the_item": (
                verify_flows, BRIDGE_PATH, f"{begin} {start}",
                f"{begin} amc.PerformActionStart(action, actionTarget, null, NULL);",
            ),
            # Codex review of #257, L2: Can asked with empty hands, the item
            # read for the start only, or Can not asked.
            "the_item_read_after_the_condition": (
                verify_flows, BRIDGE_PATH, f"{held} {refused}",
                f"ItemBase heldItem = null; {refused} heldItem = player.GetItemInHands();",
            ),
            "the_condition_not_asked": (verify_condition, BRIDGE_PATH, condition, "if (false)"),
            # Codex review of #257, Q3: the hands read again after Can.
            "the_item_read_again_after_the_condition": (
                verify_condition, BRIDGE_PATH, refused, f"{refused} heldItem = player.GetItemInHands();"
            ),
            # Codex review of #257, U1: the hands read again after Can, and
            # what they hold given to the start unless they are empty.
            "the_item_read_again_when_held": (
                verify_condition, BRIDGE_PATH, refused,
                f"{refused} ItemBase inHands = player.GetItemInHands(); "
                "if (inHands != null) { heldItem = inHands; }",
            ),
            # Codex reviews of #259, V1 and W2: the same, for a continuous or
            # an instant action only.
            "the_item_read_again_when_held_by_a_continuous_action": (
                verify_condition, BRIDGE_PATH, refused,
                f"{refused} if (!action.IsInstant()) {{ ItemBase inHands = player.GetItemInHands(); "
                "if (inHands != null) { heldItem = inHands; } }",
            ),
            "the_item_read_again_when_held_by_an_instant_action": (
                verify_condition, BRIDGE_PATH, refused,
                f"{refused} if (action.IsInstant()) {{ ItemBase inHands = player.GetItemInHands(); "
                "if (inHands != null) { heldItem = inHands; } }",
            ),
            # Codex review of #259, W1: no item for the start when Can empties
            # the hands, for a continuous or an instant action only.
            "the_item_dropped_when_a_continuous_action_empties_the_hands": (
                verify_condition, BRIDGE_PATH, refused,
                f"{refused} if (!action.IsInstant()) {{ if (player.GetItemInHands() == null) "
                "{ heldItem = null; } }",
            ),
            "the_item_dropped_when_an_instant_action_empties_the_hands": (
                verify_condition, BRIDGE_PATH, refused,
                f"{refused} if (action.IsInstant()) {{ if (player.GetItemInHands() == null) "
                "{ heldItem = null; } }",
            ),
            "start_not_counted": (verify_watch, HOLD_PATH, "s_Starts++;", ""),
            "every_start_counted": (
                verify_watch, HOLD_PATH, "if (IsWatched(action, action_data))", "if (true)"
            ),
            "begin_keeps_the_count": (
                verify_watch, HOLD_PATH,
                "s_WatchedTarget = target; s_Starts = 0;", "s_WatchedTarget = target;",
            ),
            "end_returns_zero": (verify_watch, HOLD_PATH, "return starts;", "return 0;"),
            "any_action_counts": (verify_is_watched, HOLD_PATH, "action == s_Watched &&", ""),
            "any_target_counts": (
                verify_is_watched, HOLD_PATH, "&& action_data.m_Target == s_WatchedTarget", ""
            ),
            "only_another_target_counts": (
                verify_is_watched, HOLD_PATH,
                "action_data.m_Target == s_WatchedTarget", "action_data.m_Target != s_WatchedTarget",
            ),
            # Codex review of #257, R2: m_Target read after super.Start.
            "count_after_super": (
                verify_flows, HOLD_PATH, f"{noted} {vanilla}", f"{vanilla} {noted}"
            ),
            "start_not_noted": (verify_flows, HOLD_PATH, noted, ""),
            "start_skips_super": (verify_flows, HOLD_PATH, vanilla, ""),
            "start_runs_super_twice": (verify_flows, HOLD_PATH, vanilla, f"{vanilla} {vanilla}"),
            # Codex review of #257, R3: the start call or another Start of the
            # toggle's chain stops it.
            "the_start_call_skips_instants": (
                verify_flows, HOLD_PATH, hold_start, f"if (action.IsInstant()) {{ return; }} {hold_start}"
            ),
            "the_start_call_runs_twice": (
                verify_flows, HOLD_PATH, hold_start, f"{hold_start} {hold_start}"
            ),
            "a_start_of_the_toggle_without_super": (
                verify_names, HOLD_PATH, "modded class ActionBase",
                f"modded class ActionTogglePlaceObject {{ {START} {{ }} }}; modded class ActionBase",
            ),
            "an_action_start_of_the_addon": (
                verify_names, HOLD_PATH, "bool MCP_HoldBusy()",
                "override protected void ActionStart(ActionBase action, ActionTarget target, "
                "ItemBase item, Param extra_data = NULL) { } bool MCP_HoldBusy()",
            ),
            "a_setup_action_of_the_addon": (
                verify_names, HOLD_PATH, "modded class ActionBase {",
                "modded class ActionBase { override bool SetupAction(PlayerBase player, "
                "ActionTarget target, ItemBase item, out ActionData action_data, "
                "Param extra_data = NULL) { return false; }",
            ),
            # Codex review of #257, Q2: a Can or CanBeStarted of the addon.
            "a_can_of_the_addon": (
                verify_names, HOLD_PATH, "modded class ActionBase {",
                "modded class ActionBase { override bool Can(PlayerBase player, ActionTarget target, "
                "ItemBase item) { return super.Can(player, target, null); }",
            ),
            "a_can_be_started_of_the_addon": (
                verify_names, HOLD_PATH, "modded class ActionBase {",
                "modded class ActionBase { override bool CanBeStarted() { return false; }",
            ),
            "a_second_start_call_of_the_addon": (
                verify_names, HOLD_PATH, "bool MCP_HoldBusy()",
                f"{WRAPPER.replace('override ', '')} {{ }} bool MCP_HoldBusy()",
            ),
            "watch_cleared_in_the_hold_start": (
                verify_names, HOLD_PATH, hold_start, f"{hold_start} MCPActionUseWatch.End();"
            ),
        }
        for name, (verify, path, old, new) in mutants.items():
            with self.subTest(mutant=name):
                mutated = _mutant(self.sources[path], old, new)
                with self.assertRaises(AssertionError):
                    if verify is verify_names:
                        verify_names({**self.sources, path: mutated})
                    elif verify in (verify_flows, verify_condition) and path == BRIDGE_PATH:
                        verify(mutated, self.hold)
                    elif verify in (verify_flows, verify_condition):
                        verify(self.bridge, mutated)
                    else:
                        verify(mutated)

    @slow_test
    def test_a_layout_change_stays_green(self) -> None:
        def spread(text: str) -> str:
            # A line break after each statement; comments and strings stay.
            return re.sub(
                r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|;',
                lambda match: " ;\n\t " if match.group() == ";" else match.group(),
                text,
            )

        bridge = self.bridge.replace(
            "MCPActionUseWatch.Begin(action, actionTarget);",
            "MCPActionUseWatch.Begin(action, actionTarget); // before the start",
        ).replace("if (starts > 0)", "if (starts > 0) // it ran")
        hold = self.hold.replace("static int End()", "static int End ()").replace(
            "super.Start(action_data);", "super.Start(action_data); // then vanilla"
        )
        self.assertNotEqual(bridge, self.bridge)
        self.assertNotEqual(hold, self.hold)
        verify_watch(spread(hold))
        verify_is_watched(spread(hold))
        verify_flows(spread(bridge), spread(hold))
        verify_condition(spread(bridge), spread(hold))
        verify_names({**self.sources, BRIDGE_PATH: spread(bridge), HOLD_PATH: spread(hold)})


class DeployAction(Action, Deploy):
    """A continuous ActionDeployObject whose Can wants the local player placing
    with a hologram that does not collide, as vanilla's client condition."""

    def __init__(self, watch: Watch, hold: str) -> None:
        super().__init__(watch, hold, instant=False)

    def Can(self, player: object, target: Target, item: object) -> bool:
        self.asked.append(item)
        hologram = player.GetHologramLocal() if player.IsPlacingLocal() else None
        return hologram is not None and not hologram.IsColliding()


class PlacingPlayer(Player):
    def __init__(self, item: object, hologram: Hologram | None = None) -> None:
        super().__init__(item)
        self.hologram = hologram
        self.placing = hologram is not None

    def GetHologramLocal(self) -> Hologram | None:
        return self.hologram


def toggling(player: PlacingPlayer):
    """ActionTogglePlaceObject's Start: super.Start, then the toggle."""

    def wrap(inner: Link) -> Link:
        def start(data: object) -> None:
            inner.Start(data)
            player.placing = not player.placing

        return Link(start)

    return wrap


def run(tail, manager: Manager, action: Action, player: Player) -> Result:
    result = Result()
    if tail(action, Target(), manager, player, result) is not True:
        raise AssertionError("the tail does not return true")
    return result


def tails(bridge: str, hold: str):
    """The tail of DispatchActionUse with the addon's ApplyDeployRefusal, per version."""
    for version in VERSIONS:
        watch = Watch(hold)
        namespace = model(bridge)
        yield version, watch, dispatch(
            bridge, watch, version, {"ApplyDeployRefusal": namespace["ApplyDeployRefusal"]}
        )


class DeployRefusalDispatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bridge = BRIDGE_PATH.read_text(encoding="utf-8")
        self.hold = HOLD_PATH.read_text(encoding="utf-8")

    def test_a_refused_deploy_names_its_hologram_and_starts_nothing(self) -> None:
        for version, watch, tail in tails(self.bridge, self.hold):
            cases = {
                "not placing": (None, "no_hologram"),
                "colliding": (Hologram(refusing=("is_floating",), radius=2.4), "hologram_colliding"),
            }
            for name, (hologram, error) in cases.items():
                with self.subTest(version=version, case=name):
                    manager = Manager(self.hold)
                    result = run(tail, manager, DeployAction(watch, self.hold), PlacingPlayer(KIT, hologram))
                    self.assertEqual((result.started, result.ok, result.error.text), (False, False, error))
                    self.assertEqual(manager.performed, 0)
            colliding = run(
                tail,
                Manager(self.hold),
                DeployAction(watch, self.hold),
                PlacingPlayer(KIT, Hologram(refusing=("is_floating",), radius=2.4)),
            )
            self.assertEqual(checks_of(colliding), ["is_floating"])
            self.assertEqual((colliding.hologram.min_m, colliding.hologram.max_m), (2.4, 4.8))

    def test_a_deploy_whose_hologram_fits_starts(self) -> None:
        for version, watch, tail in tails(self.bridge, self.hold):
            with self.subTest(version=version):
                manager = Manager(self.hold)
                player = PlacingPlayer(KIT, Hologram(colliding=False))
                result = run(tail, manager, DeployAction(watch, self.hold), player)
                self.assertEqual((result.started, result.ok), (True, True))
                self.assertTrue(result.placing)
                self.assertEqual(manager.performed, 1)

    def test_another_refused_action_stays_condition_failed(self) -> None:
        for version, watch, tail in tails(self.bridge, self.hold):
            with self.subTest(version=version):
                manager = Manager(self.hold)
                needs_item = Action(watch, self.hold, needs_item=True)
                result = run(tail, manager, needs_item, PlacingPlayer(None, Hologram()))
                self.assertEqual(result.error.text, "condition_failed")
                self.assertFalse(hasattr(result, "hologram"))

    def test_the_toggle_says_which_way_it_went(self) -> None:
        for version, watch, tail in tails(self.bridge, self.hold):
            with self.subTest(version=version):
                manager = Manager(self.hold)
                player = PlacingPlayer(KIT)
                toggle = Action(watch, self.hold, mods=(toggling(player), ADDON))
                first = run(tail, manager, toggle, player)
                self.assertEqual((first.started, first.ok, first.placing), (True, True, True))
                second = run(tail, manager, toggle, player)
                self.assertEqual((second.started, second.ok, second.placing), (True, True, False))

    def test_placing_is_read_after_the_start_on_every_answer(self) -> None:
        for version, watch, tail in tails(self.bridge, self.hold):
            with self.subTest(version=version):
                manager = Manager(self.hold)
                player = PlacingPlayer(KIT, Hologram())
                manager.perform = lambda a, t: manager.ActionStart(a, t, setup=False)
                refused = run(tail, manager, Action(watch, self.hold), player)
                self.assertEqual(refused.error.text, "setup_failed")
                self.assertTrue(refused.placing)


if __name__ == "__main__":
    unittest.main()
