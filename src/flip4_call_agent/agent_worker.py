"""Backward-compatibility shim for :mod:`call_agent.agent_worker`."""

import sys

from call_agent import agent_worker as _impl

sys.modules[__name__] = _impl
