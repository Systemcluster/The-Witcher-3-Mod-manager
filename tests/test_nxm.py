import subprocess
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from io import BytesIO
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

import src.core.nxm as nxm
from src.core.installer import Installer
from src.core.nxm import NexusFile, NxmDownloadWorker, NxmLink, nxmGame
from src.domain.mod import Mod
from src.gui.main_widget import CustomMainWidget
from src.util import nxm_handler

LINK = "nxm://witcher3/mods/13837/files/98765?key=aB-3_x&expires=1900000000&user_id=42"
INFO = {"file_name": "Pack 13837 1.4.8 2026-12-11T01-31Z x.ZIP", "version": "1.4.8", "uploaded_timestamp": 1790000000}
MIRRORS = [{"name": "CDN", "URI": "https://files.example/some path/Pack.zip?md5=a&expires=1"}]


def http_error(code):
    return urllib.error.HTTPError("u", code, "", Message(), None)


class NxmLinkTests(unittest.TestCase):
    def test_parses_file_links(self):
        link = NxmLink.parse(LINK)
        self.assertEqual((link.modid, link.fileid, link.key, link.expires), ("13837", "98765", "aB-3_x", "1900000000"))
        self.assertEqual(NxmLink.parse("NXM://Witcher3/mods/1/files/2"), NxmLink("1", "2"))

    def test_authorization_is_not_part_of_the_identity_or_representation(self):
        link = NxmLink.parse(LINK)
        self.assertEqual(link, NxmLink("13837", "98765"))
        self.assertNotIn("aB-3_x", repr(link))

    def test_rejects_other_links(self):
        for url in (
            "",
            "https://www.nexusmods.com/witcher3/mods/1",
            "nxm://cyberpunk2077/mods/1/files/2",
            "nxm://witcher3/collections/abc/revisions/1",
            "nxm://witcher3/mods/1/files/0",
            "nxm://witcher3/mods/1/files/../../2",
            'nxm://witcher3/mods/1/files/2?key=" --config x',
            "nxm://witcher3/mods/1/files/2\n",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                NxmLink.parse(url)

    def test_game(self):
        self.assertEqual(nxmGame("nxm://Cyberpunk2077/mods/1/files/2"), "cyberpunk2077")
        for url in ("", "nxm://", "https://witcher3/", 'nxm://starfield/"&calc', "nxm://starfield/a b"):
            self.assertEqual(nxmGame(url), "", url)


class NxmDownloadTests(unittest.TestCase):
    def download(self, payloads, body=b"archive", length=None, final="https://files.example/x"):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.side_effect = BytesIO(body).read
        response.headers = {"Content-Length": str(len(body) if length is None else length)}
        response.geturl.return_value = final
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(nxm, "_request", side_effect=payloads) as request,
            patch("urllib.request.urlopen", return_value=response) as open_url,
        ):
            worker = NxmDownloadWorker(NxmLink.parse(LINK), "SECRET", root)
            worker.run()
            content = Path(worker.file.path).read_bytes() if worker.file else None
        return worker, request, open_url, content

    def test_downloads_with_metadata(self):
        worker, request, open_url, content = self.download([(INFO, {}), (MIRRORS, {})])
        self.assertEqual((worker.error, content), ("", b"archive"))
        assert worker.file
        self.assertEqual(Path(worker.file.path).name, "Pack 13837 1.4.8 2026-12-11T01-31Z x.zip")
        self.assertEqual(
            (worker.file.modid, worker.file.version, worker.file.uploaded), ("13837", "1.4.8", "1790000000")
        )
        self.assertTrue(request.call_args_list[0].args[0].endswith("/witcher3/mods/13837/files/98765.json"))
        self.assertTrue(
            request.call_args_list[1].args[0].endswith("/98765/download_link.json?key=aB-3_x&expires=1900000000")
        )
        sent = open_url.call_args.args[0]
        self.assertEqual(sent.full_url, "https://files.example/some%20path/Pack.zip?md5=a&expires=1")
        self.assertNotIn("SECRET", str(sent.headers) + str(sent.unredirected_hdrs) + sent.full_url)

    def test_truncated_download_is_an_error(self):
        worker, *_ = self.download([(INFO, {}), (MIRRORS, {})], length=100)
        self.assertIsNone(worker.file)
        self.assertIn("interrupted", worker.error)

    def test_insecure_addresses_are_rejected(self):
        worker, _, open_url, _ = self.download([(INFO, {}), ([{"URI": "http://files.example/x"}], {})])
        self.assertTrue(worker.error)
        open_url.assert_not_called()
        worker, *_ = self.download([(INFO, {}), (MIRRORS, {})], final="http://files.example/x")
        self.assertIsNone(worker.file)
        self.assertTrue(worker.error)

    def test_expired_link_and_invalid_key(self):
        for code in (400, 403, 410):
            worker, *_ = self.download([(INFO, {}), http_error(code)])
            self.assertIn("expired", worker.error)
        worker, *_ = self.download([http_error(401)])
        self.assertIn("API key", worker.error)

    def test_names_cannot_leave_the_directory(self):
        self.assertEqual(nxm.archiveName({"file_name": "..\\../C:evil.7z"}), ".._.._C_evil.7z")
        for name in ("setup.exe", "", ".zip"):
            with self.subTest(name=name), self.assertRaises(nxm.NxmError):
                nxm.archiveName({"file_name": name})

    def test_cancelled_download_has_no_result(self):
        worker = NxmDownloadWorker(NxmLink("1", "2"), "key", "")
        worker.cancel()
        with patch.object(nxm, "_request", side_effect=[(INFO, {}), (MIRRORS, {})]), patch.object(worker, "_download"):
            worker.run()
        self.assertIsNone(worker.file)


class NxmInstallTests(unittest.TestCase):
    def test_reported_metadata_replaces_the_file_name(self):
        model = Mock()
        model.all.return_value = []
        file = NexusFile("Pack 5 x.zip", "13837", "1.4.8", "1790000000")
        with (
            tempfile.TemporaryDirectory() as root,
            patch("src.core.installer.data.getConfig") as config,
            patch("src.core.installer.fetchMod", return_value=(Mod(files=["modPack"]), [], [])),
        ):
            config.return_value = Mock(game="", mods=root, dlc=root)
            self.assertTrue(Installer(model).installMod(file.path, file)[0])
        mod = model.add.call_args.args[1]
        self.assertEqual((mod.modid, mod.version, mod.filetime), ("13837", "1.4.8", "1790000000"))

    def widget(self, **attributes):
        return Mock(nxmQueue=[], nxmActive=None, nxmWorker=None, nxmDirectory=None, **attributes)

    def test_links_are_queued_once(self):
        widget = self.widget()
        widget.mainWindow.windowState.return_value.__and__ = Mock()
        with patch("src.gui.main_widget.Qt"):
            widget.mainWindow.windowState.return_value = 0
            for _ in range(2):
                CustomMainWidget.openNxmLink(widget, LINK)
            CustomMainWidget.openNxmLink(widget, "nxm://witcher3/collections/x")
        self.assertEqual(widget.nxmQueue, [NxmLink("13837", "98765")])
        widget.startNxmDownload.assert_called_once_with()

    def test_missing_api_key_stops_the_queue(self):
        widget = self.widget()
        widget.nxmQueue = [NxmLink("1", "2"), NxmLink("1", "3")]
        with patch("src.gui.main_widget.data.getConfig", return_value=Mock(nexusapikey="")):
            CustomMainWidget.startNxmDownload(widget)
        widget.setNexusApiKey.assert_called_once_with()
        self.assertEqual((widget.nxmQueue, widget.nxmActive, widget.nxmWorker), ([], None, None))

    def test_open_dialog_delays_the_installation(self):
        widget = self.widget()
        worker = widget.nxmWorker = Mock(file=NexusFile("x.zip", "1", "", ""))
        worker.cancelled.is_set.return_value = False
        with (
            patch("src.gui.main_widget.QApplication.activeModalWidget", return_value=object()),
            patch("src.gui.main_widget.QTimer.singleShot") as retry,
        ):
            CustomMainWidget.onNxmDownloadDone(widget)
        retry.assert_called_once()
        widget.installModFiles.assert_not_called()
        self.assertIs(widget.nxmWorker, worker)

    def test_archive_is_kept_only_when_manual_steps_remain(self):
        for complete in (True, False):
            widget = self.widget()
            widget.nxmWorker = Mock(file=NexusFile("x.zip", "1", "", ""))
            widget.nxmWorker.cancelled.is_set.return_value = False
            widget.installModFiles.return_value = complete
            with patch("src.gui.main_widget.QApplication.activeModalWidget", return_value=None):
                CustomMainWidget.onNxmDownloadDone(widget)
            self.assertEqual(widget.keepNxmArchive.called, not complete)
            widget.startNxmDownload.assert_called_once_with()

    def test_kept_archive_does_not_replace_other_downloads(self):
        with (
            tempfile.TemporaryDirectory() as root,
            patch("src.gui.main_widget.QStandardPaths.writableLocation", return_value=root + "/downloads"),
        ):
            for content in ("first", "second"):
                archive = Path(root, "Pack.zip")
                archive.write_text(content)
                CustomMainWidget.keepNxmArchive(Mock(), str(archive))
            self.assertEqual(Path(root, "downloads", "Pack.zip").read_text(), "first")
            self.assertEqual(Path(root, "downloads", "Pack (1).zip").read_text(), "second")


class NxmInstanceTests(unittest.TestCase):
    def setUp(self):
        self.app = QCoreApplication.instance() or QApplication([])
        name = patch.object(nxm_handler, "_serverName", return_value=f"TW3MM-test-{uuid4().hex}")
        name.start()
        self.addCleanup(name.stop)

    def waitFor(self, condition):
        deadline = monotonic() + 20
        while not condition() and monotonic() < deadline:
            self.app.processEvents()
        self.assertTrue(condition())

    def send(self, url):
        code = (
            "import sys; from PySide6.QtCore import QCoreApplication; from src.util import nxm_handler as h;"
            "app = QCoreApplication([]); h._serverName = lambda: sys.argv[1];"
            "sys.exit(not h.sendToRunningInstance(sys.argv[2]))"
        )
        root = Path(__file__).resolve().parent.parent
        sender = subprocess.Popen([sys.executable, "-c", code, nxm_handler._serverName(), url], cwd=root)
        self.addCleanup(sender.wait)
        return sender

    def test_only_the_first_instance_listens(self):
        self.assertFalse(nxm_handler.sendToRunningInstance(LINK))
        server = nxm_handler.NxmLinkServer()
        self.addCleanup(server.close)
        self.assertTrue(server.listen())
        self.assertFalse(nxm_handler.NxmLinkServer().listen())

    def test_running_instance_receives_links_sent_before_it_is_ready(self):
        server = nxm_handler.NxmLinkServer()
        self.addCleanup(server.close)
        self.assertTrue(server.listen())
        sender = self.send(LINK)
        self.waitFor(lambda: server._pending)
        self.assertEqual(sender.wait(10), 0)
        received = []
        server.setReceiver(received.append)
        for number in range(1, 4):
            self.send(LINK + str(number))
            self.waitFor(lambda: len(received) == number + 1)
        self.assertEqual(received, [LINK, LINK + "1", LINK + "2", LINK + "3"])

    def test_link_waits_for_a_busy_instance(self):
        server = nxm_handler.NxmLinkServer()
        self.addCleanup(server.close)
        self.assertTrue(server.listen())
        sender = self.send(LINK)
        # block this thread like an installation blocks the window
        sleep(8)
        self.waitFor(lambda: server._pending)
        self.assertEqual(server._pending, [LINK])
        self.assertEqual(sender.wait(10), 0)


class NxmForwardTests(unittest.TestCase):
    def test_links_for_other_games_go_to_the_previous_handler(self):
        url = "nxm://starfield/mods/1/files/2?key=a&expires=1"
        for command, expected in (
            ('"C:\\MO2\\nxmhandler.exe" "%1"', f'"C:\\MO2\\nxmhandler.exe" "{url}"'),
            ('"C:\\MO2\\nxmhandler.exe"', f'"C:\\MO2\\nxmhandler.exe" "{url}"'),
        ):
            with (
                patch.object(nxm_handler, "previousHandler", return_value=command),
                patch.object(nxm_handler.subprocess, "Popen") as start,
            ):
                self.assertTrue(nxm_handler.forwardLink(url))
            start.assert_called_once_with(expected)

    def test_links_never_bounce_between_managers(self):
        for command in ("", nxm_handler.handlerCommand()):
            with (
                patch.object(nxm_handler, "previousHandler", return_value=command),
                patch.object(nxm_handler.subprocess, "Popen") as start,
            ):
                self.assertFalse(nxm_handler.forwardLink("nxm://starfield/mods/1/files/2"))
            start.assert_not_called()


@unittest.skipUnless(sys.platform == "win32", "Windows registry")
class NxmRegistrationTests(unittest.TestCase):
    def setUp(self):
        if sys.platform != "win32":
            return
        import winreg

        root = f"Software\\TW3MM-test-{uuid4().hex}"
        command = root + "\\nxm\\shell\\open\\command"
        for patcher in (
            patch.object(nxm_handler, "CLASS_KEY", root + "\\nxm"),
            patch.object(nxm_handler, "COMMAND_KEY", command),
            patch.object(nxm_handler, "currentHandler", lambda: nxm_handler._read(winreg.HKEY_CURRENT_USER, command)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        def clean():
            for key in (command, command[:-8], command[:-13], root + "\\nxm", root):
                try:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
                except OSError:
                    pass

        self.addCleanup(clean)
        self.setHandler = lambda value: winreg.SetValue(winreg.HKEY_CURRENT_USER, command, winreg.REG_SZ, value)

    def test_previous_handler_is_restored(self):
        other = '"C:\\MO2\\nxmhandler.exe" "%1"'
        self.setHandler(other)
        self.assertFalse(nxm_handler.isRegistered())
        nxm_handler.register()
        nxm_handler.register()
        self.assertTrue(nxm_handler.isRegistered())
        self.assertEqual(nxm_handler.previousHandler(), other)
        nxm_handler.unregister()
        self.assertEqual(nxm_handler.currentHandler(), other)
        self.assertEqual(nxm_handler.previousHandler(), "")

    def test_another_copy_keeps_the_original_previous_handler(self):
        self.setHandler("other.exe %1")
        with patch.object(nxm_handler, "handlerCommand", return_value='"C:\\old\\manager.exe" --nxm "%1"'):
            nxm_handler.register()
        nxm_handler.register()
        self.assertEqual(nxm_handler.previousHandler(), "other.exe %1")

    def test_registration_without_previous_handler_is_removed(self):
        nxm_handler.register()
        nxm_handler.unregister()
        self.assertEqual(nxm_handler.currentHandler(), "")

    def test_handler_of_another_program_is_left_alone(self):
        nxm_handler.register()
        self.setHandler("vortex.exe %1")
        nxm_handler.unregister()
        self.assertEqual(nxm_handler.currentHandler(), "vortex.exe %1")


if __name__ == "__main__":
    unittest.main()
