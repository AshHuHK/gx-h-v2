"""Control-plane import bridge to standalone `gx_libs/gx_struct_math`."""
from pathlib import Path as _Path

_STANDALONE = _Path(__file__).resolve().parent.parent / "gx_libs" / "gx_struct_math"
__path__ = [str(_STANDALONE)]

from .api import *  # noqa: E402,F401,F403
from .api import __all__  # noqa: E402
