'''Witcher 3 Mod Manager main module'''

import sys
import tempfile
import traceback
from argparse import ArgumentParser
from os import chdir, environ


def logStartupFailure(details: str) -> str | None:
    log_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix="TW3MM-startup-", suffix=".log", delete=False
        ) as log:
            log.write(details)
            log_path = log.name
    except OSError as error:
        details += f"\nCould not write startup log: {error}\n"
    if log_path:
        details += f"\nStartup log: {log_path}\n"
    if sys.stderr is not None:
        try:
            sys.stderr.write(details)
        except (OSError, ValueError):
            pass
    return log_path


if __name__ == "__main__":
    try:
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication, QMessageBox

        from src.configuration.config import Configuration
        from src.core.model import Model
        from src.core.nxm import nxmGame
        from src.globals import data
        from src.globals.constants import NEXUS_GAME_DOMAIN, TITLE, translate
        from src.gui.alerts import MessageAlertOtherInstance, MessageInitializationFailed
        from src.gui.main_widget import CustomMainWidget
        from src.gui.main_window import CustomMainWindow
        from src.gui.themes import get_dark_palette, get_light_palette, get_system_palette
        from src.util.nxm_handler import NxmLinkServer, forwardLink, sendToRunningInstance
        from src.util.util import (
            formatUserError,
            getIcon,
            getProgramRootFolder,
            getVersionString,
            reconfigureGamePath,
            translateToChosenLanguage,
        )

        # correct screen scaling
        if "QT_DEVICE_PIXEL_RATIO" in environ:
            del environ["QT_DEVICE_PIXEL_RATIO"]
        environ["QT_AUTO_SCREEN_SCALE_FACTOR"] = "1"

        # log and show uncaught exceptions
        def _logUncaughtException(exc_type, exc_value, exc_traceback):
            tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
            traceback.print_exception(exc_type, exc_value, exc_traceback, file=sys.stderr)
            msg = QMessageBox(None)
            msg.setIcon(QMessageBox.Icon.Critical)
            msg.setWindowTitle("Unexpected Error")
            msg.setText(str(exc_value))
            msg.setDetailedText(tb_text)
            msg.setStandardButtons(QMessageBox.StandardButton.Ok)
            msg.exec()

        sys.excepthook = _logUncaughtException

        documentsPath: str = ''
        gamePath: str = ''
        configPath: str = ''
        nxmLink: str = ''
        try:
            parser = ArgumentParser(description=getVersionString())
            parser.add_argument(
                "-d",
                "--debug",
                dest="debug",
                action="store_true",
                default=False,
                help="show debug information on errors",
            )
            parser.add_argument(
                "-v",
                "--version",
                dest="version",
                action="store_true",
                default=False,
                help="show version information and exit",
            )
            dirs = parser.add_argument_group(title="start overrides")
            dirs.add_argument(
                "-u", "--userdocuments", dest="userdocuments", type=str, default="", help="override the documents path"
            )
            dirs.add_argument("-g", "--game", dest="game", type=str, default="", help="override the game path")
            dirs.add_argument("-c", "--config", dest="config", type=str, default="", help="override the config path")
            parser.add_argument(
                "--nxm", dest="nxm", type=str, default="", help="download and install the mod of a Nexus nxm:// link"
            )
            args = parser.parse_args()
            data.debug = args.debug
            if args.version:
                print(getVersionString())
                sys.exit()
            documentsPath = args.userdocuments
            gamePath = args.game
            configPath = args.config
            nxmLink = args.nxm
        except Exception as e:
            print(str(e))

        if nxmLink:
            # restarting the program must not download the file again
            sys.argv = [arg for arg in sys.argv if arg != "--nxm" and nxmLink not in arg]
            # browsers start the program in their own directory, portable configuration is next to the executable
            chdir(getProgramRootFolder())
            game = nxmGame(nxmLink)
            if game and game != NEXUS_GAME_DOMAIN and forwardLink(nxmLink):
                sys.exit()

        data.app = QApplication(sys.argv)
        if nxmLink and nxmGame(nxmLink) == NEXUS_GAME_DOMAIN and sendToRunningInstance(nxmLink):
            sys.exit()
        data.config = Configuration(documentsPath, gamePath, configPath)

        data.app.setStyle("Fusion")

        data.dark_palette = get_dark_palette()
        data.light_palette = get_light_palette()

        if data.config.theme == 'Dark':
            data.app.setPalette(data.dark_palette)
        elif data.config.theme == 'Light':
            data.app.setPalette(data.light_palette)
        else:  # Follow System
            data.app.setPalette(get_system_palette())

        translateToChosenLanguage()

        if nxmLink and nxmGame(nxmLink) != NEXUS_GAME_DOMAIN:
            QMessageBox.warning(
                None,
                TITLE,
                translate("Nexus", "This Nexus link is for another game and no other mod manager handles it."),
            )
            sys.exit(1)

        # receive links of later launches while starting up
        linkServer = NxmLinkServer()
        linkServer.listen()

        if not Configuration.getCorrectGamePath(data.config.gameexe):
            if not reconfigureGamePath():
                sys.exit(1)

        try:
            modModel = Model()
        except IOError as err:
            print(err, file=sys.stderr)
            if MessageAlertOtherInstance() == QMessageBox.StandardButton.Yes:
                modModel = Model(ignorelock=True)
            else:
                sys.exit(1)
        except Exception as e:
            MessageInitializationFailed(formatUserError(e))
            sys.exit(1)

        mainWindow = CustomMainWindow()
        mainWidget = CustomMainWidget(mainWindow, modModel)
        mainWidget.checkTheme()
        mainWindow.dropCallback = mainWidget.installModFiles
        data.app.setWindowIcon(getIcon("w3a.ico"))

        mainWindow.show()
        linkServer.setReceiver(mainWidget.openNxmLink)
        if nxmLink:
            QTimer.singleShot(0, mainWidget, lambda: mainWidget.openNxmLink(nxmLink))

        ret = data.app.exec()
        linkServer.close()
        data.config.saveWindowSettings(mainWidget, mainWindow)
        data.config.write_priority().join()
        data.config.write_config().join()
        modModel.write()

        sys.exit(ret)

    except Exception as e:
        tb_text = traceback.format_exc()
        startup_log = logStartupFailure(tb_text)
        if startup_log:
            tb_text += f"\nStartup log: {startup_log}"
        try:
            from PySide6.QtWidgets import QApplication, QMessageBox

            _app = QApplication.instance() or QApplication(sys.argv)
            msg = QMessageBox(None)
            msg.setIcon(QMessageBox.Icon.Critical)
            msg.setWindowTitle("Unexpected Error")
            msg.setText(str(e))
            msg.setDetailedText(tb_text)
            msg.setStandardButtons(QMessageBox.StandardButton.Ok)
            msg.exec()
        except Exception:
            pass
        sys.exit(1)
