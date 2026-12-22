"""Backward-compatibility shim for :mod:`call_agent.phone_client`."""

import sys

from call_agent import phone_client as _impl

sys.modules[__name__] = _impl
