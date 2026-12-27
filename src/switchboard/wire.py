"""Limits and strict JSON shared by the server and the per-session stdio bridge.

Every agent session keeps one bridge process alive, so nothing here may import the
server or the domains: that cost each session about 18 MB.
"""

import json
import math

MAX_REQUEST = 64 * 1024
CATALOG_HEADER = "X-Switchboard-Catalog"


def load_json(value):
    def unique(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = item
        return result

    def invalid(_):
        raise ValueError("Non-finite JSON number")

    def finite_float(number):
        result = float(number)
        if not math.isfinite(result):
            raise ValueError("Non-finite JSON number")
        return result

    return json.loads(
        value, object_pairs_hook=unique, parse_constant=invalid, parse_float=finite_float
    )
