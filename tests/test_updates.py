import unittest
import xml.etree.ElementTree as XML
from unittest.mock import patch

import src.core.updater as updater
from src.core.model import Model
from src.core.updater import UpdateCheckWorker
from src.domain.mod import Mod
from src.util.util import compareVersions, versionTuple


class NexusFilenameParsingTests(unittest.TestCase):
    def test_parses_name_modid_version_timestamp(self):
        cases = {
            "Friendly HUD-365-x-9-7-1700000000.zip": ("365", "x.9.7", "1700000000"),
            "Brothers In Arms-2860-2-0-1-1588888888.7z": ("2860", "2.0.1", "1588888888"),
            "The Witcher 3 HD Reworked-1021-v12-1600000000.rar": ("1021", "v12", "1600000000"),
        }
        for filename, expected in cases.items():
            with self.subTest(filename=filename):
                self.assertEqual(Mod.parseNexusFilename(filename), expected)

    def test_parses_without_version_segment(self):
        self.assertEqual(Mod.parseNexusFilename("Simple Mod-123-1600000000.zip"), ("123", "", "1600000000"))

    def test_parses_bare_mod_id(self):
        self.assertEqual(Mod.parseNexusFilename("Some Mod-2678.zip"), ("2678", "", ""))

    def test_returns_empty_for_non_nexus_names(self):
        for filename in ("", "RandomMod.zip", "mod Lighting Overhaul"):
            with self.subTest(filename=filename):
                self.assertEqual(Mod.parseNexusFilename(filename), ("", "", ""))

    def test_apply_filename_sets_fields(self):
        mod = Mod()
        mod.applyNexusFilename("Friendly HUD-365-x-9-7-1700000000.zip")
        self.assertEqual(mod.modid, "365")
        self.assertEqual(mod.version, "x.9.7")
        self.assertEqual(mod.filetime, "1700000000")

    def test_nexus_url(self):
        self.assertEqual(Mod(modid="2678").nexusurl, "https://www.nexusmods.com/witcher3/mods/2678")
        self.assertEqual(Mod().nexusurl, "")


class VersionComparisonTests(unittest.TestCase):
    def test_version_tuple_ignores_non_digits(self):
        self.assertEqual(versionTuple("v1.2.3"), (1, 2, 3))
        self.assertEqual(versionTuple("1-2-3"), (1, 2, 3))
        self.assertEqual(versionTuple(""), ())

    def test_compare_versions(self):
        self.assertEqual(compareVersions("1.0.0", "1.0.1"), 1)
        self.assertEqual(compareVersions("1.2", "1.10"), 1)
        self.assertEqual(compareVersions("2.0", "1.9"), -1)
        self.assertEqual(compareVersions("1.0", "1.0.0"), 0)
        self.assertEqual(compareVersions("", "1.0"), 0)
        self.assertEqual(compareVersions("alpha", "beta"), 0)


class UpdateAvailableTests(unittest.TestCase):
    def test_no_update_without_modid_or_latest(self):
        self.assertFalse(Mod().updateavailable)
        self.assertFalse(Mod(modid="1", version="1.0").updateavailable)

    def test_update_detected_by_version(self):
        mod = Mod(modid="1", version="1.0.0", latestversion="1.1.0")
        self.assertTrue(mod.updateavailable)

    def test_no_update_when_up_to_date_by_version(self):
        mod = Mod(modid="1", version="1.2.0", latestversion="1.2.0")
        self.assertFalse(mod.updateavailable)
        self.assertFalse(Mod(modid="1", version="2.0", latestversion="1.0").updateavailable)

    def test_update_detected_by_timestamp_fallback(self):
        mod = Mod(modid="1", filetime="1000000000", latestfiletime="1600000000")
        self.assertTrue(mod.updateavailable)
        fresh = Mod(modid="1", filetime="1600000000", latestfiletime="1600000000")
        self.assertFalse(fresh.updateavailable)


class NexusMetadataPersistenceTests(unittest.TestCase):
    def test_metadata_round_trips_through_xml(self):
        mod = Mod(
            _name="Example",
            modid="365",
            version="2.0.1",
            filetime="1588888888",
            latestversion="2.1.0",
            latestfiletime="1600000000",
        )
        tree = Model.writeModToXml(mod, XML.ElementTree(XML.Element("installed")))
        element = tree.find("mod")
        assert element is not None
        restored = Model.populateModFromXml(Mod(), element)
        self.assertEqual(restored.modid, "365")
        self.assertEqual(restored.version, "2.0.1")
        self.assertEqual(restored.filetime, "1588888888")
        self.assertEqual(restored.latestversion, "2.1.0")
        self.assertEqual(restored.latestfiletime, "1600000000")
        self.assertTrue(restored.updateavailable)

    def test_absent_metadata_defaults_to_empty(self):
        element = XML.fromstring('<mod name="Legacy" enabled="True" priority="-" />')
        restored = Model.populateModFromXml(Mod(), element)
        self.assertEqual(restored.modid, "")
        self.assertEqual(restored.latestversion, "")
        self.assertFalse(restored.updateavailable)


class UpdateCheckWorkerTests(unittest.TestCase):
    def runWorker(self, mods, responses):
        '''Runs the worker synchronously with a stubbed Nexus API.'''
        checked_signals = []
        summary = {}

        def fakeFetch(modid, apikey):
            result = responses[modid]
            if isinstance(result, Exception):
                raise result
            return result

        worker = UpdateCheckWorker(mods, "APIKEY")
        worker.modChecked.connect(lambda mod, ok, msg: checked_signals.append((mod.name, ok)))
        worker.done.connect(lambda c, u, e: summary.update(checked=c, updates=u, errors=e))
        with patch.object(updater, "fetchModInfo", side_effect=fakeFetch), patch.object(updater, "REQUEST_DELAY", 0):
            worker.run()
        return checked_signals, summary

    def test_worker_flags_updates_and_reports_summary(self):
        outdated = Mod(_name="Outdated", modid="10", version="1.0.0")
        current = Mod(_name="Current", modid="20", version="2.0.0")
        responses = {
            "10": {
                "version": "1.5.0",
                "updated_timestamp": 1600000000,
                "available": True,
                "hourly_remaining": 90,
                "daily_remaining": 900,
                "name": "Outdated",
            },
            "20": {
                "version": "2.0.0",
                "updated_timestamp": 1500000000,
                "available": True,
                "hourly_remaining": 89,
                "daily_remaining": 899,
                "name": "Current",
            },
        }
        signals, summary = self.runWorker([outdated, current], responses)
        self.assertEqual(summary, {"checked": 2, "updates": 1, "errors": 0})
        self.assertTrue(outdated.updateavailable)
        self.assertEqual(outdated.latestversion, "1.5.0")
        self.assertTrue(outdated.updatechecked)
        self.assertFalse(current.updateavailable)
        self.assertEqual(len(signals), 2)

    def test_worker_skips_mods_without_modid(self):
        worker = UpdateCheckWorker([Mod(_name="NoId"), Mod(_name="Id", modid="5")], "KEY")
        self.assertEqual([mod.name for mod in worker.mods], ["Id"])

    def test_worker_records_errors(self):
        import urllib.error

        mod = Mod(_name="Broken", modid="99", version="1.0")
        responses = {"99": urllib.error.HTTPError("u", 404, "Not Found", {}, None)}
        signals, summary = self.runWorker([mod], responses)
        self.assertEqual(summary["errors"], 1)
        self.assertTrue(mod.updatechecked)
        self.assertFalse(mod.updateavailable)
        self.assertEqual(signals, [("Broken", False)])


if __name__ == "__main__":
    unittest.main()
