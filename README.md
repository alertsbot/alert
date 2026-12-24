# Casino radar

Watches casinos, their wallets and contracts, freezes, hacks, licences, forums and news in dozens of
languages, and messages you on Telegram. Runs every 5 minutes on GitHub for free.

## What you get (Telegram, and Slack if set up)

- **🚨 BREAKING**: its own message, with sound, the moment it is found. Only real emergencies: a casino contract or
  wallet drained, an admin change, stolen or parked money moving, a priority casino down or seized, a licence cluster
  going down, a gambling hack, or a news story the AI scores 85+ (police, regulator, hack). At most 8 a day.
- **📡 New lead**: a quiet message (no sound) the moment a new story scores 70 or more, so you see it within
  minutes instead of at the next digest. Up to 12 a day. Each story is sent once: later reports of the same event
  are added to it as extra sources. A story that only becomes ready later (its date is confirmed a few minutes
  after it was found, or a proper outlet picks up what a small site had first) is sent then, for up to 6 hours
  (`digest.ripe_hours`). Switch off with `digest.lead_min_score: 0`.
- **🛰 Digest** at 08:00, 12:00, 16:00 and 20:00 (Madrid):
  1. a 2 to 3 sentence AI summary of what matters,
  2. **LAST 48 HOURS**: up to 8 stories, ranked, one line each with its date, source, "+N more sources", 🆕 if new since
     the last digest, 🚨 if it was breaking, ✅ on FG if FairGambling already covered it, 📄 primary source (a filing,
     a regulator page, the company's own post), 🌍 local outlet only (nobody else has it yet), 🔄 new step in a known
     story, ⚠️ date not confirmed. A story keeps the score it was first shown with,
  3. **EARLIER THIS WEEK**: up to 5 older stories that got new coverage or are big,
  4. one footer line counting the routine stuff (small sites down, wallet moves, freezes, filtered items) and any
     warning (AI check failing, a data feed broken, many sites down at once = our network, a chain watcher that
     fell behind and what it could not read).

The digest ranks the 36 strongest stories of the last 48 hours (`digest.rank_pool`) and lists the best 8. "Urgent"
only breaks a tie between equal scores. A register that changes many small licences on one day gets two lines at
most (`digest.max_register_lines`); the rest are counted in the footer.

If a step of the radar fails three cycles in a row, a short **⚠️ Radar needs a look** message says so (at most
one every 6 hours). A failing step is skipped and the rest of the cycle still runs and saves.

Routine casino wallet moves (a hot wallet sending $1M) are never listed: on-chain only shows up when it points to a hack
or drain. A burst of "deposits collapsed" across many casinos on the same day is treated as our data feed breaking.

To see a digest right now, open the **Actions** tab → **radar** → **Run workflow**. It sends one immediately
without using up the next scheduled one.

### The AI

Claude Haiku judges every new item in batches of 20 through a fixed schema (keep / topic / one clean English line /
score 0-100), merges duplicates and writes the digest summary. If the AI call fails, items wait for the next run
instead of being shown unfiltered; after 3 failed runs the rule-based filter is used. The digest says when it is failing.

### Old articles

Some sites re-list, re-date or machine-translate old articles ("Last updated: today" on a 2022 story). Before a
story scores 60 or more the radar opens the article, reads the date it was first published (never the "updated"
date, and a date in the address wins), and has the AI read the opening lines for signs that the event is old.
Older than 4 days: dropped to the bottom. Date not found: listed with ⚠️, capped at 69, never BREAKING. An outlet
caught re-listing old stories twice is remembered for 45 days and its items start capped. Settings: `news.date_*`.

Many news sites refuse cloud servers, so a page cannot always be opened. Then a date written in the article's
address counts, and so does company: when three different outlets carry the same event within two days, or a
later outlet's article can be read and is fresh, the warning is removed and the story gets back the score it had.

### What never rings

- **A wallet balance falling.** Hot wallets are swept every day, so a single wallet dropping is never BREAKING and
  is not listed. A suspect or parked wallet moving money rings only from $500,000 (`digest.onchain_instant_min_usd`).
- **News FairGambling already published.** An item that repeats one of our own recent headlines is capped at 30
  and not listed. It comes through only when the AI sees a new step and the headline names one ours does not have
  (charged, fined, banned, sued...). When only the AI sees a new step it is listed at 55 or less with ✅ on FG and
  never sent as a lead. Our headlines are read again at every digest.
- **Commentary.** "What it means", explainers, "alternatives" lists and opinion pieces are capped at 55 and never
  sent as a lead, whatever the AI calls them.
- **Content farms.** Sites in `news.low_trust` are listed at 65 or less and never sent as a lead on their own.
- **Anything without a confirmed date.** No BREAKING and no lead until the article's publish date is read.
- **Muted stories.** A phrase in `digest.mute` drops every alert that contains it.

Every AI verdict must echo the code of the item it is for, and its summary must share words with that item.
A verdict that fails either test is thrown away and the item is judged again.

### One event, one story

Every item is named by the AI with the same few words for the same event. A later report of an event already
stored is merged into that story (more sources, same score) instead of becoming a new line. A real new step
(charges after arrests, a ruling) becomes its own line marked 🔄. Items already handled are remembered in order
of last sighting, so an item still sitting in a feed never comes back as new. Real stories are remembered for 14 days
(`digest.memory_days`) and two headlines that say the same thing in other words are merged even when the AI named
them differently.

### Slack

1. In Slack: **apps → Incoming Webhooks** (api.slack.com/apps → Create app → From scratch → Incoming Webhooks → on →
   *Add New Webhook to Workspace* → pick the channel, e.g. #radar).
2. Copy the webhook URL (`https://hooks.slack.com/services/...`).
3. GitHub repo → Settings → Secrets and variables → Actions → New repository secret: `SLACK_WEBHOOK_URL`, paste the URL.
4. Next run, breaking alerts and digests also go to that channel. Choose what goes to Slack in `config.yaml` → `slack.send`.

### What the checks flag (before the AI and the digest filter)

| Area | Urgent when |
|---|---|
| On-chain | casino contract drained, owner/admin changed, upgraded or paused; parked hack money moves; casino wallet sends $250K+ to a brand-new address or a mixer/bridge; hot wallet or bankroll loses 60% in 24h; **deposits into a casino wallet fall 75%+ against its 7-day average** |
| Messages | on-chain message to or from a hack or attacker wallet |
| Sites | several brands on one licence down together; 8+ casinos down at once; priority casino down or in maintenance; **any** casino showing "withdrawals paused", "closing", "security incident" or a **seizure banner** |
| Freezes | a frozen wallet that traded with a casino wallet |
| Hacks | new hack logged on a gambling target |
| Tokens | casino token −25% in 24h |
| Licences | known brand's licence removed or status changed |
| News | casino brand in the same headline as hack, exploit, drained, stolen, arrested, raid, charged, detained, seized, frozen, insolvent, shut down or withdrawals paused (in every language listed) |
| Forum | second scam thread on the same casino within a week |
| Telegram | a casino's own channel posting maintenance, withdrawal or hack news |

Everything else (big win payouts, fines, lawsuits, new licences) goes in the update. Change thresholds in `config.yaml`.

## What it covers

| Check | Scale | Fires when |
|---|---|---|
| **chains** | every new block on 7 chains (Ethereum, Polygon, BNB, Arbitrum, Base, Optimism, Etherlink); all watched wallets in one request per chain | watched wallet sends $250K+ to a **fresh address** or a **mixer/bridge**; casino wallet pays $2M+ (possible big win); watched contract changes owner/role, is upgraded or paused, or **sends out most of a token balance** (Betfin pool drain) |
| **messages** | latest transactions of watched wallets (needs the optional `ETHERSCAN_API_KEY` secret: the free explorer blocks cloud servers) | readable text sent to or from a watched wallet (hack negotiations) |
| **deposits** | daily deposits into every hot wallet and bankroll | deposits yesterday 75%+ below the 7-day average (the Betfin pattern) |
| **wallets** | pinned + private list + discovered casino wallets; balances read straight from each chain's public node, hundreds of wallets per request | hot wallet or bankroll loses 60% in 24h, confirmed by a second read; parked money moves |
| **freezes** | every USDT/USDC freeze on 7 chains + Tether's **pending** proposals | freeze batches; big freezes; a pending seizure; **a frozen wallet that traded with a casino wallet** |
| **hacks** | DefiLlama hack database | new hack logged; gambling or $20M+ is urgent |
| **tokens** | casino tokens | −20% in 6h or −25% in 24h |
| **sites** | ~105 priority casinos + every Anjouan and Curaçao domain (~4,500), full sweep about every 30 min | maintenance, down, parked, **withdrawals paused / closing / security notice**, or **redirects to a new domain**; several on one licence = licence cluster |
| **registers** | Anjouan (1,292 licences) every 6h, Curaçao certificates continuously | licence gone, status change, domains dropped, new licence with **copied brands** |
| **outlets** | **1,270 outlet feeds** in 140 countries + every outlet the news search shows us (learned automatically) + CFTC, DOJ, FBI, SEC and Europol press feeds | casino brand next to a trigger word; security/iGaming/court sources on any gambling story. Non-English items about a big name or a gambling topic always go to the AI |
| **news** | **Bing News** carries the load (it answers GitHub's servers in every market): the 16 top names one by one in the US and UK every cycle, plus about 180 rotating searches per cycle across 48 country editions in 40 languages (1,260 searches: brand lists, and local-language searches for any illegal gambling bust, regulator fine, blocked site or betting fraud), so the whole list comes round about every 35 minutes. Bing starts refusing a server after about 1,400 searches, so each job runs 25 minutes and the next one starts on a new server. **Google News** gets a small paced share (it blocks servers after about 15 searches a minute; each proxy in `RADAR_PROXIES` adds a share). GDELT when it answers | big names (Stake, Polymarket, Kalshi, Roobet, Rainbet, Goated and about 40 more, with owners and parent companies): any fresh headline. Others: brand or gambling word next to a trigger word |
| **courts** | CourtListener's archive of US federal dockets, 15 searches in rotation (Kalshi, Polymarket, Stake.us, Sweepsteaks, sweepstakes casino, crypto casino...) + the Federal Register | a new federal case or a new CFTC / Treasury notice, usually days before any outlet writes it up |
| **x** | 22 public X accounts (casinos, founders, Polymarket, Kalshi, ZachXBT, Lookonchain, CFTC, UKGC), no login. X limits cloud servers, so some hours nothing comes back | a casino or founder posting news words (not promos); an investigator naming a gambling brand |
| **telegram** | public Telegram channels (casino announcements, ZachXBT, Lookonchain, PeckShield, CertiK, Cyvers, SlowMist and other hack trackers) | casino channel posts maintenance/withdrawal/hack words; tracker posts a gambling story |
| **forum** | BitcoinTalk scam + gambling boards, every run (through the Ninjastic archive when BitcoinTalk shows a bot check) | new scam thread naming a casino; repeats |
| **pages** | **about 150 official pages in 55 countries**, read in rotation several times an hour: gambling regulators (UK, Ireland, Malta, Isle of Man, Alderney, Jersey, Sweden, Denmark, Norway, Germany, Belgium, France, Switzerland, Italy, Spain, Greece, Cyprus, Latvia, Ukraine, Curaçao, Anjouan, Kahnawake, Ontario, Alberta, Victoria, NSW, Philippines, South Korea, Japan, South Africa, Nigeria, Ghana, Uganda, Tanzania, Brazil, Colombia, Chile, Argentina), 25 US state gaming boards, 20 US attorneys general, CFTC, IRS-CI, and police, prosecutors and tax crime units (Eurojust, UK NCA, FIOD, Guardia Civil, Guardia di Finanza, AFP, ICAC, India ED, Brazil federal police and more). The hand-tuned ones are in `config.yaml`, the long list in `pages_global.txt` (one line each) | any new item on a regulator's page; on a general body's page only items with a gambling word (in 30 languages) or a watched brand |

The free public nodes only search their latest ~10,000 blocks. If the radar is off for longer than that covers (about an hour on BNB Chain, a day on Ethereum), the chain watcher resumes at the oldest block it can still read and the digest footer says how much it could not read. Arbitrum logs are read from the chain's own public node (the free node no longer serves them). Blocks are read in spans and the place is kept after each one, so a cycle that runs out of time or a node that fails half-way loses nothing. The newest ~15 seconds of blocks are left for the next cycle, because the free nodes sit behind load balancers and the server that answers is often a few blocks behind. A chain whose node stops answering for 6 hours shows up as a warning in the digest.

A host that refuses the server five times in a row is left alone for 6 hours instead of slowing every run.
Every digest names any source that has read nothing for 6 hours, so a blind spot is never silent.
The first run only records the current state. Alerts start from the next run.

## Setup (public repo, about 15 minutes, once)

1. **New GitHub account** (recommended) with a neutral name, so the repo isn't tied to you. Create a **public** repository with a neutral name.
2. **Upload** every file from `casino-radar.zip`. If the hidden `.github` folder doesn't upload, use "Add file" → "Create new file", name it `.github/workflows/radar.yml`, and paste that file's contents.
   **Never upload** `private_watchlist.yaml` or `private_wallets.csv` (sent separately).
3. **Secrets**: repo → Settings → Secrets and variables → Actions → New repository secret. Add five:
   | Secret | What to paste |
   |---|---|
   | `TELEGRAM_TOKEN` | your bot's token (below) |
   | `TELEGRAM_CHAT_ID` | your chat ID (below) |
   | `RADAR_PRIVATE_YAML` | the whole content of `private_watchlist.yaml` |
   | `RADAR_WALLETS_CSV` | the lines of `private_wallets.csv` |
   | `RADAR_STATE_KEY` | any long random sentence (encrypts the radar's memory) |
4. **Block strangers' workflows**: Settings → Actions → General → "Fork pull request workflows from outside collaborators" → **Require approval for all outside collaborators**. Never approve a pull request from someone else.
5. **Start**: Actions tab → enable workflows → "radar" → "Run workflow". After that it keeps itself running: one job runs a check cycle every 5 minutes for 55 minutes, saves its memory and starts the next job. An hourly schedule restarts the chain if a job ever dies.

Optional secrets:
| Secret | What it does |
|---|---|
| `SLACK_WEBHOOK_URL` | also posts breaking alerts and digests to a Slack channel |
| `RADAR_PROXIES` | comma-separated proxies (`http://user:pass@host:port`). Google News limits how fast one address can search; each proxy adds another lane, so more searches finish every cycle. Residential or ISP proxies work best |

## How stories are ranked

The AI never invents a number. For each story it answers fixed questions (what happened, who is involved, how big, new or repeat), and the score comes from a fixed table, so the same kind of story always gets the same score. In the digest every story is judged twice, a third answer settles any disagreement, and once a story is shown its score stays the same in every later digest. Run "radar" by hand with **selftest** ticked to check it: it scores the latest 40 stories twice and reports how often the answers match (92% identical in the last test).

AI spend is tracked from the API's own token counts and shown in every digest footer. Past the monthly budget (`ai.monthly_budget_usd`, default $15) only big-name stories are judged; past 1.3 times the budget the AI pauses until the 1st.

## Connect your Telegram bot

You need two things: the bot's **token** and your **chat ID**.

1. **Token.** If you already have a bot, open `@BotFather` in Telegram, send `/mybots`, pick your bot → "API Token". If not, send `/newbot` and follow the steps.
2. **Start the bot.** Open your bot in Telegram and press Start (or send any message). A bot can't message you until you have messaged it once.
3. **Chat ID.** Message `@userinfobot` in Telegram; it replies with your ID (a number). For a group: add your bot to the group, then use the group's ID (starts with `-100`).
   - Other way: open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the number after `"chat":{"id":`. If it says "Conflict" or shows nothing, your bot is already connected to something else; use `@userinfobot` instead. Sending alerts still works either way.
4. **Put both in GitHub.** Repo → Settings → Secrets and variables → Actions → New repository secret:
   - `TELEGRAM_TOKEN` = the token
   - `TELEGRAM_CHAT_ID` = the number
5. **Test.** Actions tab → "radar" → "Run workflow". You get a message as soon as something new is found, and the first 5-hour report 5 hours after the first run. To test immediately, open the run's log: each check prints its alert count.

## Adding things

- **Public wallets**: `wallets.csv`. **Leads you don't want seen**: add them to the `RADAR_WALLETS_CSV` secret instead (same format) — `name,chain,address,kind,min_usd`. Chains: eth, base, arbitrum, optimism, etherlink, gnosis, polygon, bsc, tron. kind = hot (casino wallet or bankroll) or parked (stolen or frozen money). Hundreds are fine.
- **Contracts or big holders to watch for drains and admin changes**: `contracts:` in `config.yaml` (public) or in the `RADAR_PRIVATE_YAML` secret (private), with the token addresses they hold.
- **Mixers and bridges**: `chains: mixers:` in `config.yaml`.
- **Outlets**: one per line in `outlets.txt` (`outlets_global.txt` is the big generated list) — a domain is enough, the radar finds its feed. Add `security`, `crypto` or `igaming` to flag specialist outlets.
- **Telegram channels**: `telegram_channels:` in `config.yaml`. The casino channel names there are best guesses; dead ones are skipped, so replace them with the real ones when you see them.
- **Casinos, brands, languages, regulator pages**: in `config.yaml`, each section is commented.
- **Too noisy**: raise `outflow_min_usd`, a wallet's `min_usd`, `cluster_min`, or the token percentages.
- **Telegram topics** (optional): make a Telegram group with Topics, add the bot, create topics "urgent", "updates", "reports", and put their ids under `telegram: topics:` in `config.yaml`. Without topics everything goes to one chat, which works fine.

## Test locally (optional)

    pip install -r requirements.txt pytest
    python -m pytest -q tests     # offline tests: memory, dates, merging, scoring, sources
    python radar.py --dry         # one live run, prints alerts instead of sending

## Running private instead

Private works too, with less checking: set `run_budget_seconds: 30` in `config.yaml` and the schedule in `.github/workflows/radar.yml` to `"7,37 * * * *"`. Then the free 2,000 minutes a month are enough.
