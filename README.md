# AUTO.RIA monitor (Kyiv and Kyiv region)

A local SQLite-backed, resumable scraper of the official read-only AUTO.RIA API.
It discovers listings once, checks a one-time year/price partition pass for
pagination gaps, then retrieves new IDs using the documented created_after
filter with a two-hour overlap every three hours. Existing IDs are not fetched
again unless explicitly refreshed.
New IDs (source `delta`) take precedence over the initial backlog both when
fetching details and when reviewing candidates. Newer discoveries go first;
the initial review backlog retains its equipment-score ordering.

## Runtime
Python 3.10+ and macOS curl. Set RIA_API_KEY or create a local .ria-key file
with mode 0600. Never include this file in a backup, commit or chat.
The SQLite database stores normalized public automotive fields without account
identifiers or separate contact fields. Keep the database on the same computer.

```sh
python3 monitor.py sync --max-calls 22
python3 monitor.py status
python3 monitor.py pending --limit 30
python3 monitor.py review 12345 hold "History not verified"
python3 monitor.py shortlist
python3 monitor.py refresh 12345
python3 -m unittest -v test_monitor
```

Safety: 26 locally counted requests per rolling hour, 950 per rolling 30 days
(including an initial estimated prior usage reserve in the live database).
The provider may have different reset periods or other consumers of the key.
Errors stop the scan, leaving the pending queue intact. No purchases or seller
contact. Review CarPlay evidence from the listing text, options or viewable photos; verify it
and the vehicle's mechanical condition separately. Scoring prioritizes
equipment signals in the text; it does not validate reliability or accidents.
The search includes listings without the CarPlay checkbox. Existing installs retain their cache and backfill older listings when the queue has room. Strong candidates whose only open question is CarPlay appear in reports as “Перевірити CarPlay” and are stored separately from the shortlist.

## MCP stdio
Run mcp_server.py using Python. Six tools: market_status, market_sync,
market_pending, market_shortlist, market_review, market_refresh.
For Codex use its MCP settings to add a stdio server with command python3
and the absolute path to mcp_server.py as the argument. The server is tested
for the traditional initialize/tools/list/tools/call protocol; integration
with the actual desktop client must be verified after registering it.
```sh
codex mcp add auto-ria -- python3 /absolute/path/to/ria-monitor/mcp_server.py
```

Scheduling is separate from MCP; MCP doesn't run on its own while the host is
closed. A scheduled job calls the same local scanner and must have access to
this machine and database.

## Local AI review worker (macOS)
`auto_review.py` reads the existing pending queue and passes only normalized
automotive data to the authenticated local Codex CLI. The model is read-only,
uses a structured output schema, and the wrapper applies verdicts via the
existing monitor functions. It does not start another market scan. Finalists
receive a fresh API check when necessary, respecting the same quota.
The worker can be scheduled and does not invoke the AI when no pending
listings exist. Results, if any, are saved to `latest-recommendations.md` and
dated reports under `recommendations/`, and a macOS notification is attempted.
This is not a ChatGPT push notification. If no candidates qualify, there is
no notification. A local notification accepted by macOS is recorded as
notified; if it fails, the written report remains accessible.

Run one review pass with `python3 auto_review.py`. Schedule repeated runs locally if desired.

## Private Telegram companion (macOS)

Run the installer from the clone and pass the directory of your running scanner:

```sh
python3 telegram_bot.py install /absolute/path/to/ria-monitor
```

Enter the dedicated bot token at the hidden prompt. Open the personal pairing
link printed by the installer and tap **Start**. Keep the link private.
The LaunchAgent runs while the Mac is awake and the user is logged in.
It reads the scanner database in read-only mode. Send `/status` or “шо там?”
for queue counts, or `/latest` or “фіналісти” for the latest dated report.
New reports after pairing arrive automatically. Configuration and the delivery
cursor are stored under the user's Application Support directory. A crash
between sending a message and recording its receipt can repeat that message.

Use **Запросити** in the owner's private chat to generate a single-use link
valid for 24 hours. Send it to one person and ask them to tap Start. Creating
another link replaces the unused one. Each paired chat receives future reports
from the same scanner and can toggle delivery with **Сповіщення**.

Type **топ 7** or choose **Топ N** for up to 30 saved candidates. The list
uses the last recorded activity and ranks reviewed finalists ahead of cars that
still need a CarPlay check, then by scanner score. Use **Повна картка** to
read the report. **Запитати** accepts a free-text question about that listing
using the local authenticated Codex CLI. A Telegram reply to a tagged card
also starts a question. **Написати відгук** saves a personal note. The thumbs
buttons save a personal vote. **Мій відгук** shows both in that chat.
