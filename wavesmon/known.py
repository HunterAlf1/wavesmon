"""Human names for well-known Waves addresses. Each entry notes where it was verified."""

KNOWN: dict[str, dict] = {
    "3PFjHWuH6WXNJbwnfLHqNFBpwBS5dkYjTfv": {
        "name": "XTN buyback", "tags": ["xtn"],
        "note": "Receives part of every block reward and buys back XTN "
                "(xtnBuybackAddress in /blockchain/rewards; docs.waves.tech mining-reward page)."},
    "3PEgG7eZHLFhcfsTSaYxgRhZsh4AxMvA4Ms": {
        "name": "Waves DAO (block-reward share)", "tags": [],
        "note": "daoAddress in /blockchain/rewards."},
    "3P68zNiufsu1viZpu1aY3cdahRRKcvV5N93": {
        "name": "WX Swap", "tags": ["xtn", "dex"],
        "note": "WX Network swap dApp, routes swaps through WX liquidity pools incl. XTN "
                "(docs.waves.exchange › Swap Tokens)."},
    "3P2K8CWUGqJU9mP147xnjWpSQn1q1zFX3GA": {
        "name": "WX OTC (USDT/USDC ↔ XTN)", "tags": ["xtn"],
        "note": "OTC swap contract for XTN; removed from the WX UI in 2023 but still callable "
                "(support.wx.network › OTC service)."},
    "3PC9BfRwJWWiw9AREE2B3eWzCks3CYtg4yo": {
        "name": "Neutrino main contract (XTN issuer, collateral)", "tags": ["xtn", "neutrino"],
        "note": "Issued XTN and holds Neutrino's reserves; excluded from XTN circulating supply "
                "(WavesCap asset data for XTN)."},
    "3P4PCxsJqMzQBALo8zANHtBDZRRquobHQp7": {
        "name": "Neutrino Liquidation", "tags": ["xtn", "neutrino"],
        "note": "'Neutrino – Liquidation' in WavesCap's Neutrino dApp listing; also excluded from XTN circulating supply."},
    "3PNikM6yp4NqcSU8guxQtmR5onr2D4e8yTJ": {
        "name": "Neutrino XTN Staking", "tags": ["xtn", "neutrino"],
        "note": "XTN staking contract (stakingAddresses in WavesCap asset data for XTN)."},
    "3P5Bfd58PPfNvBM2Hy8QfbcDqMeNtzg7KfP": {
        "name": "Neutrino Oracles (control)", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing. WAVES price oracle and the system's block switch."},
    "3P8w8NXZUtYdCA13tHbDY5sW4mC27ZFJgG3": {
        "name": "Neutrino NSBT Staking", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3PBiotFpqjRMkkeFBccnQNUXUopy7KFez5C": {
        "name": "Neutrino SURF Staking", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3PG2vMhK5CPqsCDodvLGzQ84QkoHXCJ3oNP": {
        "name": "Neutrino Auction", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing. Issued NSBT and SURF."},
    "3P9vKqQKjUdmpXAfiWau8krREYAY1Xr69pE": {
        "name": "Neutrino Reward Distributor", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3PQEjFmdcjd6wf1TrpkHSuDAk3zbfLSeikb": {
        "name": "Neutrino Liquidity Pool", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3PJNmr6VkXzvVWV6Tqr9uYZU6zLH5hWEiP4": {
        "name": "Neutrino NSBT Voting on Max Supply", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3PFhcMmEZoQTQ6ohA844c7C9M8ZJ18P8dDj": {
        "name": "Neutrino DeFo Staking", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3PQrVbTVpqXHqpVKftkNdjy3zZAh4dsRzN6": {
        "name": "Neutrino (dApp)", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3P7Uf5GF5feqnG39dTBEMqhGJzEq3T7MPUW": {
        "name": "Neutrino EURN Collateral", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3P5fnEVxY8DFCNqfigRqFJRCjBAUbpP6Rr4": {
        "name": "Neutrino RUBN Collateral", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3PPeM6UjZWjAkJDuuKoocZLwDcpyiSWNxWA": {
        "name": "Neutrino CNYN Collateral", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3PMVZ6LtKhvcwnYB5p1e7JmhUKLUcNbdKFg": {
        "name": "Neutrino GBPN Collateral", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3PPsoLQYRjvhQTfLYnaEm6BVeJLznBFrwZK": {
        "name": "Neutrino JPYN Collateral", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3P2xtvqBiofPU7aCrrT2iX3GXLNVodq8tUk": {
        "name": "Neutrino TRYN Collateral", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3PMsU5VCcFrFnpKMh9EMMCYhjjiYTMNpMTa": {
        "name": "Neutrino UAHN Collateral", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3P24H3bZrLHSRYFaUr7tFgUpL6Eic55Mv2b": {
        "name": "Neutrino BRLN Collateral", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3PMboKcJ3q7o5VS2BfxQ7VxntsN5iiaDh1b": {
        "name": "Neutrino NGNN Collateral", "tags": ["xtn", "neutrino"],
        "note": "WavesCap Neutrino dApp listing."},
    "3P5Qc6nyJ7b9mkj7ZK5NdQpK251DsnJet9t": {
        "name": "WavesCap donations", "tags": [],
        "note": "WavesCap's published donation address."},
    "3PKgN8rfmvF7hK7RWJbpvkh59e1pQkUzero": {
        "name": "Unit Zero chain contract", "tags": ["unit0"],
        "note": "UNITS_CHAIN_CONTRACT in the Unit Zero consensus client mainnet config."},
}


def label(address: str | None, cfg=None) -> str | None:
    """Watched-list name first (the user's own naming), then the built-in list."""
    if not address:
        return None
    if cfg is not None:
        w = cfg.watched_addresses.get(address)
        if w:
            return w["name"]
    k = KNOWN.get(address)
    return k["name"] if k else None
