"""Build-time thin plugin compilation utilities (zero runtime imports from plugin loader)."""
from .thin_compiler import compile_package, extract_method_spec

__all__ = ["compile_package", "extract_method_spec"]
