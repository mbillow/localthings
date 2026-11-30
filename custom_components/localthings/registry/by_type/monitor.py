"""Samsung Smart Monitor registry (x.com.st.d.monitor, issue #815).

A flat Tizen TV board (registry/flat.py) with no /information/vs/0, so it
routes on /oic/d alone.
"""

import dataclasses

from .tv import REGISTRY as TV_REGISTRY

# A Smart Monitor is a tuner-less TV: it binds the TV's media surface. Writes
# confirmed on an M70A (#936). No monitor has been captured in standby, so
# awake_href stays unset.
REGISTRY = dataclasses.replace(TV_REGISTRY, name="monitor", awake_href=None)
