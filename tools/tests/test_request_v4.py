"""The sealed request, version 4: the three opt-ins of dayz_test_run.

storage_policy="keep" (fb-20261202-151343-0816), no_bridge (64b9) and
server_executable="retail" (2acc). A request that uses none of them is sealed as
it was, byte for byte, so nothing that hashes it changes.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import unittest

from dayz_mcp import dayz_test_request
from tests.dayz_test_worker_helpers import POLICY

RUN_ID = "12345678-1234-4234-8234-1234567890ab"
ISOLATED = r"D:\candidates\@ExampleMod_next"
OPT_INS: dict[str, object] = {"storage_policy": "keep", "no_bridge": True, "server_executable": "retail"}
AT_REST: dict[str, object] = {"storage_policy": "rotate", "no_bridge": False, "server_executable": "diag"}

# Requests of the earlier versions, with the digest that main 0d8f0cd1 seals.
SEALED = {
    "v1 server": ({"version": 1, "mode": "server"}, "c4df8f0e5fb94d659460838dd972fbabfc56d4e43b3264e71e175e091548111f"),
    "v1 all with a build": (
        {"version": 1, "mode": "all", "build": True, "extra_mods": ["@DayZ_MCP"], "server_wait_s": 300},
        "a94e0703e93b5d31742edb9272b504453d806f57a7c81d1a0ae17fd69ca8402e",
    ),
    "v1 client": ({"version": 1, "mode": "client", "run_id": RUN_ID}, "7a20ca7dc7fc9c9b582463ff8c9eb5e5f42e3604048b8be7710d0258e900e21a"),
    "v2 another candidate": (
        {"version": 2, "mode": "server", "project_mod_override": True, "extra_mods": ["@ExampleMod_next"]},
        "3b520e2cf04bc909b24566efb64c928745cb245b9eed2e389ee724bde59ed2b7",
    ),
    "v3 server only": (
        {"version": 3, "mode": "server", "server_only_mods": ["@DayZ_MCP"], "server_adminlog": True},
        "0e4a8bfb6b5572cf533f757cc5cbab3ed5f99a63f7148d205336c4f04ec06e63",
    ),
    "v3 folder": ({"version": 3, "mode": "server", "mod_dir": ISOLATED}, "7eb1738cb93222b77bf8e013a2cb2d6ffe5ca377cde2371046fd48fe74d2a299"),
    "v3 remote client": ({"version": 3, "mode": "client", "connect_host": "10.0.0.7"}, "d7797efa0446f4efeab95dbe8f42ea81f3a1157551a559ac5b5afcf0d0068685"),
}


def _raw(**changes: object) -> bytes:
    """A document of a server run. A change to None drops the key."""
    value: dict[str, object] = {
        "version": 4,
        "dev_root": POLICY.dev_root,
        "mod": POLICY.mod,
        "mode": "server",
    }
    value.update(changes)
    return json.dumps({key: item for key, item in value.items() if item is not None}).encode("utf-8")


def _retail() -> dayz_test_request.RequestProjectPolicy:
    """The same project, allowed to start the retail server."""
    return dataclasses.replace(POLICY, allow_retail_server=True)


def _parse(raw: bytes, policy: dayz_test_request.RequestProjectPolicy = POLICY) -> dayz_test_request.ParsedDayzTestRequest:
    return dayz_test_request.parse_dayz_test_request(raw, policies=(policy,))


class _Requests(unittest.TestCase):
    def assert_refused(
        self, reason: str, policy: dayz_test_request.RequestProjectPolicy = POLICY, **changes: object
    ) -> None:
        with self.assertRaises(ValueError) as refused:
            _parse(_raw(**changes), policy)
        self.assertEqual(str(refused.exception), "invalid_dayz_test_request:" + reason)
        self.assertIn(reason, dayz_test_request.REQUEST_REJECTION_REASONS)


class SealedBytesTest(_Requests):
    def test_a_request_without_them_is_sealed_as_it_was(self) -> None:
        for label, (document, digest) in SEALED.items():
            with self.subTest(label):
                before = _parse(_raw(**document))
                self.assertEqual(before.sha256, digest)
                # Named at rest in a version 4 document, they leave no trace.
                asked = _parse(_raw(**{**document, "version": 4, **AT_REST}))
                self.assertEqual((asked.canonical_bytes, asked.sha256), (before.canonical_bytes, digest))
                self.assertEqual(asked.payload["version"], document["version"])
                # Whether the project may use the retail server does not enter it.
                self.assertEqual(_parse(_raw(**document), _retail()).sha256, digest)

    def test_each_one_is_sealed_alone_and_with_the_others(self) -> None:
        digests = set()
        for size in (1, 2, 3):
            for names in itertools.combinations(OPT_INS, size):
                asked = {name: OPT_INS[name] for name in names}
                with self.subTest(sorted(asked)):
                    parsed = _parse(_raw(**asked), _retail())
                    self.assertEqual(parsed.payload["version"], 4)
                    self.assertEqual({key: value for key, value in parsed.payload.items() if key in OPT_INS}, asked)
                    digests.add(parsed.sha256)
                    # The worker parses the sealed bytes again and compares the digest.
                    again = _parse(parsed.canonical_bytes, _retail())
                    self.assertEqual((again.payload, again.sha256), (parsed.payload, parsed.sha256))
        self.assertEqual(len(digests), 7)

    def test_the_fields_of_the_earlier_versions_travel_with_them(self) -> None:
        for label, document in (
            ("another candidate", {"project_mod_override": True, "extra_mods": ["@ExampleMod_next"]}),
            ("folder", {"mod_dir": ISOLATED}),
            ("server only", {"server_only_mods": ["@Server"]}),
            ("a build", {"build": True, "pack_only": True}),
            ("admin log", {"server_adminlog": True}),
            ("instance", {"instance_token": "pruebas", "shared_lock_root": r"C:\locks", "build_lock_wait_s": 30}),
        ):
            for name, value in OPT_INS.items():
                with self.subTest(label, opt_in=name):
                    parsed = _parse(_raw(**document, **{name: value}), _retail())
                    self.assertEqual({key: parsed.payload[key] for key in document}, document)
                    self.assertEqual((parsed.payload["version"], parsed.payload[name]), (4, value))
                    self.assertEqual(_parse(parsed.canonical_bytes, _retail()).sha256, parsed.sha256)

    def test_an_earlier_version_cannot_carry_them(self) -> None:
        for version in (1, 2, 3):
            for values in (OPT_INS, AT_REST):
                for name, value in values.items():
                    with self.subTest(version=version, name=name, value=value):
                        self.assert_refused(
                            "unknown_key", version=version, project_mod_override=False if version == 2 else None, **{name: value}
                        )

    def test_a_later_version_is_not_known(self) -> None:
        # 37da fase 3: 5 is the multi-client revision now, so the unknown one
        # is the next after it; a string that looks like a version still is
        # not one.
        for version in (6, "4"):
            for carried in ({}, OPT_INS):
                with self.subTest(version=version, carried=sorted(carried)):
                    self.assert_refused("version_unsupported", version=version, **carried)


class ValueTest(_Requests):
    def test_the_values(self) -> None:
        for value in ("", "none", "KEEP", "Rotate", 11, True, False, ["keep"], 1.5):
            with self.subTest(storage_policy=value):
                self.assert_refused("storage_policy_invalid", storage_policy=value)
        for value in ("", "be", "client", "RETAIL", "DayZServer_x64.exe", 123, True, ["retail"]):
            with self.subTest(server_executable=value):
                self.assert_refused("server_executable_invalid", server_executable=value)
        for value in ("true", 1, 0, "", ["x"]):
            with self.subTest(no_bridge=value):
                self.assert_refused("flag_not_boolean", no_bridge=value)

    def test_a_null_is_not_the_default(self) -> None:
        for name, reason in (
            ("storage_policy", "storage_policy_invalid"),
            ("server_executable", "server_executable_invalid"),
            ("no_bridge", "flag_not_boolean"),
        ):
            with self.subTest(name), self.assertRaisesRegex(ValueError, ":" + reason + "$"):
                document = json.loads(_raw())
                _parse(json.dumps({**document, name: None}).encode("utf-8"))


class ModeTest(_Requests):
    def test_keep_needs_a_launch_that_creates_its_run(self) -> None:
        for label, document in (
            ("client", {"mode": "client", "run_id": RUN_ID}),
            ("remote client", {"mode": "client", "connect_host": "10.0.0.7"}),
            ("stop", {"mode": "offline", "kill": True, "run_id": RUN_ID}),
            ("offline in a run", {"mode": "offline", "run_id": RUN_ID}),
        ):
            with self.subTest(label):
                self.assert_refused("storage_policy_requires_new_run", storage_policy="keep", **document)
        for mode in ("server", "all", "offline"):
            with self.subTest(mode=mode):
                self.assertEqual(_parse(_raw(mode=mode, storage_policy="keep")).payload["storage_policy"], "keep")

    def test_the_other_two_are_for_a_server_alone(self) -> None:
        for name, reason in (
            ("no_bridge", "no_bridge_requires_server"),
            ("server_executable", "retail_server_requires_server_mode"),
        ):
            for document in (
                {"mode": "all"},
                {"mode": "offline"},
                {"mode": "client", "run_id": RUN_ID},
                {"mode": "client", "connect_host": "10.0.0.7"},
                {"mode": "offline", "kill": True, "run_id": RUN_ID},
            ):
                with self.subTest(name, document=document):
                    self.assert_refused(reason, _retail(), **{name: OPT_INS[name]}, **document)

    def test_the_retail_server_needs_the_permission_of_the_project(self) -> None:
        self.assert_refused("retail_server_not_allowed", server_executable="retail")
        # The permission is of that one thing.
        for name in ("storage_policy", "no_bridge"):
            self.assertEqual(_parse(_raw(**{name: OPT_INS[name]})).payload["version"], 4)

    def test_the_navmesh_server_is_only_of_the_diag(self) -> None:
        self.assert_refused(
            "navmesh_data_server_requires_diag", _retail(), server_executable="retail", navmesh_data_server=True
        )
        self.assertIs(_parse(_raw(no_bridge=True, navmesh_data_server=True)).payload["navmesh_data_server"], True)


class BridgeConflictTest(_Requests):
    """no_bridge and a mod that is the bridge cannot both be true."""

    NAMES = (
        "@DayZ_MCP",
        "DayZ_MCP",
        "@dayz_mcp",
        r"P:\Mods\@DayZ_MCP",
        r"p:\mods\@DAYZ_MCP",
        "@CF;@DayZ_MCP",
        "@DayZ_MCP;@CF",
        "@CF; @DayZ_MCP",
        "@DayZ_MCP ",  # Windows opens the folder without the space
        r"P:\Mods\@CF;@DayZ_MCP",
    )

    def cases(self) -> list[dict[str, object]]:
        lists = ("base_mods", "extra_mods", "server_mods", "server_only_mods")
        return [
            {field: ["@Another", name]}
            for field in lists
            for name in self.NAMES
            if field != "server_only_mods" or ";" not in name  # mod_list_invalid there, in every version
        ] + [{"mod_dir": r"D:\candidates\@DayZ_MCP"}]

    def test_the_bridge_in_any_list_or_folder(self) -> None:
        for document in self.cases():
            with self.subTest(document=document):
                self.assert_refused("no_bridge_conflicts_with_bridge_mod", no_bridge=True, **document)

    def test_the_same_lists_are_accepted_without_it(self) -> None:
        for document in self.cases():
            with self.subTest(document=document):
                parsed = _parse(_raw(storage_policy="keep", **document))
                self.assertEqual({key: parsed.payload[key] for key in document}, document)

    def test_the_default_mods_of_the_project_count_when_they_load(self) -> None:
        policy = dataclasses.replace(POLICY, default_base_mods=("@CF", "@DayZ_MCP"))
        self.assert_refused("no_bridge_conflicts_with_bridge_mod", policy, no_bridge=True)
        self.assertEqual(_parse(_raw(no_bridge=True, no_base_mods=True), policy).payload["base_mods"], [])
        self.assertEqual(_parse(_raw(no_bridge=True, base_mods=["@CF"]), policy).payload["base_mods"], ["@CF"])

    def test_the_project_that_is_the_bridge(self) -> None:
        policy = dataclasses.replace(POLICY, mod="DayZ_MCP")
        self.assert_refused("no_bridge_conflicts_with_bridge_mod", policy, mod="DayZ_MCP", no_bridge=True)
        # With another candidate in its place, its folder is not loaded.
        parsed = _parse(
            _raw(mod="DayZ_MCP", no_bridge=True, project_mod_override=True, extra_mods=["@ExampleMod_next"]), policy
        )
        self.assertIs(parsed.payload["no_bridge"], True)

    def test_a_mod_whose_name_only_looks_like_it_is_another_mod(self) -> None:
        for name in ("@DayZ_MCP_Expansion", "@MyDayZ_MCP", "@DayZ", r"P:\Mods\@DayZ_MCP\nested"):
            with self.subTest(name=name):
                self.assertEqual(_parse(_raw(no_bridge=True, extra_mods=[name])).payload["extra_mods"], [name])

    def test_with_the_bridge_nothing_is_refused(self) -> None:
        for value in (None, False):
            self.assertEqual(
                _parse(_raw(no_bridge=value, storage_policy="keep", extra_mods=["@DayZ_MCP"])).payload["extra_mods"],
                ["@DayZ_MCP"],
            )


class PolicyTest(_Requests):
    def test_the_permission_is_a_bool_and_off(self) -> None:
        self.assertIs(POLICY.allow_retail_server, False)
        for value in (None, 1, "true", []):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^invalid_dayz_test_policy$"):
                _parse(_raw(), dataclasses.replace(POLICY, allow_retail_server=value))


if __name__ == "__main__":
    unittest.main()
