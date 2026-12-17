'''Core functionality'''

import os
from dataclasses import dataclass, field
from filecmp import cmp
from os import path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from time import gmtime, strftime
from typing import Any, Callable

from PySide6.QtWidgets import QMessageBox

from src.core.fetcher import (
    containContentFolder,
    fetchMod,
    isBaseIniFile,
    isDlcFolder,
    isLooseNativeFile,
    isModFolder,
    isPlatformIniFile,
)
from src.core.model import Model
from src.core.nxm import NexusFile
from src.domain.mod import Mod
from src.globals import data
from src.globals.constants import translate
from src.gui.alerts import MessageAlertModFromGamePath, MessageOverwrite
from src.util.util import (
    atomicWrite,
    checkInstalledPath,
    checkNativeFilePath,
    copyFolder,
    formatUserError,
    isNativeFilePath,
    nativeFileRelativePath,
    removeDirectory,
    removeInstalledFile,
    renameInstalledPath,
)


@dataclass
class Installer:
    '''Mod Installer'''

    model: Model
    ask: bool = True
    overwrite: QMessageBox.StandardButton = field(default=QMessageBox.StandardButton.No, init=False)

    progress: Callable[[float], Any] = lambda _: None
    output: Callable[[str], Any] = lambda _: None

    def installMod(self, modPath: str, nexus: NexusFile | None = None) -> tuple[bool, int, int]:
        '''Installs mod from given path. If given mod is an archive first extracts it'''

        gamePath = data.getConfig().game
        realModPath = path.realpath(modPath)
        realGamePath = path.realpath(gamePath) if gamePath else ''
        try:
            comparableModPath = path.normcase(realModPath)
            comparableGamePath = path.normcase(realGamePath)
            modFromGamePath = bool(
                comparableGamePath and path.commonpath((comparableModPath, comparableGamePath)) == comparableGamePath
            )
        except ValueError:
            modFromGamePath = False
        if modFromGamePath:
            MessageAlertModFromGamePath(realModPath, realGamePath)
            return False, 0, 0

        installCount = 0
        incompleteCount = 0
        modname = path.split(modPath)[1]
        self.output(translate("MainWindow", "Installing") + " " + Mod.formatName(modname))
        self.progress(0.1)
        mod = None
        result = True
        created: list[tuple[str, bool]] = []
        renamed: list[tuple[str, str]] = []
        extraction = TemporaryDirectory(prefix="tw3mm-")
        try:
            mod, directories, config_files = fetchMod(modPath, extraction.name)
            if len({filename.casefold() for filename in mod.nativefiles}) != len(mod.nativefiles):
                raise ValueError("Multiple variants contain the same native file. Select one variant to install.")
            mod.nativefiles = []

            mod.date = strftime("%Y-%m-%d %H:%M:%S", gmtime())
            # capture Nexus metadata from the original download name before the
            # mod name setter strips the "-<modid>-<version>-<timestamp>" suffix
            mod.applyNexusFilename(modname)
            if nexus:
                mod.modid, mod.version, mod.filetime = nexus.modid, nexus.version, nexus.uploaded
            mod.name = modname
            if not Mod.formatName(mod.name):
                raise ValueError('Mod name must not be empty')

            if not data.getConfig().mods:
                raise Exception(translate("MainWindow", "Mods folder does not exist and could not be created."))
            if not data.getConfig().dlc:
                raise Exception(translate("MainWindow", "DLC folder does not exist and could not be created."))

            keep_disabled = any(not installed.enabled and installed.name == mod.name for installed in self.model.all())
            previous = next((installed for installed in self.model.all() if installed.name == mod.name), None)
            mod.enabled = not keep_disabled

            self.progress(0.2)
            incomplete = False
            copied_config = False
            skipped_overwrite = False

            for index, directory in enumerate(directories):
                root, name = path.split(directory)
                _, parent = path.split(root)
                modfolder = isModFolder(name, parent)
                dlcfolder = isDlcFolder(name, parent)
                basepath = data.getConfig().mods if modfolder else (data.getConfig().dlc if dlcfolder else None)
                if basepath is not None:
                    installed_name = "~" + name if modfolder and keep_disabled else name
                    datapath = path.join(basepath, installed_name)
                    if modfolder:
                        other_name = name if keep_disabled else "~" + name
                        if path.lexists(path.join(basepath, other_name)):
                            raise FileExistsError(
                                f"Cannot install '{name}': conflicting status folder '{other_name}' already exists"
                            )
                    if path.lexists(datapath):
                        if not self.confirmOverwrite(
                            name, translate("MainWindow", "Mod") if modfolder else translate("MainWindow", "DLC")
                        ):
                            self.output(translate("MainWindow", "Skipped") + " " + datapath)
                            skipped_overwrite = True
                            owned = previous.files if previous and modfolder else previous.dlcs if previous else []
                            entries = mod.files if modfolder else mod.dlcs
                            prior = next(
                                (entry for entry in owned if path.normcase(entry) == path.normcase(name)), None
                            )
                            if prior is None:
                                # Only discard this occurrence; an earlier variant may have been installed.
                                entries.remove(name)
                            else:
                                entries[entries.index(name)] = prior
                            continue
                    if not path.lexists(datapath):
                        created.append((datapath, True))
                    if dlcfolder and keep_disabled:
                        copyFolder(directory, datapath, disableFiles=True)
                    else:
                        copyFolder(directory, datapath)
                    self.output(translate("MainWindow", "Installed") + " " + datapath)
                    installCount += 1
                elif containContentFolder(directory):
                    incomplete = True
                    try:
                        ddir = path.relpath(directory, extraction.name)
                    except ValueError as error:
                        self.output(formatUserError(error))
                        ddir = directory
                    self.output(
                        translate(
                            "MainWindow", "Detected data folder but could not recognize it as part of a mod or dlc: "
                        )
                        + f"{ddir}"
                    )
                    self.output(
                        translate(
                            "MainWindow",
                            "  Some manual installation may be required, please check the mod to make sure.",
                        )
                    )
                self.progress(0.2 + (0.5 / len(directories)) * (index + 1))

            mod.files = list(dict.fromkeys(mod.files))
            mod.dlcs = list(dict.fromkeys(mod.dlcs))
            for config_file in config_files:
                directory, name = path.split(config_file)
                native = nativeFileRelativePath(config_file)
                if isNativeFilePath(native):
                    copied, omitted = self.installNativeFile(config_file, native, mod, previous, created, renamed)
                    skipped_overwrite |= omitted
                    installCount += int(copied)
                    incomplete |= omitted
                    continue
                if native or isLooseNativeFile(name):
                    incomplete = True
                    self.output(
                        translate("MainWindow", "Manual installation required for unsupported native file: ")
                        + config_file
                    )
                    continue
                if isPlatformIniFile(directory, name):
                    incomplete = True
                    self.output(
                        translate("MainWindow", "Manual installation required for unsupported configuration file: ")
                        + config_file
                    )
                    continue
                base_ini = isBaseIniFile(directory, name)
                destination_directory = checkInstalledPath(
                    path.join(gamePath, 'bin', 'config', 'base') if base_ini else data.getConfig().menu,
                    modDirectory=False,
                )
                if not base_ini and not Mod.isProtectedMenu(name):
                    other_name = name if keep_disabled else name + '.disabled'
                    if path.lexists(path.join(destination_directory, other_name)):
                        raise FileExistsError(
                            f"Cannot install '{name}': conflicting status file '{other_name}' already exists"
                        )
                    if keep_disabled:
                        name += '.disabled'
                target = checkInstalledPath(path.join(destination_directory, name), modDirectory=False)
                os.makedirs(destination_directory, exist_ok=True)
                if not path.lexists(target):
                    created.append((target, False))
                with open(config_file, 'rb') as source, atomicWrite(target, 'wb') as destination:
                    copyfileobj(source, destination)
                copied_config = True

            self.progress(0.8)

            if previous and skipped_overwrite and not installCount and not copied_config:
                return True, 0, int(incomplete)
            if not mod.files and not mod.dlcs and not mod.menus and not mod.inis and not mod.nativefiles:
                if incomplete:
                    return False, 0, 1
                if directories:
                    return True, 0, int(incomplete)
                raise Exception('No data found in ' + "'" + mod.name + "'")
            if previous:
                mod.nativefiles = list(dict.fromkeys([*previous.nativefiles, *mod.nativefiles]))

            try:
                if not keep_disabled:
                    mod.installMenus()
            except Exception as err:
                incomplete = True
                self.output(formatUserError(err))
                self.output(
                    translate("MainWindow", "Note: Additions to ")
                    + translate("MainWindow", "menu xml files")
                    + translate("MainWindow", " could not be automatically installed.")
                )
            try:
                if not keep_disabled:
                    mod.installXmlKeys()
            except Exception as err:
                incomplete = True
                self.output(formatUserError(err))
                self.output(
                    translate("MainWindow", "Note: Additions to ")
                    + "input.xml"
                    + translate("MainWindow", " could not be automatically installed.")
                )
            try:
                added, skipped = mod.installInputKeys()
                self.output(
                    translate("MainWindow", "Added")
                    + f" {added} "
                    + translate("MainWindow", "input keys")
                    + (f" ({translate('MainWindow', 'skipped')} {skipped})" if skipped > 0 else "")
                )
            except Exception as err:
                incomplete = True
                self.output(formatUserError(err))
                self.output(
                    translate("MainWindow", "Note: Additions to ")
                    + "input.settings"
                    + translate("MainWindow", " could not be automatically installed.")
                )
            try:
                mod.installUserSettings()
            except Exception as err:
                incomplete = True
                self.output(formatUserError(err))
                self.output(
                    translate("MainWindow", "Note: Additions to ")
                    + "user.settings"
                    + translate("MainWindow", " could not be automatically installed.")
                )
            mod.checkPriority()

            if incomplete:
                incompleteCount += 1

            if mod.readmes:
                self.output(translate("MainWindow", "Detected one or more README files."))
                self.output(
                    translate(
                        "MainWindow",
                        "  Some manual configuration may be required, please read the readme to make sure.",
                    )
                )

            self.progress(0.9)
            exists = False
            for installed in self.model.all():
                if mod.files == installed.files and mod.name == installed.name:
                    installed.usersettings = mod.usersettings
                    installed.hidden = mod.hidden
                    installed.xmlkeys = mod.xmlkeys
                    installed.dlcs = mod.dlcs
                    installed.date = mod.date
                    installed.menus = mod.menus
                    installed.inis = mod.inis
                    installed.nativefiles = mod.nativefiles
                    installed.inputsettings = mod.inputsettings
                    installed.readmes = mod.readmes
                    # refresh Nexus metadata when reinstalling/updating a mod
                    if mod.modid:
                        installed.modid = mod.modid
                    installed.version = mod.version
                    installed.filetime = mod.filetime
                    installed.resetUpdateCheck()
                    exists = True
                    break
            if not exists:
                self.model.add(mod.name, mod)

            self.progress(1.0)
            result = True
        except Exception as err:
            self.output(formatUserError(err))
            for target, is_directory in reversed(created):
                try:
                    if path.lexists(target):
                        if is_directory:
                            removeDirectory(target)
                        else:
                            removeInstalledFile(target)
                except (OSError, ValueError) as cleanup_error:
                    self.output(
                        translate("MainWindow", "Could not remove partially installed path: ")
                        + target
                        + "\n"
                        + formatUserError(cleanup_error)
                    )
            for source_path, destination_path in reversed(renamed):
                try:
                    renameInstalledPath(destination_path, source_path, modDirectory=False)
                except (OSError, ValueError) as cleanup_error:
                    self.output(
                        translate("MainWindow", "Could not restore native file: ")
                        + destination_path
                        + "\n"
                        + formatUserError(cleanup_error)
                    )
            result = False
            installCount = 0
        finally:
            extraction.cleanup()
        return result, installCount, incompleteCount

    def confirmOverwrite(self, name: str, category: str) -> bool:
        if self.ask:
            self.overwrite = MessageOverwrite(name, category)
        if self.overwrite in (QMessageBox.StandardButton.YesToAll, QMessageBox.StandardButton.NoToAll):
            self.ask = False
        return self.overwrite in (QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.YesToAll)

    def installNativeFile(
        self,
        source: str,
        relative: str,
        mod: Mod,
        previous: Mod | None,
        created: list[tuple[str, bool]],
        renamed: list[tuple[str, str]],
    ) -> tuple[bool, bool]:
        owners = []
        for other in self.model.all():
            match = next((file for file in other.nativefiles if file.casefold() == relative.casefold()), None)
            if match is not None:
                relative = match
                if other.name != mod.name:
                    owners.append(other)
        shared_active = any(other.enabled for other in owners)
        active = mod.enabled or shared_active
        target = checkNativeFilePath(relative, enabled=active)
        opposite = checkNativeFilePath(relative, enabled=not active)
        exists = path.lexists(target)
        opposite_exists = path.lexists(opposite)
        owned = previous is not None and relative in previous.nativefiles
        identical = False
        if opposite_exists and (exists or not (owners or owned)):
            raise FileExistsError(f"Cannot install '{relative}': conflicting status file '{opposite}' already exists")
        current = opposite if opposite_exists else target
        if exists or opposite_exists:
            if not path.isfile(current) or path.islink(current):
                raise ValueError(f"Refusing to replace non-regular native file '{current}'")
            identical = cmp(source, current, shallow=False)
            if not mod.enabled and shared_active and not identical:
                self.output(translate("MainWindow", "Skipped update to native file used by an enabled mod: ") + current)
                return False, True
            if not (owners and identical) and not self.confirmOverwrite(relative, translate("MainWindow", "File")):
                self.output(translate("MainWindow", "Skipped") + " " + current)
                return False, True
        if opposite_exists:
            renameInstalledPath(opposite, target, modDirectory=False)
            renamed.append((opposite, target))
        if not (owners and (exists or opposite_exists) and identical):
            os.makedirs(path.dirname(target), exist_ok=True)
            if not (exists or opposite_exists):
                created.append((target, False))
            with open(source, "rb") as payload, atomicWrite(target, "wb") as destination:
                copyfileobj(payload, destination)
        mod.nativefiles.append(relative)
        self.output(translate("MainWindow", "Installed") + " " + target)
        return True, False

    def uninstallMod(self, mod: Mod) -> bool:
        '''Uninstalls given mod'''
        try:
            self.output(translate("MainWindow", "Uninstalling") + " " + mod.name)
            if mod.enabled:
                mod.uninstallMenus()
                mod.uninstallXmlKeys()
            else:
                mod.restoreProtectedMenus()
            mod.uninstallUserSettings()
            self.removeModMenus(mod)
            for ini in mod.inis:
                self.output(
                    translate("MainWindow", "Note: Additions to ")
                    + ini
                    + translate("MainWindow", " will not be removed.")
                )
            self.removeModDlcs(mod)
            self.removeModData(mod)
            self.removeModNativeFiles(mod)
            self.model.remove(mod.name)
            return True
        except Exception as err:
            self.output(formatUserError(err))
            return False

    def reinstallMod(self, mod: Mod) -> tuple[bool, bool]:
        try:
            self.output(translate("MainWindow", "Reinstalling") + " " + mod.name)
            incomplete = False
            if not mod.enabled:
                failed_additions = mod.enable(self.model.all())
                if failed_additions:
                    incomplete = True
                    for i in failed_additions:
                        self.output(
                            translate("MainWindow", "Note: Additions to ")
                            + i
                            + translate("MainWindow", " could not be automatically installed.")
                        )
            mod.uninstallUserSettings()
            try:
                mod.installUserSettings()
            except Exception as err:
                incomplete = True
                self.output(formatUserError(err))
                self.output(
                    translate("MainWindow", "Note: Additions to ")
                    + "user.settings"
                    + translate("MainWindow", " could not be automatically installed.")
                )
            mod.uninstallXmlKeys()
            try:
                mod.installXmlKeys()
            except Exception as err:
                incomplete = True
                self.output(formatUserError(err))
                self.output(
                    translate("MainWindow", "Note: Additions to ")
                    + "input.xml"
                    + translate("MainWindow", " could not be automatically installed.")
                )
            mod.uninstallMenus()
            try:
                mod.installMenus()
            except Exception as err:
                incomplete = True
                self.output(formatUserError(err))
                self.output(
                    translate("MainWindow", "Note: Additions to ")
                    + translate("MainWindow", "menu xml files")
                    + translate("MainWindow", " could not be automatically installed.")
                )
            try:
                added, skipped = mod.installInputKeys()
                self.output(
                    translate("MainWindow", "Added")
                    + f" {added} "
                    + translate("MainWindow", "input keys")
                    + (f" ({translate('MainWindow', 'skipped')} {skipped})" if skipped > 0 else "")
                )
            except Exception as err:
                incomplete = True
                self.output(formatUserError(err))
                self.output(
                    translate("MainWindow", "Note: Additions to ")
                    + "input.settings"
                    + translate("MainWindow", " could not be automatically installed.")
                )
            # TODO: re-fetch and copy xml files
            return (True, incomplete)
        except Exception as err:
            self.output(formatUserError(err))
            return (False, False)

    def removeModData(self, mod):
        '''Removes mod data, including folders left behind while the mod was disabled'''
        mods_directory = data.getConfig().mods
        if not mods_directory or not path.exists(mods_directory):
            return
        for file in mod.files:
            self._removeInstalledDirectory(mods_directory, file, mod)

    def removeModDlcs(self, mod):
        '''Removes dlc data, including folders left behind while the mod was disabled'''
        dlc_directory = data.getConfig().dlc
        if not dlc_directory or not path.exists(dlc_directory):
            return
        for dlc in mod.dlcs:
            self._removeInstalledDirectory(dlc_directory, dlc, mod, is_dlc=True)

    def _removeInstalledDirectory(self, base: str, name: str, mod: Mod, *, is_dlc: bool = False) -> None:
        for installed in (name, "~" + name):
            target = path.join(base, installed)
            if path.exists(target):
                checkInstalledPath(target, modDirectory=True)
                if any(
                    other.name != mod.name
                    and path.normcase(name) in map(path.normcase, other.dlcs if is_dlc else other.files)
                    and (is_dlc or other.enabled == (installed == name))
                    for other in self.model.all()
                ):
                    self.output(translate("MainWindow", "Keeping shared folder") + " " + target)
                    continue
                removeDirectory(target)

    def removeModMenus(self, mod):
        '''Removes menu data'''
        if not data.getConfig().menu or not path.exists(data.getConfig().menu):
            return
        for menu in mod.menus:
            disabled = menu if menu.endswith(".disabled") else menu + ".disabled"
            for installed in (menu, disabled):
                target = path.join(data.getConfig().menu, installed)
                if not path.exists(target):
                    continue
                if Mod.isProtectedMenu(menu):
                    self.output(
                        translate("MainWindow", "Note: Additions to ")
                        + menu
                        + translate("MainWindow", " will not be removed.")
                    )
                    break
                removeInstalledFile(target)

    def removeModNativeFiles(self, mod: Mod) -> None:
        for relative in mod.nativefiles:
            active = checkNativeFilePath(relative)
            inactive = checkNativeFilePath(relative, enabled=False)
            if path.lexists(active) and path.lexists(inactive):
                raise FileExistsError(f"Conflicting native files: '{active}' and '{inactive}'")
            owners = [
                other
                for other in self.model.all()
                if other.name != mod.name and relative.casefold() in (file.casefold() for file in other.nativefiles)
            ]
            current = active if path.lexists(active) else inactive
            if owners:
                desired = active if any(other.enabled for other in owners) else inactive
                if current != desired and path.lexists(current):
                    renameInstalledPath(current, desired, modDirectory=False)
                self.output(translate("MainWindow", "Keeping shared file") + " " + desired)
            elif path.lexists(current):
                removeInstalledFile(current)
