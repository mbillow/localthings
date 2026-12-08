"""Samsung projector registry (x.com.st.d.projector, #1054).

A flat Tizen TV board (registry/flat.py) with no /information/vs/0, so it
routes on /oic/d alone.
"""

import dataclasses

from .tv import REGISTRY as TV_REGISTRY

# The Premiere (SP-LSP9TFAX, #1054) serves the TV's /sec/tv/* tree and calls
# itself a projector in /sec/tv/deviceinfo. In standby it answers every read
# with its switch off, so it keeps polling and reads as off; the TV's
# awake_href would make it unavailable instead. It turns on by Wake-on-LAN
# (av.py), like a TV. Push subscriptions are measured on a TV only.
REGISTRY = dataclasses.replace(
    TV_REGISTRY,
    name="projector",
    awake_href=None,
    read_per_href_lock=False,
    pushed_hrefs=frozenset(),
)
