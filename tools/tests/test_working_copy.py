"""The AddonBuilder working copy check behind dayz_test_run's own clean=true."""

from __future__ import annotations

import os
import tempfile
import unittest

from dayz_mcp import working_copy


class WorkingCopyStaleInputTest(unittest.TestCase):
    MOD = "ExampleMod"
    SOURCE_NAME = "MyMod"

    def setUp(self) -> None:
        self.tree = tempfile.TemporaryDirectory()
        self.addCleanup(self.tree.cleanup)
        self.root = self.tree.name
        self.build_temp = os.path.join(self.root, "build-temp")
        self.source = os.path.join(self.root, self.SOURCE_NAME)
        os.makedirs(self.source)

    def _write(self, base: str, rel: str) -> str:
        path = os.path.join(base, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("// test\n")
        return path

    def _working(self) -> str:
        return os.path.join(self.build_temp, self.MOD, self.SOURCE_NAME)

    def _stale(self, *, pack_only: bool = False) -> bool:
        return working_copy.has_stale_input(
            self.build_temp, self.MOD, self.source, pack_only=pack_only
        )

    def test_no_working_copy_leaves_nothing_to_do(self) -> None:
        self._write(self.source, "config.cpp")
        self._write(self.source, "Scripts/5_Mission/Mod.c")
        self.assertFalse(self._stale())
        self.assertFalse(self._stale(pack_only=True))

    def test_a_copy_equal_to_the_sources_is_not_stale_in_pack_only(self) -> None:
        for base in (self.source, self._working()):
            self._write(base, "config.cpp")
            self._write(base, "Scripts/5_Mission/Mod.c")
        self.assertFalse(self._stale())

    def test_a_binarized_copy_equal_to_the_sources_is_not_stale(self) -> None:
        for base in (self.source, self._working()):
            self._write(base, "Scripts/5_Mission/Mod.c")
        self._write(self.source, "config.cpp")
        self._write(self.source, "Layout.rvmat")
        self._write(self._working(), "config.bin")
        self.assertFalse(self._stale())

    def test_pack_only_then_binarized_leaves_the_old_config_cpp(self) -> None:
        self._write(self.source, "config.cpp")
        self._write(self.source, "Scripts/5_Mission/Mod.c")
        self._write(self.source, "Layout.rvmat")
        self._write(self._working(), "config.cpp")
        self._write(self._working(), "Scripts/5_Mission/Mod.c")
        self.assertTrue(self._stale())
        self.assertFalse(self._stale(pack_only=True))

    def test_binarized_then_pack_only_leaves_the_old_config_bin(self) -> None:
        self._write(self.source, "config.cpp")
        self._write(self.source, "Scripts/5_Mission/Mod.c")
        working = self._working()
        self._write(working, "config.cpp")
        self._write(working, "config.bin")
        self._write(working, "Scripts/5_Mission/Mod.c")
        self.assertTrue(self._stale(pack_only=True))
        os.remove(os.path.join(working, "config.bin"))
        self.assertFalse(self._stale(pack_only=True))

    def test_a_renamed_script_leaves_the_old_name(self) -> None:
        self._write(self.source, "config.cpp")
        self._write(self.source, "Scripts/Renamed.c")
        working = self._working()
        self._write(working, "Scripts/Renamed.c")
        self._write(working, "Scripts/Old.c")
        self.assertTrue(self._stale())
        self.assertTrue(self._stale(pack_only=True))
        os.remove(os.path.join(working, "Scripts", "Old.c"))
        self.assertFalse(self._stale())

    def test_a_removed_subfolder_leaves_its_config_bin(self) -> None:
        self._write(self.source, "config.cpp")
        self._write(self.source, "Layout.rvmat")
        working = self._working()
        self._write(working, "config.bin")
        self._write(working, "Sub/config.bin")
        self.assertTrue(self._stale())
        os.remove(os.path.join(working, "Sub", "config.bin"))
        self.assertFalse(self._stale())

    def test_an_extra_texture_model_or_sound_does_not_count(self) -> None:
        self._write(self.source, "config.cpp")
        self._write(self.source, "Layout.rvmat")
        working = self._working()
        self._write(working, "config.bin")
        self._write(working, "Textures/Old.paa")
        self._write(working, "Layout.rvmat")
        self._write(working, "Models/Old.p3d")
        self._write(working, "Sound/Old.ogg")
        self.assertFalse(self._stale())
        os.remove(os.path.join(working, "config.bin"))
        self._write(working, "config.cpp")
        self._write(working, "Extra/Old.tex")
        self.assertFalse(self._stale(pack_only=True))

    @unittest.skipUnless(os.name == "nt", "Windows paths ignore case")
    def test_other_letter_case_names_the_same_file(self) -> None:
        self._write(self.source, "config.cpp")
        self._write(self.source, "Scripts/Mod.c")
        working = self._working()
        self._write(working, "CONFIG.CPP")
        self._write(working, "scripts/MOD.C")
        self.assertFalse(self._stale())
        self._write(working, "Config.Bin")
        self.assertTrue(self._stale(pack_only=True))

    def test_a_config_cpp_in_a_subfolder_that_is_still_there(self) -> None:
        for base in (self.source, self._working()):
            self._write(base, "config.cpp")
            self._write(base, "Sub/config.cpp")
            self._write(base, "Scripts/5_Mission/Mod.c")
        self.assertFalse(self._stale())
        os.remove(os.path.join(self.source, "Sub", "config.cpp"))
        self.assertTrue(self._stale())

    def test_a_binarized_subfolder_whose_config_still_exists(self) -> None:
        self._write(self.source, "config.cpp")
        self._write(self.source, "Layout.rvmat")
        self._write(self.source, "Sub/config.cpp")
        working = self._working()
        self._write(working, "config.bin")
        self._write(working, "Sub/config.bin")
        self.assertFalse(self._stale())
        os.remove(os.path.join(self.source, "Sub", "config.cpp"))
        self.assertTrue(self._stale())

    def test_the_working_folder_is_the_source_basename(self) -> None:
        self.assertEqual(
            working_copy.working_copy_root(self.build_temp, self.MOD, self.source),
            self._working(),
        )
        self.assertFalse(
            working_copy.has_stale_input(
                self.build_temp, self.MOD, self.source + os.sep
            )
        )


if __name__ == "__main__":
    unittest.main()
