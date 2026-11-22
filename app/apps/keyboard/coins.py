"""
Coin packs the keyboard app sells through the stores (Myket now, Bazaar later).

- **SKUs.** The store product ids (``coins_100``, ``coins_300``, ``coins_1200``)
  are the app's own; the stores' panels must use the same ids.
- **Coins.** ``coins`` is the whole bundle the buyer gets. ``coins_1200`` is
  1000 paid coins and 200 bonus coins, as on the site's catalog.
- **Prices.** None here. A store price is set in the store's panel and shown
  to the buyer from the store's own SKU details; the site build reads the
  shop's live catalog price. Nothing in code sets a price.
"""

from dataclasses import dataclass

ASSET = "coin"


@dataclass(frozen=True)
class CoinPack:
    sku: str
    coins: int


COIN_PACKS: dict[str, CoinPack] = {
    pack.sku: pack
    for pack in (
        CoinPack("coins_100", 100),
        CoinPack("coins_300", 300),
        CoinPack("coins_1200", 1200),
    )
}
