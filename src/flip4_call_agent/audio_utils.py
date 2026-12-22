"""Backward-compatibility shim for :mod:`call_agent.audio_utils`."""

import sys

from call_agent import audio_utils as _impl

sys.modules[__name__] = _impl
