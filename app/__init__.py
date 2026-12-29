# Every process that uses this package refuses connections to non-public addresses.
from . import netguard as _netguard

_netguard.install()
