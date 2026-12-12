'''Nexus Mods update checker.

Queries the official Nexus Mods API for the mods that were installed from a
Nexus download (so their mod id is known) and flags the ones that have a newer
version available, similar to how Mod Organizer 2 marks outdated mods.

The check requires a personal Nexus API key, which the user can create at
https://www.nexusmods.com/users/myaccount?tab=api . The key is only ever sent
to api.nexusmods.com; no other data about the user is transmitted.'''

import json
import time
import urllib.error
import urllib.request
from typing import List, Optional, Tuple

from PySide6.QtCore import QThread, Signal

from src.domain.mod import Mod
from src.globals.constants import NEXUS_API_BASE, NEXUS_GAME_DOMAIN, VERSION

# Minimum delay between requests to stay well within the Nexus rate limits.
REQUEST_DELAY = 0.3
REQUEST_TIMEOUT = 20


def _request(url: str, apikey: str) -> Tuple[dict, dict]:
    '''Performs an authenticated GET request and returns (json, headers).'''
    request = urllib.request.Request(url, method="GET")
    request.add_header("apikey", apikey)
    request.add_header("Accept", "application/json")
    request.add_header("User-Agent", f"TheWitcher3ModManager/{VERSION}")
    request.add_header("Application-Name", "The Witcher 3 Mod Manager")
    request.add_header("Application-Version", VERSION)
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        payload = response.read().decode("utf-8")
        headers = {key.lower(): value for key, value in response.getheaders()}
    return json.loads(payload), headers


def validateApiKey(apikey: str) -> Tuple[bool, str]:
    '''Validates a Nexus API key. Returns (valid, message/username).'''
    if not apikey:
        return False, "No API key set"
    try:
        data, _ = _request(f"{NEXUS_API_BASE}/users/validate.json", apikey)
    except urllib.error.HTTPError as error:
        if error.code == 401:
            return False, "Invalid API key"
        return False, f"HTTP error {error.code}"
    except (urllib.error.URLError, OSError) as error:
        return False, f"Connection error: {error}"
    except (ValueError, KeyError) as error:
        return False, f"Unexpected response: {error}"
    return True, str(data.get("name") or data.get("email") or "valid")


def fetchModInfo(modid: str, apikey: str) -> dict:
    '''Fetches mod information for a single Nexus mod id.

    Returns a dict with at least ``version``, ``updated_timestamp``,
    ``available`` and the rate-limit remaining counters.'''
    url = f"{NEXUS_API_BASE}/games/{NEXUS_GAME_DOMAIN}/mods/{modid}.json"
    data, headers = _request(url, apikey)
    return {
        "version": str(data.get("version") or ""),
        "updated_timestamp": data.get("updated_timestamp"),
        "available": bool(data.get("available", True)),
        "name": str(data.get("name") or ""),
        "hourly_remaining": _header_int(headers, "x-rl-hourly-remaining"),
        "daily_remaining": _header_int(headers, "x-rl-daily-remaining"),
    }


def _header_int(headers: dict, name: str) -> Optional[int]:
    try:
        return int(headers[name])
    except (KeyError, TypeError, ValueError):
        return None


class UpdateCheckWorker(QThread):
    '''Background worker that checks a list of mods for Nexus updates.'''

    # mod, success, message
    modChecked = Signal(object, bool, str)
    # current index (1-based), total
    progress = Signal(int, int)
    # checked, updates found, errors
    done = Signal(int, int, int)

    def __init__(self, mods: List[Mod], apikey: str, parent=None):
        super().__init__(parent)
        self.mods = [mod for mod in mods if mod.modid]
        self.apikey = apikey
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        checked = 0
        updates = 0
        errors = 0
        total = len(self.mods)
        for index, mod in enumerate(self.mods):
            if self._cancel:
                break
            self.progress.emit(index + 1, total)
            try:
                info = fetchModInfo(mod.modid, self.apikey)
            except urllib.error.HTTPError as error:
                mod.updatechecked = True
                if error.code == 404:
                    mod.updateerror = "Mod not found on Nexus (404)"
                elif error.code == 401:
                    mod.updateerror = "Invalid API key (401)"
                    errors += 1
                    self.modChecked.emit(mod, False, mod.updateerror)
                    # an invalid key will fail for every mod, so stop early
                    break
                else:
                    mod.updateerror = f"HTTP error {error.code}"
                errors += 1
                self.modChecked.emit(mod, False, mod.updateerror)
                time.sleep(REQUEST_DELAY)
                continue
            except (urllib.error.URLError, OSError, ValueError) as error:
                mod.updatechecked = True
                mod.updateerror = f"{error}"
                errors += 1
                self.modChecked.emit(mod, False, mod.updateerror)
                time.sleep(REQUEST_DELAY)
                continue

            mod.latestversion = info["version"]
            mod.latestfiletime = str(info["updated_timestamp"] or "")
            mod.updatechecked = True
            mod.updateerror = ''
            checked += 1
            if mod.updateavailable:
                updates += 1
            self.modChecked.emit(mod, True, info["version"])

            # respect the Nexus rate limits; stop if the daily budget runs out
            if info["daily_remaining"] is not None and info["daily_remaining"] <= 0:
                errors += 1
                break
            time.sleep(REQUEST_DELAY)

        self.done.emit(checked, updates, errors)
