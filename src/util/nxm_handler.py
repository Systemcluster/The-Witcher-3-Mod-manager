'''Receive nxm:// links: Windows registration and hand-over to the running instance.'''

import os
import subprocess
import sys
from collections.abc import Callable
from hashlib import sha256

from PySide6.QtCore import QObject, Slot
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from src.util.util import getProgramRootFolder

SUPPORTED = sys.platform == "win32"
ARGUMENT = "--nxm"
CLASS_KEY = r"Software\Classes\nxm"
COMMAND_KEY = CLASS_KEY + r"\shell\open\command"
# Stored beside the command it replaces, so every copy of the manager can restore it.
PREVIOUS_VALUE = "TW3MMPreviousHandler"
MAX_MESSAGE = 8192
HANDOVER_TIMEOUT = 10 * 60 * 1000

if sys.platform == "win32":
    import winreg

    def _read(root: int, key: str, name: str = "") -> str:
        try:
            with winreg.OpenKey(root, key) as handle:
                value, kind = winreg.QueryValueEx(handle, name)
        except OSError:
            return ""
        if not isinstance(value, str):
            return ""
        return winreg.ExpandEnvironmentStrings(value) if kind == winreg.REG_EXPAND_SZ else value

    def currentHandler() -> str:
        return _read(winreg.HKEY_CLASSES_ROOT, r"nxm\shell\open\command")

    def previousHandler() -> str:
        return _read(winreg.HKEY_CURRENT_USER, COMMAND_KEY, PREVIOUS_VALUE)

    def register() -> None:
        '''Handle nxm links with this program and remember the handler it replaces.'''
        current = currentHandler()
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, CLASS_KEY) as handle:
            winreg.SetValueEx(handle, "", 0, winreg.REG_SZ, "URL:NXM Protocol")
            winreg.SetValueEx(handle, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, COMMAND_KEY) as handle:
            # Another copy of this manager is not a previous handler. Links would bounce between both.
            if current and not _isManager(current):
                winreg.SetValueEx(handle, PREVIOUS_VALUE, 0, winreg.REG_SZ, current)
            winreg.SetValueEx(handle, "", 0, winreg.REG_SZ, handlerCommand())

    def unregister() -> None:
        '''Give nxm links back to the previous handler, unless another program already took them.'''
        if not isRegistered():
            return
        previous = previousHandler()
        if previous:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, COMMAND_KEY, 0, winreg.KEY_SET_VALUE) as handle:
                winreg.SetValueEx(handle, "", 0, winreg.REG_SZ, previous)
                winreg.DeleteValue(handle, PREVIOUS_VALUE)
            return
        key = COMMAND_KEY
        while key.startswith(CLASS_KEY):
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
            key = key.rpartition("\\")[0]
else:

    def currentHandler() -> str:
        return ""

    def previousHandler() -> str:
        return ""

    def register() -> None:
        raise OSError("Not supported on this platform")

    def unregister() -> None:
        pass


def _isManager(command: str) -> bool:
    return f" {ARGUMENT} " in command


def handlerCommand() -> str:
    program = [sys.executable]
    if not getattr(sys, "frozen", False):
        program.append(getProgramRootFolder() + "/main.py")
    return " ".join(f'"{os.path.normpath(part)}"' for part in program) + f' {ARGUMENT} "%1"'


def isRegistered() -> bool:
    return SUPPORTED and os.path.normcase(currentHandler()) == os.path.normcase(handlerCommand())


def forwardLink(url: str) -> bool:
    '''Pass a validated link for another game to the handler this program replaced.'''
    command = previousHandler()
    if not command or _isManager(command):
        return False
    command = command.replace("%1", url) if "%1" in command else f'{command} "{url}"'
    try:
        subprocess.Popen(command)
    except OSError as error:
        print(f"could not start the previous nxm handler: {error}", file=sys.stderr)
        return False
    return True


def _serverName() -> str:
    # Windows pipe names are shared by all users
    return "TW3MM-nxm-" + sha256(os.path.expanduser("~").encode("utf-8", "replace")).hexdigest()[:16]


def sendToRunningInstance(url: str) -> bool:
    '''Return whether a running instance accepted the connection and the link.'''
    socket = QLocalSocket()
    socket.connectToServer(_serverName())
    if not socket.waitForConnected(1000):
        return False
    if url:
        if sys.platform == "win32":
            from ctypes import windll

            # Let the running instance come to the foreground on behalf of this process
            windll.user32.AllowSetForegroundWindow(-1)
        socket.write(url.encode("utf-8"))
        while socket.bytesToWrite():
            # Windows only completes the write once the running instance reads it, which it cannot do
            # while it is copying the files of another mod.
            if not socket.waitForBytesWritten(HANDOVER_TIMEOUT):
                return False
    socket.disconnectFromServer()
    return True


class NxmLinkServer(QObject):
    '''Receives links from later launches. Keeps them until the main window is ready.'''

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._receiver: Callable[[str], object] | None = None
        self._pending: list[str] = []
        self._sockets: list[QLocalSocket] = []
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._accept)

    def listen(self) -> bool:
        # Windows lets several servers share a name, so only the first instance may listen.
        if sendToRunningInstance(""):
            return False
        QLocalServer.removeServer(_serverName())
        return self._server.listen(_serverName())

    def close(self) -> None:
        self._server.close()

    def setReceiver(self, receiver: Callable[[str], object]) -> None:
        self._receiver = receiver
        pending, self._pending = self._pending, []
        for url in pending:
            receiver(url)

    def _accept(self) -> None:
        while (socket := self._server.nextPendingConnection()) is not None:
            self._sockets.append(socket)
            # Do not capture the socket in the slot. PySide crashes when a connection owns its own sender.
            socket.disconnected.connect(self._readFinished)
        self._readFinished()

    @Slot()
    def _readFinished(self) -> None:
        '''Read every connection the sender has closed, because each one carries a single link'''
        finished = [s for s in self._sockets if s.state() == QLocalSocket.LocalSocketState.UnconnectedState]
        self._sockets = [s for s in self._sockets if s not in finished]
        urls = []
        for socket in finished:
            urls.append(bytes(socket.read(MAX_MESSAGE).data()).decode("utf-8", "replace"))
            socket.deleteLater()
        for url in filter(None, urls):
            if self._receiver is None:
                self._pending.append(url)
            else:
                self._receiver(url)
