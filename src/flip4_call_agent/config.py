"""Backward-compatibility shim for :mod:`call_agent.config`."""

import sys

from call_agent import config as _impl

sys.modules[__name__] = _impl
