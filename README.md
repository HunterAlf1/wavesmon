# Waves ecosystem monitor

A personal dashboard that answers one question: **is the Waves ecosystem working right now?**
It runs entirely on your own computer: one Python process, a local SQLite file, and a page at
http://127.0.0.1:8080. It has no account, wallet or tracking, and only reads public data. The nodes and APIs it reads from
can see your IP address, as with any website. Every 6 hours it also asks up to 30 public Waves nodes it finds on the network
for their block data; set `discover_nodes = false` in `config.toml` to switch that off.

> **It can be wrong.** A project shown as down, paused or short of funds may be a false alarm or out of date. Check with the
> project itself. Nothing here is financial advice.

![The dashboard, running on the simulated chain used for testing](docs/dashboard.png)

*The dashboard on the simulated chain from `tests/run_e2e.py`, which replays every kind of problem at once.*

**What it checks**

| Area | What shows up as a problem |
|---|---|
| **Sites & services** (Vires.Finance, PepeBridge, WX, Puzzle Swap, PowerDAO, Units Network, explorers, WavesCap, Keeper, docs…) | Down (error, no answer, or the page doesn't contain the expected text, e.g. a parked or "deployment disabled" page) · slow (> 3 s) · SSL certificate expiring within 14 days · domain registration expiring within 30 days. Uptime for 24 h / 7 d and a response-time chart for each |
| **Projects on-chain** (Vires.Finance, PepeBridge, Puzzle Swap, WX Network, PowerDAO) | Each project's contracts are checked every 5 min: **recent use** (no successful contract call, direct or via another contract, within its usual rhythm: 2 h for PowerDAO's keeper, 6 h for swaps, 3 days for Vires and the bridge) · **failed calls** (most direct calls in the last hour failing) · **switches** such as pause / shutdown flags (shown as "Partly paused", with an event whenever one flips). Vires is shown as partly paused on purpose: it's under a repayment plan with most operations switched off |
| **Attacks** (every contract on Waves; these ring the alarm) | One transaction swapping back and forth through the same pool, including small test runs beforehand · the same wallet reaching 3 or more pools · a contract losing ≥ 30 % of its funds within 30 min (≥ $200), however it happened · a token's supply growing ≥ 25 % in 30 min (≥ $1,000) · a listed coin's price moving ≥ 40 % in 30 min · Puzzle's or WX Network's stop switch turning on or off · an attacker's wallet moving money. Levels are in `[attacks]` in `config.toml` |
| **Waves L1** | No new block for 5 min on *any* node · all nodes unreachable · fork/rollback detected |
| **Waves nodes** | Each configured public node is compared with the others: unreachable (3 checks in a row) or ≥ 5 blocks behind |
| **Unit Zero** | No new block for 5 min · RPC unreachable |
| **Unit Zero ↔ Waves** | Unit Zero blocks stop being registered in the chain contract (`3PKgN8rfmvF7hK7RWJbpvkh59e1pQkUzero`) · `stopped` flag set · main chain switched (fork) · block delay changed · miners joined/left |
| **Watched contracts** (PowerDAO, Unit Zero, XTN buyback, plus any you add) | Script changed (with readable before/after diff) · settings keys changed in data storage · first-ever call of a function · balance moves ≥ 10 % (optional) |
| **Whole Waves chain** | Script updated on any *active* dApp · script/supply changes on tracked tokens (WAVES, PWR, UNIT0, XTN) · spike in failed transactions |
| **Neutrino** (the contracts WavesCap lists for the Neutrino dApp, without its 9 old currency tokens such as EURN and RUBN) | Code changes on each of them · key settings on the main, XTN staking, auction and liquidation contracts · swaps blocked / whole system blocked (shown with the reason recorded on-chain, event when it changes) · no use of the main or staking contract for 7 days. The XTN panel opens with where every XTN is, as a table that adds up: locked in Neutrino (the addresses WavesCap excludes from circulation, where buybacks deliver XTN), Vires' older vesting contract, the XTN staking contract (split into Vires' current vesting stake and other stakers) and everyone else (free), plus how much has been burned since the 1 trillion issued in 2019. Each address is in exactly one group; the panel shows checks that the groups add up to the total, that nothing is counted twice or negative, and, once a day, that every holder's balance adds up to the total and the remainder matches "free". It also shows what Vires' current vesting owes its users against what it holds, and the daily withdrawal cap. It also shows the collateral value against XTN's market value (from WavesCap), XTN staked and by how many wallets, the collateral basket, and Neutrino's WAVES price oracle with how old it is |
| **XTN** | Is the block-reward share arriving and being spent on XTN buybacks · how much XTN each buyback delivers to the Neutrino main contract (the buyback sends what it buys there instead of burning it) · buybacks that spend WAVES but deliver no XTN · protocol feature #19/#20/#21 votes (#21 ends the buyback) · XTN supply going up instead of down · failed buyback calls |
| **Prices** | WAVES, XTN, PWR, WX, UNIT0 from WavesCap (every minute), CoinGecko as fallback. Only a sudden crash or jump is alerted (see Attacks) |
| **Block integrity** | A block whose fee doesn't match its transactions, or an abnormally large block fee (≥ 100 WAVES or 50× usual) · reward shares not adding up · **WAVES supply growing faster than block rewards**: checks designed for problems like the November 2026 fake-WAVES incident |
| **Node cross-check** | All configured nodes compared on the same block: different blocks at the same height = fork alert · new Waves node / Units consensus-client releases on GitHub (critical when marked MANDATORY) · nodes still on an old version after a mandatory release |
| **Protocol** | Block reward, ×10 boost blocks left, the per-block split (generator / DAO / XTN buyback), reward votes (alert when a vote passes) · **every** feature vote (alert when one starts, is approved, activates) · generator concentration (one generator ≥ 40 % of blocks in 24 h) and big new generators · Waves DAO treasury balance |
| **Unit Zero activity** | Transactions, gas use, base fee and miners per hour · full blocks 10 in a row · **bridge**: big transfers either way (≥ $10k), UNIT0-on-Waves supply moving ≥ 1M in an hour |
| **Ecosystem contracts** | WX, Vires, Puzzle Lend, Swop, WavesBridge and the Waves DAO treasury: script changes (with diff) · balance moves (DAO, WavesBridge) · reissue/burn of any token worth ≥ $10k |
| **DeFi** | TVL of every Waves / Unit Zero protocol on DefiLlama (Vires, WX, Puzzle, Swop, PepeTeam…) and of both chains · alert on a sharp TVL drop beyond WAVES' own price move · stablecoins on Waves leaving their $1 peg |
| **Exchanges** | WAVES deposits / withdrawals on Gate, KuCoin, HTX and Bithumb, Upbit trading warnings |
| **The monitor itself** | Daily summary in the event feed at 9:00 (heights, reward votes, prices, TVL, the day's top alerts) · optional `HEARTBEAT_URL` pinged every 5 min, so an outside service tells you when it stops |

**Tabs.** *Now* answers "do I need to do anything?" on one screen. The other tabs hold the details:
*Network* (chains, votes, Unit Zero), *Projects & sites*, *XTN & markets*, *Contracts & wallets* and
*Events*. A number on a tab is how many of its things need attention.

**Now** has five panels:

* **Needs attention**: every current problem in one list, with how long it has lasted. Click one to
  jump to its details.
* **Everything checked**: one dot per chain, project and site: green (working), amber (slow, partly
  paused, a node behind, something expiring soon) or red (down). Hover for the reason and uptime. An
  uptime figure is printed only when it's below 99.5 % in 24 h.
* **Prices**, for context only.
* **Coming up**: when votes end, approved features go live, the block reward boost runs out, and
  certificates or domains expire (within 30 days).
* **What changed**: warnings, failures and recoveries since you last had the page open (away for
  10 minutes or more). Repeats are one line with ×N.

The browser tab title shows how many things are down, e.g. "(2) Waves ecosystem monitor".

**Known issues** don't count: they're folded away under *Needs attention*. A problem is known when
it's intentional (`expected = true` on a project's flag in `config.toml`, e.g. Vires paused under its
repayment plan, Neutrino's planned shutdown), when you press ✓ next to it (↺ undoes it), or when an
amber problem has stayed exactly the same for a day. As soon as the problem changes it counts again.
Red ones only become known when you press ✓.

**Wallet map**: paste a wallet or contract address (or an alias such as `blackturtlenode`) to see
who it deals with in its latest 200–1000 transactions: transfers in and out, contract calls
(including calls nested inside other contracts' calls), leases and trades. Each counterparty gets a
name and description when one is known: your watch list, the built-in list, WavesCap's dApp
listings, or its own aliases; addresses that generated blocks are marked as nodes. Click any
address on the map or in the list to map it in turn; the trail above the map takes you back.
The 🗺 buttons in *Explain* and *Watched contracts* open it too.

**Alarm sound**: a 5-second siren for every critical alert and a short chime for security warnings, while
the dashboard is open in a browser tab. Browsers keep a page silent until you've clicked it once, so
after opening it press *Turn sound on* in the yellow bar (or click anywhere). The 🔊 button in the top
bar mutes it; ⋯ → *Test the alarm* plays the siren.

What attack alerts can't see: blocks are read once two newer ones exist, so an alert comes about 2
minutes after the transaction. Theft that looks like ordinary use (a stolen user wallet, a slow drain
below the levels above, tokens without a known price) isn't caught, and neither is an attack on Unit
Zero contracts, where only bridge and network problems show.

**Notifications** (optional): press ⋯ in the top bar, then *🔕 Notifications off* and allow notifications.
While the dashboard tab is open, you get a desktop notification and a short sound when a tile turns
amber or red, and when it's working again. Nothing leaves your computer: it's your browser
showing it.

**Fork / rollback checks**: when a new block doesn't build on the one stored before it, the monitor
compares the two versions block by block (who made each, when, which transactions) back to where
they agree, and checks where any missing transaction ended up. If it was just the newest block read
while it was still growing (microblocks), that's recorded but not alerted. A real rollback is alerted
with its depth. *Details* on the event opens the full report.

Everything it finds lands in the dashboard's **event feed** (links open in [wavesexplorer.com](https://wavesexplorer.com)).
A problem that lasts (a stalled chain, a closed exchange…) is recorded once when it starts, stays under
*Needs attention*, and gets a ✅ *resolved* event when it clears. Repeats of any other event are held
back for 30 min.

**Explain box** (top of the dashboard): paste a transaction ID, address, alias, asset ID, block
height or a wavesexplorer.com link and get a plain-language breakdown: what was called, every
nested contract call, who gained or lost what, burns, data changes. For addresses it shows balances,
tokens, leases, callable functions and recent activity. Click any ⓘ to drill into a linked address or transaction.

**Layout**: every panel can be dragged by its ⠿ handle (or moved with ↑ ↓), switched between half and
full width (½ / ⇔), and collapsed (▾, or double-click its header). Panels move within
their tab, and the buttons appear when you point at a panel's header. Your layout is remembered in the
browser; ⋯ → *Reset layout* restores the default.

---

## Run it

Needs Python 3.11+.

```bash
cd wavesmon
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m wavesmon
```

Open **http://127.0.0.1:8080**. The first minute seeds history from the last 60 blocks.
"First call of a function" events start after 6 hours of history; everything else works immediately.

The dashboard only listens on `127.0.0.1`, so only this computer can open it.

### Start automatically on Windows (and stop any time)

Double-click `scripts\windows\autostart-on.cmd` once. From then on the monitor starts hidden
(no window) every time you log in to Windows, and two shortcuts appear on your desktop:

* **Start WavesMon**: starts it if it isn't running and opens the dashboard.
* **Stop WavesMon**: stops it. ⋯ → **⏻ Stop monitor** on the dashboard does the same.

A stopped monitor starts again at the next logon. To switch that off, run
`scripts\windows\autostart-off.cmd`. No admin rights are needed for any of this; the log is in
`data\wavesmon.log`.

Optional: `docker compose up -d` runs the same thing in Docker (restarts automatically). It uses
host networking, which works on Linux but not in Docker Desktop on Windows or macOS.

### When the monitor was off

It notices when it wasn't running (computer off, asleep, stopped). On the next start it records
"Monitor was off for …" in the events, shows a notice at the top for a day, and forgets problems that
were ongoing before (it checks them again instead of claiming they were "resolved" just now).
Uptime only counts time the monitor was running, so when part of the window has no data the
figure shows as `~100%` in amber; hover it to see how many hours it covers. After a long break
the chain scan catches up on the blocks it missed (about 10 blocks a second); chain-wide anomaly
alerts wait until it's current, and anything it finds in old blocks says when it actually happened.

---

## Tuning (`config.toml`)

* **Nodes**: `endpoints.waves_nodes` lists the Waves node APIs. The first is used for everything; the
  others take over if it fails and are compared with it. Add your own node here if you run one.
* **Sites & services**: open *Projects & sites* on the dashboard → *Add a site or service*. Give the
  address, optionally a name, a group and **text the page must contain** (this catches blank,
  error, parked and maintenance pages that still return "200 OK"). Choose *EVM JSON-RPC node* for
  RPC endpoints. **✕** removes one. `[[resources]]` in `config.toml` is only the starting list.
  Timing and expiry thresholds are in `[sites]`. Domain expiry dates come from the public RDAP
  service at rdap.org (one lookup per domain per day); some domain endings don't publish one, and
  then the Domain column stays empty. Sites are fetched with an honest `wavesmon/1.0` identity, so
  sites with bot protection may answer 403. `ok_codes = [200, 403]` in `config.toml` accepts that, but then
  the check only proves the protection answers: it can't see an outage of the site behind it.
* **Projects on-chain**: `[[protocols]]` in `config.toml`, each with `[[protocols.checks]]` of type
  `activity` (address + `max_idle_hours`), `failures` (address) or `flag` (address + data `key` +
  the normal value `ok`; `default` is used when the key isn't set). `site` links a project to its
  row in *Sites & services*. The addresses shipped were taken from each project's own site code and
  checked against the contracts' functions on-chain. "Failed calls" counts direct calls only; for
  contracts mostly used through other contracts (WX Swap, PowerDAO) it will usually say "no calls".
* **Tracked tokens**: `[assets] tracked` lists the tokens whose script, supply and info changes are
  flagged, and whose balances are checked on contracts with balance alerts.
* **Noise**: if a known bot keeps tripping alerts, add it to `scanner.ignore_addresses`.
* **Contract data watching**: each watched contract has a `mode`:
  `full` (every data key; used for the Config contract), `patterns` (only keys matching the regex:
  admin/owner/fee/quorum/pause…), or `script`. If a voting contract's routine writes match the
  pattern and get noisy, give it its own `pattern = "..."` or switch it to `script`.
* **Adding / removing addresses**: open *Contracts & wallets* on the dashboard → *Watch another address*, paste one or more
  addresses (any separators) and press **Add**; **✕** stops watching one. Entries in
  `config.toml` are only the starting list: they're added on first run, and one you remove in the
  dashboard stays removed.
* **Prices**: `[markets]`. Add coins with a Waves `asset_id` (WavesCap and CoinGecko ids are matched
  automatically) or a `coingecko_id`. If CoinGecko rate-limits you, get a free demo key at
  coingecko.com and put `COINGECKO_API_KEY=...` in `.env`.
* **XTN**: `[xtn]` holds the buyback address (`xtnBuybackAddress` from the node's
  `/blockchain/rewards`) and alert settings. The "Contracts that move XTN" list fills in from live
  activity over the first hours; click **Watch** to add one to your watch list.
* **Password**: put `DASHBOARD_PASSWORD=...` in `.env` and the browser asks for it (any user name).
  Do this before running the monitor on a server, and list the server's name in `dashboard.allowed_hosts`.
* **Heartbeat**: create a free check at healthchecks.io (or similar), put its ping URL in `.env` as
  `HEARTBEAT_URL=...`. If the monitor stops pinging, that service alerts you.
* **Daily summary**: `[digest]` sets the hour and your UTC offset; `enabled = false` turns it off.
* **Newer sections**: `[protocol]`, `[defi]`, `[unit0]`, `[exchanges]` and `[markets.pegs]` hold the
  thresholds for the protocol, DeFi, Unit Zero and exchange checks; each line has a comment.

## How the Unit Zero check works

Unit Zero miners record every block they produce in the chain contract on Waves (key
`chain_<mainChainId>` = `height,blockHash`). The monitor compares three clocks: Waves block times,
Unit Zero block times from `rpc.unit0.dev`, and the height recorded in the chain contract. This
separates "Unit Zero stopped" from "Unit Zero is running but its blocks aren't reaching Waves",
which point to different problems.

## Testing

* `python -m unittest discover -s tests`: fast unit tests (a few seconds).
* `python tests/run_e2e.py`: runs the whole monitor against a simulated chain (fake Waves nodes,
  Unit Zero RPC and price APIs) that replays every problem scenario and checks each one is reported.
  Takes ~100 s.

## Layout

```
wavesmon/
  __main__.py           starts everything in one process
  monitors/health.py    Waves nodes / Unit Zero / chain-contract health
  monitors/sites.py     ecosystem sites & services: uptime, speed, page content, SSL & domain expiry
  monitors/attacks.py   attack alerts: what each contract call did, who lost and gained
  monitors/protocols.py on-chain project checks: recent use, failed calls, pause/shutdown switches
  monitors/scanner.py   per-block chain-wide rules
  monitors/contracts.py script + data + balance watching
  monitors/markets.py   prices
  monitors/xtn.py       XTN buyback, supply, related contracts
  monitors/protocol.py  block reward, supply, feature votes, generators, node cross-check, releases
  monitors/defi.py      DefiLlama TVL
  monitors/unit0.py     Unit Zero activity, UNIT0 supply on Waves
  monitors/exchanges.py exchange deposit / withdrawal status
  monitors/digest.py    daily summary, heartbeat ping
  explain.py            the transaction / address interpreter
  mapper.py             wallet map: counterparties of an address, with names
  alerts.py             event log + ongoing conditions
  clients.py            Waves node client (with failover), Unit Zero RPC, price APIs
  web.py, static/       dashboard
data/wavesmon.db        SQLite (created on first run; 30-day history, 90-day events)
```

## Licence

[MIT](LICENSE). Not affiliated with Waves or any project it watches.
