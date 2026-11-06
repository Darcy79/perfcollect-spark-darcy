"""Closed capability only: no power polling, proxies or I/V derivation."""


def chip_power_capability():
    return {
        'enabled': False,
        'status': 'disabled',
        'reason': 'no_verified_direct_chip_power_counter_under_normal_debug_permissions',
        'source': None,
        'estimation': False,
        'privileged_fallback': False,
        'polling': False,
    }
