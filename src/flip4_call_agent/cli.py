"""Backward-compatibility shim for :mod:`call_agent.cli`."""

import sys

from call_agent import cli as _impl

if __name__ == "__main__":
    raise SystemExit(_impl.main())

sys.modules[__name__] = _impl
