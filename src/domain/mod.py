'''Mod Class'''

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from os import path
from time import gmtime, strftime, time
from typing import List, Optional, Tuple, Union

from PySide6.QtWidgets import QMessageBox

from src.domain.key import Key
from src.domain.usersetting import Usersetting
from src.globals import data
from src.globals.constants import URL_NEXUS_MOD, translate
from src.gui.alerts import MessageRebindKeys
from src.util.util import (
    CaseSensitiveConfigParser,
    atomicWrite,
    checkInstalledPath,
    checkNativeFilePath,
    compareVersions,
    detectEncoding,
    getDlcFileRenames,
    renameInstalledPath,
    versionTuple,
)


@dataclass
class Mod:
    '''Mod object containing all mod data'''

    _name: str = ''
    _priority: Optional[str] = ''
    enabled: bool = True
    date: str = ''
    source: str = ''

    # Nexus Mods metadata, used by the update checker.
    # modid/version/filetime describe the installed version (parsed from the
    # downloaded archive name); latestversion/latestfiletime hold the most
    # recent values reported by the Nexus API on the last update check.
    modid: str = ''
    version: str = ''
    filetime: str = ''
    latestversion: str = ''
    latestfiletime: str = ''

    files: List[str] = field(default_factory=list)
    dlcs: List[str] = field(default_factory=list)
    menus: List[str] = field(default_factory=list)
    xmlkeys: List[str] = field(default_factory=list)
    usersettings: List[Usersetting] = field(default_factory=list)
    inputsettings: List[Key] = field(default_factory=list)
    hidden: List[str] = field(default_factory=list)
    readmes: List[str] = field(default_factory=list)
    inis: List[str] = field(default_factory=list)
    nativefiles: List[str] = field(default_factory=list)
    # Older inventories stored the page edit time under latestfiletime.
    latestfileverified: bool = False

    def __post_init__(self):
        self.date = strftime("%Y-%m-%d %H:%M:%S", gmtime())
        # runtime-only: set to True once the online update check has run this
        # session, so the UI can tell "no update" apart from "not yet checked"
        self.updateToken = object()
        self.updatechecked = False
        self.updateerror = ''

    def resetUpdateCheck(self) -> None:
        '''Invalidate cached and in-flight results after an install or ID change.'''
        self.updateToken = object()
        self.updatechecked = False
        self.updateerror = ''
        self.latestversion = self.latestfiletime = ''
        self.latestfileverified = False

    @staticmethod
    def parseNexusFilename(filename: str) -> Tuple[str, str, str]:
        '''Extracts (mod id, version, upload timestamp) from a Nexus archive name.

        Nexus download names follow ``Name-<modid>-<version>-<timestamp>.<ext>``
        where the version has its dots replaced by dashes and the timestamp is a
        unix epoch. Returns empty strings for any part that cannot be detected.'''
        match = re.fullmatch(
            r"(.+?)-([0-9]+)(?:-(.+))?-([0-9]{10})\.(?:zip|rar|7z)", path.basename(filename), re.IGNORECASE
        )
        if not match:
            return '', '', ''
        _, modid, raw, filetime = match.groups()
        # A bare number or a long build number is insufficient evidence of a Nexus download.
        # Bound seconds to the game's release and allow a day of clock skew.
        if not re.fullmatch(r"[1-9][0-9]{0,6}", modid) or not 1431993600 <= int(filetime) <= time() + 86400:
            return '', '', ''
        version = (raw or "").replace("-", ".")
        # A second version prefix suggests the first number belongs to the title.
        if version and (not versionTuple(version) or re.search(r"\.[vx]\d", version, re.IGNORECASE)):
            return '', '', ''
        return modid, version, filetime

    def applyNexusFilename(self, filename: str) -> None:
        '''Populates the Nexus metadata from a downloaded archive file name.'''
        modid, version, filetime = self.parseNexusFilename(filename)
        if modid:
            self.resetUpdateCheck()
            self.modid = modid
            self.version = version
            self.filetime = filetime

    @property
    def nexusurl(self) -> str:
        '''Link to the mod's Nexus Mods page, if the mod id is known.'''
        if not self.modid:
            return ''
        return URL_NEXUS_MOD + self.modid

    @property
    def updateavailable(self) -> bool:
        '''Whether the last update check found a newer version on Nexus.'''
        if not self.modid:
            return False
        if self.version:
            return compareVersions(self.version, self.latestversion) > 0
        if self.latestfileverified and self.latestfiletime and self.filetime:
            try:
                return 0 < int(self.filetime) < int(self.latestfiletime)
            except ValueError:
                return False
        return False

    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, value: str) -> None:
        self._name = self.formatName(value)

    @property
    def priority(self) -> str:
        return self._priority if self._priority else '-'

    @priority.setter
    def priority(self, value: Union[str, int, None]):
        if value is None or not str(value).isdecimal():
            for modfile in iter(self.files):
                data.getConfig().removePriority(modfile)
            self._priority = None
        else:
            for filedata in iter(self.files):
                data.getConfig().setPriority(filedata, str(int(value)))
            self._priority = str(int(value))

    def increasePriority(self):
        new_priority = int(self.priority) + 1 if self.priority and self.priority.isdecimal() else 0
        self.priority = new_priority

    def decreasePriority(self):
        new_priority = int(self.priority) - 1 if self.priority and self.priority.isdecimal() else -1
        if new_priority < 0:
            self.priority = None
        else:
            self.priority = new_priority

    @staticmethod
    def formatName(name: str) -> str:
        if re.match("^mod.*", name):
            name = name[3:]

        length = len(name)
        for match in re.finditer(r"-[0-9]+-.+", name):
            length = match.span()[0]
        name = name[0:length]

        if re.search(r".*\.(zip|rar)$", name):
            name = name[:-4]
        elif re.search(r".*\.7z$", name):
            name = name[:-3]

        name = re.sub(r"([a-z]{2,})([A-Z1-9])", r"\1 \2", name)
        name = re.sub(r"(_)", r" ", name)
        name = re.sub(r"([a-zA-Z])-([0-9])", r"\1 \2", name)
        name = re.sub(r"([0-9])-([a-zA-Z])", r"\1 \2", name)

        return name

    def enable(self, otherMods: Iterable["Mod"] = ()) -> list[str]:
        return self._setEnabled(True, otherMods)

    def disable(self, otherMods: Iterable["Mod"] = ()) -> None:
        self._setEnabled(False, otherMods)

    def nativeStatusRenames(self, enabled: bool, otherMods: Iterable["Mod"] = ()) -> list[tuple[str, str, bool]]:
        if not self.nativefiles:
            return []
        active_shared = {
            filename.casefold()
            for mod in otherMods
            if mod.name != self.name and mod.enabled
            for filename in mod.nativefiles
        }
        renames = []
        for filename in self.nativefiles:
            active = checkNativeFilePath(filename)
            inactive = checkNativeFilePath(filename, enabled=False)
            if enabled or filename.casefold() in active_shared:
                renames.append((inactive, active, False))
            else:
                renames.append((active, inactive, False))
        return renames

    def _menuRenames(self, enabled: bool, *, protectedOnly: bool = False) -> list[tuple[str, str, bool]]:
        renames = []
        for menu in self.menus:
            if not enabled and menu.endswith(".disabled"):
                continue
            if protectedOnly and not self.isProtectedMenu(menu):
                continue
            active = path.join(data.getConfig().menu, menu)
            inactive = active + ".disabled"
            if self.isProtectedMenu(menu) and (not enabled or not path.lexists(inactive)):
                continue
            renames.append((inactive, active, False) if enabled else (active, inactive, False))
        return renames

    def _statusRenames(self, enabled: bool, otherMods: Iterable["Mod"] = ()) -> list[tuple[str, str, bool]]:
        renames = self.nativeStatusRenames(enabled, otherMods)
        renames.extend(self._menuRenames(enabled))
        for dlc in self.dlcs:
            directory = data.getConfig().dlc
            if directory is None:
                raise ValueError("No game directory configured for DLC files")
            renames.extend(
                (source, destination, True)
                for source, destination in getDlcFileRenames(path.join(directory, dlc), enabled)
            )
        for file in self.files:
            if not enabled and file.startswith("~"):
                continue
            directory = data.getConfig().mods
            if directory is None:
                raise ValueError("No game directory configured for mod files")
            active = path.join(directory, file)
            inactive = path.join(directory, "~" + file)
            renames.append((inactive, active, True) if enabled else (active, inactive, True))
        return renames

    def restoreProtectedMenus(self) -> None:
        self._applyStatusRenames(True, self._menuRenames(True, protectedOnly=True))

    def _applyStatusRenames(self, enabled: bool, renames: list[tuple[str, str, bool]]) -> None:
        pending = []
        for source, destination, mod_directory in dict.fromkeys(renames):
            source = checkInstalledPath(source, modDirectory=mod_directory)
            destination = checkInstalledPath(destination, modDirectory=mod_directory)
            if not path.lexists(source):
                continue
            if path.lexists(destination):
                raise FileExistsError(f"Cannot rename '{source}': destination '{destination}' already exists")
            pending.append((source, destination, mod_directory))
        recovered_menus = [
            path.basename(destination)
            for _, destination, _ in pending
            if enabled
            and self.isProtectedMenu(path.basename(destination))
            and destination.casefold().endswith(".xml")
            and path.dirname(destination) == path.normpath(data.getConfig().menu)
        ]
        originals: dict[str, bytes] = {}
        if not enabled or recovered_menus:
            shared = []
            if not enabled and self.xmlkeys:
                shared.append("input.xml")
            if not enabled and self.hidden:
                shared.append("hidden.xml")
            if recovered_menus or any(not self.isProtectedMenu(menu) for menu in self.menus):
                shared.extend(("dx11filelist.txt", "dx12filelist.txt"))
            for name in shared:
                filename = checkInstalledPath(path.join(data.getConfig().menu, name), modDirectory=False)
                if path.isfile(filename):
                    with open(filename, "rb") as file:
                        originals[filename] = file.read()
        renamed = []
        try:
            for source, destination, mod_directory in pending:
                renameInstalledPath(source, destination, modDirectory=mod_directory)
                renamed.append((source, destination, mod_directory))
            if not enabled:
                self.uninstallXmlKeys()
                self.uninstallMenus()
            elif recovered_menus:
                self.updateMenuFileLists(install=True, menus=recovered_menus)
        except Exception as error:
            failures = []
            for source, destination, mod_directory in reversed(renamed):
                try:
                    renameInstalledPath(destination, source, modDirectory=mod_directory)
                except (OSError, ValueError) as restore_error:
                    failures.append(f"{destination} -> {source}: {restore_error}")
            for filename, contents in originals.items():
                try:
                    with open(filename, "rb") as file:
                        changed = file.read() != contents
                    if changed:
                        with atomicWrite(filename, "wb") as file:
                            file.write(contents)
                except (OSError, ValueError) as restore_error:
                    failures.append(f"{filename}: {restore_error}")
            if failures:
                raise RuntimeError(
                    f"Status change failed: {error}. Could not restore: {'; '.join(failures)}"
                ) from error
            raise

    def _setEnabled(self, enabled: bool, otherMods: Iterable["Mod"] = ()) -> list[str]:
        if self.enabled == enabled:
            return []
        self._applyStatusRenames(enabled, self._statusRenames(enabled, otherMods))
        incomplete = []
        if enabled:
            try:
                self.installXmlKeys()
            except Exception as e:
                incomplete.append("input.xml")
                print("failed to install xmlkeys", e)
            try:
                self.installMenus()
            except Exception as e:
                incomplete.append(translate("MainWindow", "menu xml files"))
                print("failed to install menus", e)
        self.enabled = enabled
        return incomplete

    def checkPriority(self, *, clearMissing: bool = False):
        if not self.files:
            return
        config = data.getConfig()
        if not clearMissing and not any(config.priority.has_section(name) for name in self.files):
            return
        values = {config.getPriority(name) for name in self.files}
        value = values.pop() if len(values) == 1 else None
        # Reading a package must never copy one folder's priority to its siblings.
        self._priority = value if value and value.isdecimal() else None

    def installMenus(self):
        self.updateMenuFileLists(install=True)

    @staticmethod
    def isProtectedMenu(menu: str) -> bool:
        return menu.casefold() in (
            "audio.xml",
            "display.xml",
            "dx11filelist.txt",
            "dx12filelist.txt",
            "gameplay.xml",
            "gamma.xml",
            "graphics.xml",
            "graphicsdx11.xml",
            "hidden.xml",
            "hud.xml",
            "input.xml",
            "localization.xml",
            "postprocess.xml",
            "rendering.xml",
        )

    def updateMenuFileLists(self, install: bool, menus: list[str] | None = None):
        if menus is None:
            menus = [menu for menu in self.menus if not self.isProtectedMenu(menu)]
        if not menus or not data.getConfig().menu:
            return
        for filename in ('dx11filelist.txt', 'dx12filelist.txt'):
            filelist = path.join(data.getConfig().menu, filename)
            if not path.isfile(filelist):
                continue
            filelist = checkInstalledPath(filelist, modDirectory=False)
            with open(filelist, 'r', encoding=detectEncoding(filelist)) as userfile:
                original = userfile.read().splitlines()
            lines = list(original)
            for menu in menus:
                entry = menu + ';'
                if install:
                    if entry.casefold() not in {line.strip().casefold() for line in lines}:
                        lines.append(entry)
                else:
                    lines = [line for line in lines if line.strip().casefold() != entry.casefold()]
            if lines != original:
                with atomicWrite(filelist, 'w', encoding='utf-16') as userfile:
                    userfile.write('\n'.join(lines) + '\n')

    def installXmlKeys(self):
        if self.xmlkeys:
            input_file = checkInstalledPath(path.join(data.getConfig().menu, "input.xml"), modDirectory=False)
            text = ''
            with open(input_file, "r", encoding=detectEncoding(input_file)) as userfile:
                text = userfile.read()
            for xml in iter(self.xmlkeys):
                if xml not in text:
                    text = text.replace(
                        "<!-- [BASE_CharacterMovement] -->", xml + "\n<!-- [BASE_CharacterMovement] -->"
                    )
            with atomicWrite(input_file, "w", encoding="utf-16") as userfile:
                userfile.write(text)
        if self.hidden:
            hidden_file = checkInstalledPath(path.join(data.getConfig().menu, "hidden.xml"), modDirectory=False)
            text = ''
            with open(
                hidden_file,
                "r",
                encoding=detectEncoding(hidden_file),
            ) as userfile:
                text = userfile.read()
            for xml in iter(self.hidden):
                if xml not in text:
                    text = text.replace("</VisibleVars>", xml + "\n</VisibleVars>")
            with atomicWrite(hidden_file, "w", encoding="utf-16") as userfile:
                userfile.write(text)

    def uninstallMenus(self):
        self.updateMenuFileLists(install=False)

    def uninstallXmlKeys(self):
        if (self.xmlkeys) and path.exists(data.getConfig().menu + "/input.xml"):
            input_file = checkInstalledPath(path.join(data.getConfig().menu, "input.xml"), modDirectory=False)
            text = ''
            with open(input_file, "r", encoding=detectEncoding(input_file)) as userfile:
                text = userfile.read()
            for xml in iter(self.xmlkeys):
                if xml in text:
                    text = text.replace(xml + "\n", '')
            with atomicWrite(input_file, "w", encoding="utf-16") as userfile:
                userfile.write(text)
        if (self.hidden) and path.exists(data.getConfig().menu + "/hidden.xml"):
            hidden_file = checkInstalledPath(path.join(data.getConfig().menu, "hidden.xml"), modDirectory=False)
            text = ''
            with open(
                hidden_file,
                "r",
                encoding=detectEncoding(hidden_file),
            ) as userfile:
                text = userfile.read()
            for xml in iter(self.hidden):
                if xml in text:
                    text = text.replace(xml + "\n", '')
            with atomicWrite(hidden_file, "w", encoding="utf-16") as userfile:
                userfile.write(text)

    def installInputKeys(self) -> Tuple[int, int]:
        print("installing input settings", str(self.inputsettings))
        if not self.inputsettings:
            return 0, 0
        added = 0
        skipped = 0
        existing: List[Key] = []
        filename = data.getConfig().settings + "/input.settings"
        original_text = ''
        if path.exists(filename):
            with open(filename, 'r', encoding=detectEncoding(filename), newline='') as userfile:
                original_text = userfile.read()
        context = ''
        for line in original_text.splitlines():
            stripped = line.strip()
            section = re.fullmatch(r"(\[.*?\])(?:\s*[;#].*)?", stripped)
            if section:
                context = section.group(1)
                existing.append(Key(context))
            else:
                parsed = self.inputSettingKey(context, stripped)
                if parsed is not None:
                    existing.append(parsed)
        original_keys = list(existing)
        conflicts: List[Tuple[Key, List[Key]]] = []
        if self.inputsettings:
            for key in iter(self.inputsettings):
                if any(x for x in existing if x == key):
                    continue
                conflicting = [
                    x
                    for x in existing
                    if not x.empty
                    and x.action is not None
                    and key.action is not None
                    and x.context == key.context
                    and x.action["Action"] == key.action["Action"]
                    and ((x.type == key.type and x.key != key.key) or (x.key == key.key and x.action != key.action))
                ]
                if len(conflicting) == 0:
                    added += 1
                    existing.append(key)
                else:
                    conflicts.append((key, conflicting))
        if conflicts:
            saved = None
            for key, conflicting in conflicts:
                print("conflicting key", key, conflicting)
                for e in conflicting:
                    justModifiers = e.key == key.key and e.action != key.action
                    if saved is None:
                        msg = MessageRebindKeys(e, key, e.context, justModifiers)
                    else:
                        msg = saved
                    if msg == QMessageBox.StandardButton.Yes:
                        existing.remove(e)
                        existing.append(key)
                        added += 1
                    elif msg == QMessageBox.StandardButton.No:
                        skipped += 1
                    elif msg == QMessageBox.StandardButton.YesToAll:
                        existing.remove(e)
                        existing.append(key)
                        added += 1
                        saved = QMessageBox.StandardButton.Yes
                    elif msg == QMessageBox.StandardButton.NoToAll:
                        skipped += 1
                        saved = QMessageBox.StandardButton.No
        added_keys = [key for key in existing if key not in original_keys]
        removed_keys = [key for key in original_keys if key not in existing]
        if not added_keys and not removed_keys:
            return added, skipped
        text = self.mergeInputSettings(original_text, added_keys, removed_keys)
        with atomicWrite(filename, 'w', encoding="utf-8", newline='', follow_symlinks=True) as userfile:
            userfile.write(text)

        return added, skipped

    @staticmethod
    def inputSettingKey(context: str, line: str) -> Key | None:
        match = re.fullmatch(r"(IK_.+=\(Action=.+?\)|Version=\d+)(?:\s*[;#].*)?", line)
        if context and match:
            return Key(context, match.group(1))
        return None

    @staticmethod
    def mergeInputSettings(text: str, added_keys: List[Key], removed_keys: List[Key]) -> str:
        def contextName(context: str) -> str:
            return context if context.startswith('[') and context.endswith(']') else '[' + context + ']'

        newline = '\r\n' if '\r\n' in text else '\n'
        additions: dict[str, List[Key]] = {}
        for key in added_keys:
            keys = additions.setdefault(contextName(key.context), [])
            if not key.empty:
                keys.append(key)
        removals = {(contextName(key.context), repr(key)) for key in removed_keys}
        output: List[str] = []
        current_context = ''

        def appendAdditions(context: str) -> None:
            keys = additions.pop(context, [])
            if keys and output and not output[-1].endswith(('\n', '\r')):
                output.append(newline)
            output.extend(repr(key) + newline for key in sorted(keys))

        for line in text.splitlines(keepends=True):
            stripped = line.strip()
            section = re.fullmatch(r"(\[.*?\])(?:\s*[;#].*)?", stripped)
            if section:
                appendAdditions(current_context)
                current_context = contextName(section.group(1))
            parsed = Mod.inputSettingKey(current_context, stripped)
            if parsed is None or (current_context, repr(parsed)) not in removals:
                output.append(line)
        appendAdditions(current_context)
        for context, keys in additions.items():
            if output and not output[-1].endswith(('\n', '\r')):
                output.append(newline)
            if output and output[-1].strip():
                output.append(newline)
            output.append(context + newline)
            output.extend(repr(key) + newline for key in sorted(keys))
        return ''.join(output)

    def installUserSettings(self) -> int:
        added = 0
        if self.usersettings:
            added = self.installUserSettingsToFile("user.settings")

            if data.getConfig().gameversion in ("ng", "re"):
                dx12AdditionCount = self.installUserSettingsToFile("dx12user.settings")
                if added != dx12AdditionCount:
                    raise Exception(
                        self.name
                        + " failed to install same number of user settings to dx11 and dx12 user.settings files dx11 count: "
                        + str(added)
                        + "dx12 count: "
                        + str(dx12AdditionCount)
                    )
        return added

    def installUserSettingsToFile(self, fileName) -> int:
        added = 0
        absFilePath = data.getConfig().settings + "/" + fileName
        config = CaseSensitiveConfigParser(strict=False)
        if path.exists(absFilePath):
            config.read(absFilePath, encoding=detectEncoding(absFilePath))
        for setting in iter(self.usersettings):
            if not config.has_section(setting.context):
                config.add_section(setting.context)
            config.set(setting.context, setting.option, setting.value)
            added += 1
        with atomicWrite(absFilePath, 'w', encoding="utf-8", follow_symlinks=True) as userfile:
            config.write(userfile, space_around_delimiters=False)
        return added

    def uninstallUserSettings(self):
        if self.usersettings:
            self.uninstallUserSettingsFromFile("user.settings")

            if data.getConfig().gameversion in ("ng", "re"):
                self.uninstallUserSettingsFromFile("dx12user.settings")

    def uninstallUserSettingsFromFile(self, fileName):
        absFilePath = data.getConfig().settings + "/" + fileName
        if not path.exists(absFilePath):
            return
        config = CaseSensitiveConfigParser(strict=False)
        config.read(absFilePath, encoding=detectEncoding(absFilePath))
        for setting in iter(self.usersettings):
            if config.has_section(setting.context):
                config.remove_option(setting.context, setting.option)
        with atomicWrite(absFilePath, 'w', encoding="utf-8", follow_symlinks=True) as userfile:
            config.write(userfile, space_around_delimiters=False)

    def __repr__(self):
        string = (
            translate("MOD", "NAME: ")
            + str(self.name)
            + "\n"
            + translate("MOD", "ENABLED: ")
            + str(self.enabled)
            + "\n"
            + translate("MOD", "PRIORITY: ")
            + self.priority
            + "\n"
        )
        if self.modid:
            string += translate("MOD", "NEXUS MOD ID: ") + str(self.modid) + "\n"
        if self.version:
            string += translate("MOD", "VERSION: ") + str(self.version) + "\n"
        if self.latestversion:
            string += translate("MOD", "LATEST VERSION: ") + str(self.latestversion)
            if self.updateavailable:
                string += " " + translate("MOD", "(update available)")
            string += "\n"
        if self.files:
            string += "\n" + translate("MOD", "DATA:") + "\n"
            for file in iter(self.files):
                string += file + "\n"
        if self.dlcs:
            string += "\n" + translate("MOD", "DLC:") + "\n"
            for dlc in iter(self.dlcs):
                string += dlc + "\n"
        if self.menus:
            string += "\n" + translate("MOD", "MENUS:") + "\n"
            for menu in iter(self.menus):
                string += menu + "\n"
        if self.nativefiles:
            string += "\n" + translate("MOD", "NATIVE FILES:") + "\n"
            string += "\n".join(self.nativefiles) + "\n"
        if self.xmlkeys:
            string += "\n" + translate("MOD", "XML VARIABLES:") + "\n"
            for xml in iter(self.xmlkeys):
                string += xml + "\n"
        if self.hidden:
            string += "\n" + translate("MOD", "HIDDEN XML:") + "\n"
            for xml in iter(self.hidden):
                string += xml + "\n"
        if self.inputsettings:
            string += "\n" + translate("MOD", "INPUT KEYS:") + "\n"
            context = ''
            for elem in iter(self.inputsettings):
                if elem.context != context:
                    if context != "":
                        string += '\n'
                    context = elem.context
                    string += context + '\n'
                string += str(elem) + "\n"
        if self.usersettings:
            string += "\n" + translate("MOD", "USER SETTINGS:") + "\n"
            context = ''
            for elem in iter(self.usersettings):
                if elem.context != context:
                    if context != "":
                        string += '\n'
                    context = elem.context
                    string += '[' + context + ']' + '\n'
                string += str(elem) + "\n"
        if self.readmes:
            string += "\n" + translate("MOD", "READMES:") + "\n"
            for readme in iter(self.readmes):
                string += readme + "\n"
        return string
