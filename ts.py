'''Generate language source file'''

import re
import subprocess
from pathlib import Path

root = Path(__file__).resolve().parent
# lupdate no longer reads .pro files without qmake, so pass the listed files directly
project = (root / "ts.pro").read_text(encoding="utf-8").replace("\\\n", " ")
variables = dict(re.findall(r"^(\w+)\s*=\s*(.*)$", project, re.MULTILINE))
sources = variables["SOURCES"].split()
translations = variables["TRANSLATIONS"].split()

for translation in translations:
    (root / translation).unlink(missing_ok=True)

subprocess.run(["pyside6-lupdate", *sources, "-ts", *translations], cwd=root, check=True)
