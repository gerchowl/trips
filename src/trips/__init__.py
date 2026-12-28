"""trips — observation log, index and dedup for holiday-rental records."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("trips")  # single source: pyproject.toml
except PackageNotFoundError:  # running from a source tree without installing
    __version__ = "0.0.0+unknown"
