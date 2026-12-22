"""chromedriver_patch.py (TASK-003): the automation marker is blanked in a cached copy."""
from __future__ import annotations

import logging
import os
import stat
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from bots.google_meet import chromedriver_patch as cp

# The block a stock chromedriver injects into every page (shape as found in the dev
# server's driver, 2026-12-22), plus a renamed one like the laptop's hand-patched driver.
STOCK = (b"{window.cdc_adoQpoasnfa76pfcZLmcfl_Array = window.Array;"
         b"window.cdc_adoQpoasnfa76pfcZLmcfl_Object = window.Object;"
         b"window.cdc_adoQpoasnfa76pfcZLmcfl_Promise = window.Promise;"
         b"window.cdc_adoQpoasnfa76pfcZLmcfl_Proxy = window.Proxy;"
         b"window.cdc_adoQpoasnfa76pfcZLmcfl_Symbol = window.Symbol;"
         b"window.cdc_adoQpoasnfa76pfcZLmcfl_JSON = window.JSON;}")
RENAMED = STOCK.replace(b"cdc_", b"hmp_")
BINARY = b"\x7fELF" + b"\x00" * 64 + b"before;" + STOCK + b";after" + b"\x01" * 32


class BlankMarkerTests(SimpleTestCase):
    def test_the_block_is_blanked_in_place(self):
        patched = cp.blank_marker(BINARY)
        self.assertEqual(len(patched), len(BINARY))           # no byte moves
        self.assertNotIn(b"cdc_", patched)
        self.assertNotIn(b"window.Array", patched)
        start = BINARY.index(STOCK)
        self.assertEqual(patched[start:start + 2], b"{}")
        self.assertEqual(patched[start + 2:start + len(STOCK)].strip(b" "), b"")
        self.assertEqual(patched[:start], BINARY[:start])
        self.assertEqual(patched[start + len(STOCK):], BINARY[start + len(STOCK):])

    def test_a_renamed_marker_is_blanked_too(self):
        patched = cp.blank_marker(b"x" + RENAMED + b"y")
        self.assertNotIn(b"hmp_", patched)

    def test_a_clean_driver_is_left_alone(self):
        self.assertIsNone(cp.blank_marker(b"\x7fELF nothing to see"))
        self.assertIsNone(cp.blank_marker(cp.blank_marker(BINARY)))


class PatchedCopyTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "chromedriver"
        self.source.write_bytes(BINARY)
        self.cache = Path(self.tmp.name) / "cache"

    def test_the_copy_is_patched_executable_and_the_original_untouched(self):
        copy = cp.patched_copy(self.source, self.cache)
        self.assertEqual(copy.read_bytes(), cp.blank_marker(BINARY))
        self.assertTrue(copy.stat().st_mode & stat.S_IXUSR)
        self.assertEqual(self.source.read_bytes(), BINARY)
        self.assertEqual(list(self.cache.glob(".chromedriver-*")), [])   # no temp left

    def test_the_copy_is_reused(self):
        first = cp.patched_copy(self.source, self.cache)
        os.utime(first, (1, 1))
        second = cp.patched_copy(self.source, self.cache)
        self.assertEqual(first, second)
        self.assertEqual(second.stat().st_mtime, 1)             # not written again

    def test_a_new_driver_version_gets_its_own_copy(self):
        first = cp.patched_copy(self.source, self.cache)
        self.source.write_bytes(BINARY + b"v2")
        self.assertNotEqual(cp.patched_copy(self.source, self.cache), first)

    def test_a_clean_driver_needs_no_copy(self):
        self.source.write_bytes(b"\x7fELF clean")
        self.assertIsNone(cp.patched_copy(self.source, self.cache))
        self.assertFalse(self.cache.exists())


class DriverWithoutMarkerTests(SimpleTestCase):
    def test_the_configured_driver_is_patched(self):
        with mock.patch.object(cp, "patched_copy", return_value=Path("/c/x-nomarker")) as copy:
            self.assertEqual(cp.driver_without_marker("/d/chromedriver", None), "/c/x-nomarker")
        copy.assert_called_once_with("/d/chromedriver")

    def test_selenium_manager_finds_the_driver_when_none_is_configured(self):
        finder = mock.Mock()
        finder.return_value.get_driver_path.return_value = "/sm/chromedriver"
        with mock.patch("selenium.webdriver.common.driver_finder.DriverFinder", finder), \
                mock.patch.object(cp, "patched_copy", return_value=None) as copy:
            self.assertEqual(cp.driver_without_marker(None, object()), "/sm/chromedriver")
        copy.assert_called_once_with("/sm/chromedriver")

    def test_any_problem_starts_the_driver_unchanged(self):
        with self.assertLogs("bots.google_meet.chromedriver_patch", logging.WARNING):
            self.assertEqual(cp.driver_without_marker("/no/such/driver", None),
                             "/no/such/driver")

    def test_the_switch(self):
        self.assertTrue(cp.patch_enabled({}))
        self.assertTrue(cp.patch_enabled({cp.PATCH_ENV: "true"}))
        for off in ("false", "0", "no", "OFF"):
            self.assertFalse(cp.patch_enabled({cp.PATCH_ENV: off}))
