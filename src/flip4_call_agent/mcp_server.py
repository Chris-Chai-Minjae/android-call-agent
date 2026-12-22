"""Backward-compatibility shim for :mod:`call_agent.mcp_server`."""

import sys

from call_agent import mcp_server as _impl

sys.modules[__name__] = _impl
