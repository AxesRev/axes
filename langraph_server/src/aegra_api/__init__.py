"""Aegra API - Self-hosted Agent Protocol server."""

import asyncio
import sys
from importlib.metadata import PackageNotFoundError, version

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

try:
    __version__ = version("aegra-api")
except PackageNotFoundError:
    # The Docker image runs aegra_api from source on PYTHONPATH without installing it.
    __version__ = "unknown"

# Code-only change: the image build should reuse the cached dependency layers.
