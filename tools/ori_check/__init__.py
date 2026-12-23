import sys
from pathlib import Path
from zipimport import zipimporter

# The worker ZIP puts the shared packages at its root. The CLI starts in tools/.
if not isinstance(__loader__, zipimporter):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
