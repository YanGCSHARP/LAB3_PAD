"""Shared building blocks of the EventPass services.

The package is not installed from PyPI: every service image copies it from a named
Docker build context (`--build-context common=libs/common`, see the Dockerfiles).
Modules import their third-party dependencies lazily, so a service only needs
the packages for the modules it actually uses.
"""

__version__ = "1.0.0"
