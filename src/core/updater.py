'''Check installed Witcher 3 mods using the official Nexus Mods API.'''

import http.client
import json
import re
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from threading import Event
from typing import Any

from PySide6.QtCore import QThread, Signal

from src.domain.mod import Mod
from src.globals.constants import NEXUS_API_BASE, NEXUS_GAME_DOMAIN, VERSION, translate

REQUEST_DELAY = 0.3
REQUEST_TIMEOUT = 5
REQUEST_ERRORS = (OSError, ValueError, http.client.HTTPException)
MODS_URL = f"{NEXUS_API_BASE}/games/{NEXUS_GAME_DOMAIN}/mods"


def _request(url: str, apikey: str, expected: type = dict) -> tuple[Any, dict]:
    '''Perform one authenticated GET using the system trust store.'''
    request = urllib.request.Request(url, method="GET")
    request.add_unredirected_header("apikey", apikey)
    request.add_header("Accept", "application/json")
    request.add_header("User-Agent", f"TheWitcher3ModManager/{VERSION}")
    request.add_header("Application-Name", "The Witcher 3 Mod Manager")
    request.add_header("Application-Version", VERSION)
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT, context=ssl.create_default_context()) as response:
        payload = json.loads(response.read().decode("utf-8"))
        headers = {key.lower(): value for key, value in response.getheaders()}
    if not isinstance(payload, expected):
        raise ValueError(f"Expected a JSON {expected.__name__}")
    return payload, headers


def _quota(headers: dict) -> dict:
    limits = {}
    for period in ("hourly", "daily"):
        try:
            limits[period + "_remaining"] = int(headers[f"x-rl-{period}-remaining"])
        except (KeyError, TypeError, ValueError):
            continue
    return limits


def _exhausted(info: dict) -> bool:
    return any(info.get(key) is not None and info[key] <= 0 for key in ("hourly_remaining", "daily_remaining"))


def _limitMessage() -> str:
    return translate("Nexus", "Nexus request limit reached. Try again later.")


def _errorMessage(error: Exception) -> str:
    if isinstance(error, urllib.error.HTTPError):
        if error.code == 401:
            return translate("Nexus", "Invalid Nexus API key (401).")
        if error.code == 404:
            return translate("Nexus", "Mod not found on Nexus (404).")
        if error.code == 429:
            message = _limitMessage()
            retry = error.headers.get("Retry-After", "") if error.headers else ""
            if retry.isdecimal() and len(retry) <= 8:
                message += " " + translate("Nexus", "Retry in %1 seconds.").replace("%1", retry)
            return message
        return translate("Nexus", "Nexus returned HTTP error %1.").replace("%1", str(error.code))
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):
        return translate(
            "Nexus", "Cannot verify the Nexus certificate. Check the system clock and trusted certificates."
        )
    if isinstance(reason, ssl.SSLError):
        return translate("Nexus", "Could not establish a secure connection to Nexus.")
    if isinstance(reason, TimeoutError):
        return translate("Nexus", "The connection to Nexus timed out. Try again later.")
    if isinstance(error, ValueError):
        return translate("Nexus", "Unexpected response from Nexus.")
    return translate("Nexus", "Cannot connect to Nexus. Check your internet connection and try again.")


def validateApiKey(apikey: str) -> tuple[bool, str]:
    '''Return (valid, username or error message).'''
    if not apikey:
        return False, translate("Nexus", "No Nexus API key set.")
    try:
        data, _ = _request(f"{NEXUS_API_BASE}/users/validate.json", apikey)
        if not isinstance(data, dict) or not (data.get("name") or data.get("email")):
            raise ValueError("Missing account")
        return True, str(data.get("name") or data.get("email"))
    except REQUEST_ERRORS as error:
        return False, _errorMessage(error)


def _version(data: dict) -> str:
    version = data.get("version")
    if not isinstance(version, str) or not version.strip() or not version.isprintable():
        raise ValueError("Missing or invalid version")
    return version.strip()


def fetchModInfo(modid: str, apikey: str) -> dict:
    '''Page edit timestamps do not identify file uploads.'''
    data, headers = _request(f"{MODS_URL}/{modid}.json", apikey)
    if not isinstance(data, dict):
        raise ValueError("Invalid mod data")
    if data.get("available", True) is not True:
        return {"available": False, **_quota(headers)}
    return {"version": _version(data), "available": True, **_quota(headers)}


def fetchMainFile(modid: str, apikey: str) -> dict:
    '''Only use upload times for unversioned installs with a unique current MAIN file.'''
    data, headers = _request(f"{MODS_URL}/{modid}/files.json?category=main", apikey)
    files = data.get("files")
    if not isinstance(files, list):
        raise ValueError("Missing files")
    main = [f for f in files if isinstance(f, dict) and f.get("category_name") == "MAIN"]
    if len(main) != 1:
        return {"available": False, **_quota(headers)}
    uploaded = str(main[0].get("uploaded_timestamp"))
    if not re.fullmatch(r"[1-9][0-9]{9}", uploaded):
        raise ValueError("Invalid upload time")
    version = _version(main[0]) if main[0].get("version") else ""
    return {"version": version, "uploaded": uploaded, "available": True, **_quota(headers)}


@dataclass(frozen=True)
class UpdateTarget:
    name: str
    modid: str
    version: str
    filetime: str
    token: object

    @classmethod
    def fromMod(cls, mod: Mod) -> "UpdateTarget":
        return cls(mod.name, mod.modid, mod.version, mod.filetime, mod.updateToken)


@dataclass(frozen=True)
class UpdateResult:
    target: UpdateTarget
    version: str = ""
    uploaded: str = ""
    error: str = ""

    def apply(self, mod: Mod) -> bool:
        '''Called on the GUI thread. Ignore changed or replaced installations.'''
        if self.target != UpdateTarget.fromMod(mod):
            return False
        mod.updatechecked = True
        mod.updateerror = self.error
        if not self.error:
            mod.latestversion = self.version
            mod.latestfiletime = self.uploaded
            mod.latestfileverified = bool(self.uploaded)
        return True


class UpdateCheckWorker(QThread):
    '''Read immutable snapshots. Only consume results after QThread.finished.'''

    progress = Signal(int, int)

    def __init__(self, mods: list[Mod], apikey: str, parent=None):
        super().__init__(parent)
        self.mods = [UpdateTarget.fromMod(mod) for mod in mods if mod.modid]
        self.apikey = apikey
        self.cancelled = Event()
        self.results: list[UpdateResult] = []
        self.stopReason = ""

    def cancel(self) -> None:
        self.cancelled.set()

    def run(self) -> None:
        total = len(self.mods)
        for index, mod in enumerate(self.mods):
            if self.cancelled.wait(REQUEST_DELAY if index else 0):
                break
            limited = False
            try:
                if not re.fullmatch(r"[1-9][0-9]*", mod.modid):
                    raise ValueError("Invalid Nexus ID")
                useFile = not mod.version and bool(mod.filetime)
                fetch = fetchMainFile if useFile else fetchModInfo
                info = fetch(mod.modid, self.apikey)
                limited = _exhausted(info)
                if info.get("available", True):
                    result = UpdateResult(mod, info["version"], info["uploaded"] if useFile else "")
                else:
                    message = (
                        translate("Nexus", "Cannot identify a unique main file on Nexus.")
                        if useFile
                        else translate("Nexus", "This mod is unavailable on Nexus.")
                    )
                    result = UpdateResult(mod, error=message)
            except REQUEST_ERRORS as error:
                result = UpdateResult(mod, error=_errorMessage(error))
                if isinstance(error, urllib.error.HTTPError):
                    limited = _exhausted(_quota({k.lower(): v for k, v in (error.headers or {}).items()}))
                    stop = error.code != 404
                else:
                    stop = not isinstance(error, ValueError)
                if stop:
                    self.stopReason = result.error
            if self.cancelled.is_set():
                break
            self.results.append(result)
            self.progress.emit(index + 1, total)
            if limited and index + 1 < total and not self.stopReason:
                self.stopReason = _limitMessage()
            if self.stopReason:
                break
