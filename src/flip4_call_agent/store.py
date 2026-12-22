"""Backward-compatibility shim for :mod:`call_agent.store`."""

import sys

from call_agent import store as _impl

sys.modules[__name__] = _impl
