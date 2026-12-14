# cite-my-paper

Find new arXiv papers connected to your research, check whether they cite your work, and receive a daily email organized by research direction.

You provide your authored papers as local Markdown files. The tool uses your configured LLM API to build contribution cards, review new papers, and suggest useful scientific connections. Each direction gets **up to five strong recommendations**, with no need to fill all five slots. Reports, cards, and suggested messages are in English.

The email goes to **you or your configured recipients**. Suggested messages to paper authors are saved for you to review and send yourself.

**ScholarAIO is not required.** Any source of full-text Markdown can be used.

## How it works

```mermaid
flowchart TD
    P[Authored PDF and selected library] --> M[MinerU converts and archives the paper]
    M --> A[Your papers as local Markdown]
    A --> B[Contribution card for each paper]
    B --> C[Direction and subtopic summary cards]
    D[Manual date range or daily timer] --> E[Fetch arXiv titles and abstracts]
    C --> F[LLM screens by direction and subtopic]
    E --> F
    F --> G[Read arXiv HTML or the same revision in PDF]
    G --> H[Compare contributions and check references]
    H --> I[Rank strong matches within each direction]
    I --> J[Save full report, contacts, drafts and token usage]
    J --> K[Email you a short digest with the full HTML attached]
```

For larger libraries, summary cards guide the search toward relevant subtopics. All authored-paper cards in the selected subtopics are compared in batches. BM25 orders those cards; the batch size is not a limit on how many related papers can be considered.

## 1. Install

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/). Linux and macOS are supported; the automatic scheduling instructions below use Linux systemd.

```bash
git clone https://github.com/agn-jxw-group/cite-my-paper.git
cd cite-my-paper
uv sync --locked
cp .env.example .env
chmod 600 .env
cp config.example.json config.local.json
```

Run the commands in this guide from the `cite-my-paper` directory.

### Set your API and mail credentials

Open `.env` in a text editor and fill in:

```dotenv
CMP_LLM_API_KEY=your-api-key
CMP_MAIL=your-address@mail.ustc.edu.cn
CMP_MAIL_SMTP_PASSWORD=your-mail-client-password
MINERU_API_KEY=your-mineru-api-token
```

For USTC mail, use the client-specific password provided by the mailbox security settings. Sending uses SMTP; you do not need to configure IMAP. Mail credentials can be left until you are ready to send email. Variables already exported in your shell take precedence over `.env`.

Check the setup:

```bash
uv run cite-my-paper doctor
uv run cite-my-paper doctor --network
```

The first command checks local settings. The second also lists available API models and checks arXiv connectivity; neither sends email.

### Choose categories and model

Edit `config.local.json`. The supplied example selects:

| Setting | Example value | Meaning |
|---|---|---|
| `arxiv.use_proxy` | `false` | Connect directly to arXiv; set true to use environment proxies |
| `arxiv.categories` | `["astro-ph.GA", "astro-ph.HE", "astro-ph.CO"]` | Galaxies, high-energy astrophysics, and cosmology |
| `llm.base_url` | `https://api.llm.ustc.edu.cn/v1` | USTC API endpoint |
| `llm.model` | `deepseek-flash` | Model ID sent to the API |
| `llm.thinking` | `false` | Disable extended reasoning by default |
| `report.max_contact_recommendations` | `5` | Default maximum recommendations per direction |
| `report.per_direction` | `{"LRD": 5, "accretion-disk": 5}` | Optional limits for individual directions |
| `email.allowed_recipients` | `[]` | Empty means send to `CMP_MAIL`; otherwise use this list |

Use an exact model ID returned by `doctor --network`. The application calls the configured API for scientific analysis; it does not require a running Codex session. To use a different provider, update the endpoint, model, and `llm.api_key_env`.

`config.local.json` is your complete local configuration. Missing settings use built-in defaults; it is not merged with `config.example.json`.

## 2. Add your authored papers

Create one folder per research direction, then one folder per paper:

```text
library/
├── LRD/
│   └── Chen-2026-Local-LRD-Analogs/
│       ├── paper.md
│       ├── meta.json          # optional, recommended
│       └── figures/           # optional
└── accretion-disk/
    └── Chen-2025-Soft-Excess-Broadband/
        ├── paper.md
        └── meta.json
```

The direction names are yours to choose. **The full-text file must be named `paper.md`**, and paper folder names must be unique across the library.

For example, to add an existing Markdown paper:

```bash
mkdir -p library/accretion-disk/My-New-Paper
cp /path/to/my-full-text.md library/accretion-disk/My-New-Paper/paper.md
```

You can also copy an entire paper folder, including figures, then rename its main Markdown file to `paper.md`. Use the full article, including references, rather than just its abstract. The model reads the Markdown text, including any captions written there; figure image files are not sent to the model.

### Import a PDF with MinerU

If you have a PDF instead of Markdown, import it directly:

```bash
uv run cite-my-paper library ingest /path/to/paper.pdf --library LRD

# Import and immediately generate contribution cards through your LLM API
uv run cite-my-paper library ingest /path/to/paper.pdf \
  --library accretion-disk --name Chen-2026-My-Paper --build
```

`--library` selects the research direction inside your configured library root. The PDF filename supplies the paper folder name unless you pass `--name`. An existing paper folder is kept; use a new name for a new article, or edit the existing Markdown for a revision.

The importer saves `paper.md`, `images/` (when returned), `source.pdf`, `meta.json`, `content_list.json` (when returned), and an `import.json` conversion record. Without `--build`, the next analysis run will generate its contribution card automatically.

With `MINERU_API_KEY` set, the default `auto` provider uses the [MinerU cloud API](https://mineru.net/apiManage/docs): it uploads your PDF, waits for parsing, and downloads the Markdown and images. No local MinerU server or ScholarAIO installation is needed. The original result ZIP is also saved as `mineru-result.zip`.

You can configure the provider in `config.local.json`:

```json
{
  "mineru": {
    "provider": "auto",
    "api_key_env": "MINERU_API_KEY",
    "model_version": "vlm",
    "api_url": "http://localhost:8000",
    "backend": "pipeline",
    "language": "en",
    "timeout_seconds": 600
  }
}
```

Add this section to your configuration. To use a self-hosted service, set `provider` to `local` or pass `--api-url http://your-server:8000` for one import. Without a key, `auto` uses the local service at `api_url`. Supply paper metadata with `--metadata /path/to/meta.json`. MinerU connects directly by default; `mineru.use_proxy=true` enables environment proxies. PDF conversion does not use your LLM API; `--build` does.

### Add metadata

Place `meta.json` beside `paper.md` to provide a reliable title, author list, and identifiers. This illustrative example shows the accepted fields; replace the values with your paper's information:

```json
{
  "title": "The full title of your paper",
  "authors": ["Chen, S. J.", "Another, A."],
  "year": 2026,
  "doi": "10.xxxx/your-doi",
  "ids": {"arxiv": "YYMM.NNNNN"},
  "directions": ["accretion-disk"]
}
```

Omit identifiers you do not have. The parent directory already assigns the primary direction. `directions` adds extra memberships: a paper stored under `LRD` with the example above belongs to both `LRD` and `accretion-disk`, without duplicating its files.

### Build the library

```bash
uv run cite-my-paper library build
```

This calls the LLM API to create English contribution cards and direction summaries. Open:

- `index/cards/` for individual paper cards (`.md` and `.json`).
- `index/directions/index.md` for links to direction and subtopic summaries.
- `index/references.json` for short paper labels used in reports.

**When you add or revise a paper later:** copy or edit its files, then run `library build` again. Only changed material and affected summaries are rebuilt. A normal analysis run also synchronizes the library automatically, so the next scheduled run will pick up additions.

Removing a paper folder removes it from the next library build. To deliberately regenerate all cards through the API:

```bash
uv run cite-my-paper library build --fresh
```

## 3. Run your first analysis

Start with a single date:

```bash
uv run cite-my-paper run --date 2026-11-18
```

Or process an inclusive date range:

```bash
uv run cite-my-paper run --from 2026-11-16 --to 2026-11-18
```

Dates refer to arXiv API **UTC submission or update dates**, rather than announcement dates. Replace these examples with the dates you want to check.

Useful options:

```bash
# Analyze one research direction only
uv run cite-my-paper run --date 2026-11-18 --topic accretion-disk

# Override the configured categories for this run
uv run cite-my-paper run --date 2026-11-18 \
  --category astro-ph.GA --category astro-ph.HE

# Reanalyze a date instead of reusing cached scientific assessments
uv run cite-my-paper run --date 2026-11-18 --fresh
```

Manual runs save reports without sending email. Completed API work is cached; interrupted or unfinished work can resume on a later run. By default, a run attempts up to 30 distinct paper versions for full-text review, with remaining work kept in the queue.

## 4. Read the results

The command prints the report location. Each run has its own folder:

```text
output/runs/<run-id>/
```

Start with these files:

| File | What you will find |
|---|---|
| `report.html` | Full report: recommendations by direction, scientific evidence, citation checks, contacts, and suggested messages |
| `cite-my-paper_<date>_<run-id>.html` | Dated copy of the full report used as the email attachment |
| `email.html` | Preview of the short email body |
| `report.md` | Markdown version of the report |
| `ranking.csv` | All comparison results for your own filtering |
| `drafts/*.txt` | Suggested English messages for selected contact opportunities |
| `usage.json` | Token usage for this run, including a breakdown by stage |
| `run.json` | Run dates, model, progress, and processing status |
| `errors.jsonl` | Errors, when present |

Open `report.html` in your browser. On a remote server, copy the run folder to your computer to read it locally. Reports stay on disk; the application does not automatically delete them.

### What gets recommended?

Each direction gets **up to five papers with a specific scientific connection** by default. A completed review and relevance of at least 3 on the 0–4 scale qualify a paper as reading interest. Differences in sample, redshift or interpretation can be explained in the full report. Contact opportunities still require relevance of at least 3 and confidence in the specific comparison.

Recommendations distinguish:

- **Contact opportunity:** a strong connection, a useful contribution to point out, and your paper was not found in the extracted references.
- **Reading interest:** scientifically relevant, including cases where citation status could not be checked.
- **Already cited:** relevant work that already references your paper.

Relevance measures the scientific connection. Contact value measures how useful your contribution could be to the new paper's argument, comparison, or method. Contact suggestions require contact value of at least 2 on the same strong match.

Citation labels are `cited`, `not_found`, or `unknown`. Contacts show the name, email, and affiliation available in the paper itself. CMP reads arXiv HTML first. If the HTML is missing or unreadable, it downloads the same revision as a PDF and uses Poppler's `pdftotext` (install `poppler-utils` on Ubuntu or `poppler` with Homebrew). PDF citations without a verified identifier or title match remain `unknown`.

### Resume incomplete reviews

CMP keeps successful comparisons and retries missing decisions in smaller batches. Daily runs resume pending reviews. Three separate run days with paper-specific failures move a paper to **Failed**. Network outages and throttling do not count toward that limit. The attachment lists unresolved papers and the latest error.

```bash
cite-my-paper digest retry
cite-my-paper digest retry --id 2611.38152v2
cite-my-paper digest retry --from 2026-12-07 --to 2026-12-13
cite-my-paper digest retry --failed
```

These commands use saved metadata for the latest revision, skip completed papers, and never send email. The default retries pending work. Use `--failed` for failed papers only, or repeat `--id` to select specific unresolved papers. Retry reports and usage are saved under `output/runs/<timestamp>_retry/`. Regenerate a weekly preview to include recovered results. Weekly token totals cover daily runs only.

## 5. Send the digest to yourself

Test your SMTP settings:

```bash
uv run cite-my-paper mail test
```

Then send a report for a chosen date:

```bash
uv run cite-my-paper run --date 2026-11-18 --send-email
```

The message contains a short list grouped by direction, explicit references to your authored papers, and the full dated HTML report as an attachment. `delivery.json` in the run folder records delivery status.

To run the daily workflow immediately:

```bash
uv run cite-my-paper run --daily
```

Daily mode sends email by default. Its main digest covers **yesterday's complete UTC date**. An internal overlap window checks for missed items and processes unfinished work; earlier-date results appear in the full report's catch-up section. If arXiv discovery fails, the email is marked **`[INCOMPLETE]`** rather than reporting that no relevant papers were found.

Set `email.enabled` to `false` to save daily reports without automatic email. An explicit `--send-email` still requests delivery.

## 6. Schedule a daily run on a Linux server

Use a **user systemd timer**. The default schedule starts analysis at **08:00 Asia/Shanghai**; email arrives after processing finishes. Your SSH session does not need to stay open.

On the server, clone the repository, run `uv sync --locked`, and add your `library/`, `config.local.json`, and credentials as described above. Local papers, configuration, and generated data are excluded from Git, so transfer them separately.

After checking a manual run and test email:

```bash
# Generate the service, timer, and private credentials file for this checkout
uv run python deploy/install_user_service.py

# Allow the user service to run while you are logged out
loginctl enable-linger "$USER"

# Enable daily execution
systemctl --user enable --now cite-my-paper.timer
```

The installer reads credentials from `.env` or your exported environment, writes `~/.config/cite-my-paper/env` with private permissions, and uses this checkout's path. It takes the time and timezone from `schedule.start_time` and `schedule.timezone` in your configuration. Rerun the installer after changing those settings, then restart the timer:

```bash
systemctl --user restart cite-my-paper.timer
```

Useful commands:

```bash
# Check the next scheduled run
systemctl --user list-timers cite-my-paper.timer

# Start a daily run now
systemctl --user start cite-my-paper.service

# Read recent service logs
journalctl --user -u cite-my-paper.service -n 100

# Stop future scheduled runs
systemctl --user disable --now cite-my-paper.timer
```

`enable-linger` may require administrator help on some servers. The timer catches a missed activation after a server restart.

### Existing 5860 deployment

The installed checkout is:

```text
/ssd/astrosoft/repository/cite-my-paper
```

To add a paper there, copy its folder into that checkout's `library/<direction>/`, then run:

```bash
cd /ssd/astrosoft/repository/cite-my-paper
.venv/bin/cite-my-paper library build
```

You can also let the next daily run build the new cards automatically. Updating only your laptop's library does not update the server's library.

## 7. Check token usage

```bash
# API responses recorded on one date
uv run cite-my-paper usage --date 2026-11-19

# An inclusive date range
uv run cite-my-paper usage --from 2026-11-01 --to 2026-11-19

# All recorded usage on this installation
uv run cite-my-paper usage
```

Usage dates follow the configured timezone (Asia/Shanghai by default). They describe when API responses arrived, independently of the arXiv paper dates being analyzed.

Per-run totals are in `output/runs/<run-id>/usage.json` and the full HTML report. The response ledger is `state/usage.jsonl`. Cached results add no new API calls. These are recorded tokens, not an account balance; requests that time out without returning usage may be missing. Laptop and server ledgers are separate.

## Your usual routine

| When | What to do |
|---|---|
| You publish or revise an authored paper | Add or update its Markdown and metadata in the library used by your runner |
| You want to inspect its new contribution card immediately | Run `library build` and open `index/cards/` |
| Every morning | Read the emailed digest and open the attached full report for promising matches |
| You missed a week or want to revisit a period | Run `run --from YYYY-MM-DD --to YYYY-MM-DD` |
| You want fresh assessments for an old period | Add `--fresh` to that manual run |
| You move to another machine | Transfer your library, local config, and credentials; preserve `state/`, `index/`, and `cache/` to retain progress and reuse work |

Back up `library/` and `state/`; retain `output/` for your report archive. `index/` stores generated library cards, and `cache/` stores reusable API results and arXiv HTML.

## Development

```bash
uv sync --locked --extra dev
uv run pytest -q
uv run ruff check src tests
uv run ruff format --check src tests
```

Tests use mocked services and do not send email or call a live LLM.

### Recovery from arXiv rate limits

On HTTP 429, the application records a persistent cooldown (at least 30 minutes,
longer if requested by `Retry-After`) and stops further arXiv requests during that
period. Discovery retries up to three times, retaining the original date window
and already downloaded pages. The email is sent after recovery succeeds or the
last attempt fails, rather than after each attempt.

Configure `arxiv.discovery_attempts` (default `3`) and
`arxiv.retry_delay_seconds` (default `1800`) to adjust this behavior. A rate-limited
run can therefore deliver later than usual. Failed discovery never advances the
successful discovery date, so later daily runs catch up automatically.

Request status, elapsed time, route, and selected response headers are recorded in
`state/arxiv-requests.jsonl`; the cooldown deadline is in
`state/arxiv-cooldown.json`. No API keys or mail credentials are written there.
Successful discovery pages are stored under `cache/discovery-pages/` for the UTC
day. These measures reduce repeated work; they cannot guarantee upstream availability.

## Group library and weekly digest

A SciX inventory uses `SCIX_API_TOKEN` (also accepts `ADS_API_TOKEN` or
`ADS_DEV_KEY`). Alternatively, export the full list of bibcodes as a
whitespace separated text file and pass `--bibcodes` to resolve metadata,
or use a previously fetched `--snapshot scix-snapshot.json` offline.

```bash
cite-my-paper library group inventory
cite-my-paper library group stage --limit 8
cite-my-paper library group stage
cite-my-paper library group suggest-topics
```

Review `state/group-library/inventory.csv` for exact first-author matches,
unresolved initials, duplicate records, and missing full texts. To confirm an
ambiguous name, pass `--overrides` to inventory with a JSON object mapping
bibcodes to a roster name or `"exclude"`. Keep the evidence used for the
decision. Existing full texts can also be placed under
`state/group-library/reuse/<topic>/<paper>/` with a matching `meta.json`.

Review `state/group-library/topics.proposed.json`, then set `"approved": true`
in a copy and apply it before enabling automated analysis:

```bash
cite-my-paper library group apply-topics approved-topics.json
cite-my-paper library build
cite-my-paper digest weekly
cite-my-paper digest weekly --week-start 2026-11-23
```

With daily email disabled and explicit recipients configured, install the
daily analysis and weekly delivery units with
`python deploy/install_user_service.py --weekly`. After reviewing a preview,
send the trial with `cite-my-paper digest weekly --send-email`. Enable both
timers once the trial succeeds, and use user linger for unattended execution.
Weekly dates are UTC Mondays through Sundays. Usage totals include calls made
by the daily runs for that week, and the report lists dates whose discovery
coverage is still missing. The default weekly delivery is Monday at 11:00
in the configured scheduler time zone.
