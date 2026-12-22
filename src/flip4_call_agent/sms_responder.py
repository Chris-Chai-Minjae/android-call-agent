"""Backward-compatibility shim for :mod:`call_agent.sms_responder`."""

import sys

from call_agent import sms_responder as _impl

sys.modules[__name__] = _impl
