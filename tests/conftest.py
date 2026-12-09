import os
import sys
import tempfile
from pathlib import Path

# Permite `import app` al ejecutar pytest desde la raíz del proyecto.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# `app.main` crea la app al importarse: que su users.csv no sea el real de data/.
os.environ["USERS_CSV"] = str(Path(tempfile.mkdtemp(prefix="packing-tests-")) / "users.csv")
