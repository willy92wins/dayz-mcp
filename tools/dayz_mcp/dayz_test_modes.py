"""Single, dependency-free authority for DayZ test mode policy.

Consumers deliberately read :data:`MODE_RECORDS` through the accessors in this
module for every call.  The binding is replaceable in tests, while the records
and their steps are immutable values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable


class ModeAuthorityError(ValueError):
    """Raised when a mode authority view is unknown or internally invalid."""


# ---------------------------------------------------------------------------
# 37da: the names of the connected players.
#
# A run starts one server and N clients. The first client is the role/peer
# "client" (what every launch had before this ficha, byte for byte); the K-th
# client (K >= 2) is "clientK", digits, no leading zero. The daemon, the mod,
# the launcher and the tools all read the rule from here or from the copy of it
# in loopback (same regex), so a name one side accepts is never refused by the
# other.
#
# The only bound on K is the width of the digits in the name: 9. It is not a
# policy cap; it is what keeps `clientK` a name both sides can parse (Python's
# int() refuses longer decimal strings) and it holds a billion windows.
# ---------------------------------------------------------------------------
CLIENT_ROLE_PREFIX = "client"
CLIENT_ROLE_DIGITS_MAX = 9
MAX_CLIENTS = 10 ** CLIENT_ROLE_DIGITS_MAX - 1
# "client" plus a K >= 2 written without a leading zero.
_CLIENT_ROLE_SUFFIX = re.compile(r"[1-9][0-9]{0,%d}\Z" % (CLIENT_ROLE_DIGITS_MAX - 1))


def client_role_name(index: int) -> str:
    """Role/peer name of the K-th connected player (1 is the historical one)."""

    if index == 1:
        return CLIENT_ROLE_PREFIX
    return f"{CLIENT_ROLE_PREFIX}{index}"


def is_client_role(role: object) -> bool:
    """True for "client" and for every well-formed "clientK" (K >= 2)."""

    return client_role_index(role) is not None


def client_role_index(role: object) -> int | None:
    """1 for "client", K for "clientK", None for anything else."""

    if not isinstance(role, str) or not role.startswith(CLIENT_ROLE_PREFIX):
        return None
    if role == CLIENT_ROLE_PREFIX:
        return 1
    suffix = role[len(CLIENT_ROLE_PREFIX) :]
    if _CLIENT_ROLE_SUFFIX.match(suffix) is None:
        return None
    # "client1" is the first player written the long way, not a name of its own.
    index = int(suffix)
    return None if index < 2 else index


def is_player_role(role: object) -> bool:
    """Every role a person plays in: the clients and the offline client."""

    return role == "offline" or is_client_role(role)


def client_roles(clients: int) -> tuple[str, ...]:
    """The client roles of a run with `clients` connected players, in order."""

    return tuple(client_role_name(index) for index in range(1, clients + 1))



@dataclass(frozen=True, slots=True)
class ModeStep:
    """One ordered operation in a mode's normal execution sequence."""

    kind: str
    role: str | None = None
    root: str | None = None
    run_id_source: str | None = None
    required: bool | None = None

    def __post_init__(self) -> None:
        if self.kind not in {"adopt_supplied", "start", "readiness"}:
            raise ModeAuthorityError("unknown mode step")
        if self.kind == "adopt_supplied":
            if self.role is not None or self.root is not None or self.run_id_source is not None:
                raise ModeAuthorityError("adopt_supplied has unexpected fields")
            if type(self.required) is not bool:
                raise ModeAuthorityError("adopt_supplied requires a boolean")
        elif self.kind == "start":
            if self.role is None or self.root is None or self.run_id_source is None:
                raise ModeAuthorityError("start requires role, root and run_id_source")
            if self.required is not None:
                raise ModeAuthorityError("start has unexpected required field")
        else:
            if self.role is not None or self.root is not None:
                raise ModeAuthorityError("readiness has unexpected fields")
            if self.run_id_source != "current" or self.required is not None:
                raise ModeAuthorityError("readiness must use current run")


@dataclass(frozen=True, slots=True)
class ModeRecord:
    """Immutable policy record consumed by request, tool and worker layers."""

    name: str
    public: bool
    request_visible: bool
    steps: tuple[ModeStep, ...]
    artifact_roots: tuple[str, ...]
    starts_client: bool
    default_when_omitted: bool

    @property
    def mode(self) -> str:
        return self.name

    @property
    def request(self) -> bool:
        return self.request_visible

    @property
    def publicly_visible(self) -> bool:
        return self.public

    @property
    def arranca_cliente(self) -> bool:
        return self.starts_client

    @property
    def roots(self) -> tuple[str, ...]:
        return self.artifact_roots

    @property
    def sequence(self) -> tuple[ModeStep, ...]:
        return self.steps


def adopt_supplied(*, required: bool) -> ModeStep:
    return ModeStep(kind="adopt_supplied", required=required)


def start(role: str, root: str, run_id_source: str) -> ModeStep:
    return ModeStep(
        kind="start",
        role=role,
        root=root,
        run_id_source=run_id_source,
    )


def readiness(run_id_source: str = "current") -> ModeStep:
    return ModeStep(kind="readiness", run_id_source=run_id_source)


MODE_RECORDS: tuple[ModeRecord, ...] = (
    ModeRecord(
        name="all",
        public=True,
        request_visible=True,
        steps=(
            start("server", "_server", "new"),
            readiness("current"),
            start("client", "_client", "current"),
        ),
        artifact_roots=("_server", "_client"),
        starts_client=True,
        default_when_omitted=True,
    ),
    # 37da: a second connected player. Same server+client pair as "all", plus a
    # second DayZDiag client in its own root (_client2). Since ficha 37da fase 3
    # the pair is the clients=2 case of `multi`; the name stays because it is
    # the two-player spelling the tools and the PR already publish, and it
    # resolves to the same generated steps (mode_start_steps), never to a
    # second code path.
    ModeRecord(
        name="duo",
        public=True,
        request_visible=True,
        steps=(
            start("server", "_server", "new"),
            readiness("current"),
            start("client", "_client", "current"),
            start("client2", "_client2", "current"),
        ),
        artifact_roots=("_server", "_client", "_client2"),
        starts_client=True,
        default_when_omitted=False,
    ),
    # 37da fase 3: N connected players, N from the request's `clients`
    # (2..MAX_CLIENTS). The record names only the shape that does not depend on
    # N; the client steps and the client roots are generated per request by
    # mode_start_steps / mode_artifact_roots, so there is no fixed list of
    # players anywhere. mode="duo" is this mode at clients=2.
    ModeRecord(
        name="multi",
        public=True,
        request_visible=True,
        steps=(
            start("server", "_server", "new"),
            readiness("current"),
        ),
        artifact_roots=("_server",),
        starts_client=True,
        default_when_omitted=False,
    ),
    ModeRecord(
        name="server",
        public=True,
        request_visible=True,
        steps=(start("server", "_server", "new"),),
        artifact_roots=("_server",),
        starts_client=False,
        default_when_omitted=False,
    ),
    ModeRecord(
        name="client",
        public=True,
        request_visible=True,
        steps=(
            adopt_supplied(required=True),
            start("client", "_client", "supplied"),
        ),
        artifact_roots=("_client",),
        starts_client=True,
        default_when_omitted=False,
    ),
    ModeRecord(
        name="offline",
        public=False,
        request_visible=True,
        steps=(
            adopt_supplied(required=False),
            start("offline", "_client", "supplied_or_new"),
        ),
        artifact_roots=("_client",),
        starts_client=True,
        default_when_omitted=False,
    ),
)


# 37da: the profile root each role keeps under dev_root. dayz_test_worker
# composes the same join for its argv, and this is the one place the clients of
# a run are told apart: clientK gets its own root (`_clientK`), so its RPT, its
# script log and its engine config never touch another client's. The table holds
# the roles whose root does not follow their name; every clientK root does.
ROLE_PROFILE_ROOTS: dict[str, str] = {
    "server": "_server",
    "client": "_client",
    "offline": "_client",
}


def role_profile_root(role: object) -> str | None:
    """The root under dev_root for this role, or None when it has none."""

    if not isinstance(role, str):
        return None
    if is_client_role(role):
        return "_" + role
    return ROLE_PROFILE_ROOTS.get(role)


def role_for_profile_root(root: object) -> str | None:
    """The inverse of role_profile_root for a `_clientK` root (`_client` is
    ambiguous: it is the first client and the offline run; the caller keeps
    the role it already had)."""

    if not isinstance(root, str):
        return None
    if root == ROLE_PROFILE_ROOTS["server"]:
        return "server"
    role = root[1:] if root.startswith("_") else ""
    return role if is_client_role(role) and role != "client" else None


# 37da: the modes that connect more than one client. "duo" is the name the
# two-player case kept; the count comes from the request's `clients`, so the
# modes differ only in the default and in what the request may say.
MULTI_MODE = "multi"
MULTI_MODE_ALIASES = frozenset({"duo"})
MIN_CLIENTS = 2

# Modes that start the server process of the run.
SERVER_MODES = frozenset({"server", "all", MULTI_MODE}) | MULTI_MODE_ALIASES


def starts_multi_clients(mode: object) -> bool:
    """True for the modes whose client count comes from `clients`."""

    return mode == MULTI_MODE or mode in MULTI_MODE_ALIASES


def starts_server(mode: object) -> bool:
    """True for every mode that starts the server process of its run."""

    return isinstance(mode, str) and mode in SERVER_MODES


def is_server_mode(mode: object) -> bool:
    """Alias with the name box_reserve reads it by."""

    return starts_server(mode)


def clients_for_mode(mode: object, clients: object = None) -> int:
    """How many connected players a mode starts.

    One for every single-player mode, `clients` for `multi`, and exactly two for
    the "duo" spelling whatever the request says (the request rejects a
    `clients` field beside it).
    """

    if mode in MULTI_MODE_ALIASES:
        return 2
    if mode == MULTI_MODE:
        if isinstance(clients, bool) or not isinstance(clients, int):
            return MIN_CLIENTS
        return clients
    return 1


def mode_start_steps(
    name: object, clients: object = None, records: Iterable[ModeRecord] | None = None
) -> tuple[ModeStep, ...]:
    """The steps a mode runs, with one client step per connected player.

    Every consumer of a mode's sequence asks here: the record's own `steps` are
    the fixed shape of the modes whose client count is fixed at one.
    """

    record = resolve_mode(str(name), records)
    if not starts_multi_clients(record.name):
        return record.steps
    count = clients_for_mode(record.name, clients)
    # The fixed steps first (server, readiness), then one client start per
    # connected player in index order. A record that already spells client
    # steps (duo) contributes them once, in this same position, which is why
    # mode_start_steps("duo") is byte-identical to its record.
    head = [
        step
        for step in record.steps
        if step.kind != "start" or not is_client_role(step.role)
    ]
    return tuple(head) + tuple(
        start(role, role_profile_root(role) or "_client", "current")
        for role in client_roles(count)
    )


def mode_artifact_roots(
    name: object, clients: object = None, records: Iterable[ModeRecord] | None = None
) -> tuple[str, ...]:
    """The profile roots a mode leaves behind, one per connected player."""

    record = resolve_mode(str(name), records)
    roots = list(record.artifact_roots)
    if not starts_multi_clients(record.name):
        return tuple(roots)
    for role in client_roles(clients_for_mode(record.name, clients)):
        root = role_profile_root(role) or "_client"
        if root not in roots:
            roots.append(root)
    return tuple(roots)


def player_name_for(player_name: str, index: int) -> str:
    """The `-name` the K-th client is launched with.

    The request bounds player_name to 64 characters, and the suffix is appended
    inside that bound, so the names differ in the ordinary case. One case cannot
    be told apart on the wire: a 64-character name that already ends in the
    suffix keeps its own spelling, and the census then shows two players with the
    same name. Nothing picks a player by name (`query_all_players(name=...)`
    answers `ambiguous_player_name`), so the group stays addressable by uid.
    """

    name = player_name if isinstance(player_name, str) else ""
    suffix = "" if index <= 1 else str(index)
    room = 64 - len(suffix)
    return (name if len(name) <= room else name[:room]) + suffix


# 37da: the -name of the second client (mode=duo / clients=2). One place for the
# worker that launches it and for the selector that has to recognise it.
SECOND_PLAYER_SUFFIX = "2"


def second_player_name(player_name: str) -> str:
    """The name the second client is launched with (clients=2)."""

    return player_name_for(player_name, 2)


def _validated_view(records: Iterable[ModeRecord]) -> tuple[ModeRecord, ...]:
    view = tuple(records)
    if not view:
        raise ModeAuthorityError("mode authority view is empty")
    names: set[str] = set()
    for record in view:
        if not isinstance(record, ModeRecord):
            raise ModeAuthorityError("mode authority contains an invalid record")
        if not record.name or record.name in names:
            raise ModeAuthorityError("mode authority contains duplicate or empty mode")
        names.add(record.name)
        if type(record.public) is not bool or type(record.request_visible) is not bool:
            raise ModeAuthorityError("mode visibility is invalid")
        if type(record.starts_client) is not bool or type(record.default_when_omitted) is not bool:
            raise ModeAuthorityError("mode policy flags are invalid")
        if not record.steps or not isinstance(record.steps, tuple):
            raise ModeAuthorityError("mode sequence is invalid")
        if not isinstance(record.artifact_roots, tuple) or not record.artifact_roots:
            raise ModeAuthorityError("mode artifact roots are invalid")
        if any(not isinstance(root, str) or not root for root in record.artifact_roots):
            raise ModeAuthorityError("mode artifact roots are invalid")
    return view


def mode_records() -> tuple[ModeRecord, ...]:
    """Return the current immutable record view."""

    return _validated_view(MODE_RECORDS)


def get_mode_records() -> tuple[ModeRecord, ...]:
    return mode_records()


def resolve_mode(name: str, records: Iterable[ModeRecord] | None = None) -> ModeRecord:
    """Resolve an exact mode name from the supplied/current authority view."""

    view = _validated_view(MODE_RECORDS if records is None else records)
    matches = tuple(record for record in view if record.name == name)
    if len(matches) != 1:
        raise ModeAuthorityError("unknown mode")
    return matches[0]


def lookup_mode(name: str, records: Iterable[ModeRecord] | None = None) -> ModeRecord:
    return resolve_mode(name, records)


def resolve_default_mode(records: Iterable[ModeRecord] | None = None) -> ModeRecord:
    """Resolve the sole request-visible default, failing closed otherwise."""

    view = _validated_view(MODE_RECORDS if records is None else records)
    defaults = tuple(
        record
        for record in view
        if record.default_when_omitted and record.request_visible
    )
    marked = tuple(record for record in view if record.default_when_omitted)
    if len(defaults) != 1 or len(marked) != 1:
        raise ModeAuthorityError("mode authority requires exactly one request-visible default")
    return defaults[0]


def public_mode_names(records: Iterable[ModeRecord] | None = None) -> tuple[str, ...]:
    view = _validated_view(MODE_RECORDS if records is None else records)
    return tuple(record.name for record in view if record.public)


def request_mode_names(records: Iterable[ModeRecord] | None = None) -> tuple[str, ...]:
    view = _validated_view(MODE_RECORDS if records is None else records)
    return tuple(record.name for record in view if record.request_visible)


__all__ = (
    "CLIENT_ROLE_DIGITS_MAX",
    "CLIENT_ROLE_PREFIX",
    "MAX_CLIENTS",
    "MIN_CLIENTS",
    "MODE_RECORDS",
    "MULTI_MODE",
    "MULTI_MODE_ALIASES",
    "ModeAuthorityError",
    "ModeRecord",
    "ModeStep",
    "ROLE_PROFILE_ROOTS",
    "SECOND_PLAYER_SUFFIX",
    "SERVER_MODES",
    "adopt_supplied",
    "client_role_index",
    "client_role_name",
    "client_roles",
    "clients_for_mode",
    "get_mode_records",
    "is_client_role",
    "is_player_role",
    "lookup_mode",
    "mode_artifact_roots",
    "mode_records",
    "mode_start_steps",
    "player_name_for",
    "public_mode_names",
    "readiness",
    "request_mode_names",
    "resolve_default_mode",
    "resolve_mode",
    "role_for_profile_root",
    "role_profile_root",
    "second_player_name",
    "start",
    "starts_multi_clients",
)
