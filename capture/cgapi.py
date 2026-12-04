#!/usr/bin/env python3
"""Shared CoinGecko Pro onchain client helpers.

pools/multi: up to 50 pool addresses per call on the Analyst key
(/onchain/networks/{network}/pools/multi/{csv}). The response carries fields
the megafilter does not return (launchpad_details, locked_liquidity_percentage,
pool_fee_percentage, net_buy_volume_usd), so the capture daemon enriches every
new pool's birth snapshot with one batched call per 50 pools.

The key is always passed in, never printed.
"""

import json
import urllib.parse

import urllib.request

POOLS_MULTI = ("https://pro-api.coingecko.com/api/v3/onchain/networks/%s"
               "/pools/multi/")
MULTI_BATCH = 50


def pools_multi_url(network: str, addresses: list[str]) -> str:
    return POOLS_MULTI % network + urllib.parse.quote(",".join(addresses),
                                                      safe=",")


def pools_multi(network: str, addresses: list[str], key: str, limiter,
                http_get_json=None) -> tuple[dict, int]:
    """Fetch up to 50 pool addresses in one call.

    Returns ({address: attributes-dict}, http_code). Addresses the API does
    not know are simply absent from the mapping.
    """
    if not addresses:
        return {}, 200
    addresses = addresses[:MULTI_BATCH]
    if http_get_json is None:
        from sweep_e2b import http_get_json as _h
        http_get_json = _h
    d, code = http_get_json(pools_multi_url(network, addresses), key, limiter)
    out = {}
    if code == 200 and isinstance(d, dict):
        for row in d.get("data", []):
            a = row.get("attributes") or {}
            addr = a.get("address")
            if addr:
                out[addr] = a
    return out, code
