'''Download mods from the Nexus "Mod Manager Download" button (nxm:// links).'''

import re
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from os import path
from threading import Event
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from PySide6.QtCore import QThread, Signal

from src.core.fetcher import isArchive
from src.core.updater import MODS_URL, REQUEST_ERRORS, _errorMessage, _request
from src.globals.constants import NEXUS_GAME_DOMAIN, VERSION, translate

DOWNLOAD_TIMEOUT = 15
CHUNK_SIZE = 256 * 1024


class NxmError(Exception):
    '''A download problem with a message meant for the user.'''


def nxmGame(url: str) -> str:
    '''Return the game domain of a well-formed nxm link, or an empty string.'''
    # Links come from web pages. Never accept characters that could break out of a quoted argument.
    if not re.fullmatch(r"nxm://[!#-~]+", url, re.IGNORECASE):
        return ""
    try:
        return urlsplit(url).netloc.lower()
    except ValueError:
        return ""


@dataclass(frozen=True)
class NxmLink:
    modid: str
    fileid: str
    # Temporary download authorization, only present for accounts without Premium.
    key: str = field(default="", repr=False, compare=False)
    expires: str = field(default="", repr=False, compare=False)

    @classmethod
    def parse(cls, url: str) -> "NxmLink":
        if nxmGame(url) != NEXUS_GAME_DOMAIN:
            raise ValueError("Not a Witcher 3 nxm link")
        parts = urlsplit(url)
        match = re.fullmatch(r"/mods/([1-9][0-9]*)/files/([1-9][0-9]*)/?", parts.path, re.IGNORECASE)
        if not match:
            raise ValueError("Not a mod file link")
        query = parse_qs(parts.query)
        return cls(match[1], match[2], query.get("key", [""])[0], query.get("expires", [""])[0])


@dataclass(frozen=True)
class NexusFile:
    '''A downloaded archive with the metadata reported by Nexus.'''

    path: str
    modid: str
    version: str
    uploaded: str


def archiveName(info: dict) -> str:
    '''Return a safe local name for the archive described by the Nexus API.'''
    name = info.get("file_name")
    if not isinstance(name, str):
        raise ValueError("Missing file name")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip()
    stem, extension = path.splitext(name)
    name = stem + extension.lower()
    if not isArchive(name):
        raise NxmError(
            translate("Nexus", "This file is not a zip, rar or 7z archive. Download and install it manually.")
        )
    return name


def fetchDownloadUrl(link: NxmLink, apikey: str) -> str:
    url = f"{MODS_URL}/{link.modid}/files/{link.fileid}/download_link.json"
    if link.key:
        url += "?" + urlencode({"key": link.key, "expires": link.expires})
    try:
        mirrors, _ = _request(url, apikey, list)
    except urllib.error.HTTPError as error:
        if error.code in (400, 403, 410):
            raise NxmError(
                translate(
                    "Nexus",
                    "Nexus rejected the download link. It may have expired or belong to a different account "
                    "than the API key. Click 'Mod Manager Download' again.",
                )
            ) from error
        raise
    for mirror in mirrors:
        address = mirror.get("URI") if isinstance(mirror, dict) else None
        if isinstance(address, str) and address.lower().startswith("https://"):
            return quote(address, safe="%/:=&?~#+!$,;'@()*[]")
    raise ValueError("Missing download URL")


class NxmDownloadWorker(QThread):
    '''Download one file. Only consume file and error after QThread.finished.'''

    named = Signal(str)
    progress = Signal(float)

    def __init__(self, link: NxmLink, apikey: str, directory: str, parent=None):
        super().__init__(parent)
        self.link = link
        self.apikey = apikey
        self.directory = directory
        self.cancelled = Event()
        self.file: NexusFile | None = None
        self.error = ""

    def cancel(self) -> None:
        self.cancelled.set()

    def run(self) -> None:
        try:
            info, _ = _request(f"{MODS_URL}/{self.link.modid}/files/{self.link.fileid}.json", self.apikey)
            name = archiveName(info)
            self.named.emit(name)
            address = fetchDownloadUrl(self.link, self.apikey)
            target = path.join(self.directory, name)
            self._download(address, target)
            if self.cancelled.is_set():
                return
            uploaded = str(info.get("uploaded_timestamp") or "")
            self.file = NexusFile(
                target,
                self.link.modid,
                str(info.get("version") or "").strip(),
                uploaded if re.fullmatch(r"[1-9][0-9]{9}", uploaded) else "",
            )
        except NxmError as error:
            self.error = str(error)
        except REQUEST_ERRORS as error:
            self.error = _errorMessage(error)

    def _download(self, address: str, target: str) -> None:
        # The file servers are authorized by the URL itself and must never receive the API key.
        request = urllib.request.Request(address, headers={"User-Agent": f"TheWitcher3ModManager/{VERSION}"})
        with urllib.request.urlopen(
            request, timeout=DOWNLOAD_TIMEOUT, context=ssl.create_default_context()
        ) as response:
            if not response.geturl().lower().startswith("https://"):
                raise ValueError("Insecure redirect")
            length = response.headers.get("Content-Length") or ""
            total = int(length) if length.isdecimal() else 0
            received = percent = 0
            try:
                output = open(target, "wb")
            except OSError as error:
                raise self._saveError(error) from error
            with output:
                while not self.cancelled.is_set():
                    chunk = response.read(CHUNK_SIZE)
                    if not chunk:
                        # http.client does not report connections closed early when reading in chunks
                        if total and received != total:
                            raise NxmError(translate("Nexus", "The download was interrupted. Try again."))
                        break
                    try:
                        output.write(chunk)
                    except OSError as error:
                        raise self._saveError(error) from error
                    received += len(chunk)
                    if total and 100 * received // total != percent:
                        percent = 100 * received // total
                        self.progress.emit(received / total)

    @staticmethod
    def _saveError(error: OSError) -> NxmError:
        return NxmError(translate("Nexus", "Could not save the download:") + f" {error.strerror or error}")
