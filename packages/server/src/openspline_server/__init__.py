from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("openspline-server")
except PackageNotFoundError:
    # The installer probes GPU hardware from the source tree before installing the package.
    __version__ = "0+unknown"
