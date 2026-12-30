from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("openspline-server")
except PackageNotFoundError:  # Running from an uninstalled source tree.
    __version__ = "0.0.0"

__all__ = ["__version__"]
