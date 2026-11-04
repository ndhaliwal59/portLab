# -----------------------------------------------------------------------------
#   Copyright (c) 2008 by David P. D. Moss. All rights reserved.
#
#   Released under the BSD license. See the LICENSE file for details.
# -----------------------------------------------------------------------------
"""
IEEE 48-bit EUI (MAC address) logic.

Supports numerous MAC string formats including Cisco's triple hextet as well
as bare MACs containing no delimiters.

This module is a thin binding shim: the implementation lives in
``netaddr._netaddr_rs.netaddr_strategy_eui48`` (Rust, PyO3).
"""

from netaddr._netaddr_rs import netaddr_strategy_eui48 as _native

globals().update(
    {
        _name: _value
        for _name, _value in vars(_native).items()
        if _name
        not in {
            '__name__',
            '__loader__',
            '__package__',
            '__spec__',
            '__doc__',
        }
    }
)

del _native
