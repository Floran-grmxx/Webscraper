# webscraper

Flexible Python web scraper that extracts text, links and tables from a single page or an entire site.

## Features

- Single-page scraping or full crawl (`--crawl`)
- JavaScript rendering via Playwright (dynamic/React/Vue sites)
- BeautifulSoup fallback for static sites
- Configurable parallelism (`--workers`)
- Respects `robots.txt`
- Automatic HTML cleanup (navigation, ads, scripts)
- Extraction of prices, internal/external links, tables
- Resume after interruption (`--resume`)
- JSON and Markdown export

## Stack

- Python 3.11+
- `requests` + `BeautifulSoup4` — static scraping
- `playwright` — JavaScript rendering

## Installation

```bash
pip install -r requirements.txt
playwright install chromium
```

## Usage

```bash
# Single page
python scraper.py https://example.com

# Full crawl (up to 200 pages by default)
python scraper.py https://example.com --crawl

# Options
python scraper.py <url> [--crawl] [--max-pages 500] [--delay 1.5] [--workers 10]

# Resume an interrupted crawl
python scraper.py --resume data/example.com/state.json
```

Results are saved to `data/<domain>/`.

## License

MIT — see [LICENSE](LICENSE).
