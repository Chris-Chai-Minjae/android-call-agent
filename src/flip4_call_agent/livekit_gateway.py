"""Backward-compatibility shim for :mod:`call_agent.livekit_gateway`."""

import sys

from call_agent import livekit_gateway as _impl

sys.modules[__name__] = _impl
