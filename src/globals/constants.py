'''Global constants'''

from PySide6.QtCore import QCoreApplication

translate = QCoreApplication.translate

VERSION = "0.10.5"
TITLE = translate("GLOBALS", "The Witcher 3 Mod Manager")
AUTHORS = [
    "Stefan Kostic (stefan3372)",
    "Christian Sdunek (Systemcluster)",
    "Adam Sunderman (madman asunder)",
    "Henry Hsieh (henry-hsieh)",
    "George Burduli (burdulixda)",
]
AUTHORS_MAIL = [
    "stekos@live.com",
    "me@systemcluster.me",
    "amsunderman@gmail.com",
    "r901042004@yahoo.com.tw",
    "burduli01@pm.me",
]

URL_WEB = "https://www.nexusmods.com/witcher3/mods/2678"
URL_GIT = "https://github.com/Systemcluster/The-Witcher-3-Mod-manager.git"

# Nexus Mods integration (used by the mod update checker)
NEXUS_GAME_DOMAIN = "witcher3"
NEXUS_API_BASE = "https://api.nexusmods.com/v1"
URL_NEXUS_MOD = "https://www.nexusmods.com/witcher3/mods/"
URL_NEXUS_API_KEY = "https://www.nexusmods.com/users/myaccount?tab=api"
