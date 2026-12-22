"""Backward-compatibility shim for :mod:`call_agent.booking_client`."""

import sys

from call_agent import booking_client as _impl

sys.modules[__name__] = _impl
