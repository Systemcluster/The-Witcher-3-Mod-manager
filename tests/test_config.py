import configparser
import io
import json
import ntpath
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import src.configuration.config as config_module
from src.configuration.config import Configuration
from src.core.model import Model
from src.domain.mod import Mod
from src.globals import data
from src.gui.main_widget import CustomMainWidget
from src.util.util import normalizePath, reconfigureGamePath


class ConfigurationPersistenceTests(unittest.TestCase):
    @contextmanager
    def environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            documents = root / 'Documents'
            documents.mkdir()
            with patch.object(Configuration, 'write_config'):
                config = Configuration(str(documents), configPath=str(root / 'Manager'))
            yield root, config

    def test_priority_write_preserves_format_and_case_insensitive_access(self):
        for spaced in (False, True):
            with self.subTest(spaced=spaced), self.environment() as (_, config):
                config.priority.read_string(
                    '[modExample]\n'
                    'ENABLED=1\n'
                    'Priority=7\n'
                    'UnknownKEY=value=with:delimiters\n'
                    'Valueless\n'
                    '[modOther]\n'
                    'enabled=0\n'
                    'priority=2\n'
                )
                config.write_priority(space_around_delimiters=spaced).join()
                separator = ' = ' if spaced else '='
                expected = (
                    f'[modExample]\n'
                    f'Enabled{separator}1\n'
                    f'Priority{separator}7\n'
                    f'Unknownkey{separator}value=with:delimiters\n'
                    f'Valueless\n\n'
                    f'[modOther]\n'
                    f'Enabled{separator}0\n'
                    f'Priority{separator}2\n\n'
                )
                self.assertEqual((Path(config.settings) / 'mods.settings').read_text(encoding='utf-8'), expected)
                self.assertEqual(
                    config.priority.options('modExample'), ['enabled', 'priority', 'unknownkey', 'valueless']
                )
                self.assertEqual(config.getPriority('modExample'), '7')
                self.assertEqual(config.priority.get('modExample', 'PRIORITY'), '7')
                config.readPriority()
                self.assertEqual(config.getPriority('modExample'), '7')
                self.assertIsNone(config.priority.get('modExample', 'valueless'))

    def test_priority_refresh_preserves_folder_values_and_last_good_settings(self):
        with self.environment() as (_, config), patch.object(data, 'config', config):
            settings = Path(config.settings) / 'mods.settings'
            mod = Mod(files=['modFirst', 'modSecond'], _priority='42')
            settings.write_text('[modFirst]\nPriority=0\n[modSecond]\nPriority=7\n')
            self.assertTrue(config.readPriority())
            mod.checkPriority()
            self.assertEqual(mod.priority, '-')
            self.assertEqual(config.getPriority('modFirst'), '0')
            self.assertEqual(config.getPriority('modSecond'), '7')

            settings.write_text('[modFirst]\nPriority=0\n[modSecond]\nPriority=0\n')
            self.assertTrue(config.readPriority())
            mod.checkPriority()
            self.assertEqual(mod.priority, '0')
            settings.write_text('invalid settings')
            with patch.object(config_module, 'MessageAlertReadingConfigINI') as alert:
                self.assertFalse(config.readPriority())
                alert.assert_called_once()
            self.assertEqual(config.getPriority('modSecond'), '0')

    def test_priority_refresh_and_write_preserve_literal_percent_values(self):
        with self.environment() as (_, config), patch.object(data, 'config', config):
            settings = Path(config.settings) / 'mods.settings'
            settings.write_text('[modExample]\nPriority=7\nLabel=100%\n')
            self.assertTrue(config.readPriority())
            self.assertTrue(config.readPriority())
            mod = Mod(files=['modExample'])
            mod.checkPriority()
            self.assertEqual(mod.priority, '7')
            mod.priority = '8'
            config.write_priority().join()
            self.assertIn('Label=100%', settings.read_text())

    def test_watcher_suppresses_refresh_for_350_ms_after_priority_write(self):
        with (
            self.environment() as (_, config),
            patch.object(data, 'config', config),
            patch.object(config_module, 'time') as clock,
        ):
            widget = Mock()
            clock.monotonic.return_value = 0.0
            config.setPriority('modExample', '7')
            config.write_priority().join()
            clock.monotonic.return_value = 0.349
            CustomMainWidget.onModsSettingsChanged(widget)
            widget.refreshLoadOrder.assert_not_called()

            config.write_priority().join()
            clock.monotonic.return_value = 0.350
            CustomMainWidget.onModsSettingsChanged(widget)
            widget.refreshLoadOrder.assert_called_once_with()

    def test_refresh_does_not_discard_pending_priority_edits(self):
        with self.environment() as (_, config):
            for value in ('7', '9'):
                config.setPriority('modExample', value)
                self.assertFalse(config.readPriority())
                config.write_priority().join()
                self.assertTrue(config.readPriority())
                self.assertEqual(config.getPriority('modExample'), value)

    def test_priority_write_preserves_inherited_defaults(self):
        with self.environment() as (_, config):
            config.priority.read_string('[DEFAULT]\nenabled=1\n[modExample]\npriority=7\n')
            config.write_priority().join()
            contents = (Path(config.settings) / 'mods.settings').read_text(encoding='utf-8')
            self.assertEqual(contents, '[DEFAULT]\nenabled=1\n\n[modExample]\nPriority=7\nEnabled=1\n\n')
            self.assertEqual(config.priority.defaults(), {'enabled': '1'})

    def test_write_snapshots_are_independent_and_skip_unchanged_files(self):
        with self.environment() as (_, first), self.environment() as (_, second):
            for config, value in ((first, 'first'), (second, 'second')):
                self.assertIsNone(config.configLastWritten)
                self.assertIsNone(config.priorityLastWritten)
                config.config['TEST'] = {'value': value}
                config.setPriority('modExample', '7')
                config.write_config().join()
                config.write_priority().join()
                self.assertEqual(config.configLastWritten, config.config)
                self.assertEqual(config.priorityLastWritten, config.priority)
                self.assertIsNot(config.configLastWritten, config.config)
                self.assertIsNot(config.priorityLastWritten, config.priority)

            first.config.set('TEST', 'value', 'updated')
            first.setPriority('modExample', '9')
            self.assertNotEqual(first.configLastWritten, first.config)
            self.assertNotEqual(first.priorityLastWritten, first.priority)
            self.assertEqual(second.configLastWritten, second.config)
            self.assertEqual(second.priorityLastWritten, second.priority)
            with patch.object(config_module.util, 'atomicWrite', wraps=config_module.util.atomicWrite) as write:
                second.write_config().join()
                second.write_priority().join()
                write.assert_not_called()
                first.write_config().join()
                first.write_priority().join()
                self.assertEqual(write.call_count, 2)
            self.assertIn('value=updated', (Path(first.configuration) / 'config.ini').read_text(encoding='utf-8'))
            self.assertIn('Priority=9', (Path(first.settings) / 'mods.settings').read_text(encoding='utf-8'))
            self.assertEqual(second.get('TEST', 'value'), 'second')
            self.assertEqual(second.getPriority('modExample'), '7')


class ConfigurationPathTests(unittest.TestCase):
    def test_failed_windows_documents_lookup_does_not_use_working_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            documents = Path(temporary) / "Documents"
            documents.mkdir()
            shell = Mock()
            for result in (-1, 0):
                with (
                    self.subTest(result=result),
                    patch("sys.platform", "win32"),
                    patch("ctypes.windll", shell, create=True),
                    patch.object(config_module.util.QStandardPaths, "writableLocation", return_value=str(documents)),
                    patch.object(config_module.util, "QFileDialog") as dialog,
                    patch("sys.stderr", new_callable=io.StringIO) as errors,
                ):
                    shell.shell32.SHGetFolderPathW.return_value = result
                    self.assertEqual(config_module.util.getDocumentsFolder(), str(documents))
                    self.assertIn("Could not resolve", errors.getvalue())
                    dialog.assert_not_called()

    def test_removed_onedrive_documents_are_redetected_and_override_is_preserved(self):
        for saved_exists in (False, True):
            for override in (False, True):
                with (
                    self.subTest(saved_exists=saved_exists, override=override),
                    tempfile.TemporaryDirectory() as temporary,
                    patch.object(Configuration, "write_config"),
                ):
                    root = Path(temporary)
                    saved = root / "OneDrive/Documents"
                    local = root / "Documents"
                    manager = root / "Manager"
                    local.mkdir()
                    manager.mkdir()
                    if saved_exists:
                        saved.mkdir(parents=True)
                    (local / "The Witcher 3").mkdir()
                    (local / "The Witcher 3/mods.settings").write_text("[modLocal]\nEnabled=1\nPriority=7\n")
                    (manager / "config.ini").write_text(f"[PATHS]\ndocuments={saved.as_posix()}\n")
                    with patch.object(config_module.util, "getDocumentsFolder", return_value=str(local)) as detect:
                        config = Configuration(str(local) if override else "", configPath=str(manager))
                        if saved_exists and not override:
                            self.assertEqual(config.documents, saved.as_posix())
                            detect.assert_not_called()
                        else:
                            self.assertEqual(config.documents, str(local))
                            self.assertEqual(Path(config.settings), local / "The Witcher 3")
                            self.assertEqual(config.getPriority("modLocal"), "7")
                            self.assertEqual(config.get("PATHS", "documents"), str(local))
                            self.assertEqual(detect.call_count, int(not override))

    def test_documents_file_is_not_accepted_as_a_directory(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(Configuration, "write_config"):
            root = Path(temporary)
            invalid = root / "not-a-directory"
            invalid.touch()
            documents = root / "Documents"
            documents.mkdir()
            manager = root / "Manager"
            manager.mkdir()
            (manager / "config.ini").write_text(f"[PATHS]\ndocuments={invalid.as_posix()}\n")
            with patch.object(config_module.util, "getDocumentsFolder", return_value=str(documents)):
                config = Configuration(str(invalid), configPath=str(manager))
            self.assertEqual(config.documents, str(documents))
            self.assertTrue(invalid.is_file())

    def test_xbox_content_wrapper_resolves_to_actual_game_root(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(Configuration, "write_config"):
            wrapper = Path(temporary) / "XboxGames/The Witcher 3"
            game = wrapper / "Content"
            (game / "content").mkdir(parents=True)
            executable = game / "bin/x64_dx12/witcher3.exe"
            executable.parent.mkdir(parents=True)
            executable.touch()
            # A wrapper's launcher must never be selected as the game's executable.
            (game / "GameLaunchHelper.exe").touch()
            self.assertEqual(Configuration.getCorrectGamePath(str(wrapper)), executable.as_posix())
            self.assertEqual(Configuration.getCorrectGamePath(str(game)), executable.as_posix())
            self.assertEqual(Configuration.getCorrectGamePath(str(executable)), executable.as_posix())
            config = Configuration.__new__(Configuration)
            config.config = configparser.ConfigParser()
            config.gameexe = str(wrapper)
            self.assertEqual(config.game, game.as_posix())
            self.assertEqual(config.graphicsapi, "dx12")
            self.assertEqual(config.usersettings, "dx12user.settings")
            self.assertEqual(config.mods, str(game / "Mods"))
            self.assertEqual(config.dlc, str(game / "DLC"))
            self.assertFalse((wrapper / "Mods").exists())
            self.assertFalse((wrapper / "DLC").exists())
            native_isdir = os.path.isdir

            def case_sensitive_isdir(filename):
                if str(filename) == str(wrapper / "content"):
                    return False
                return native_isdir(filename)

            with patch.object(config_module.path, "isdir", side_effect=case_sensitive_isdir):
                self.assertEqual(Configuration.getCorrectGamePath(str(wrapper)), executable.as_posix())

    def test_config_and_priority_writes_preserve_file_links(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            documents = root / 'Documents'
            documents.mkdir()
            with patch.object(Configuration, 'write_config'):
                config = Configuration(str(documents), configPath=str(root / 'Manager'))
            targets = []
            for folder, filename in ((config.configuration, 'config.ini'), (config.settings, 'mods.settings')):
                target = root / filename
                target.write_text('')
                link = Path(folder) / filename
                try:
                    link.symlink_to(target)
                except OSError as error:
                    self.skipTest(f'Symbolic links unavailable: {error}')
                targets.append((link, target))
            config.config['TEST'] = {'value': 'updated'}
            config.priority['modExample'] = {'priority': '7'}
            config.write_config().join()
            config.write_priority().join()
            for link, target in targets:
                self.assertTrue(link.is_symlink())
                self.assertTrue(target.read_text())
            self.assertIn('value=updated', targets[0][1].read_text())
            self.assertIn('Priority=7', targets[1][1].read_text())

    def test_unconfigured_game_properties(self):
        config = Configuration.__new__(Configuration)
        config.config = configparser.ConfigParser()
        for value in (None, ''):
            with self.subTest(value=value):
                if value is not None:
                    config.config['PATHS'] = {'gameexe': value}
                self.assertEqual(config.game, '')
                self.assertEqual(config.graphicsapi, 'dx11')
                self.assertEqual(Configuration.getCorrectGamePath(value), '')

    def test_relative_game_path_is_effectively_absolute_without_changing_preference(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'game/content').mkdir(parents=True)
            executable = root / 'game/bin/x64/witcher3.exe'
            executable.parent.mkdir(parents=True)
            executable.touch()
            previous = os.getcwd()
            try:
                os.chdir(root)
                relative = 'game/bin/x64/witcher3.exe'
                config = Configuration.__new__(Configuration)
                config.config = configparser.ConfigParser()
                config.config['PATHS'] = {'gameexe': relative}
                expected = normalizePath(os.path.abspath(relative))
                self.assertEqual(config.gameexe, expected)
                self.assertEqual(Configuration.getCorrectGamePath(relative), expected)
                self.assertTrue(os.path.isabs(config.game))
                self.assertEqual(config.get('PATHS', 'gameexe'), relative)
            finally:
                os.chdir(previous)

    def test_supported_layouts_preserve_selected_executable(self):
        for directories in (('x64',), ('x64', 'x64_dx12'), ('x64_dx12',)):
            with self.subTest(directories=directories), tempfile.TemporaryDirectory() as root:
                os.makedirs(os.path.join(root, 'content'))
                for directory in directories:
                    exe = os.path.join(root, 'bin', directory, 'witcher3.exe')
                    os.makedirs(os.path.dirname(exe))
                    with open(exe, 'w', encoding='utf-8'):
                        pass
                    self.assertEqual(Configuration.getCorrectGamePath(exe), normalizePath(exe))
                    self.assertEqual(Configuration.getGameRoot(exe), normalizePath(root))

    def test_case_variant_executable_selection_and_edition_agree(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'content').mkdir()
            executable = root / 'bin/x64_dx12/Witcher3.exe'
            executable.parent.mkdir(parents=True)
            executable.touch()
            config = Configuration.__new__(Configuration)
            config.config = configparser.ConfigParser()
            config.config['PATHS'] = {'gameexe': str(executable)}
            native_isfile = os.path.isfile

            def case_sensitive_isfile(filename):
                return native_isfile(filename) and os.path.basename(filename) in os.listdir(os.path.dirname(filename))

            with patch.object(config_module.path, 'isfile', side_effect=case_sensitive_isfile):
                self.assertEqual(Configuration.getCorrectGamePath(str(root)), normalizePath(str(executable)))
                self.assertEqual(config.gameversion, 're')
                self.assertEqual(config.graphicsapi, 'dx12')
                (root / 'bin/x64').mkdir()
                self.assertEqual(config.gameversion, 're')
                (root / 'bin/x64/WITCHER3.EXE').touch()
                self.assertEqual(config.gameversion, 'ng')

    def test_game_root_accepts_windows_normalized_paths(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, 'content'))
            exe = os.path.join(root, 'bin', 'x64_dx12', 'witcher3.exe')
            os.makedirs(os.path.dirname(exe))
            Path(exe).touch()
            with (
                patch.object(config_module.path, "normcase", ntpath.normcase),
                patch.object(config_module.path, "commonpath", ntpath.commonpath),
            ):
                self.assertEqual(Configuration.getGameRoot(exe), normalizePath(root))

    def test_game_version_falls_back_to_installed_renderers(self):
        for directories, expected in ((("x64",), "og"), (("x64", "x64_dx12"), "ng"), (("x64_dx12",), "re")):
            with self.subTest(directories=directories), tempfile.TemporaryDirectory() as root:
                os.makedirs(os.path.join(root, 'content'))
                for directory in directories:
                    exe = os.path.join(root, 'bin', directory, 'witcher3.exe')
                    os.makedirs(os.path.dirname(exe))
                    with open(exe, 'w', encoding='utf-8'):
                        pass
                config = Configuration.__new__(Configuration)
                config.config = configparser.ConfigParser()
                config.config["PATHS"] = {"gameexe": os.path.join(root, "bin", directories[0], "witcher3.exe")}
                self.assertEqual(config.gameversion, expected)

    def test_edition_and_store_use_launcher_metadata(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, 'content'))
            exe = os.path.join(root, 'bin', 'x64_dx12', 'witcher3.exe')
            os.makedirs(os.path.dirname(exe))
            with open(exe, 'w', encoding='utf-8'):
                pass
            config = Configuration.__new__(Configuration)
            config.config = configparser.ConfigParser()
            config.config['PATHS'] = {'gameexe': exe}
            self.assertEqual(config.gameversion, 're')
            self.assertFalse(config.steam)
            for store in ('steam', 'gog'):
                with self.subTest(store=store):
                    with open(os.path.join(root, 'launcher-configuration.json'), 'w', encoding='utf-8') as file:
                        json.dump(
                            {"gameId": "witcher3", "platform": store, "editions": [{"name": "remasteredEdition"}]}, file
                        )
                    self.assertEqual(config.gameversion, 're')
                    self.assertEqual(config.steam, store == 'steam')
                    self.assertEqual(config.usersettings, 'dx12user.settings')

    def test_graphics_api_uses_executable_directory_only(self):
        config = Configuration.__new__(Configuration)
        config.config = configparser.ConfigParser()
        for exe, expected in (
            ('/games/x64_dx12 backup/bin/x64/witcher3.exe', 'dx11'),
            ("C:\\Games\\bin\\X64_DX12\\WITCHER3.EXE", "dx12"),
        ):
            with self.subTest(exe=exe):
                config.config['PATHS'] = {'gameexe': exe}
                self.assertEqual(config.graphicsapi, expected)

    def test_invalid_launcher_metadata_falls_back_to_installed_executables(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'content').mkdir()
            exe = root / 'bin/x64_dx12/witcher3.exe'
            exe.parent.mkdir(parents=True)
            exe.touch()
            config = Configuration.__new__(Configuration)
            config.config = configparser.ConfigParser()
            config.config['PATHS'] = {'gameexe': str(exe)}
            for text in (
                "{",
                "null",
                "[]",
                '{"gameId":"other","platform":"steam"}',
                '{"gameId":"witcher3","editions":null}',
            ):
                with self.subTest(text=text):
                    (root / 'launcher-configuration.json').write_text(text, encoding='utf-8')
                    self.assertEqual(config.gameversion, 're')
                    self.assertFalse(config.steam)

    def test_legacy_steam_manifest_fallback_respects_explicit_store(self):
        with tempfile.TemporaryDirectory() as temporary:
            steamapps = Path(temporary)
            root = steamapps / 'common/The Witcher 3'
            (root / 'content').mkdir(parents=True)
            exe = root / 'bin/x64/witcher3.exe'
            exe.parent.mkdir(parents=True)
            exe.touch()
            (steamapps / 'appmanifest_292030.acf').touch()
            config = Configuration.__new__(Configuration)
            config.config = configparser.ConfigParser()
            config.config['PATHS'] = {'gameexe': str(exe)}
            self.assertTrue(config.steam)
            (root / "launcher-configuration.json").write_text(
                '{"gameId":"witcher3","platform":"gog"}', encoding="utf-8"
            )
            self.assertFalse(config.steam)

    def test_gog_installation_markers_override_steam_launcher_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'content').mkdir()
            exe = root / 'bin/x64_dx12/witcher3.exe'
            exe.parent.mkdir(parents=True)
            exe.touch()
            config = Configuration.__new__(Configuration)
            config.config = configparser.ConfigParser()
            config.config['PATHS'] = {'gameexe': str(exe)}
            (root / 'launcher-configuration.json').write_text(
                '{"gameId":"witcher3","platform":"steam","editions":[{"name":"remasteredEdition"}]}'
            )
            self.assertTrue(config.steam)
            marker = root / 'goggame-1495134320.info'
            marker.write_text('{}')
            self.assertFalse(config.steam)
            self.assertEqual(config.gameversion, 're')
            marker.unlink()
            self.assertTrue(config.steam)

    def test_fresh_configuration_and_game_path_override(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(Configuration, 'write_config'):
            root = Path(temporary)
            documents = root / 'Documents'
            documents.mkdir()
            game = root / 'Game'
            (game / 'content').mkdir(parents=True)
            exe = game / 'bin/x64_dx12/witcher3.exe'
            exe.parent.mkdir(parents=True)
            exe.touch()
            config = Configuration(str(documents), configPath=str(root / 'Manager'))
            self.assertEqual(config.game, '')
            for selected in (game, exe):
                with self.subTest(selected=selected):
                    config = Configuration(str(documents), str(selected), str(root / 'Manager'))
                    self.assertEqual(config.gameexe, exe.as_posix())
                    self.assertEqual(config.game, game.as_posix())

    def test_changing_game_path_invalidates_cached_mod_and_dlc_paths(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(Configuration, 'write_config'):
            config = Configuration.__new__(Configuration)
            config.config = configparser.ConfigParser()
            for name in ('Old Game', 'New Game'):
                root = Path(temporary) / name
                (root / 'content').mkdir(parents=True)
                exe = root / 'bin/x64_dx12/witcher3.exe'
                exe.parent.mkdir(parents=True)
                exe.touch()
                config.gameexe = str(exe)
                self.assertEqual(config.mods, str(root / 'Mods'))
                self.assertEqual(config.dlc, str(root / 'DLC'))
            exe.unlink()
            self.assertEqual(config.game, '')
            self.assertEqual(Configuration.getCorrectGamePath(config.gameexe), '')

    def test_fresh_game_dialog_can_be_canceled_or_select_dx12(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(Configuration, 'write_config'):
            root = Path(temporary)
            (root / 'content').mkdir()
            exe = root / 'bin/x64_dx12/witcher3.exe'
            exe.parent.mkdir(parents=True)
            exe.touch()
            config = Configuration.__new__(Configuration)
            config.config = configparser.ConfigParser()
            with (
                patch("src.globals.data.config", config),
                patch("src.gui.alerts.MessageNotConfigured"),
                patch("src.util.util.QFileDialog") as dialog,
            ):
                dialog.return_value.exec.return_value = False
                self.assertFalse(reconfigureGamePath())
                self.assertIsNone(config.gameexe)
                dialog.return_value.exec.return_value = True
                dialog.return_value.selectedFiles.return_value = [str(exe)]
                self.assertTrue(reconfigureGamePath())
                self.assertEqual(config.gameexe, exe.as_posix())

    def test_rejects_unrelated_paths_inside_installation(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, 'content'))
            exe = os.path.join(root, 'bin', 'x64_dx12', 'witcher3.exe')
            os.makedirs(os.path.dirname(exe))
            with open(exe, 'w', encoding='utf-8'):
                pass
            unrelated = os.path.join(root, 'Mods', 'witcher3.exe')
            os.makedirs(os.path.dirname(unrelated))
            with open(unrelated, 'w', encoding='utf-8'):
                pass
            for selected in (os.path.join(root, 'missing'), unrelated):
                with self.subTest(selected=selected):
                    self.assertEqual(Configuration.getCorrectGamePath(selected), '')

    def test_rejects_game_paths_resolving_outside_installation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "The Witcher 3"
            outside = Path(temporary) / "Outside"
            outside.mkdir()

            for escaped_part in ("content", "executable"):
                with self.subTest(escaped_part=escaped_part):
                    game = root / escaped_part
                    game.mkdir(parents=True)
                    content = game / "content"
                    exe = game / "bin/x64_dx12/witcher3.exe"
                    exe.parent.mkdir(parents=True)
                    if escaped_part == "content":
                        content.symlink_to(outside, target_is_directory=True)
                        exe.touch()
                    else:
                        content.mkdir()
                        external_exe = outside / "witcher3.exe"
                        external_exe.touch()
                        exe.symlink_to(external_exe)

                    self.assertEqual(Configuration.getGameRoot(str(exe)), "")
                    self.assertEqual(Configuration.getCorrectGamePath(str(game)), "")

    def test_game_root_uses_platform_case_rules_for_resolved_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "content").mkdir()
            exe = root / "bin/x64_dx12/witcher3.exe"
            exe.parent.mkdir(parents=True)
            exe.touch()

            realpath = os.path.realpath
            resolved_root = realpath(root)
            with (
                patch(
                    "src.configuration.config.path.realpath",
                    side_effect=lambda value: (
                        resolved_root if realpath(value) == resolved_root else realpath(value).upper()
                    ),
                ),
                patch("src.configuration.config.path.normcase", side_effect=lambda value: value.lower()),
                patch("src.configuration.config.path.commonpath", side_effect=ntpath.commonpath),
            ):
                self.assertEqual(Configuration.getGameRoot(str(exe)), normalizePath(str(root)))

    def test_get_correct_game_path_accepts_remastered_dx12_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "The Witcher 3")
            exe = os.path.join(root, "bin", "x64_dx12", "witcher3.exe")
            os.makedirs(os.path.join(root, "content"), exist_ok=True)
            os.makedirs(os.path.dirname(exe), exist_ok=True)
            with open(exe, "w", encoding="utf-8") as handle:
                handle.write("x")

            self.assertEqual(Configuration.getCorrectGamePath(exe), normalizePath(exe))
            self.assertEqual(Configuration.getGameRoot(exe), normalizePath(root))

    def test_get_correct_game_path_accepts_game_directory_for_remastered_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "The Witcher 3")
            exe = os.path.join(root, "bin", "x64_dx12", "witcher3.exe")
            os.makedirs(os.path.join(root, "content"), exist_ok=True)
            os.makedirs(os.path.dirname(exe), exist_ok=True)
            with open(exe, "w", encoding="utf-8") as handle:
                handle.write("x")

            self.assertEqual(Configuration.getCorrectGamePath(root), normalizePath(exe))

    def test_internal_path_case_match_stays_under_its_parent(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary) / "The Witcher 3"
            existing = game / "mods"
            existing.mkdir(parents=True)
            requested = game / "Mods"
            isdir = os.path.isdir

            with patch(
                "src.configuration.config.path.isdir",
                side_effect=lambda value: False if os.fspath(value) == str(requested) else isdir(value),
            ):
                self.assertEqual(Configuration.verifyInternalPath(str(requested)), str(existing))


class ConfigurationUpgradeTests(unittest.TestCase):
    def assert_remastered_upgrade(self, edition, renderer):
        with tempfile.TemporaryDirectory() as temporary, patch.object(Configuration, 'write_config') as write_config:
            root = Path(temporary)
            game = root / 'The Witcher 3'
            documents = root / 'Documents'
            manager = root / 'Manager'
            documents.mkdir()
            manager.mkdir()
            (game / 'content').mkdir(parents=True)
            dx11 = game / 'bin/x64/witcher3.exe'
            dx12 = game / 'bin/x64_dx12/witcher3.exe'
            dx11.parent.mkdir(parents=True)
            dx11.touch()
            if edition == 'ng':
                dx12.parent.mkdir()
                dx12.touch()
                (game / "launcher-configuration.json").write_text(
                    json.dumps({"gameId": "witcher3", "platform": "steam", "editions": []}), encoding="utf-8"
                )

            selected = dx11 if renderer == 'dx11' else dx12
            saved = configparser.ConfigParser()
            saved["PATHS"] = {"gameexe": selected.as_posix(), "documents": str(documents), "scriptmerger": ""}
            saved['SETTINGS'] = {'AllowPopups': '1', 'language': 'English.qm'}
            saved['TOOLBAR'] = {}
            config_file = manager / 'config.ini'
            with config_file.open('w', encoding='utf-8') as file:
                saved.write(file)
            original_bytes = config_file.read_bytes()
            config = Configuration(configPath=str(manager))
            self.assertEqual(config.gameversion, edition)
            self.assertEqual(config.graphicsapi, renderer)
            self.assertEqual(config.gameexe, selected.as_posix())
            self.assertEqual(config.usersettings, "user.settings" if renderer == "dx11" else "dx12user.settings")
            self.assertEqual(config.mods, str(game / 'Mods'))
            self.assertEqual(config.dlc, str(game / 'DLC'))

            dx11.unlink()
            dx11.parent.rmdir()
            dx12.parent.mkdir(exist_ok=True)
            dx12.touch()
            (game / "launcher-configuration.json").write_text(
                json.dumps(
                    {
                        "gameId": "witcher3",
                        "platform": "steam",
                        'editions': [{'name': 'remasteredEdition'}],
                        "executables": [
                            {
                                "description": "DirectX 12",
                                "executable": {"directoryPath": "bin\\x64_dx12", "fileName": "witcher3.exe"},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            for state, current in (("running", config), ("restarted", Configuration(configPath=str(manager)))):
                with self.subTest(state=state):
                    self.assertEqual(current.gameversion, 're')
                    self.assertEqual(current.gameexe, dx12.as_posix())
                    self.assertEqual(current.game, game.as_posix())
                    self.assertEqual(current.graphicsapi, 'dx12')
                    self.assertEqual(current.usersettings, 'dx12user.settings')
                    self.assertTrue(current.steam)
                    self.assertEqual(current.mods, str(game / 'Mods'))
                    self.assertEqual(current.dlc, str(game / 'DLC'))
                    self.assertEqual(Configuration.getCorrectGamePath(current.gameexe), dx12.as_posix())
                    self.assertEqual(current.config, saved)

            dx11.parent.mkdir()
            dx11.touch()
            if edition == 'og':
                dx12.unlink()
                dx12.parent.rmdir()
                (game / 'launcher-configuration.json').unlink()
            else:
                (game / "launcher-configuration.json").write_text(
                    json.dumps({"gameId": "witcher3", "platform": "steam", "editions": []}), encoding="utf-8"
                )
            for state, current in (("running", config), ("restarted", Configuration(configPath=str(manager)))):
                with self.subTest(state=state, phase='rollback'):
                    self.assertEqual(current.gameversion, edition)
                    self.assertEqual(current.gameexe, selected.as_posix())
                    self.assertEqual(current.graphicsapi, renderer)
                    self.assertEqual(
                        current.usersettings, "user.settings" if renderer == "dx11" else "dx12user.settings"
                    )
                    self.assertEqual(current.steam, edition == 'ng')
                    self.assertEqual(current.config, saved)
            self.assertEqual(config_file.read_bytes(), original_bytes)
            write_config.assert_not_called()

    def test_original_upgrades_to_remastered_without_config_changes(self):
        self.assert_remastered_upgrade('og', 'dx11')

    def test_next_gen_dx11_upgrades_to_remastered_without_config_changes(self):
        self.assert_remastered_upgrade('ng', 'dx11')

    def test_next_gen_dx12_upgrades_to_remastered_without_config_changes(self):
        self.assert_remastered_upgrade('ng', 'dx12')

    def test_next_gen_mod_inventory_survives_remastered_upgrade(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(Configuration, 'write_config'):
            root = Path(temporary)
            game = root / "The Witcher 3"
            documents = root / "Documents"
            manager = root / "Manager"
            documents.mkdir()
            manager.mkdir()
            (game / "content").mkdir(parents=True)
            dx11 = game / "bin/x64/witcher3.exe"
            dx12 = game / "bin/x64_dx12/witcher3.exe"
            dx11.parent.mkdir(parents=True)
            dx12.parent.mkdir(parents=True)
            dx11.touch()
            dx12.touch()
            (game / "launcher-configuration.json").write_text(
                json.dumps({"gameId": "witcher3", "platform": "steam", "editions": []}), encoding="utf-8"
            )

            saved = configparser.ConfigParser()
            saved["PATHS"] = {
                "gameexe": dx11.as_posix(),
                "documents": str(documents),
                "scriptmerger": "",
            }
            saved["SETTINGS"] = {"AllowPopups": "1", "language": "English.qm"}
            saved["TOOLBAR"] = {}
            config_file = manager / "config.ini"
            with config_file.open("w", encoding="utf-8") as file:
                saved.write(file)

            next_gen = Configuration(configPath=str(manager))
            with patch.object(data, "config", next_gen):
                model = Model(ignorelock=True)
                model.add("Existing Mod", Mod(_name="Existing Mod", files=["modExisting"]))
            inventory = (manager / "installed.xml").read_bytes()

            dx11.unlink()
            (game / "launcher-configuration.json").write_text(
                json.dumps(
                    {
                        "gameId": "witcher3",
                        "platform": "steam",
                        "editions": [{"name": "remasteredEdition"}],
                    }
                ),
                encoding="utf-8",
            )

            remastered = Configuration(configPath=str(manager))
            with patch.object(data, "config", remastered):
                restored = Model(ignorelock=True)
                self.assertEqual(list(restored.list()), ["Existing Mod"])
                self.assertEqual(restored.get("Existing Mod").files, ["modExisting"])

            self.assertEqual(remastered.gameversion, "re")
            self.assertEqual(remastered.gameexe, dx12.as_posix())
            self.assertEqual(remastered.mods, str(game / "Mods"))
            self.assertEqual(remastered.dlc, str(game / "DLC"))
            self.assertEqual(remastered.get("PATHS", "gameexe"), dx11.as_posix())
            self.assertEqual((manager / "installed.xml").read_bytes(), inventory)

    def test_missing_renderer_does_not_switch_to_another_installation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old_game = root / 'Old Game'
            (old_game / 'content').mkdir(parents=True)
            selected = old_game / 'bin/x64/witcher3.exe'
            selected.parent.mkdir(parents=True)
            selected.touch()
            replacement = root / 'Other Game/bin/x64_dx12/witcher3.exe'
            replacement.parent.mkdir(parents=True)
            replacement.touch()
            (root / 'Other Game/content').mkdir()
            config = Configuration.__new__(Configuration)
            config.config = configparser.ConfigParser()
            config.config['PATHS'] = {'gameexe': selected.as_posix()}
            self.assertEqual(config.game, old_game.as_posix())
            selected.unlink()
            self.assertEqual(config.gameexe, selected.as_posix())
            self.assertEqual(config.game, '')
            self.assertEqual(Configuration.getCorrectGamePath(config.gameexe), '')


if __name__ == "__main__":
    unittest.main()
