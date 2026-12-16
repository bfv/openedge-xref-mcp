"""openedge-xref-mcp: MCP server for OpenEdge ABL XREF cross-reference data."""

from importlib.metadata import PackageNotFoundError, version

__all__ = ["__version__"]

try:
    __version__ = version("openedge-xref-mcp")  # derived from the git tag when building
except PackageNotFoundError:  # running from a source tree that is not installed
    __version__ = "0.0.0+unknown"
