"""The attributes the status-received_at index projects, read from moto/bootstrap.py, the one definition the emulator tests share.

moto/bootstrap.py runs inside the moto image, where it is not a package, so it
is loaded by path under another name.
"""

import importlib.util
from pathlib import Path

BOOTSTRAP = Path(__file__).resolve().parents[2] / "moto" / "bootstrap.py"


def load_bootstrap():
    """Return the module of moto/bootstrap.py."""
    spec = importlib.util.spec_from_file_location("moto_bootstrap", BOOTSTRAP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INDEX_ATTRIBUTES = load_bootstrap().INDEX_ATTRIBUTES
