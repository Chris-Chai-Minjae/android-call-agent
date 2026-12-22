"""Backward-compatibility shim for :mod:`call_agent.notifier`."""

import sys

from call_agent import notifier as _impl

sys.modules[__name__] = _impl
