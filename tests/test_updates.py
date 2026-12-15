import ssl
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as XML
from email.message import Message
from unittest.mock import Mock, patch

import src.core.updater as updater
from src.core.installer import Installer
from src.core.model import Model
from src.core.updater import UpdateCheckWorker
from src.domain.mod import Mod
from src.gui.main_widget import CustomMainWidget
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

    def test_rejects_bare_mod_id(self):
        self.assertEqual(Mod.parseNexusFilename("Some Mod-2678.zip"), ("", "", ""))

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
        mod = Mod(modid="1", filetime="1000000000", latestfiletime="1600000000", latestfileverified=True)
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

        def fakeFetch(modid, apikey):
            result = responses[modid]
            if isinstance(result, Exception):
                raise result
            return result

        worker = UpdateCheckWorker(mods, "APIKEY")
        with patch.object(updater, "fetchModInfo", side_effect=fakeFetch), patch.object(updater, "REQUEST_DELAY", 0):
            worker.run()
        widget = Mock(updateWorker=worker, manualCheck=False)
        widget.model.modList = {mod.name: mod for mod in mods}
        widget.treeWidget.topLevelItemCount.return_value = 0
        widget.onModUpdateChecked.side_effect = lambda mod, ok, msg: checked_signals.append((mod.name, ok))
        CustomMainWidget.onUpdateCheckDone(widget)
        widget.setProgress.assert_not_called()
        widget.refreshList.assert_not_called()
        return checked_signals, widget.output.call_args.args[0]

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
        self.assertIn("2 checked, 1 with updates", summary)
        self.assertTrue(outdated.updateavailable)
        self.assertEqual(outdated.latestversion, "1.5.0")
        self.assertTrue(outdated.updatechecked)
        self.assertFalse(current.updateavailable)
        self.assertEqual(len(signals), 2)

    def test_worker_skips_mods_without_modid(self):
        worker = UpdateCheckWorker([Mod(_name="NoId"), Mod(_name="Id", modid="5")], "KEY")
        self.assertEqual([mod.name for mod in worker.mods], ["Id"])

    def test_worker_records_errors(self):
        mod = Mod(_name="Broken", modid="99", version="1.0")
        responses = {"99": http_error(404)}
        signals, summary = self.runWorker([mod], responses)
        self.assertIn("1 errors", summary)
        self.assertTrue(mod.updatechecked)
        self.assertFalse(mod.updateavailable)
        self.assertEqual(signals, [("Broken", False)])


class UpdateRegressionTests(unittest.TestCase):
    def test_native_files_remain_visible_when_update_icon_changes(self):
        widget, item = Mock(), Mock()
        mod = Mod(modid="123", version="1", latestversion="2", nativefiles=["bin/x64/example.asi"])
        with patch("src.gui.main_widget.data.getConfig", return_value=Mock(checkforupdates="1")):
            CustomMainWidget.setUpdateIcon(widget, item, mod)
            tooltip = item.setToolTip.call_args.args[1]
            self.assertIn("1 → 2", tooltip)
            self.assertIn("bin/x64/example.asi", tooltip)
            mod.latestversion = "1"
            CustomMainWidget.setUpdateIcon(widget, item, mod)
            self.assertEqual(item.setToolTip.call_args.args[1], "Native files:\nbin/x64/example.asi")

    def test_icon_changes_cannot_toggle_mods(self):
        widget = Mock()
        CustomMainWidget.modToggled(widget, Mock(), 1)
        widget.model.write.assert_not_called()
        widget.model.get.assert_not_called()

    def test_background_completion_rejects_stale_results(self):
        deleted = Mod(_name="Deleted", modid="1")
        replaced = Mod(_name="Replaced", modid="2")
        reinstalled = Mod(_name="Reinstalled", modid="3")
        current = Mod(_name="Current", modid="4", version="2")
        worker = UpdateCheckWorker([deleted, replaced, reinstalled, current], "key")
        with patch.object(updater, "fetchModInfo", return_value=info()), patch.object(updater, "REQUEST_DELAY", 0):
            worker.start()
            self.assertTrue(worker.wait(2000))
        self.assertFalse(current.updatechecked)
        replacement = Mod(_name="Replaced", modid="2")
        reinstalled.resetUpdateCheck()
        widget = Mock(updateWorker=worker, manualCheck=False)
        widget.model.modList = {m.name: m for m in (replacement, reinstalled, current)}
        widget.treeWidget.topLevelItemCount.return_value = 0
        CustomMainWidget.onUpdateCheckDone(widget)
        widget.model.write.assert_called_once_with()
        widget.setProgress.assert_not_called()
        self.assertTrue(current.updatechecked)
        self.assertFalse(current.updateavailable)
        self.assertEqual(current.latestfiletime, "")
        self.assertFalse(any(m.updatechecked for m in (deleted, replaced, replacement, reinstalled)))

    def test_main_upload_is_verified_and_persisted(self):
        mod = Mod(_name="Pack", modid="1", filetime="1600000000")
        worker = UpdateCheckWorker([mod], "key")
        main = {"category_name": "MAIN", "version": "2", "uploaded_timestamp": 1600000001}
        extra = {"category_name": "OPTIONAL", "version": "3", "uploaded_timestamp": 1700000000}
        with patch.object(updater, "_request", return_value=({"files": [main, extra]}, {})) as request:
            worker.run()
        self.assertIn("/mods/1/files.json", request.call_args.args[0])
        self.assertTrue(worker.results[0].apply(mod))
        tree = Model.writeModToXml(mod, XML.ElementTree(XML.Element("installed")))
        element = tree.find("mod")
        assert element is not None
        restored = Model.populateModFromXml(Mod(), element)
        self.assertTrue(restored.updateavailable)
        self.assertEqual(restored.latestfiletime, "1600000001")
        for files in ([extra], [main, main]):
            with patch.object(updater, "_request", return_value=({"files": files}, {})):
                self.assertFalse(updater.fetchMainFile("1", "key")["available"])

    def test_limits_on_error_and_retry_after(self):
        for code in (404, 429):
            error = http_error(code)
            error.headers["X-RL-Hourly-Remaining"] = "0"
            error.headers["Retry-After"] = "120"
            worker = UpdateCheckWorker([Mod(modid="1"), Mod(modid="2")], "key")
            with patch.object(updater, "fetchModInfo", side_effect=error) as fetch:
                worker.run()
            fetch.assert_called_once()
            self.assertIn("limit", worker.stopReason)
            if code == 429:
                self.assertIn("120", worker.stopReason)

    def test_last_success_consumes_quota_without_error(self):
        worker = UpdateCheckWorker([Mod(modid="1")], "key")
        with patch.object(updater, "_request", return_value=({"version": "1"}, {"x-rl-daily-remaining": "0"})):
            worker.run()
        self.assertFalse(worker.stopReason)
        self.assertFalse(worker.results[0].error)

    def test_unavailable_mod_does_not_replace_cache(self):
        mod = Mod(modid="1", version="2", latestversion="2")
        worker = UpdateCheckWorker([mod], "key")
        with patch.object(updater, "fetchModInfo", return_value=info(available=False, version="3")):
            worker.run()
        self.assertTrue(worker.results[0].apply(mod))
        self.assertTrue(mod.updateerror)
        self.assertEqual(mod.latestversion, "2")
        self.assertFalse(mod.updateavailable)

    def test_verified_https_request_without_redirecting_key(self):
        with patch("urllib.request.urlopen") as open_url:
            response = open_url.return_value.__enter__.return_value
            response.read.return_value = b'{"version":"1"}'
            response.getheaders.return_value = [("X-RL-Hourly-Remaining", "0")]
            self.assertEqual(updater.fetchModInfo("123", "key")["hourly_remaining"], 0)
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.nexusmods.com/v1/games/witcher3/mods/123.json")
        self.assertNotIn("Apikey", request.headers)
        self.assertEqual(request.get_header("Apikey"), "key")
        context = open_url.call_args.kwargs["context"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertLessEqual(open_url.call_args.kwargs["timeout"], 5)

    def test_unreliable_archive_suffixes(self):
        for name in (
            "Textures-2024.zip",
            "Pack-123-123456789.zip",
            "Pack-123-123456789012.zip",
            "Pack-123-1-9999999999.zip",
            "Pack-0-v2-1700000000.zip",
            "Pack-4-365-v1-1700000000.zip",
            "Pack-123-1-1600000000-1700000000.zip",
            "Pack-123-not-a-version-1700000000.zip",
        ):
            with self.subTest(name=name):
                self.assertEqual(Mod.parseNexusFilename(name), ("", "", ""))

    def test_version_order(self):
        for local, remote, order in (
            ("v1.0", "1.0b", 1),
            ("1.0b", "1.0a", -1),
            ("1.0-hotfix", "1", -1),
            ("1.0-hotfix2", "1.0-hotfix10", 1),
            ("1.0", "1.0-rc2", -1),
            ("1.0.0", "v1.0", 0),
            ("1.2+build5", "1.2+build6", 0),
            ("alpha2", "beta3", 0),
            ("x.9.7", "x-9-8", 1),
            ("x.9.7", "12", 0),
        ):
            with self.subTest(local=local, remote=remote):
                self.assertEqual(compareVersions(local, remote), order)

    def test_legacy_page_edit_is_not_an_upload(self):
        for version in ("", "1.0", "beta"):
            mod = Mod(
                modid="1", version=version, latestversion=version, filetime="1600000000", latestfiletime="1700000000"
            )
            tree = Model.writeModToXml(mod, XML.ElementTree(XML.Element("installed")))
            element = tree.find("mod")
            assert element is not None
            self.assertFalse(Model.populateModFromXml(Mod(), element).updateavailable)

    def test_reinstall_does_not_inherit_the_previous_version(self):
        old = Mod(_name="Pack", files=["modPack"], modid="123", version="9", latestversion="10")
        old.updateerror = "old error"
        model = Mock()
        model.all.return_value = [old]
        with (
            tempfile.TemporaryDirectory() as root,
            patch("src.core.installer.data.getConfig") as config,
            patch("src.core.installer.fetchMod", return_value=(Mod(files=["modPack"]), [], [])),
        ):
            config.return_value = Mock(game="", mods=root, dlc=root)
            self.assertTrue(Installer(model).installMod("Pack-123-1700000000.zip")[0])
        self.assertEqual(
            (old.modid, old.version, old.filetime, old.latestversion, old.updateerror),
            ("123", "", "1700000000", "", ""),
        )

    def test_worker_does_not_modify_the_model(self):
        mod = Mod(_name="Pack", modid="123", version="1")
        worker = UpdateCheckWorker([mod], "key")
        mod.modid = "555"
        with (
            patch.object(updater, "fetchModInfo", return_value=info()) as fetch,
            patch.object(updater, "REQUEST_DELAY", 0),
        ):
            worker.run()
        self.assertFalse(mod.updatechecked)
        fetch.assert_called_once_with("123", "key")

    def test_cancel_during_fetch_discards_response(self):
        mod = Mod(_name="Pack", modid="123", version="1")
        worker = UpdateCheckWorker([mod], "key")

        def cancel(*args):
            worker.cancel()
            return info()

        with patch.object(updater, "fetchModInfo", side_effect=cancel), patch.object(updater, "REQUEST_DELAY", 0):
            worker.run()
        self.assertFalse(mod.updatechecked)
        self.assertFalse(worker.results)

    def test_shutdown_joins_worker(self):
        widget = Mock()
        worker = widget.updateWorker
        CustomMainWidget.stopUpdateCheck(widget)
        worker.cancel.assert_called_once()
        worker.wait.assert_called_once_with()

    def test_automatic_check_leaves_progress_alone(self):
        widget = Mock(updateWorker=None)
        widget.model.all.return_value = [Mod(modid="1")]
        with patch("src.gui.main_widget.data.getConfig"), patch("src.gui.main_widget.UpdateCheckWorker") as worker:
            CustomMainWidget.startUpdateCheck(widget, manual=False)
            worker.return_value.progress.connect.assert_not_called()

    def test_validation_reports_certificate_failure(self):
        error = urllib.error.URLError(ssl.SSLCertVerificationError("untrusted"))
        with patch.object(updater, "_request", side_effect=error):
            valid, message = updater.validateApiKey("key")
        self.assertFalse(valid)
        self.assertIn("certificate", message.lower())

    def test_stop_after_quota_or_connection_failure(self):
        for response in (
            info(hourly_remaining=0),
            info(daily_remaining=0),
            http_error(429),
            TimeoutError(),
            urllib.error.URLError(ssl.SSLCertVerificationError("untrusted")),
            http_error(503),
        ):
            with self.subTest(response=response):
                worker = UpdateCheckWorker([Mod(modid="1"), Mod(modid="2")], "key")
                with (
                    patch.object(updater, "fetchModInfo", side_effect=[response, info()]) as fetch,
                    patch.object(updater, "REQUEST_DELAY", 0),
                ):
                    worker.run()
                self.assertEqual(fetch.call_count, 1)
                self.assertTrue(worker.stopReason)

    def test_invalid_payload(self):
        for payload in ([], {"version": {}}, {"version": None}):
            with self.subTest(payload=payload), patch.object(updater, "_request", return_value=(payload, {})):
                with self.assertRaises(ValueError):
                    updater.fetchModInfo("123", "key")

    def test_manual_id_edit_saves_without_rebuilding_the_mod_list(self):
        widget = Mock()
        mod = Mod(_name="Pack", modid="123", version="1", latestversion="2")
        widget.getSelectedMods.return_value = ["Pack"]
        widget.model.get.return_value = mod
        with patch("src.gui.main_widget.QInputDialog.getText", return_value=("456", True)):
            CustomMainWidget.setNexusModId(widget)
        self.assertEqual(mod.modid, "456")
        self.assertFalse(mod.updateavailable)
        widget.model.write.assert_called_once_with()
        widget.refreshUpdateIcons.assert_called_once_with()
        widget.refreshList.assert_not_called()

    def test_disabling_updates_only_refreshes_icons(self):
        widget = Mock()
        widget.actionCheckForUpdates.isChecked.return_value = False
        with patch("src.gui.main_widget.data.getConfig") as config:
            CustomMainWidget.checkForUpdatesChanged(widget)
            self.assertEqual(config.return_value.checkforupdates, "0")
        widget.updateWorker.cancel.assert_called_once_with()
        widget.refreshUpdateIcons.assert_called_once_with()
        widget.refreshList.assert_not_called()

    def test_invalid_manual_id_keeps_previous_metadata(self):
        widget = Mock()
        mod = Mod(modid="123", version="1")
        widget.getSelectedMods.return_value = ["Pack"]
        widget.model.get.return_value = mod
        for value in ("abc1-23-4", "https://www.nexusmods.com/skyrim/mods/444", "0"):
            with patch("src.gui.main_widget.QInputDialog.getText", return_value=(value, True)):
                CustomMainWidget.setNexusModId(widget)
            self.assertEqual(mod.modid, "123")


def info(**overrides):
    return {
        "version": "2",
        "updated_timestamp": 1700000000,
        "available": True,
        "hourly_remaining": 90,
        "daily_remaining": 900,
        **overrides,
    }


def http_error(code):
    return urllib.error.HTTPError("u", code, "", Message(), None)


if __name__ == "__main__":
    unittest.main()
