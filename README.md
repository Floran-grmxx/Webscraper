# webscraper

Web scraper flexible en Python qui extrait texte, liens et tableaux depuis une page unique ou un site entier.

## Fonctionnalités

- Scraping page seule ou crawl complet (`--crawl`)
- Rendu JavaScript via Playwright (sites dynamiques/React/Vue)
- Fallback BeautifulSoup pour les sites statiques
- Parallélisme configurable (`--workers`)
- Respect du `robots.txt`
- Nettoyage automatique du HTML (navigation, publicités, scripts)
- Extraction de prix, liens internes/externes, tableaux
- Reprise après interruption (`--resume`)
- Export JSON et Markdown

## Stack

- Python 3.11+
- `requests` + `BeautifulSoup4` — scraping statique
- `playwright` — rendu JavaScript

## Installation

```bash
pip install -r requirements.txt
playwright install chromium
```

## Usage

```bash
# Page seule
python scraper.py https://example.com

# Crawl complet (jusqu'à 200 pages par défaut)
python scraper.py https://example.com --crawl

# Options
python scraper.py <url> [--crawl] [--max-pages 500] [--delay 1.5] [--workers 10]

# Reprendre un crawl interrompu
python scraper.py --resume data/example.com/state.json
```

Les résultats sont sauvegardés dans `data/<domaine>/`.

## Licence

MIT — voir [LICENSE](LICENSE).
