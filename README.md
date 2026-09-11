# film-bot

Watches São Paulo's independent "cinemas de rua" and the Cinemateca for new screenings, matches
them against Letterboxd watchlists, and pings subscribers on WhatsApp when a saved film comes up.

See `/Users/thomas/.claude/plans/wondrous-beaming-fox.md` for the full design and build order.

## Setup

The machine's system Python is broken (framework Python 3.8 install is unusable, and Homebrew is
blocked pending an Xcode license). This project uses a dedicated conda environment instead:

```bash
conda create -n film-bot python=3.12   # already done
conda activate film-bot
pip install -e ".[dev]"
cp .env.example .env                    # then fill in TMDB_API_KEY, WHATSAPP_* values
```

## Running tests

```bash
conda activate film-bot
pytest
```

## Project layout

- `film_bot/` — the package: config, DB schema, scrapers (one module per venue), Letterboxd
  scraping, TMDB resolution, matching, WhatsApp notifications, and the pipeline that ties them
  together.
- `scripts/` — CLI entrypoints (`run_pipeline.py` for the scheduled job, `add_subscriber.py` to
  register a person).
- `tests/fixtures/` — saved HTML snapshots so scraper tests don't depend on live sites.
