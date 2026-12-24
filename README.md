# film-bot

A WhatsApp bot that watches São Paulo's independent cinemas and tells you when a film on your
Letterboxd watchlist is showing.

Every morning it reads the programme of 15 venues (Cinemateca Brasileira, Belas Artes, IMS
Paulista, CineSesc, CinUSP, Cine Marquise and others), and in October that of the Mostra SP film
festival. It works out which film each listing actually is, checks those films against each
subscriber's Letterboxd watchlist, and sends each person one WhatsApp message: what's on, where, and
when. A button in every message opens a personal page with every session.

It has run every day since September 2026 for its two users, my partner and me. Each of us also
follows the other's watchlist, so a film on either list reaches both of us.

<p align="center">
  <img src="docs/whatsapp.png" width="340" alt="A film-bot digest on WhatsApp: three films from a watchlist showing at Cinemateca Brasileira, each with its session, and an 'Abrir minha página' button">
  &nbsp;
  <img src="docs/page.png" width="340" alt="A subscriber's page: films from their watchlists showing in São Paulo, with each cinema and its sessions">
</p>
<p align="center"><sub>Left: the digest from the 13 December run. Right: the personal page behind its
<i>Abrir minha página</i> (open my page) button.</sub></p>

## In numbers (13 December 2026)

- **14 venues** read every morning
- **1,322 screenings** read, of which 956 were matched to a specific film (683 different films)
- **1,657 films** on the watchlists it follows
- **181 screening alerts** delivered over WhatsApp
- **241 tests**, which run against saved copies of the real venue pages, with no network access

## How it works

```
venue websites ──scrape──▶ listings ──resolve on TMDB──▶ film ids ─┐
                                                                   ├─▶ match ─▶ WhatsApp digest
Letterboxd watchlists ──scrape──▶ film ids ────────────────────────┘          └▶ personal page
```

1. **Scrape.** One module per venue (`film_bot/scrapers/`). Each one reads the venue's own source: a
   JSON API where there is one, HTML where there isn't.
2. **Identify.** Brazilian listings use Portuguese release titles, which are often nothing like the
   original title. Each listing is resolved to a TMDB id with a Brazilian-Portuguese search. Year and
   director from the venue's detail pages tell apart remakes and films that share a title.
3. **Match.** Watchlists are read from Letterboxd and resolved to the same TMDB ids. Any screening
   of a watchlist film counts as a match. Sent alerts are recorded so nobody is told twice.
4. **Notify.** Each person gets one digest per run through the WhatsApp Cloud API, plus a button to
   their page.

## The hard parts

- **Titles don't match.** *Um Cão Andaluz* is *Un Chien Andalou*, and IMS once listed *A Ascenção*,
  a misspelling. A general TMDB search misses these, so a second pass asks a narrower question:
  is this listing one of the ~1,600 films on a watchlist? It compares the listing against every
  title TMDB has for each of those films (Portuguese, original, English and alternative titles),
  using year and director as corroboration (`film_bot/watchlist_match.py`). Reading the year and
  original title from Cinemateca's detail pages also removed two false matches found in live data.
- **Some venues can't be read at all.** Sesc blocks automated requests, and doesn't offer another
  way in. Its five cinemas are read from [Cinema em SP](https://cinemaemsp.substack.com/), a
  newsletter of the city's repertory screenings, through its public RSS feed. The same feed stands in
  for any other venue on days its own site fails. It covers two or three days at a time and comes
  out during the day, so two lighter runs look for new issues after the morning one. Its host
  challenges servers too, so the feed takes the relay described next
  (`film_bot/scrapers/newsletter.py`).
- **Some venues block servers.** Cinemateca (behind a Cloudflare challenge), Belas Artes and IMS
  refuse requests from datacenter IP addresses but serve a home connection normally. A relay on a
  home machine scrapes them each evening and uploads the result. The server tries each venue live
  first and falls back to the relayed file (`film_bot/scrapers/relay.py`).
- **Some listings are free text.** Belas Artes' special events (cineclubs, silent films with live
  music) are editorial prose mixed in with concerts and fairs. An LLM (Gemini) extracts the
  screenings, and every date, time, title, director and year it returns is checked against the
  page text. Anything not found there is dropped (`film_bot/llm.py`,
  `film_bot/scrapers/belas_artes.py`). CCBB lays out each film festival's page differently: there,
  code reads the days and times, and the LLM only says which films each session shows
  (`film_bot/scrapers/ccbb.py`).
- **WhatsApp Business is strict.** Meta doesn't let a foreign number message Brazilian numbers
  (error 130497), so its free test number was no use; the bot runs on its own Brazilian number.
  Outside a 24-hour conversation window, only pre-approved message templates can be sent. They are
  capped at 1,024 characters and can't carry a link per film. So each run sends a single digest
  with a URL button to a personal page (`film_bot/page.py`). A webhook records delivery and read
  receipts, and replies with what's showing when a subscriber writes in (`film_bot/webhook.py`,
  `film_bot/reply.py`).
- **Things break quietly.** When a venue can't be read two runs in a row, the operator gets a
  WhatsApp alert, and another when it reads again (`film_bot/health.py`). Subscribers never get
  these alerts.

## Venues

| Venue | Source |
|---|---|
| Cinemateca Brasileira | Its own events API, plus detail pages for year and original title |
| CineSesc, Sesc Consolação, Pompeia, Avenida Paulista, 24 de Maio | The [Cinema em SP](https://cinemaemsp.substack.com/) newsletter |
| Cine Belas Artes | Its own site: the regular programme parsed in code, special events read by an LLM and verified |
| IMS Paulista | IMS's programme API |
| CinUSP Paulo Emílio, CinUSP Maria Antônia | CinUSP's site, one page per film |
| Cine Marquise | Its own site |
| CineSala | Velox Tickets' per-day programme |
| Cine Tutu | Its own site's Squarespace JSON |
| Centro Cultural São Paulo | The Circuito Spcine listing |
| CCBB São Paulo | Its own site: film festivals only, a few times a year, their sessions matched to films by an LLM and verified |
| Mostra SP (October) | The festival's programme API: some 400 films in more than 50 rooms, each session listed under its cinema |

Where a venue's sessions are also listed elsewhere, the sources were compared with the venue's own
site before choosing one. Ingresso.com, for example, misses Belas Artes' special sessions and Cine
Tutu's festival screenings.

## Stack

Python 3.12, httpx, BeautifulSoup and SQLite. External services: the TMDB API, Letterboxd's public
pages, Gemini (free tier, used only on public listing text, never on subscriber data) and the
WhatsApp Cloud API. It runs as a daily systemd timer (08:00) on a small VPS, with Caddy providing
HTTPS. One process serves the webhook and the personal pages.

## Status

This is a personal project in daily use by two people, and it isn't open for sign-ups. Known gap:
Sesc's sessions are only known two or three days ahead, as they come from the newsletter.

## Running it

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest                                      # no network or API keys needed
cp .env.example .env                        # TMDB, WhatsApp Cloud API and Gemini keys
python scripts/run_pipeline.py --dry-run    # logs matches instead of sending them
```

## Layout

- `film_bot/scrapers/`: one module per venue, plus the relay and the newsletter
- `film_bot/tmdb.py`, `film_bot/watchlist_match.py`: turning listings into films
- `film_bot/letterboxd.py`, `film_bot/sync.py`: watchlists
- `film_bot/matcher.py`, `film_bot/digest.py`, `film_bot/notifier.py`: matching and WhatsApp messages
- `film_bot/pipeline.py`: one scheduled run, end to end
- `film_bot/webhook.py`, `film_bot/page.py`, `film_bot/reply.py`: the always-on server
- `deploy/`: the systemd units, Caddy config and sync script for the VPS
- `tests/fixtures/`: saved venue pages, so the scraper tests don't depend on live sites
