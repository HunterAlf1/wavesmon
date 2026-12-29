"""Links to the Waves block explorer (wavesexplorer.com paths). The dashboard page has the same
paths in static/index.html (`wx`). The site shows a blank page for any other path."""


def address_url(base: str, address: str) -> str:
    """`address` may also be an alias, written alias:W:name."""
    if address.startswith("alias:"):
        return f"{base}/aliases/{address.rsplit(':', 1)[-1]}"
    return f"{base}/address/{address}"


def tx_url(base: str, txid: str) -> str:
    return f"{base}/tx/{txid}"


def block_url(base: str, height: int) -> str:
    return f"{base}/blocks/{height}"
