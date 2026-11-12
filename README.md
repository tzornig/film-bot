# film-bot

Watches São Paulo's independent "cinemas de rua" and the Cinemateca for new screenings, matches
them against Letterboxd watchlists, and pings subscribers on WhatsApp when a saved film comes up.

See `/Users/thomas/.claude/plans/wondrous-beaming-fox.md` for the full design and build order.

## Status

Built and verified against real data: Letterboxd watchlist sync (including cross-following a
partner's watchlist), TMDB matching, a working scraper for **Cinemateca Brasileira** (the first
venue), a production WhatsApp number sending approved templates, and `film_bot/pipeline.py`
tying it all together with dedup via `notifications_sent`. Run it with
`python scripts/run_pipeline.py` (add `--dry-run` to log matches instead of sending); not yet
wired up to a recurring schedule (cron/systemd timer) on a real server.

When a venue can't be read two runs in a row, the operator - `ALERT_WHATSAPP_NUMBER`, never a
subscriber - gets one WhatsApp message saying which and why, and another once it reads again
(`film_bot/health.py`).

## Venues being onboarded

| Venue | Status |
|---|---|
| Cinemateca Brasileira | ✅ Built and live-verified |
| CineSesc | ✅ Built and live-verified (no year-based disambiguation yet - see below) |
| Sesc Consolação, Pompeia, Avenida Paulista, 24 de Maio | ✅ Built, same API as CineSesc (film_bot/scrapers/cinesesc.py, one SescScraper per unit); coverage checked against each unit's page |
| Other Sesc units | Not planned - add a SescScraper with the unit's `data-unit-id` if wanted |
| Cine Belas Artes (REAG) | ✅ Built and live-verified, from its own site (film_bot/scrapers/belas_artes.py): regular programme parsed in code, special events read by Gemini and verified against the page text |
| Centro Cultural São Paulo (CCSP) | ✅ Built, from the Circuito Spcine listing (film_bot/scrapers/spcine.py): both rooms, festivals film by film; CCSP-run cineclubes aren't on Spcine |
| CCBB-SP | Not planned - cinema only in occasional festivals, as free text |
| IMS-SP | ✅ Built and live-verified, via IMS's own programme API (film_bot/scrapers/ims.py) - Ingresso.com lists only its paid sessions |
| CinUSP Paulo Emílio and CinUSP Maria Antônia | ✅ Built, from cinusp.webhostusp.sti.usp.br (film_bot/scrapers/cinusp.py): per-film pages with every session's room, year and director; one venue per room |
| Cine Marquise | ✅ Built, from its own site (film_bot/scrapers/cine_marquise.py): programme with exact session links, film pages for original title/year/director; coverage checked against AdoroCinema |
| CineSala | ✅ Built, from Velox Tickets (film_bot/scrapers/velox.py): per-date programme JSON with original titles; coverage checked against cinesala.com.br |
| Cine Tutu | ✅ Built, from its own site (film_bot/scrapers/cine_tutu.py): Squarespace JSON, one post per film-day; Ingresso.com lists only its regular sessions, not the Mostra ones |

(Reserva Cultural was considered but left out of v1 by request.)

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
