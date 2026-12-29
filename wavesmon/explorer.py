"""Links to the Waves block explorer (wavesexplorer.com paths). The dashboard page has the same
paths in static/index.html (`wx`)."""


def address_url(base: str, address: str) -> str:
    return f"{base}/addresses/{address}"


def tx_url(base: str, txid: str) -> str:
    return f"{base}/transactions/{txid}"


def block_url(base: str, height: int) -> str:
    return f"{base}/blocks/{height}"
