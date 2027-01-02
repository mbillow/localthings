"""Smart-plug device registry (``oic.d.smartplug``; Samsung/Leedarson
7A-PL-W-A1, ``mnmn`` 0AJD, issue #1300).

A flat board (registry/flat.py): no ``/device/0`` Collection, so each
``/capability/*`` href that ``/oic/res`` advertises is read on its own. It
routes on ``/oic/d``'s ``rt`` (``oic.d.smartplug``) -- the device naming its
own type -- since the outlet reports no ``/information/vs/0`` or consumer
model string to guess from.
"""

from ..capabilities import common, ignored, smart_plug
from ._base import DeviceRegistry, _build, unpolled

REGISTRY = DeviceRegistry(
    name="smart_plug",
    capabilities=_build(
        [
            smart_plug.SWITCH,
            smart_plug.POWER_METER,
            smart_plug.ENERGY_METER,
            # Read or advertised on any appliance, so every registry carries them.
            *unpolled(ignored.IGNORED),
            common.FILE_LIST,
            common.FILE_TRANSFER,
        ]
    ),
    # The outlet answers all three resources whether its relay is on or off,
    # so there is no network-standby awake gate.
    awake_href=None,
)
