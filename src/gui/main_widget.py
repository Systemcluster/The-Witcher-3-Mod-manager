'''Main Widget'''

import os
import re
import shlex
import subprocess
from collections.abc import Callable
from os import path
from shutil import move
from sys import platform
from tempfile import TemporaryDirectory

from PySide6.QtCore import (
    QByteArray,
    QFileInfo,
    QMetaObject,
    QRect,
    QSignalBlocker,
    QSize,
    QStandardPaths,
    Qt,
    QThread,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QAction, QActionGroup, QCursor, QIcon, QResizeEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileIconProvider,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMenuBar,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStyle,
    QTextEdit,
    QToolBar,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from src.core.installer import Installer
from src.core.model import Model
from src.core.nxm import NexusFile, NxmDownloadWorker, NxmLink
from src.core.updater import UpdateCheckWorker
from src.globals import data
from src.globals.constants import TITLE, URL_GIT, URL_NEXUS_API_KEY, URL_WEB, translate
from src.gui.alerts import (
    MessageAlertIncompleteInstallation,
    MessageAlertScript,
    MessageUnsupportedOSAction,
)
from src.gui.details_dialog import DetailsDialog
from src.gui.themes import get_dark_palette, get_light_palette, get_system_palette
from src.gui.tree_widget import CustomTreeWidgetItem
from src.util import nxm_handler
from src.util.util import (
    debounceGui,
    formatUserError,
    getFile,
    getIcon,
    getKey,
    getProgramRootFolder,
    getSize,
    isData,
    openFile,
    openUrl,
    reconfigureGamePath,
    reconfigureScriptMergerPath,
    restartProgram,
    showAboutWindow,
    throttle,
)


class ModsSettingsEventHandler(FileSystemEventHandler):
    def __init__(self, callback: Callable[[FileSystemEvent], None]):
        super().__init__()
        self.callback = callback

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.is_directory or event.event_type not in ("modified", "created", "moved", "deleted"):
            return
        if any(path.basename(os.fsdecode(p)).casefold() == "mods.settings" for p in (event.src_path, event.dest_path)):
            self.callback(event)


class ModsSettingsWatcher(QThread):
    '''Watches for changes in mods.settings file and signals for UI updates'''

    refresh = Signal(object)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.modsEventHandler = ModsSettingsEventHandler(lambda e: self.refresh.emit(e))
        self.running = False
        self.observer = Observer()
        self.observer.schedule(self.modsEventHandler, path=data.getConfig().settings, recursive=False)
        self.observer.start()

    def stop(self):
        if hasattr(self, "observer") and self.observer is not None:
            self.observer.stop()
            self.observer.join()
            self.observer = None


class CustomMainWidget(QWidget):
    '''Main Widget'''

    def __init__(self, parent: QMainWindow, model: Model):
        super().__init__(parent)

        self.mainWindow = parent
        self.model = model
        self.searchString = ""

        # Nexus update checker state
        self.updateWorker: UpdateCheckWorker | None = None
        self.manualCheck = False
        self.updateIcon = self.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning)

        # Nexus "Mod Manager Download" state
        self.nxmQueue: list[NxmLink] = []
        self.nxmActive: NxmLink | None = None
        self.nxmWorker: NxmDownloadWorker | None = None
        self.nxmDirectory: TemporaryDirectory | None = None

        self.modsSettingsWatcher = ModsSettingsWatcher()
        # connect to a method so the refresh always runs on the GUI thread
        self.modsSettingsWatcher.refresh.connect(self.onModsSettingsChanged)
        app = QApplication.instance()
        if app is None:
            raise RuntimeError("Application has not been initialized")
        app.aboutToQuit.connect(self.modsSettingsWatcher.stop)
        app.aboutToQuit.connect(self.stopUpdateCheck)
        app.aboutToQuit.connect(self.stopNxmDownload)

        self.setupMainWindow()
        self.setupUI()
        self.setupMenuBar()

        self.createMenus()
        self.createActions()
        self.populateMenu()

        self.translateUi()
        self.configureUi()
        self.configureToolbar()
        self.restoreWindowState()
        self.checkLanguage()
        self.checkTheme()
        self.refreshList()

        QMetaObject.connectSlotsByName(self.mainWindow)

        self.mainWindow.resizeEvent = lambda e: self.onResize()  # type: ignore
        self.loadOrder.header().sectionResized.connect(lambda: self.onResize())
        self.treeWidget.header().sectionResized.connect(lambda: self.onResize())

        self.actionAlert_to_run_Script_Merger.setChecked(data.getConfig().allowpopups == "1")
        self.actionUseNativeFileDialogs.setChecked(data.getConfig().get("SETTINGS", "usenativedialog", "1") == "1")
        self.actionCheckForUpdates.setChecked(data.getConfig().checkforupdates == "1")
        self.actionHandleNxmLinks.setChecked(nxm_handler.isRegistered())
        self.actionHandleNxmLinks.setVisible(nxm_handler.SUPPORTED)

        self.maybeAutoCheckUpdates()

    @debounceGui(200)
    def onResize(self):
        '''Save window settings when resized'''
        data.getConfig().saveWindowSettings(self, self.mainWindow)

    def resizeEvent(self, event: QResizeEvent):
        '''Handle resize events'''
        self.onResize()

    def onModsSettingsChanged(self, _event=None):
        '''Handle external mods.settings changes'''
        if data.getConfig().write_priority_elapsed() < 350:
            return
        self.refreshLoadOrder()

    def restoreWindowState(self):
        '''Restore the toolbar position/layout saved from a previous session'''
        state = data.getConfig().get("WINDOW", "state")
        if state:
            try:
                self.mainWindow.restoreState(QByteArray.fromBase64(state.encode("ascii")))
            except Exception as err:
                print("failed to restore window state:", err)

    def setupMainWindow(self):
        '''Configure main window properties'''
        self.mainWindow.setObjectName("MainWindow")

        width = data.getConfig().get("WINDOW", "width")
        height = data.getConfig().get("WINDOW", "height")
        wini = int(width) if width else 1024
        hini = int(height) if height else 720

        self.mainWindow.resize(wini, hini)
        if data.getConfig().get("WINDOW", "maximized") == "1":
            self.mainWindow.setWindowState(self.mainWindow.windowState() | Qt.WindowState.WindowMaximized)
        self.mainWindow.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
        self.mainWindow.setWindowOpacity(1.0)
        self.mainWindow.setStatusTip("")
        self.mainWindow.setAutoFillBackground(False)
        self.mainWindow.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        self.mainWindow.setAcceptDrops(True)

    def setupMenuBar(self):
        '''Setup the menu bar'''
        self.menubar = QMenuBar(self.mainWindow)
        self.menubar.setGeometry(QRect(0, 0, 583, 21))
        self.menubar.setObjectName("menubar")
        self.mainWindow.setMenuBar(self.menubar)

        self.toolBar = QToolBar(self.mainWindow)
        self.toolBar.setObjectName("toolBar")
        self.mainWindow.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.toolBar)

    def setupUI(self):
        '''Setup all UI components'''
        # Central widget
        self.centralwidget = QWidget(self.mainWindow)
        self.centralwidget.setObjectName("centralwidget")
        self.verticalLayout_2 = QVBoxLayout(self.centralwidget)
        self.verticalLayout_2.setObjectName("verticalLayout_2")

        # Search widget
        self.searchWidget = QLineEdit(self.centralwidget)
        self.searchWidget.setObjectName("searchWidget")
        self.searchWidget.setPlaceholderText(translate("MainWindow", "Search"))
        self.verticalLayout_2.addWidget(self.searchWidget)

        # Setup tree widget
        self.setupTreeWidget()

        # Setup text output and buttons
        self.setupOutputArea()

        # Progress bar
        self.progressBar = QProgressBar(self.centralwidget)
        self.progressBar.setProperty("value", 0)
        self.progressBar.setObjectName("progressBar")
        self.verticalLayout_2.addWidget(self.progressBar)

        # Stretch factors
        self.verticalLayout_2.setStretch(0, 4)
        self.verticalLayout_2.setStretch(1, 1)

        self.mainWindow.setCentralWidget(self.centralwidget)

    def setupTreeWidget(self):
        '''Setup tree widget and load order panel'''
        # Mod list tree widget
        self.treeWidget = QTreeWidget(self.centralwidget)
        self.treeWidget.setMinimumSize(QSize(600, 350))
        self.treeWidget.setUniformRowHeights(True)
        self.treeWidget.setAnimated(True)
        self.treeWidget.setHeaderHidden(False)
        self.treeWidget.setColumnCount(8)
        self.treeWidget.setObjectName("treeWidget")
        self.treeWidget.header().setCascadingSectionResizes(True)
        self.treeWidget.header().setHighlightSections(False)
        self.treeWidget.header().setSortIndicatorShown(True)
        self.treeWidget.setSortingEnabled(True)

        # Splitter for the tree and load order
        self.horizontalSplitter_tree = QSplitter()
        self.horizontalSplitter_tree.setObjectName("horizontalSplitter_tree")
        self.horizontalSplitter_tree.addWidget(self.treeWidget)

        # Load order tree widget
        self.loadOrder = QTreeWidget(self.centralwidget)
        self.loadOrder.setUniformRowHeights(True)
        self.loadOrder.setAnimated(True)
        self.loadOrder.setHeaderHidden(False)
        self.loadOrder.setColumnCount(2)
        self.loadOrder.setObjectName("loadOrder")
        self.loadOrder.setMinimumWidth(200)
        self.loadOrder.setSortingEnabled(False)

        # Configure splitter
        self.horizontalSplitter_tree.addWidget(self.loadOrder)
        self.horizontalSplitter_tree.setCollapsible(0, False)
        self.horizontalSplitter_tree.setCollapsible(1, True)
        self.horizontalSplitter_tree.setStretchFactor(0, 3)
        self.horizontalSplitter_tree.setStretchFactor(1, 1)
        self.verticalLayout_2.addWidget(self.horizontalSplitter_tree)

    def setupOutputArea(self):
        '''Setup output text area and action buttons'''
        self.horizontalLayout_2 = QHBoxLayout()
        self.horizontalLayout_2.setObjectName("horizontalLayout_2")

        # Output text widget
        self.textEdit = QTextEdit(self.centralwidget)
        self.textEdit.setMaximumSize(QSize(16777215, 16777215))
        self.textEdit.setReadOnly(True)
        self.textEdit.setObjectName("textEdit")
        self.horizontalLayout_2.addWidget(self.textEdit)

        # Button layout
        self.verticalLayout = QVBoxLayout()
        self.verticalLayout.setObjectName("verticalLayout")

        # Script merger button
        self.scriptMergerButton = QPushButton(self.centralwidget)
        sizePolicy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        sizePolicy.setHorizontalStretch(0)
        sizePolicy.setVerticalStretch(0)
        sizePolicy.setHeightForWidth(self.scriptMergerButton.sizePolicy().hasHeightForWidth())
        self.scriptMergerButton.setSizePolicy(sizePolicy)
        self.scriptMergerButton.setMinimumSize(QSize(100, 50))
        self.scriptMergerButton.setObjectName("scriptMergerButton")
        self.verticalLayout.addWidget(self.scriptMergerButton)

        # Run game button
        self.runGameButton = QPushButton(self.centralwidget)
        sizePolicy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        sizePolicy.setHorizontalStretch(0)
        sizePolicy.setVerticalStretch(0)
        sizePolicy.setHeightForWidth(self.runGameButton.sizePolicy().hasHeightForWidth())
        self.runGameButton.setSizePolicy(sizePolicy)
        self.runGameButton.setMinimumSize(QSize(100, 50))
        self.runGameButton.setObjectName("runGameButton")
        self.verticalLayout.addWidget(self.runGameButton)

        # Add button layout to horizontal layout
        self.horizontalLayout_2.addLayout(self.verticalLayout)
        self.horizontalLayout_2.setStretch(0, 3)
        self.horizontalLayout_2.setStretch(1, 1)
        self.verticalLayout_2.addLayout(self.horizontalLayout_2)

    def configureUi(self):
        for i in range(self.treeWidget.header().count()):
            if not data.getConfig().getWindowSection(i):
                data.getConfig().setDefaultWindow()
                break

        self.treeWidget.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.treeWidget.header().setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        self.treeWidget.sortByColumn(1, Qt.SortOrder.AscendingOrder)

        self.loadOrder.header().setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        self.loadOrder.header().setStretchLastSection(False)
        self.loadOrder.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.loadOrder.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)

        self.resizeColumns()

        self.actionInstall_Mods.triggered.connect(self.installMods)
        self.actionUninstall_Mods.triggered.connect(self.uninstallMods)
        self.actionReinstall_Mods.triggered.connect(self.reinstallMods)
        self.actionAbout.triggered.connect(showAboutWindow)
        self.actionEnable_Disable_Mods.triggered.connect(self.enableDisableMods)
        self.actionRefresh_Mod_List.triggered.connect(lambda e: self.refreshList())
        self.actionRefresh_Load_Order.triggered.connect(lambda e: self.refreshLoadOrder())
        self.actionSelect_All_Mods.triggered.connect(self.selectAllMods)
        self.actionRun_The_Game.triggered.connect(self.runTheGame)
        self.actionRun_Script_Merger.triggered.connect(self.runScriptMerger)
        self.actionMain_Web_Page.triggered.connect(lambda: openUrl(URL_WEB))
        self.actionGitHub.triggered.connect(lambda: openUrl(URL_GIT))
        self.actionAlert_to_run_Script_Merger.triggered.connect(self.alertPopupChanged)
        self.actionUseNativeFileDialogs.triggered.connect(self.nativeFileDialogsChanged)
        self.actionCheckForUpdates.triggered.connect(self.checkForUpdatesChanged)
        self.actionSetNexusApiKey.triggered.connect(self.setNexusApiKey)
        self.actionHandleNxmLinks.triggered.connect(self.handleNxmLinksChanged)
        self.actionCheckUpdatesNow.triggered.connect(lambda: self.startUpdateCheck(manual=True))
        self.actionOpenNexusPage.triggered.connect(self.openNexusPage)
        self.actionSetNexusModId.triggered.connect(self.setNexusModId)
        self.actionChange_Game_Path.triggered.connect(self.changeGamePath)
        self.actionChange_Script_Merger_Path.triggered.connect(self.changeScriptMergerPath)
        self.actionClearOutput.triggered.connect(self.clear)
        self.actionRename.triggered.connect(self.rename)
        self.actionDetails.triggered.connect(self.details)
        self.actionOpenFolder.triggered.connect(self.openFolder)
        self.actionIncreasePriority.triggered.connect(self.increasePriority)
        self.actionDecreasePriority.triggered.connect(self.decreasePriority)
        self.actionIncreaseLoadOrderPriority.triggered.connect(self.increaseLoadOrderPriority)
        self.actionDecreaseLoadOrderPriority.triggered.connect(self.decreaseLoadOrderPriority)
        self.actionSetPriority.triggered.connect(self.setPriority)
        self.actionUnsetPriority.triggered.connect(self.unsetPriority)
        self.actionRestoreColumns.triggered.connect(self.restoreColumns)

        self.scriptMergerButton.clicked.connect(self.runScriptMerger)
        self.runGameButton.clicked.connect(self.runTheGame)

        self.treeWidget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.treeWidget.customContextMenuRequested.connect(self.openMenu)

        self.toolBar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.toolBar.customContextMenuRequested.connect(self.toolbarMenu)

        self.textEdit.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.textEdit.customContextMenuRequested.connect(self.openEditMenu)

        self.treeWidget.itemChanged.connect(self.modToggled)
        self.treeWidget.itemDoubleClicked.connect(self.modDoubleClicked)
        self.treeWidget.header().setStretchLastSection(False)

        self.loadOrder.itemDoubleClicked.connect(self.loadOrderDoubleClicked)

        self.searchWidget.textChanged.connect(self.setSearchString)

    def openByConfigKey(self, option):
        '''Open or run any kind of folder/file or executable by configuration key'''
        openFile(getattr(data.getConfig(), option))

    def configureToolbar(self):
        '''Creates and configures toolbar'''
        self.toolBar.clear()

        self.toolBar.addAction(self.actionInstall_Mods)
        self.toolBar.addAction(self.actionUninstall_Mods)
        self.toolBar.addAction(self.actionEnable_Disable_Mods)
        self.toolBar.setIconSize(QSize(32, 32))
        self.toolBar.addSeparator()

        actionTemp = QAction(self.mainWindow)
        actionTemp.triggered.connect(lambda: self.openByConfigKey("mods"))
        actionTemp.setText("M")
        actionTemp.setIconText(translate("MainWindow", "Mods"))
        actionTemp.setIcon(getIcon("mods.ico"))
        actionTemp.setToolTip(translate("MainWindow", "Open Mods folder"))
        self.toolBar.addAction(actionTemp)

        actionTemp = QAction(self.mainWindow)
        actionTemp.triggered.connect(lambda: self.openByConfigKey("dlc"))
        actionTemp.setText("D")
        actionTemp.setIconText(translate("MainWindow", "DLC"))
        actionTemp.setIcon(getIcon("dlc.ico"))
        actionTemp.setToolTip(translate("MainWindow", "Open DLC folder"))
        self.toolBar.addAction(actionTemp)

        actionTemp = QAction(self.mainWindow)
        actionTemp.triggered.connect(lambda: self.openByConfigKey("menu"))
        actionTemp.setText("I")
        actionTemp.setIconText(translate("MainWindow", "Menus"))
        actionTemp.setIcon(getIcon("menu.ico"))
        actionTemp.setToolTip(translate("MainWindow", "Open Menus folder"))
        self.toolBar.addAction(actionTemp)

        actionTemp = QAction(self.mainWindow)
        actionTemp.triggered.connect(lambda: self.openByConfigKey("settings"))
        actionTemp.setText("S")
        actionTemp.setIconText(translate("MainWindow", "Settings"))
        actionTemp.setIcon(getIcon("settings.ico"))
        actionTemp.setToolTip(translate("MainWindow", "Open Settings folder"))
        self.toolBar.addAction(actionTemp)

        self.toolBar.addSeparator()

        actionTemp = QAction(self.mainWindow)
        actionTemp.triggered.connect(lambda: openFile(data.getConfig().menu + "/input.xml"))
        actionTemp.setText(translate("MainWindow", "Input Xml"))
        actionTemp.setIcon(getIcon("xml.ico"))
        actionTemp.setToolTip(translate("MainWindow", "Open input.xml file"))
        self.toolBar.addAction(actionTemp)

        actionTemp = QAction(self.mainWindow)
        actionTemp.triggered.connect(lambda: openFile(data.getConfig().settings + "/input.settings"))
        actionTemp.setText(translate("MainWindow", "Input Settings"))
        actionTemp.setIcon(getIcon("input.ico"))
        actionTemp.setToolTip(translate("MainWindow", "Open input.settings file"))
        self.toolBar.addAction(actionTemp)

        actionTemp = QAction(self.mainWindow)
        actionTemp.triggered.connect(lambda: openFile(data.getConfig().settings + "/" + data.getConfig().usersettings))
        actionTemp.setText(translate("MainWindow", "User Settings"))
        actionTemp.setIcon(getIcon("user.ico"))
        actionTemp.setToolTip(translate("MainWindow", "Open user.settings file"))
        self.toolBar.addAction(actionTemp)

        actionTemp = QAction(self.mainWindow)
        actionTemp.triggered.connect(lambda: openFile(data.getConfig().settings + "/mods.settings"))
        actionTemp.setText(translate("MainWindow", "Mods Settings"))
        actionTemp.setIcon(getIcon("modset.ico"))
        actionTemp.setToolTip(translate("MainWindow", "Open mods.settings file"))
        self.toolBar.addAction(actionTemp)

        self.toolBar.addSeparator()

        for custom in data.getConfig().getOptions("TOOLBAR"):
            self.addToToolbar(custom)
        self.actionAddToToolbar = QAction(self.mainWindow)
        self.actionAddToToolbar.triggered.connect(self.addToToolbar)
        self.actionAddToToolbar.setText(translate("MainWindow", "Add New.."))

    def openMenu(self, position):
        '''Right click menu on mod list (Left panel)'''
        menu = QMenu()
        menu.addAction(self.actionDetails)
        menu.addSeparator()
        menu.addAction(self.actionSetPriority)
        menu.addAction(self.actionUnsetPriority)
        menu.addSeparator()
        menu.addAction(self.actionOpenFolder)
        menu.addAction(self.actionOpenNexusPage)
        menu.addAction(self.actionSetNexusModId)
        menu.addSeparator()
        menu.addAction(self.actionRename)
        menu.addAction(self.actionReinstall_Mods)
        menu.addAction(self.actionUninstall_Mods)
        menu.addAction(self.actionEnable_Disable_Mods)
        menu.exec(self.treeWidget.viewport().mapToGlobal(position))

    def openEditMenu(self, position):
        '''Right click menu on output'''
        menu = QMenu()
        menu.addAction(self.actionClearOutput)
        menu.exec(self.textEdit.viewport().mapToGlobal(position))

    def toolbarMenu(self, position):
        '''Right click menu on toolbar'''
        menu = QMenu(self.mainWindow)
        menu.addAction(self.actionAddToToolbar)
        rem = QMenu(menu)
        rem.setTitle(translate("MainWindow", "Remove.."))
        actions = self.toolBar.actions()[14:]
        for action in actions:
            temp = self.makeTempAction(action)
            rem.addAction(temp)
            del action
        menu.addAction(rem.menuAction())
        menu.exec(self.toolBar.mapToGlobal(position))

    def removeFromToolbar(self, action):
        '''Creates menu for removing actions from toolbar'''
        self.toolBar.removeAction(action)
        data.getConfig().removeOption("TOOLBAR", action.toolTip())

    def addToToolbar(self, selected=""):
        '''Adds custom action to the toolbar selected by user'''
        try:
            if not selected:
                temp = getFile(self)
                if temp:
                    selected = temp[0]
            if selected:
                fileInfo = QFileInfo(selected)
                iconProvider = QFileIconProvider()
                icon = iconProvider.icon(fileInfo)

                _, file = path.split(selected)
                fl, _ = path.splitext(file)
                actionTemp = QAction(self.mainWindow)
                actionTemp.triggered.connect(lambda: openFile(selected))
                actionTemp.setText(fl)
                actionTemp.setIcon(icon)
                actionTemp.setToolTip(selected)
                self.toolBar.addAction(actionTemp)
                data.getConfig().setOption("TOOLBAR", selected)
        except Exception as err:
            self.output(formatUserError(err))

    def restoreColumns(self):
        data.getConfig().setDefaultWindow()
        self.resizeColumns()

    def resizeColumns(self):
        for i in range(self.treeWidget.header().count()):
            self.treeWidget.header().resizeSection(i, data.getConfig().getWindowSection(i) or 60)
        for i in range(self.loadOrder.header().count() + 1):
            size = data.getConfig().getWindowSection(i, "lo")
            if size:
                self.loadOrder.header().resizeSection(i, size)
        try:
            hsplit0 = data.getConfig().get("WINDOW", "hsplit0")
            hsplit1 = data.getConfig().get("WINDOW", "hsplit1")
            if hsplit0 and hsplit1:
                self.horizontalSplitter_tree.setSizes([int(hsplit0), int(hsplit1)])
        except Exception as e:
            print(f"couldn't restore split: {e}")

    def output(self, appendation):
        '''Prints appendation to the output text field'''
        self.textEdit.append(appendation)

    def clear(self):
        '''Removes all text from output text field'''
        self.textEdit.setText("")

    def rename(self):
        '''Renames selected mod'''
        selected = self.getSelectedMods()
        if selected:
            try:
                renamed = 0
                for oldname in selected:
                    newname, ok = QInputDialog.getText(
                        None,
                        translate("MainWindow", "Rename") + " " + oldname,
                        translate("MainWindow", "Enter new mod name") + ": ",
                        QLineEdit.EchoMode.Normal,
                        oldname,
                    )
                    if ok and self.model.rename(oldname, newname):
                        renamed += 1
                    elif ok:
                        self.output(translate("MainWindow", "Couldn't rename") + " " + oldname)
                if renamed:
                    self.refreshList()
            except Exception as err:
                self.output(formatUserError(err))

    def details(self):
        '''Shows details of the selected mods'''
        selected = self.getSelectedMods()
        if selected:
            try:
                for modname in selected:
                    details = DetailsDialog(self, self.model.get(modname))
                    details.show()
            except Exception as err:
                self.output(formatUserError(err))

    def openFolder(self):
        '''Open folders of the selected mods/DLCs'''
        selected = self.getSelectedMods()
        if selected:
            try:
                for modname in selected:
                    mod = self.model.get(modname)
                    # Open mod folders
                    for file in mod.files:
                        self.model.explore(mod, file, is_dlc=False)
                    # Open DLC folders
                    for dlc in mod.dlcs:
                        self.model.explore(mod, dlc, is_dlc=True)
            except Exception as err:
                self.output(formatUserError(err))

    def modToggled(self, item, column):
        """Triggered when the mod check state is changed.
        Enables or disables the mod based on the current check state"""
        if column != 0:
            return
        mod = None
        try:
            mod = self.model.get(item.text(1))
            if (item.checkState(0) == Qt.CheckState.Checked) == mod.enabled:
                return
            if item.checkState(column) == Qt.CheckState.Checked:
                incomplete = mod.enable(self.model.all())
                if incomplete:
                    for i in incomplete:
                        self.output(
                            translate("MainWindow", "Note: Additions to ")
                            + i
                            + translate("MainWindow", " could not be automatically installed.")
                        )
            elif item.checkState(column) == Qt.CheckState.Unchecked:
                mod.disable(self.model.all())
            self.model.write()
            self.refreshLoadOrder()
            self.alertRunScriptMerger()
        except Exception as err:
            self.output(formatUserError(err))
        finally:
            if mod is not None:
                with QSignalBlocker(self.treeWidget):
                    item.setCheckState(0, Qt.CheckState.Checked if mod.enabled else Qt.CheckState.Unchecked)

    def modDoubleClicked(self):
        '''Triggered when double clicked on the mod'''
        self.setPriority()

    def loadOrderDoubleClicked(self, item):
        '''Triggered when double clicked on the mod on the right panel. Sets priority'''
        try:
            selected = item.text(0)
            if selected[0] == "~":
                QMessageBox.critical(
                    self,
                    translate("MainWindow", "Error"),
                    translate("MainWindow", "You cannot set priority to disabled mod") + " ",
                )
                return
            selectedvalue = item.text(1)
            if selectedvalue:
                value = int(selectedvalue)
            else:
                value = 0
            priority, ok = QInputDialog.getInt(
                self,
                translate("MainWindow", "Set Priority"),
                translate("MainWindow", "Enter new priority") + ": ",
                value,
                0,
            )
            if ok:
                data.getConfig().setPriority(str(selected), str(priority))
                data.getConfig().write_priority()
                self.refreshLoadOrder()
        except Exception as err:
            self.output(formatUserError(err))

    @throttle(25)
    def increaseLoadOrderPriority(self):
        '''Increases the priority of the selected mods in the load order list'''
        items = self.loadOrder.selectedItems()
        if items:
            item = items[0]
            selected = item.text(0)
            if selected.startswith("~"):
                self.output(translate("MainWindow", "You cannot set priority to disabled mod") + " '" + selected + "'")
                return
            selectedvalue = item.text(1)
            if selectedvalue:
                value = int(selectedvalue)
            else:
                value = 0
            value = value + 1
            data.getConfig().setPriority(str(selected), str(value))
            item.setText(1, str(value))
            data.getConfig().write_priority()
            self.syncEditedPriorities()

    @throttle(25)
    def decreaseLoadOrderPriority(self):
        '''Decreases the priority of the selected mods in the load order list'''
        items = self.loadOrder.selectedItems()
        if items:
            item = items[0]
            selected = item.text(0)
            if selected.startswith("~"):
                self.output(translate("MainWindow", "You cannot set priority to disabled mod") + " '" + selected + "'")
                return
            selectedvalue = item.text(1)
            if selectedvalue:
                value = max(-1, int(selectedvalue) - 1)
                if value < 0:
                    data.getConfig().removePriority(str(selected))
                    item.setText(1, "")
                else:
                    data.getConfig().setPriority(str(selected), str(value))
                    item.setText(1, str(value))
                data.getConfig().write_priority()
                self.syncEditedPriorities()

    def alertPopupChanged(self):
        '''Triggered when option to alert popup is changed. Saves the change'''
        if self.actionAlert_to_run_Script_Merger.isChecked():
            data.getConfig().allowpopups = "1"
        else:
            data.getConfig().allowpopups = "0"

        data.getConfig().write_config()

    def nativeFileDialogsChanged(self):
        '''Triggered when option to use native file dialogs is changed. Saves the change'''
        if self.actionUseNativeFileDialogs.isChecked():
            data.getConfig().set("SETTINGS", "usenativedialog", "1")
        else:
            data.getConfig().set("SETTINGS", "usenativedialog", "0")

    # --- Nexus mod update checking ---

    def checkForUpdatesChanged(self):
        '''Enables or disables the Nexus mod update checker from the Settings menu'''
        enabled = self.actionCheckForUpdates.isChecked()
        data.getConfig().checkforupdates = "1" if enabled else "0"
        data.getConfig().write_config()
        if enabled:
            if not data.getConfig().nexusapikey:
                answer = QMessageBox.question(
                    self,
                    translate("MainWindow", "Nexus API Key"),
                    translate(
                        "MainWindow",
                        "Checking for mod updates needs a personal Nexus Mods API key.\nDo you want to set it now?",
                    ),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                if answer == QMessageBox.StandardButton.Yes:
                    self.setNexusApiKey()
            self.startUpdateCheck(manual=False)
        elif self.updateWorker is not None:
            self.updateWorker.cancel()
        self.refreshUpdateIcons()

    def setNexusApiKey(self):
        '''Prompts the user for their personal Nexus Mods API key and stores it'''
        current = data.getConfig().nexusapikey
        key, ok = QInputDialog.getText(
            self,
            translate("MainWindow", "Nexus API Key"),
            translate("MainWindow", "Paste your personal Nexus Mods API key.")
            + "\n"
            + translate("MainWindow", "You can create one at:")
            + "\n"
            + URL_NEXUS_API_KEY,
            QLineEdit.EchoMode.Password,
            current,
        )
        if ok:
            if self.updateWorker is not None and current != key.strip():
                self.updateWorker.cancel()
            data.getConfig().nexusapikey = key.strip()
            data.getConfig().write_config()
            if key.strip():
                self.output(translate("MainWindow", "Nexus API key saved."))
            else:
                self.output(translate("MainWindow", "Nexus API key cleared."))

    def maybeAutoCheckUpdates(self):
        '''Runs an update check on startup when the feature and a key are set'''
        if data.getConfig().checkforupdates == "1" and data.getConfig().nexusapikey:
            self.startUpdateCheck(manual=False)

    def startUpdateCheck(self, manual=False):
        '''Starts a background check of installed Nexus mods for newer versions'''
        if self.updateWorker is not None:
            if manual:
                self.output(translate("MainWindow", "An update check is already running."))
            return
        apikey = data.getConfig().nexusapikey
        if not apikey:
            if manual:
                self.setNexusApiKey()
                apikey = data.getConfig().nexusapikey
            if not apikey:
                if manual:
                    self.output(
                        translate(
                            "MainWindow",
                            "No Nexus API key set. Set one from Settings > Mod Updates.",
                        )
                    )
                return
        mods = [mod for mod in self.model.all() if mod.modid]
        if not mods:
            if manual:
                self.output(
                    translate(
                        "MainWindow",
                        "No installed mods have a known Nexus mod id. "
                        "Reinstall them from their Nexus download, or set the id manually.",
                    )
                )
            return
        self.output(
            translate("MainWindow", "Checking") + f" {len(mods)} " + translate("MainWindow", "mods for updates...")
        )
        self.manualCheck = manual
        self.updateWorker = UpdateCheckWorker(mods, apikey, self)
        if manual:
            self.updateWorker.progress.connect(self.onUpdateCheckProgress)
        self.updateWorker.finished.connect(self.onUpdateCheckDone)
        self.updateWorker.start()

    def stopUpdateCheck(self):
        '''Cancels a running update check and waits for the worker to finish'''
        if self.updateWorker is not None:
            self.updateWorker.cancel()
            self.updateWorker.wait()

    @Slot(int, int)
    def onUpdateCheckProgress(self, current, total):
        '''Updates the progress bar while checking for updates'''
        if self.manualCheck and total:
            self.setProgress(100 * current / total)

    def onModUpdateChecked(self, mod, success, message):
        '''Reports the result of checking a single mod'''
        if not success:
            self.output(translate("MainWindow", "Update check failed for") + f" '{mod.name}': {message}")
        elif mod.updateavailable:
            self.output(
                "> "
                + mod.name
                + ": "
                + translate("MainWindow", "update available")
                + f" ({mod.version or '?'} → {mod.latestversion or '?'})"
            )

    @Slot()
    def onUpdateCheckDone(self):
        '''Apply completed results only to the same installations on the GUI thread.'''
        worker = self.updateWorker
        if worker is None:
            return
        self.updateWorker = None
        worker.deleteLater()
        if self.manualCheck:
            self.setProgress(0)
            self.manualCheck = False
        if worker.cancelled.is_set():
            return
        checked = updates = errors = 0
        for result in worker.results:
            mod = self.model.modList.get(result.target.name)
            if mod is None or not result.apply(mod):
                continue
            if result.error:
                errors += 1
            else:
                checked += 1
                updates += int(mod.updateavailable)
            if not result.error or result.error != worker.stopReason:
                self.onModUpdateChecked(mod, not result.error, result.error)
        if checked:
            self.model.write()
            self.refreshUpdateIcons()
        if worker.stopReason:
            self.output(worker.stopReason)
        self.output(
            "> "
            + (
                translate("Nexus", "Update check stopped")
                if worker.stopReason
                else translate("MainWindow", "Update check finished")
            )
            + ": "
            + f"{checked} "
            + translate("MainWindow", "checked")
            + f", {updates} "
            + translate("MainWindow", "with updates")
            + (f", {errors} " + translate("MainWindow", "errors") if errors else "")
        )

    def openNexusPage(self):
        '''Opens the Nexus Mods page for the selected mods'''
        selected = self.getSelectedMods()
        if not selected:
            return
        for modname in selected:
            mod = self.model.get(modname)
            if mod.nexusurl:
                openUrl(mod.nexusurl)
            else:
                self.output(
                    translate("MainWindow", "No Nexus mod id known for")
                    + f" '{modname}'. "
                    + translate("MainWindow", "You can set it with 'Set Nexus Mod ID'.")
                )

    def setNexusModId(self):
        '''Lets the user assign a Nexus mod id to the selected mods manually'''
        selected = self.getSelectedMods()
        if not selected:
            return
        changed = False
        for modname in selected:
            mod = self.model.get(modname)
            text, ok = QInputDialog.getText(
                self,
                translate("MainWindow", "Set Nexus Mod ID") + " - " + modname,
                translate("MainWindow", "Enter the Nexus mod id (the number in the mod's URL) or paste the URL:"),
                QLineEdit.EchoMode.Normal,
                mod.modid or "",
            )
            if not ok:
                continue
            value = text.strip()
            match = re.fullmatch(
                r"(?:(?:https?://)?(?:www\.)?nexusmods\.com/witcher3/mods/)?([1-9][0-9]*)/?(?:[?#].*)?",
                value,
                re.IGNORECASE,
            )
            if value and not match:
                self.output(translate("Nexus", "Enter a valid Witcher 3 Nexus mod ID or URL."))
                continue
            modid = match[1] if match else ""
            if modid == mod.modid:
                continue
            mod.modid = modid
            mod.resetUpdateCheck()
            changed = True
        if changed:
            self.model.write()
            self.refreshUpdateIcons()

    # --- Nexus "Mod Manager Download" links ---

    def handleNxmLinksChanged(self):
        '''Starts or stops handling the nxm links of the Nexus website'''
        enabled = self.actionHandleNxmLinks.isChecked()
        try:
            if enabled:
                nxm_handler.register()
                self.output(translate("Nexus", "'Mod Manager Download' links for The Witcher 3 now open here."))
                if nxm_handler.previousHandler():
                    self.output(translate("Nexus", "Links for other games are passed to the previous mod manager."))
            else:
                nxm_handler.unregister()
                self.output(translate("Nexus", "'Mod Manager Download' links are no longer handled here."))
        except OSError as error:
            self.output(formatUserError(error))
        self.actionHandleNxmLinks.setChecked(nxm_handler.isRegistered())

    def openNxmLink(self, url: str) -> None:
        '''Queues the file of a Nexus link for download and installation'''
        window = self.mainWindow
        window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
        window.raise_()
        window.activateWindow()
        try:
            link = NxmLink.parse(url)
        except ValueError:
            self.output(translate("Nexus", "This Nexus link is not a Witcher 3 mod file."))
            return
        if link == self.nxmActive or link in self.nxmQueue:
            self.output(translate("Nexus", "This file is already being downloaded."))
            return
        self.nxmQueue.append(link)
        self.startNxmDownload()

    def startNxmDownload(self) -> None:
        '''Starts the next queued download unless one is being downloaded or installed'''
        if self.nxmActive is not None or not self.nxmQueue:
            return
        self.nxmActive = self.nxmQueue.pop(0)
        if not data.getConfig().nexusapikey:
            self.setNexusApiKey()
        apikey = data.getConfig().nexusapikey
        if not apikey:
            self.nxmActive = None
            self.nxmQueue.clear()
            self.output(translate("MainWindow", "No Nexus API key set. Set one from Settings > Mod Updates."))
            return
        try:
            self.nxmDirectory = TemporaryDirectory(prefix="tw3mm-nxm-", ignore_cleanup_errors=True)
        except OSError as error:
            self.nxmActive = None
            self.output(formatUserError(error))
            return
        self.nxmWorker = NxmDownloadWorker(self.nxmActive, apikey, self.nxmDirectory.name, self)
        self.nxmWorker.named.connect(self.onNxmDownloadNamed)
        self.nxmWorker.progress.connect(self.onNxmDownloadProgress)
        self.nxmWorker.finished.connect(self.onNxmDownloadDone)
        self.nxmWorker.start()

    def stopNxmDownload(self) -> None:
        '''Cancels the running download and waits for the worker to finish'''
        self.nxmQueue.clear()
        if self.nxmWorker is not None:
            self.nxmWorker.cancel()
            self.nxmWorker.wait()
        if self.nxmDirectory is not None:
            self.nxmDirectory.cleanup()

    @Slot(str)
    def onNxmDownloadNamed(self, name: str) -> None:
        self.output(translate("Nexus", "Downloading") + " " + name)

    @Slot(float)
    def onNxmDownloadProgress(self, progress: float) -> None:
        self.setProgress(100 * progress)

    @Slot()
    def onNxmDownloadDone(self) -> None:
        '''Installs the downloaded file and continues with the next one'''
        worker = self.nxmWorker
        if worker is None or worker.cancelled.is_set():
            return
        # An open dialog may belong to another installation. Never start a second one inside it.
        if worker.file and QApplication.activeModalWidget() is not None:
            QTimer.singleShot(500, self, self.onNxmDownloadDone)
            return
        self.nxmWorker = None
        worker.deleteLater()
        self.setProgress(0)
        if worker.file is None:
            self.output(translate("Nexus", "Download failed:") + " " + worker.error)
        elif not self.installModFiles([worker.file.path], worker.file):
            self.keepNxmArchive(worker.file.path)
        if self.nxmDirectory is not None:
            self.nxmDirectory.cleanup()
            self.nxmDirectory = None
        self.nxmActive = None
        self.startNxmDownload()

    def keepNxmArchive(self, archive: str) -> None:
        '''Keeps an archive that needs manual steps in the downloads folder'''
        directory = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        stem, extension = path.splitext(path.basename(archive))
        target = path.join(directory, stem + extension)
        number = 1
        while path.lexists(target):
            target = path.join(directory, f"{stem} ({number}){extension}")
            number += 1
        try:
            os.makedirs(directory, exist_ok=True)
            move(archive, target)
        except OSError as error:
            self.output(formatUserError(error))
            return
        self.output(translate("Nexus", "The downloaded archive was kept for manual installation:") + " " + target)

    def changeLanguage(self, language):
        '''Triggered when language is changed. Saves the change and restarts the program'''
        data.getConfig().language = str(language)
        button = QMessageBox.question(
            self,
            translate("MainWindow", "Change language"),
            translate("MainWindow", "You need to restart the program to apply the changes.")
            + "\n"
            + translate("MainWindow", "Do you want to restart it now?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if button == QMessageBox.StandardButton.Yes:
            restartProgram()

    def checkLanguage(self):
        '''Checks which language is selected, and checks it'''
        language = data.getConfig().language
        for lang in self.menuSelect_Language.actions():
            if language == lang.text() + ".qm":
                lang.setChecked(True)
                break

    def setPriority(self):
        '''Sets the priority of the selected mods'''
        try:
            selected = self.getSelectedMods()
            if selected:
                old_priority = self.model.get(selected[0]).priority
                if not old_priority or not old_priority.isdecimal():
                    old_priority = 0
                else:
                    old_priority = int(old_priority)
                priority, ok = QInputDialog.getInt(
                    self,
                    translate("MainWindow", "Set Priority"),
                    translate("MainWindow", "Enter new priority: "),
                    old_priority,
                    0,
                )
                if not ok:
                    return
                for modname in selected:
                    mod = self.model.get(modname)
                    if mod.enabled:
                        mod.priority = priority
                    else:
                        self.output(
                            translate("MainWindow", "You cannot set priority to disabled mod") + " '" + modname + "'"
                        )
                data.getConfig().write_priority()
                self.refreshList()
        except Exception as err:
            self.output(formatUserError(err))

    def unsetPriority(self):
        '''Removes priority of the selected mods'''
        selected = self.getSelectedMods()
        if selected:
            for modname in selected:
                self.model.get(modname).priority = None
            data.getConfig().write_priority()
            self.refreshList()

    @throttle(25)
    def increasePriority(self):
        '''Increases the priority of the selected mods'''
        selected = self.getSelectedMods()
        if selected:
            for modname in selected:
                mod = self.model.get(modname)
                if mod.enabled:
                    mod.increasePriority()
                else:
                    self.output(
                        translate("MainWindow", "You cannot set priority to disabled mod") + " '" + modname + "'"
                    )
            data.getConfig().write_priority()
            self.refreshList()

    @throttle(25)
    def decreasePriority(self):
        '''Decreases the priority of the selected mods'''
        selected = self.getSelectedMods()
        if selected:
            for modname in selected:
                mod = self.model.get(modname)
                if mod.enabled:
                    mod.decreasePriority()
                else:
                    self.output(
                        translate("MainWindow", "You cannot set priority to disabled mod") + " '" + modname + "'"
                    )
            data.getConfig().write_priority()
            self.refreshList()

    def changeGamePath(self):
        '''Changes game path'''
        if reconfigureGamePath():
            self.refreshList()
            self.translateUi()
            self.configureToolbar()

    def changeScriptMergerPath(self):
        '''Changes script merger path'''
        reconfigureScriptMergerPath()

    def installMods(self):
        '''Installs selected mods'''
        self.clear()
        file = getFile(self, data.getConfig().lastpath or "", "*.zip *.rar *.7z")
        self.installModFiles(file)

    def installModFiles(self, file, nexus: NexusFile | None = None) -> bool:
        '''Installs passed list of mods. Returns whether nothing is left to do manually'''
        successCount = 0
        errorCount = 0
        incompleteCount = 0
        try:
            if file:
                progress = 0
                progressMax = len(file)
                installer = Installer(self.model, output=self.output)
                for mod in file:
                    progressStart = 100 * progress / progressMax
                    progressEnd = 100 * (progress + 1) / progressMax
                    progressCur = progressEnd - progressStart
                    installer.progress = lambda p: self.setProgress(progressStart + progressCur * p)
                    result, count, incomplete = installer.installMod(mod, nexus)
                    if result:
                        successCount += count
                    else:
                        errorCount += 1
                    if incomplete:
                        incompleteCount += 1
                    progress += 1
                    self.setProgress(100 * progress / progressMax)
                if nexus is None:
                    lastpath, _ = path.split(file[0])
                    data.getConfig().lastpath = lastpath
                self.refreshList()
                if incompleteCount:
                    MessageAlertIncompleteInstallation()
                if successCount:
                    self.alertRunScriptMerger()
                self.setProgress(0)
            else:
                self.output(translate("MainWindow", "Installation canceled"))
        except Exception as err:
            self.setProgress(0)
            self.output(formatUserError(err))
            errorCount += 1
        self.output(
            "> "
            + translate("MainWindow", "Installed")
            + f" {successCount} "
            + translate("MainWindow", "mods, DLCs or native files")
            + f" ({errorCount} "
            + translate("MainWindow", "errors")
            + ")"
            + (f" ({incompleteCount} " + translate("MainWindow", "incomplete") + ")" if incompleteCount else "")
        )
        return not errorCount and not incompleteCount

    def uninstallMods(self):
        '''Uninstalls selected mods'''
        try:
            selected = self.getSelectedMods()
            if selected:
                errors = 0
                clicked = QMessageBox.question(
                    self,
                    translate("MainWindow", "Confirm"),
                    translate("MainWindow", "Are you sure you want to uninstall ")
                    + str(len(selected))
                    + translate("MainWindow", " selected mods?"),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                if clicked == QMessageBox.StandardButton.Yes:
                    progress = 0
                    progressMax = len(selected)
                    installer = Installer(self.model, output=self.output)
                    for modname in selected:
                        success = installer.uninstallMod(self.model.get(modname))
                        if not success:
                            errors += 1
                        progress += 1
                        self.setProgress(100 * progress / progressMax)
                    self.refreshList()
                    self.setProgress(0)
                    if errors:
                        self.output(
                            translate("MainWindow", "Failed to uninstall ")
                            + str(errors)
                            + " "
                            + translate("MainWindow", "mods")
                        )
                    else:
                        self.alertRunScriptMerger()
        except Exception as err:
            self.setProgress(0)
            self.output(formatUserError(err))

    def reinstallMods(self):
        '''Reinstalls selected mods'''
        try:
            selected = self.getSelectedMods()
            if selected:
                errors = 0
                incompleteCount = 0
                clicked = QMessageBox.question(
                    self,
                    translate("MainWindow", "Confirm"),
                    translate("MainWindow", "Restore default settings for ")
                    + str(len(selected))
                    + translate("MainWindow", " selected mods?")
                    + "\n\n"
                    + translate(
                        "MainWindow",
                        "This resets mod settings to their defaults and enables disabled mods.\n"
                        "Mod files and missing menu XML files are not restored.",
                    ),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                if clicked == QMessageBox.StandardButton.Yes:
                    self.setProgress(20)
                    installer = Installer(self.model, output=self.output)
                    for modname in selected:
                        success, incomplete = installer.reinstallMod(self.model.get(modname))
                        if not success:
                            errors += 1
                        if incomplete:
                            incompleteCount += 1
                    self.setProgress(100)
                    self.refreshList()
                    self.setProgress(0)
                    if incompleteCount:
                        MessageAlertIncompleteInstallation()
                    if errors:
                        self.output(
                            translate("MainWindow", "Failed to reinstall ")
                            + str(errors)
                            + " "
                            + translate("MainWindow", "mods")
                        )
                    if errors < len(selected):
                        self.alertRunScriptMerger()
        except Exception as err:
            self.setProgress(0)
            self.output(formatUserError(err))

    @staticmethod
    def launchThroughSteam():
        return data.getConfig().steam and (platform not in ("win32", "cygwin") or data.getConfig().gameversion == "re")

    @staticmethod
    def gameLaunchLabel():
        if not data.getConfig().gamelaunchcommand and CustomMainWidget.launchThroughSteam():
            return "Steam"
        return data.getConfig().graphicsapi

    def runTheGame(self):
        '''Runs the game'''
        try:
            command = data.getConfig().gamelaunchcommand
            if command:
                subprocess.Popen(command if platform in ("win32", "cygwin") else shlex.split(command))
            elif CustomMainWidget.launchThroughSteam():
                openUrl("steam://rungameid/292030")
            else:
                gamepath = data.getConfig().gameexe
                if not gamepath:
                    raise ValueError("No game executable configured")
                directory, _ = path.split(gamepath)
                if platform in ("win32", "cygwin"):
                    subprocess.Popen([gamepath], cwd=directory)
                elif platform in ("linux", "darwin"):
                    subprocess.Popen(["wine", gamepath], cwd=directory)
                else:
                    MessageUnsupportedOSAction("")
        except Exception as err:
            self.output(formatUserError(err))

    def runScriptMerger(self):
        '''Runs script merger'''
        try:
            scriptmergerpath = data.getConfig().scriptmerger
            if not scriptmergerpath:
                self.changeScriptMergerPath()
                scriptmergerpath = data.getConfig().scriptmerger
            if not scriptmergerpath:
                return
            directory, _ = path.split(scriptmergerpath)
            if platform == "win32" or platform == "cygwin":
                subprocess.Popen([scriptmergerpath], cwd=directory)
            elif platform == "linux" or platform == "darwin":
                command = data.getConfig().mergerlaunchcommand
                if command:
                    subprocess.Popen(command, cwd=directory, shell=True)
                else:
                    subprocess.Popen(["wine", scriptmergerpath], cwd=directory)
            else:
                MessageUnsupportedOSAction("")
        except Exception as err:
            self.output(formatUserError(err))

    def selectAllMods(self):
        '''Selects all mods in the list'''
        self.treeWidget.selectAll()

    def enableDisableMods(self):
        '''Changes checked state of the selected mods'''
        try:
            selected = self.treeWidget.selectedItems()
            if not selected:
                return
            self.setProgress(0)
            progress = 0
            progressMax = len(selected)
            for item in selected:
                if item.checkState(0) == Qt.CheckState.Checked:
                    item.setCheckState(0, Qt.CheckState.Unchecked)
                else:
                    item.setCheckState(0, Qt.CheckState.Checked)
                progress += 1
                self.setProgress(100 * progress / progressMax)
            self.refreshList()
            self.alertRunScriptMerger()
            self.setProgress(0)
        except Exception as err:
            self.setProgress(0)
            self.output(formatUserError(err))

    def setSearchString(self, searchString):
        self.searchString = searchString
        self.refreshList(False)

    # Helpers

    @throttle(200)
    def refreshList(self, write=True):
        '''Refreshes mod list'''
        try:
            selected = self.getSelectedMods()
            self.treeWidget.clear()
            moddata = []
            for mod in self.model.all():
                if len(self.searchString) > 0:
                    if self.searchString.lower() not in mod.name.lower():
                        continue
                moddata += mod.files
                modsize = 0
                for modfile in mod.files:
                    mods_directory = data.getConfig().mods
                    if mods_directory is None:
                        raise ValueError("No game directory configured for mod files")
                    modsize += getSize(mods_directory + "/" + modfile)
                    modsize += getSize(mods_directory + "/~" + modfile)
                for dlcfile in mod.dlcs:
                    dlc_directory = data.getConfig().dlc
                    if dlc_directory is None:
                        raise ValueError("No game directory configured for DLC files")
                    modsize += getSize(dlc_directory + "/" + dlcfile)
                    modsize += getSize(dlc_directory + "/~" + dlcfile)
                for native in mod.nativefiles:
                    for suffix in ("", ".disabled"):
                        filename = path.join(data.getConfig().game, native + suffix)
                        if path.isfile(filename):
                            modsize += path.getsize(filename)
                userstr = translate("MainWindow", "No")
                if mod.usersettings:
                    userstr = translate("MainWindow", "Yes")
                self.addToList(
                    mod.enabled,
                    mod.name,
                    mod.priority,
                    len(mod.files),
                    len(mod.dlcs),
                    len(mod.menus),
                    len(mod.xmlkeys),
                    len(mod.hidden),
                    len(mod.inputsettings),
                    userstr,
                    modsize,
                    mod.date,
                    mod,
                )
            for item in selected:
                rows = self.treeWidget.findItems(item, Qt.MatchFlag.MatchEndsWith, 1)
                if rows:
                    for row in rows:
                        row.setSelected(True)
            if write:
                self.refreshLoadOrder()
                self.model.write()
        except Exception as err:
            self.output(translate("MainWindow", "Couldn't refresh list: ") + f"{formatUserError(err)}")
            return err
        return None

    @debounceGui(100)
    def syncEditedPriorities(self):
        # Keep the current load-order item and scroll position during keyboard edits.
        self.syncPackagePriorities(clearMissing=True)

    def syncPackagePriorities(self, *, clearMissing: bool):
        changed = False
        for mod in self.model.all():
            previous = mod.priority
            mod.checkPriority(clearMissing=clearMissing)
            if previous != mod.priority:
                changed = True
                for row in self.treeWidget.findItems(
                    mod.name, Qt.MatchFlag.MatchExactly | Qt.MatchFlag.MatchCaseSensitive, 1
                ):
                    row.setText(2, mod.priority)
        if changed:
            self.model.write()

    @debounceGui(100)
    def refreshLoadOrder(self):
        '''Refreshes right panel list - load order'''
        try:
            selected = self.getSelectedFiles()
            if not data.getConfig().readPriority():
                return
            self.syncPackagePriorities(clearMissing=data.getConfig().priorityLastWritten is not None)
            dirs = []
            for data_ in os.listdir(data.getConfig().mods):
                templist = []
                templist.append(data_)
                prt = data.getConfig().getPriority(data_.removeprefix("~"))
                if prt and prt.isdecimal():
                    temp = int(prt)
                else:
                    temp = float("inf")
                templist.append(temp)
                dirs.append(templist)
            dirs = sorted(dirs, key=getKey)
            self.loadOrder.clear()
            for directory in dirs:
                if isData(directory[0]):
                    if directory[1] == float("inf"):
                        res = ""
                    else:
                        res = str(directory[1])
                    dirlist = [directory[0], res]
                    item = CustomTreeWidgetItem(dirlist)
                    item.setTextAlignment(1, Qt.AlignmentFlag.AlignCenter)
                    self.loadOrder.addTopLevelItem(item)
            for name in selected:
                flags = Qt.MatchFlag.MatchExactly | Qt.MatchFlag.MatchCaseSensitive
                rows = self.loadOrder.findItems(name, flags, 0)
                if not rows:
                    toggled = name[1:] if name.startswith("~") else "~" + name
                    rows = self.loadOrder.findItems(toggled, flags, 0)
                for row in rows:
                    row.setSelected(True)
        except Exception as err:
            self.output(translate("MainWindow", "Couldn't read or refresh load order: ") + f"{formatUserError(err)}")
            return err
        return None

    def setProgress(self, currentProgress):
        '''Sets the progress to currentProgress'''
        self.progressBar.setProperty("value", currentProgress)

    def addToList(
        self,
        on,
        name,
        prio,
        data_,
        dlc,
        menu,
        keys,
        hidden,
        inputkeys,
        settings,
        size,
        date,
        mod=None,
    ):
        '''Adds mod data to the list'''
        if data_ == 0:
            datastr = "-"
        else:
            datastr = str(data_)
        if dlc == 0:
            dlcstr = "-"
        else:
            dlcstr = str(dlc)
        if menu == 0:
            menustr = "-"
        else:
            menustr = str(menu)
        if keys == 0:
            keystr = "-"
        else:
            keystr = str(keys)
        if inputkeys == 0:
            inkeystr = "-"
        else:
            inkeystr = str(inputkeys)
        if hidden == 0:
            hiddenstr = "-"
        else:
            hiddenstr = str(hidden)
        size //= 1024
        if size // 1024 == 0:
            sizestr = str(size) + "KB"
        else:
            size /= 1024
            sizestr = f"{size:.1f}" + "MB"
        proplist = [
            "",
            str(name),
            str(prio),
            datastr,
            dlcstr,
            menustr,
            keystr,
            hiddenstr,
            inkeystr,
            str(settings),
            sizestr,
            str(date),
        ]
        item = CustomTreeWidgetItem(proplist)
        item.setTextAlignment(2, Qt.AlignmentFlag.AlignCenter)
        item.setTextAlignment(3, Qt.AlignmentFlag.AlignCenter)
        item.setTextAlignment(4, Qt.AlignmentFlag.AlignCenter)
        item.setTextAlignment(5, Qt.AlignmentFlag.AlignCenter)
        item.setTextAlignment(6, Qt.AlignmentFlag.AlignCenter)
        item.setTextAlignment(7, Qt.AlignmentFlag.AlignCenter)
        item.setTextAlignment(8, Qt.AlignmentFlag.AlignCenter)
        item.setTextAlignment(9, Qt.AlignmentFlag.AlignCenter)
        item.setTextAlignment(10, Qt.AlignmentFlag.AlignRight)
        item.setTextAlignment(11, Qt.AlignmentFlag.AlignCenter)
        if on:
            item.setCheckState(0, Qt.CheckState.Checked)
        else:
            item.setCheckState(0, Qt.CheckState.Unchecked)
        self.setUpdateIcon(item, mod)
        self.treeWidget.addTopLevelItem(item)
        return item

    def refreshUpdateIcons(self):
        for index in range(self.treeWidget.topLevelItemCount()):
            item = self.treeWidget.topLevelItem(index)
            if item is not None:
                self.setUpdateIcon(item, self.model.modList.get(item.text(1)))

    def setUpdateIcon(self, item, mod):
        tooltip = ""
        if mod is not None and data.getConfig().checkforupdates == "1" and mod.updateavailable:
            item.setIcon(1, self.updateIcon)
            latest = mod.latestversion or translate("MainWindow", "newer version")
            current = mod.version or translate("MainWindow", "unknown")
            tooltip = (
                translate("MainWindow", "Update available on Nexus")
                + f": {current} → {latest}"
                + "\n"
                + translate("MainWindow", "Right-click and choose 'Open Nexus Page' to download it.")
            )
        else:
            item.setIcon(1, QIcon())
        if mod is not None and mod.nativefiles:
            native = translate("MainWindow", "Native files:") + "\n" + "\n".join(mod.nativefiles)
            tooltip = tooltip + "\n\n" + native if tooltip else native
        item.setToolTip(1, tooltip)

    def getSelectedMods(self):
        '''Returns list of mod names of the selected mods'''
        array = []
        getSelected = self.treeWidget.selectedItems()
        if getSelected:
            for selected in getSelected:
                baseNode = selected
                array.append(baseNode.text(1))
        return array

    def getSelectedFiles(self):
        array = []
        getSelected = self.loadOrder.selectedItems()
        if getSelected:
            for selected in getSelected:
                baseNode = selected
                array.append(baseNode.text(0))
        return array

    def makeTempAction(self, action):
        '''Temp function for bypassing actions with same names problem'''
        temp = QAction(action)
        temp.setText(action.text())
        temp.setIcon(action.icon())
        temp.triggered.connect(lambda: self.removeFromToolbar(action))
        return temp

    def makeLangAction(self, ts):
        name, _ = path.splitext(ts)
        action = QAction()
        action.setText(name)
        action.setToolTip(name)
        action.setCheckable(True)
        action.setChecked(False)
        action.triggered.connect(lambda: self.changeLanguage(ts))
        return action

    @throttle(2000)
    def alertRunScriptMerger(self):
        '''Shows previous dialog based on settings'''
        if data.getConfig().allowpopups == "1":
            res = MessageAlertScript()
            if res == QMessageBox.StandardButton.Yes:
                self.runScriptMerger()

    def changeTheme(self, theme):
        data.getConfig().theme = theme
        if theme == "Dark":
            data.getApp().setPalette(get_dark_palette())
        elif theme == "Light":
            data.getApp().setPalette(get_light_palette())
        else:
            data.getApp().setPalette(get_system_palette())
        data.getConfig().write_config()

    def checkTheme(self):
        theme = data.getConfig().theme
        for action in self.menuSelect_Theme.actions():
            if action.text() == theme:
                action.setChecked(True)
                break

    def createActions(self):
        '''Create all action objects'''
        self.actionInstall_Mods = QAction(self.mainWindow)
        self.actionInstall_Mods.setIcon(getIcon("Add.ico"))
        self.actionInstall_Mods.setIconVisibleInMenu(False)
        self.actionInstall_Mods.setObjectName("actionInstall_Mods")
        self.actionInstall_Mods.setIconText(translate("MainWindow", "Add"))

        self.actionRestoreColumns = QAction(self.mainWindow)
        self.actionRestoreColumns.setIconVisibleInMenu(False)
        self.actionRestoreColumns.setObjectName("actionRestoreColumns")

        self.actionUninstall_Mods = QAction(self.mainWindow)
        self.actionUninstall_Mods.setIcon(getIcon("rem.ico"))
        self.actionUninstall_Mods.setIconVisibleInMenu(False)
        self.actionUninstall_Mods.setObjectName("actionUninstall_Mods")
        self.actionUninstall_Mods.setIconText(translate("MainWindow", "Remove"))

        self.actionEnable_Disable_Mods = QAction(self.mainWindow)
        self.actionEnable_Disable_Mods.setIcon(getIcon("check.ico"))
        self.actionEnable_Disable_Mods.setIconVisibleInMenu(False)
        self.actionEnable_Disable_Mods.setObjectName("actionEnable_Disable_Mods")
        self.actionEnable_Disable_Mods.setIconText(translate("MainWindow", "Toggle"))

        self.actionReinstall_Mods = QAction(self.mainWindow)
        self.actionReinstall_Mods.setObjectName("actionReinstall_Mods")

        self.actionRefresh_Mod_List = QAction(self.mainWindow)
        self.actionRefresh_Mod_List.setObjectName("actionRefresh_Mod_List")

        self.actionRefresh_Load_Order = QAction(self.mainWindow)
        self.actionRefresh_Load_Order.setObjectName("actionRefresh_Load_Order")

        self.actionSelect_All_Mods = QAction(self.mainWindow)
        self.actionSelect_All_Mods.setObjectName("actionSelect_All_Mods")

        self.actionSetPriority = QAction(self.mainWindow)
        self.actionSetPriority.setObjectName("actionSetPriority")

        self.actionUnsetPriority = QAction(self.mainWindow)
        self.actionUnsetPriority.setObjectName("actionUnsetPriority")

        self.actionRun_The_Game = QAction(self.mainWindow)
        self.actionRun_The_Game.setObjectName("actionRun_The_Game")

        self.actionRun_Script_Merger = QAction(self.mainWindow)
        self.actionRun_Script_Merger.setObjectName("actionRun_Script_Merger")

        self.actionAbout = QAction(self.mainWindow)
        self.actionAbout.setObjectName("actionAbout")

        self.actionRename = QAction(self.mainWindow)
        self.actionRename.setObjectName("actionRename")

        self.actionDetails = QAction(self.mainWindow)
        self.actionDetails.setObjectName("actionDetails")

        self.actionOpenFolder = QAction(self.mainWindow)
        self.actionOpenFolder.setObjectName("actionOpenFolder")

        self.actionIncreasePriority = QAction(self.mainWindow)
        self.actionIncreasePriority.setObjectName("actionIncreasePriority")

        self.actionDecreasePriority = QAction(self.mainWindow)
        self.actionDecreasePriority.setObjectName("actionDecreasePriority")

        self.actionIncreaseLoadOrderPriority = QAction(self.mainWindow)
        self.actionIncreaseLoadOrderPriority.setObjectName("actionIncreaseLoadOrderPriority")

        self.actionDecreaseLoadOrderPriority = QAction(self.mainWindow)
        self.actionDecreaseLoadOrderPriority.setObjectName("actionDecreaseLoadOrderPriority")

        self.actionMain_Web_Page = QAction(self.mainWindow)
        self.actionMain_Web_Page.setObjectName("actionMain_Web_Page")

        self.actionGitHub = QAction(self.mainWindow)
        self.actionGitHub.setObjectName("acitionGitHub")

        self.actionAlert_to_run_Script_Merger = QAction(self.mainWindow)
        self.actionAlert_to_run_Script_Merger.setCheckable(True)
        self.actionAlert_to_run_Script_Merger.setObjectName("actionAlert_to_run_Script_Merger")

        self.actionUseNativeFileDialogs = QAction(self.mainWindow)
        self.actionUseNativeFileDialogs.setCheckable(True)
        self.actionUseNativeFileDialogs.setObjectName("actionUseNativeFileDialogs")

        self.actionCheckForUpdates = QAction(self.mainWindow)
        self.actionCheckForUpdates.setCheckable(True)
        self.actionCheckForUpdates.setObjectName("actionCheckForUpdates")

        self.actionHandleNxmLinks = QAction(self.mainWindow)
        self.actionHandleNxmLinks.setCheckable(True)
        self.actionHandleNxmLinks.setObjectName("actionHandleNxmLinks")

        self.actionSetNexusApiKey = QAction(self.mainWindow)
        self.actionSetNexusApiKey.setObjectName("actionSetNexusApiKey")

        self.actionCheckUpdatesNow = QAction(self.mainWindow)
        self.actionCheckUpdatesNow.setObjectName("actionCheckUpdatesNow")

        self.actionOpenNexusPage = QAction(self.mainWindow)
        self.actionOpenNexusPage.setObjectName("actionOpenNexusPage")

        self.actionSetNexusModId = QAction(self.mainWindow)
        self.actionSetNexusModId.setObjectName("actionSetNexusModId")

        self.actionChange_Game_Path = QAction(self.mainWindow)
        self.actionChange_Game_Path.setObjectName("actionChange_Game_Path")

        # Add the missing action
        self.actionChange_Script_Merger_Path = QAction(self.mainWindow)
        self.actionChange_Script_Merger_Path.setObjectName("actionChange_Script_Merger_Path")

        self.actionClearOutput = QAction(self.mainWindow)
        self.actionClearOutput.setObjectName("actionClearOutput")

        # Create language actions
        self.languageActionGroup = QActionGroup(self.mainWindow)
        for lang in os.listdir(getProgramRootFolder() + "/translations/"):
            temp = self.makeLangAction(lang)
            self.languageActionGroup.addAction(temp)
            self.menuSelect_Language.addAction(temp)

        # Create theme actions
        self.themeActionGroup = QActionGroup(self.mainWindow)
        for theme in ["Follow System", "Light", "Dark"]:
            action = QAction(theme, self.mainWindow, checkable=True)
            action.triggered.connect(lambda _, t=theme: self.changeTheme(t))
            self.themeActionGroup.addAction(action)
            self.menuSelect_Theme.addAction(action)

    def createMenus(self):
        '''Create menu objects'''

        self.menubar.clear()

        # Create main menus

        self.menuFile = QMenu(self.menubar)
        self.menuFile.setObjectName("menuFile")
        self.menuFile.setTitle(translate("MainWindow", "Mods"))

        self.menuEdit = QMenu(self.menubar)
        self.menuEdit.setObjectName("menuEdit")
        self.menuEdit.setTitle(translate("MainWindow", "Edit"))

        self.menuSettings = QMenu(self.menubar)
        self.menuSettings.setObjectName("menuSettings")
        self.menuSettings.setTitle(translate("MainWindow", "Settings"))

        self.menuHelp = QMenu(self.menubar)
        self.menuHelp.setObjectName("menuHelp")
        self.menuHelp.setTitle(translate("MainWindow", "Help"))

        # Create Settings submenus

        self.menuSelect_Theme = QMenu(self.menuSettings)
        self.menuSelect_Theme.setObjectName("menuSelect_Theme")
        self.menuSelect_Theme.setTitle(translate("MainWindow", "Select Theme"))

        self.menuSelect_Language = QMenu(self.menuSettings)
        self.menuSelect_Language.setObjectName("menuSelect_Language")
        self.menuSelect_Language.setTitle(translate("MainWindow", "Select Language"))

        self.menuConfigure_Settings = QMenu(self.menuSettings)
        self.menuConfigure_Settings.setObjectName("menuConfigure_Settings")
        self.menuConfigure_Settings.setTitle(translate("MainWindow", "Change Setting"))

        self.menuMod_Updates = QMenu(self.menuSettings)
        self.menuMod_Updates.setObjectName("menuMod_Updates")
        self.menuMod_Updates.setTitle(translate("MainWindow", "Mod Updates"))

        # Add main menus to menubar

        self.menubar.addAction(self.menuFile.menuAction())
        self.menubar.addAction(self.menuEdit.menuAction())
        self.menubar.addAction(self.menuSettings.menuAction())
        self.menubar.addAction(self.menuHelp.menuAction())

    def populateMenu(self):
        '''Populate the menu and submenus'''

        self.menuFile.clear()
        self.menuEdit.clear()
        self.menuSettings.clear()
        self.menuHelp.clear()
        self.menuConfigure_Settings.clear()
        self.menuMod_Updates.clear()

        # --- Build File/Mods menu ---
        self.menuFile.addAction(self.actionInstall_Mods)
        self.menuFile.addAction(self.actionUninstall_Mods)
        self.menuFile.addAction(self.actionEnable_Disable_Mods)
        self.menuFile.addSeparator()
        self.menuFile.addAction(self.actionOpenFolder)
        self.menuFile.addSeparator()
        self.menuFile.addAction(self.actionReinstall_Mods)
        self.menuFile.addAction(self.actionRefresh_Mod_List)
        self.menuFile.addAction(self.actionRefresh_Load_Order)
        self.menuFile.addAction(self.actionSelect_All_Mods)

        # --- Build Edit menu ---
        self.menuEdit.addAction(self.actionDetails)
        self.menuEdit.addAction(self.actionRename)
        self.menuEdit.addSeparator()
        self.menuEdit.addAction(self.actionSetPriority)
        self.menuEdit.addAction(self.actionUnsetPriority)
        self.menuEdit.addSeparator()
        self.menuEdit.addAction(self.actionIncreasePriority)
        self.menuEdit.addAction(self.actionDecreasePriority)
        self.menuEdit.addAction(self.actionIncreaseLoadOrderPriority)
        self.menuEdit.addAction(self.actionDecreaseLoadOrderPriority)

        # --- Build Help menu ---
        self.menuHelp.addAction(self.actionAbout)
        self.menuHelp.addAction(self.actionMain_Web_Page)
        self.menuHelp.addAction(self.actionGitHub)

        # --- Build Settings submenus ---

        # Configure Settings submenu
        self.menuConfigure_Settings.addAction(self.actionChange_Game_Path)
        self.menuConfigure_Settings.addAction(self.actionChange_Script_Merger_Path)
        self.menuConfigure_Settings.addSeparator()
        self.menuConfigure_Settings.addAction(self.actionRestoreColumns)
        self.menuConfigure_Settings.addSeparator()
        self.menuConfigure_Settings.addAction(self.actionAlert_to_run_Script_Merger)
        self.menuConfigure_Settings.addAction(self.actionUseNativeFileDialogs)

        # Mod Updates submenu
        self.menuMod_Updates.addAction(self.actionCheckForUpdates)
        self.menuMod_Updates.addSeparator()
        self.menuMod_Updates.addAction(self.actionCheckUpdatesNow)
        self.menuMod_Updates.addAction(self.actionSetNexusApiKey)

        # Add submenus to Settings menu
        self.menuSettings.addAction(self.menuSelect_Theme.menuAction())
        self.menuSettings.addAction(self.menuSelect_Language.menuAction())
        self.menuSettings.addAction(self.menuConfigure_Settings.menuAction())
        self.menuSettings.addAction(self.menuMod_Updates.menuAction())
        self.menuSettings.addSeparator()
        self.menuSettings.addAction(self.actionHandleNxmLinks)

    def translateUi(self):
        self.mainWindow.setWindowTitle(translate("MainWindow", TITLE))

        self.treeWidget.headerItem().setText(0, translate("MainWindow", "Enabled"))
        self.treeWidget.headerItem().setText(1, translate("MainWindow", "Mod Name"))
        self.treeWidget.headerItem().setText(2, translate("MainWindow", "Priority"))
        self.treeWidget.headerItem().setText(3, translate("MainWindow", "Data"))
        self.treeWidget.headerItem().setText(4, translate("MainWindow", "DLC"))
        self.treeWidget.headerItem().setText(5, translate("MainWindow", "Menu"))
        self.treeWidget.headerItem().setText(6, translate("MainWindow", "Var"))
        self.treeWidget.headerItem().setText(7, translate("MainWindow", "Hidden"))
        self.treeWidget.headerItem().setText(8, translate("MainWindow", "Key"))
        self.treeWidget.headerItem().setText(9, translate("MainWindow", "Settings"))
        self.treeWidget.headerItem().setText(10, translate("MainWindow", "Size"))
        self.treeWidget.headerItem().setText(11, translate("MainWindow", "Date Installed"))

        self.loadOrder.headerItem().setText(0, translate("MainWindow", "Load Order"))
        self.loadOrder.headerItem().setText(1, translate("MainWindow", "Priority"))

        self.textEdit.setPlaceholderText(translate("MainWindow", "Output"))
        self.textEdit.setCursor(QCursor(Qt.CursorShape.ArrowCursor))

        self.scriptMergerButton.setText(translate("MainWindow", "Run Script Merger"))
        launchLabel = self.gameLaunchLabel()
        self.runGameButton.setText(translate("MainWindow", "Run the Game") + " (" + launchLabel + ")")
        self.toolBar.setWindowTitle(translate("MainWindow", "toolBar"))

        self.actionInstall_Mods.setText(translate("MainWindow", "Install Mods"))
        self.actionInstall_Mods.setToolTip(translate("MainWindow", "Install one or more Mods from folders or archives"))
        self.actionInstall_Mods.setShortcut("Ctrl+E")
        self.actionRestoreColumns.setText(translate("MainWindow", "Restore default column widths"))
        self.actionRestoreColumns.setToolTip(translate("MainWindow", "Restore default column widths"))
        self.actionUninstall_Mods.setText(translate("MainWindow", "Uninstall"))
        self.actionUninstall_Mods.setToolTip(translate("MainWindow", "Uninstall one or more selected Mods"))
        self.actionUninstall_Mods.setShortcut("Del")
        self.actionEnable_Disable_Mods.setText(translate("MainWindow", "Enable/Disable"))
        self.actionEnable_Disable_Mods.setToolTip(translate("MainWindow", "Enable or disable selected Mods"))
        self.actionEnable_Disable_Mods.setShortcut("Ctrl+Q")
        self.actionRefresh_Mod_List.setText(translate("MainWindow", "Refresh Mod List"))
        self.actionRefresh_Mod_List.setShortcut("F5")
        self.actionReinstall_Mods.setText(translate("MainWindow", "Restore Settings"))
        self.actionReinstall_Mods.setToolTip(
            translate("MainWindow", "Restore stored mod settings and key bindings to their defaults")
        )
        self.actionRefresh_Load_Order.setText(translate("MainWindow", "Refresh Load Order"))
        self.actionRefresh_Load_Order.setShortcut("F6")
        self.actionSelect_All_Mods.setText(translate("MainWindow", "Select All Mods"))
        self.actionSelect_All_Mods.setShortcut("Ctrl+A")
        self.actionRun_The_Game.setText(translate("MainWindow", "Run the Game"))
        self.actionRun_The_Game.setShortcut("Ctrl+R")
        self.actionRun_Script_Merger.setText(translate("MainWindow", "Run Script Merger"))
        self.actionRun_Script_Merger.setShortcut("Ctrl+S")
        self.actionAbout.setText(translate("MainWindow", "About"))
        self.actionAbout.setShortcut("F1")
        self.actionMain_Web_Page.setText(translate("MainWindow", "Main Web Page"))
        self.actionGitHub.setText(translate("MainWindow", "GitHub"))
        self.actionMain_Web_Page.setShortcut("Ctrl+F1")
        self.actionGitHub.setShortcut("Ctrl+F2")
        self.actionAlert_to_run_Script_Merger.setText(translate("MainWindow", "Alert to run Script Merger"))
        self.actionUseNativeFileDialogs.setText(translate("MainWindow", "Use Native File Dialogs"))
        self.actionCheckForUpdates.setText(translate("MainWindow", "Check for Mod Updates"))
        self.actionCheckForUpdates.setToolTip(
            translate("MainWindow", "Check installed Nexus mods for newer versions and mark outdated ones")
        )
        self.actionCheckUpdatesNow.setText(translate("MainWindow", "Check for Updates Now"))
        self.actionCheckUpdatesNow.setToolTip(
            translate("MainWindow", "Check all installed Nexus mods for updates right now")
        )
        self.actionHandleNxmLinks.setText(translate("MainWindow", "Handle Nexus 'Mod Manager Download' Links"))
        self.actionHandleNxmLinks.setToolTip(
            translate("MainWindow", "Download and install Witcher 3 mods with the button on Nexus Mods")
        )
        self.actionSetNexusApiKey.setText(translate("MainWindow", "Set Nexus API Key..."))
        self.actionSetNexusApiKey.setToolTip(
            translate("MainWindow", "Set the personal Nexus Mods API key used to check for updates")
        )
        self.actionOpenNexusPage.setText(translate("MainWindow", "Open Nexus Page"))
        self.actionOpenNexusPage.setToolTip(translate("MainWindow", "Open the mod's page on Nexus Mods"))
        self.actionSetNexusModId.setText(translate("MainWindow", "Set Nexus Mod ID..."))
        self.actionSetNexusModId.setToolTip(
            translate("MainWindow", "Manually set the Nexus mod id so updates can be checked")
        )
        self.actionChange_Game_Path.setText(translate("MainWindow", "Change Game Path"))
        self.actionChange_Script_Merger_Path.setText(translate("MainWindow", "Change Script Merger Path"))
        self.actionClearOutput.setText(translate("MainWindow", "Clear Output"))
        self.actionRename.setText(translate("MainWindow", "Rename"))
        self.actionRename.setShortcut("F2")
        self.actionDetails.setShortcut("F3")
        self.actionDetails.setText(translate("MainWindow", "Details"))
        self.actionOpenFolder.setShortcut("Ctrl+L")
        self.actionOpenFolder.setText(translate("MainWindow", "Open Folder"))
        self.actionIncreasePriority.setShortcut("Ctrl+Up")
        self.actionIncreasePriority.setText(translate("MainWindow", "Increase Priority"))
        self.actionDecreasePriority.setShortcut("Ctrl+Down")
        self.actionDecreasePriority.setText(translate("MainWindow", "Decrease Priority"))
        self.actionIncreaseLoadOrderPriority.setShortcut("Ctrl+Shift+Up")
        self.actionIncreaseLoadOrderPriority.setText(translate("MainWindow", "Increase Load Order Priority"))
        self.actionDecreaseLoadOrderPriority.setShortcut("Ctrl+Shift+Down")
        self.actionDecreaseLoadOrderPriority.setText(translate("MainWindow", "Decrease Load Order Priority"))
        self.actionSetPriority.setShortcut("Ctrl+P")
        self.actionSetPriority.setText(translate("MainWindow", "Set Priority"))
        self.actionUnsetPriority.setShortcut("Ctrl+U")
        self.actionUnsetPriority.setText(translate("MainWindow", "Remove Priority"))
