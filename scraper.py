"""
Web scraper flexible : extrait texte, liens, tableaux (et images en option)
depuis une page seule OU tout un site (--crawl) avec parallélisme.
Nettoyage auto du HTML, filtrage des URLs inutiles, respect du robots.txt.

Usage :
    python scraper.py <url> [options]
    python scraper.py --resume <chemin>
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup, Tag


SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = SCRIPT_DIR / "data"

DEFAULT_MAX_PAGES = 200
DEFAULT_DELAY = 1.0
DEFAULT_WORKERS = 5

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}

PRICE_PATTERN = re.compile(
    r"(\d{1,3}(?:[\s.,]\d{3})*(?:[.,]\d{1,2})?)\s*(€|EUR|\$|USD|£|GBP|CHF)",
    re.IGNORECASE,
)

SKIP_EXTENSIONS = {
    ".pdf", ".zip", ".tar", ".gz", ".exe", ".dmg", ".pkg",
    ".mp4", ".mp3", ".avi", ".mov", ".wmv", ".flv", ".webm",
    ".svg", ".gif", ".png", ".jpg", ".jpeg", ".webp", ".ico",
    ".css", ".js", ".xml", ".rss", ".atom", ".woff", ".woff2", ".ttf",
}

SKIP_PATH_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in [
        r"/login", r"/signin", r"/sign-in", r"/signup", r"/sign-up", r"/register",
        r"/logout", r"/signout",
        r"/admin", r"/dashboard", r"/wp-admin", r"/wp-login",
        r"/cart", r"/checkout", r"/panier",
        r"/account", r"/mon-compte", r"/profile", r"/settings", r"/preferences",
        r"/terms", r"/privacy", r"/legal", r"/cgu", r"/cgv", r"/mentions-legales",
        r"/cookie", r"/gdpr", r"/consent",
        r"/tag/", r"/tags/",
        r"/author/", r"/auteur/",
        r"/feed$", r"/rss$", r"/atom$",
        r"/wp-json/", r"/api/", r"/graphql",
        r"/search", r"/recherche",
        r"/print/", r"/embed/", r"/amp/",
        r"/share$", r"/partager$",
        r"/page/\d+$",
        r"\?replytocom=",
        r"#comment",
    ]
]

NOISE_TAGS = {"nav", "header", "footer", "aside", "script", "style", "noscript", "iframe", "svg"}

NOISE_KEYWORDS = {
    "cookie", "banner", "popup", "modal", "overlay",
    "sidebar", "widget",
    "menu", "nav", "navigation", "breadcrumb",
    "footer", "topbar",
    "ads", "advert", "advertisement", "sponsor",
    "social", "share", "sharing",
    "comment", "comments", "disqus",
    "newsletter", "subscribe",
    "consent", "gdpr", "rgpd",
}

_TOKEN_SPLIT = re.compile(r"[\s\-_]+")


# --- Fetcher (sync, pour page unique) ---

@contextmanager
def get_fetcher():
    """Retourne une fonction fetch(url) -> html avec un navigateur Playwright partagé."""
    try:
        from playwright.sync_api import sync_playwright
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
    except ImportError:
        print("Erreur : Playwright n'est pas installé.", file=sys.stderr)
        print("Lance : pip install playwright && playwright install chromium", file=sys.stderr)
        sys.exit(1)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=HEADERS["User-Agent"])

        def fetch(url: str) -> str:
            page = context.new_page()
            try:
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=30000)
                except PlaywrightTimeout:
                    print("    (timeout DOM, on récupère ce qui est chargé)", file=sys.stderr)
                return page.content()
            finally:
                page.close()

        try:
            yield fetch
        finally:
            browser.close()


# --- Filtrage d'URLs ---

def is_same_domain(url: str, base_domain: str) -> bool:
    netloc = urlparse(url).netloc.lower()
    return netloc == base_domain or netloc.endswith("." + base_domain)


def should_crawl_url(url: str, base_domain: str,
                     exclude_patterns=None, include_patterns=None,
                     robots=None) -> bool:
    if not is_same_domain(url, base_domain):
        return False

    parsed = urlparse(url)
    path = parsed.path.lower()

    ext = os.path.splitext(path)[1]
    if ext in SKIP_EXTENSIONS:
        return False

    if parsed.query.count("&") > 3:
        return False

    for pattern in SKIP_PATH_PATTERNS:
        if pattern.search(path):
            return False

    if exclude_patterns:
        for pat in exclude_patterns:
            if re.search(pat, url, re.IGNORECASE):
                return False

    if include_patterns:
        if not any(re.search(pat, url, re.IGNORECASE) for pat in include_patterns):
            return False

    if robots and not robots.can_fetch(HEADERS["User-Agent"], url):
        return False

    return True


# --- Robots.txt ---

def load_robots_txt(base_url: str):
    parsed = urlparse(base_url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    rp = RobotFileParser()
    rp.set_url(robots_url)
    try:
        rp.read()
        # A 401/403 on robots.txt means "disallow everything" (RobotFileParser sets disallow_all)
        if rp.disallow_all:
            print("  robots.txt protégé (401/403) : crawl interdit. Utilise --ignore-robots "
                  "si tu as l'autorisation.", file=sys.stderr)
            return rp
        disallowed = sum(1 for _ in (rp.default_entry.rulelines if rp.default_entry else []))
        print(f"  robots.txt chargé ({disallowed} règles).", file=sys.stderr)
        if disallowed == 0 and not rp.entries:
            print("  robots.txt vide ou invalide, on l'ignore.", file=sys.stderr)
            return None
        return rp
    except Exception:
        print("  robots.txt introuvable ou illisible, on continue sans.", file=sys.stderr)
        return None


# --- Nettoyage HTML ---

def clean_soup(soup: BeautifulSoup) -> BeautifulSoup:
    """Supprime les éléments de bruit (nav, footer, pubs, cookies...) du soup."""
    for tag_name in NOISE_TAGS:
        for tag in soup.find_all(tag_name):
            tag.decompose()

    protected_tags = {"html", "body", "main", "article"}
    for element in list(soup.find_all(True)):
        if not isinstance(element, Tag) or element.attrs is None:
            continue
        if element.name in protected_tags:
            continue
        classes = " ".join(element.get("class", [])).lower()
        el_id = (element.get("id") or "").lower()
        role = (element.get("role") or "").lower()

        if role in ("navigation", "banner", "contentinfo", "complementary"):
            element.decompose()
            continue

        tokens = set(_TOKEN_SPLIT.split(f"{classes} {el_id}".strip()))
        if tokens & NOISE_KEYWORDS:
            element.decompose()

    return soup


# --- Extraction ---

def extract_text_blocks(soup: BeautifulSoup) -> dict:
    title = soup.title.string.strip() if soup.title and soup.title.string else None

    meta_desc = None
    meta_tag = soup.find("meta", attrs={"name": "description"})
    if meta_tag and meta_tag.get("content"):
        meta_desc = meta_tag["content"].strip()

    headings = {}
    for level in range(1, 4):
        tags = soup.find_all(f"h{level}")
        headings[f"h{level}"] = [t.get_text(strip=True) for t in tags if t.get_text(strip=True)]

    paragraphs = [
        p.get_text(strip=True)
        for p in soup.find_all("p")
        if p.get_text(strip=True) and len(p.get_text(strip=True)) > 20
    ]

    return {
        "title": title,
        "meta_description": meta_desc,
        "headings": headings,
        "paragraphs": paragraphs,
    }


def extract_prices(soup: BeautifulSoup) -> list:
    text = soup.get_text(" ", strip=True)
    matches = PRICE_PATTERN.findall(text)
    prices = []
    seen = set()
    for value, currency in matches:
        key = f"{value}{currency}"
        if key not in seen:
            seen.add(key)
            prices.append({"value": value.strip(), "currency": currency})
    return prices


def extract_links(soup: BeautifulSoup, base_url: str) -> list:
    links = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        absolute = urljoin(base_url, href).split("#")[0]
        if absolute in seen:
            continue
        seen.add(absolute)
        text = a.get_text(strip=True)
        links.append({"text": text, "url": absolute})
    return links


def extract_tables(soup: BeautifulSoup) -> list:
    tables = []
    for table in soup.find_all("table"):
        rows = []
        for tr in table.find_all("tr"):
            cells = [td.get_text(strip=True) for td in tr.find_all(["td", "th"])]
            if cells:
                rows.append(cells)
        if rows:
            tables.append(rows)
    return tables


def extract_image_urls(soup: BeautifulSoup, base_url: str) -> list:
    urls = []
    seen = set()
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src") or img.get("data-original")
        if not src:
            continue
        absolute = urljoin(base_url, src.strip())
        if absolute in seen:
            continue
        seen.add(absolute)
        urls.append(absolute)
    return urls


def download_images(image_urls: list, dest_dir: Path) -> list:
    dest_dir.mkdir(parents=True, exist_ok=True)
    downloaded = []
    for idx, url in enumerate(image_urls, start=1):
        if url.startswith("data:"):
            continue
        parsed = urlparse(url)
        ext = os.path.splitext(parsed.path)[1] or ".jpg"
        ext = ext.split("?")[0][:5]
        filename = dest_dir / f"image_{idx:03d}{ext}"
        for attempt in range(3):
            try:
                r = requests.get(url, headers=HEADERS, timeout=20)
                if r.status_code == 429:
                    time.sleep(2 ** attempt)
                    continue
                r.raise_for_status()
                filename.write_bytes(r.content)
                downloaded.append(str(filename))
                break
            except Exception as e:
                if attempt == 2:
                    print(f"  ! Échec téléchargement {url} : {e}", file=sys.stderr)
                else:
                    time.sleep(2 ** attempt)
        time.sleep(0.2)
    return downloaded


# --- Scrape d'une page ---

def scrape_page(url: str, html: str, css_selectors=None, clean=True) -> dict:
    soup = BeautifulSoup(html, "html.parser")

    links = extract_links(soup, url)
    images = extract_image_urls(soup, url)
    title = soup.title.string.strip() if soup.title and soup.title.string else None

    if css_selectors:
        selected = []
        for selector in css_selectors:
            for el in soup.select(selector):
                selected.append({
                    "selector": selector,
                    "text": el.get_text(strip=True),
                    "html": str(el),
                })
        return {
            "source_url": url,
            "title": title,
            "selected_elements": selected,
            "links": links,
            "images": images,
        }

    if clean:
        content_soup = BeautifulSoup(html, "html.parser")
        clean_soup(content_soup)
    else:
        content_soup = soup

    return {
        "source_url": url,
        **extract_text_blocks(content_soup),
        "prices": extract_prices(content_soup),
        "links": links,
        "tables": extract_tables(content_soup),
        "images": images,
    }


# --- Crawl async (parallèle) ---

class PermanentPageError(RuntimeError):
    """The page answered but will never be usable (404, 410, empty page): not worth retrying."""


def is_retryable_status(status: int) -> bool:
    # 429 (rate limit) and 5xx are temporary; other 4xx are final
    return status == 429 or status >= 500


async def crawl_async(start_url, max_pages, workers=5, delay=1.0,
                      url_filter_fn=None,
                      initial_visited=None, initial_queue=None, initial_pages=None,
                      on_page=None, state_saver=None,
                      css_selectors=None, clean=True):
    try:
        from playwright.async_api import async_playwright
        from playwright.async_api import TimeoutError as PlaywrightTimeout
    except ImportError:
        print("Erreur : Playwright n'est pas installé.", file=sys.stderr)
        sys.exit(1)

    base_domain = urlparse(start_url).netloc.lower()
    visited = set(initial_visited) if initial_visited is not None else {start_url}
    queue = deque(initial_queue) if initial_queue is not None else deque([start_url])
    pages = list(initial_pages) if initial_pages is not None else []
    # Pages lost to a network error, a timeout or a 5xx: kept in the saved queue so --resume retries them
    # (otherwise a connection drop silently drained the whole queue)
    failed = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=HEADERS["User-Agent"])
        sem = asyncio.Semaphore(workers)

        async def fetch_one(url):
            async with sem:
                page = await context.new_page()
                try:
                    response = None
                    try:
                        response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    except PlaywrightTimeout:
                        # Only a timeout keeps the partially loaded content; network errors propagate
                        print(f"    (timeout {url}, récup contenu chargé)", file=sys.stderr)
                    if response is not None and response.status >= 400:
                        if is_retryable_status(response.status):
                            raise RuntimeError(f"HTTP {response.status}")
                        raise PermanentPageError(f"HTTP {response.status}")
                    html = await page.content()
                    body_text = await page.evaluate(
                        "() => document.body ? document.body.innerText.trim() : ''"
                    )
                    if not body_text:
                        raise PermanentPageError("page vide")
                    return html
                finally:
                    await page.close()

        while queue and len(pages) < max_pages:
            batch_size = min(workers, len(queue), max_pages - len(pages))
            batch_urls = [queue.popleft() for _ in range(batch_size)]

            tasks = [fetch_one(url) for url in batch_urls]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for url, result in zip(batch_urls, results):
                if isinstance(result, Exception):
                    print(f"    ! Erreur {url}: {result}", file=sys.stderr)
                    if not isinstance(result, PermanentPageError):
                        failed.append(url)
                    if state_saver:
                        state_saver(visited, list(queue) + failed, pages)
                    continue

                page_data = scrape_page(url, result, css_selectors=css_selectors, clean=clean)
                pages.append(page_data)
                print(f"  [{len(pages)}/{max_pages}] {url}", file=sys.stderr)

                for link in page_data["links"]:
                    target = link["url"]
                    if not target.startswith(("http://", "https://")):
                        continue
                    if target in visited:
                        continue
                    if url_filter_fn and not url_filter_fn(target):
                        visited.add(target)
                        continue
                    visited.add(target)
                    queue.append(target)

                if on_page:
                    on_page(len(pages), page_data)

                if state_saver:
                    state_saver(visited, list(queue) + failed, pages)

            if delay > 0 and queue:
                await asyncio.sleep(delay)

        await browser.close()

    if failed:
        print(f"  {len(failed)} page(s) en échec réseau gardées dans la file : relance avec --resume.",
              file=sys.stderr)
    return pages, len(queue) + len(failed)


# --- Formatage sortie ---

def to_markdown(data: dict) -> str:
    lines = []
    lines.append(f"# {data.get('title') or 'Page sans titre'}\n")
    lines.append(f"**URL source** : {data['source_url']}\n")

    if data.get("meta_description"):
        lines.append(f"> {data['meta_description']}\n")

    if data.get("selected_elements"):
        lines.append("## Éléments sélectionnés\n")
        current_sel = None
        for el in data["selected_elements"]:
            if el["selector"] != current_sel:
                current_sel = el["selector"]
                lines.append(f"### `{current_sel}`\n")
            lines.append(el["text"] + "\n")
    else:
        headings = data.get("headings", {})
        for level in ("h1", "h2", "h3"):
            for h in headings.get(level, []):
                prefix = "#" * (int(level[1]) + 1)
                lines.append(f"{prefix} {h}")
        if any(headings.values()):
            lines.append("")

        if data.get("paragraphs"):
            lines.append("## Contenu textuel\n")
            for p_text in data["paragraphs"]:
                lines.append(p_text + "\n")

        if data.get("prices"):
            lines.append("## Prix détectés\n")
            for price in data["prices"]:
                lines.append(f"- {price['value']} {price['currency']}")
            lines.append("")

        if data.get("tables"):
            lines.append("## Tableaux\n")
            for i, table in enumerate(data["tables"], start=1):
                lines.append(f"### Tableau {i}\n")
                if not table:
                    continue
                header_row = table[0]
                lines.append("| " + " | ".join(header_row) + " |")
                lines.append("| " + " | ".join(["---"] * len(header_row)) + " |")
                for row in table[1:]:
                    row = row + [""] * (len(header_row) - len(row))
                    lines.append("| " + " | ".join(row[: len(header_row)]) + " |")
                lines.append("")

    if data.get("links"):
        lines.append(f"## Liens ({len(data['links'])})\n")
        for link in data["links"][:100]:
            text = link["text"] or link["url"]
            lines.append(f"- [{text}]({link['url']})")
        if len(data["links"]) > 100:
            lines.append(f"- ... {len(data['links']) - 100} liens supplémentaires omis")
        lines.append("")

    if data.get("images"):
        lines.append(f"## Images ({len(data['images'])})\n")
        for img in data["images"]:
            lines.append(f"- {img}")

    if data.get("images_downloaded"):
        lines.append(f"\n## Images téléchargées ({len(data['images_downloaded'])})\n")
        for path in data["images_downloaded"]:
            lines.append(f"- {path}")

    return "\n".join(lines)


def to_markdown_multi(pages: list, start_url: str, remaining: int) -> str:
    lines = [
        f"# Crawl de {start_url}\n",
        f"**Pages scrapées** : {len(pages)}",
        f"**Pages restantes dans la file** : {remaining}",
        f"**Statut** : {'complet (file vide)' if remaining == 0 else 'limite atteinte, il reste des pages à scraper'}\n",
        "---\n",
    ]
    for i, page in enumerate(pages, start=1):
        lines.append(f"\n# Page {i} — {page.get('title') or page['source_url']}\n")
        lines.append(to_markdown(page))
        lines.append("\n---\n")
    return "\n".join(lines)


# --- Gestion d'état (resume) ---

def reconstruct_state_from_crawl_json(json_path: Path, data: dict) -> dict:
    print(f"  → reconstruction de l'état depuis {json_path.name}...", file=sys.stderr)
    start_url = data["start_url"]
    base_domain = urlparse(start_url).netloc.lower()
    pages_data = data["pages"]
    visited = {p["source_url"] for p in pages_data}

    queue = []
    queue_seen = set()
    for page in pages_data:
        for link in page.get("links", []):
            target = link["url"]
            if not target.startswith(("http://", "https://")):
                continue
            if target in visited or target in queue_seen:
                continue
            if not is_same_domain(target, base_domain):
                continue
            queue_seen.add(target)
            queue.append(target)
            visited.add(target)

    print(f"  → {len(pages_data)} pages déjà scrapées, {len(queue)} URLs à explorer.", file=sys.stderr)
    return {
        "start_url": start_url,
        "max_pages": len(pages_data) + len(queue),
        "output_format": "json",
        "images": False,
        "site_dir": None,
        "output_file": str(json_path),
        "visited": sorted(visited),
        "queue": queue,
        "pages": pages_data,
    }


def reconstruct_state_from_single_page(json_path: Path, data: dict) -> dict:
    start_url = data["source_url"]
    base_domain = urlparse(start_url).netloc.lower()
    pages_data = [data]
    visited = {start_url}
    queue = []
    queue_seen = set()
    for link in data.get("links", []):
        target = link["url"]
        if not target.startswith(("http://", "https://")):
            continue
        if target in visited or target in queue_seen:
            continue
        if not is_same_domain(target, base_domain):
            continue
        queue_seen.add(target)
        queue.append(target)
        visited.add(target)

    new_output = json_path.parent / (json_path.stem + "_crawl.json")
    print(
        f"  → page unique détectée. Crawl depuis cette page : {len(queue)} liens à explorer.",
        file=sys.stderr,
    )
    return {
        "start_url": start_url,
        "max_pages": DEFAULT_MAX_PAGES,
        "output_format": "json",
        "images": False,
        "site_dir": None,
        "output_file": str(new_output),
        "visited": sorted(visited),
        "queue": queue,
        "pages": pages_data,
    }


def load_resume_state(arg: str) -> dict:
    p = Path(arg).expanduser().resolve()

    if p.exists() and p.name.endswith(".state.json"):
        return json.loads(p.read_text(encoding="utf-8"))

    if p.is_dir():
        candidate = p / "state.json"
        if candidate.exists():
            return json.loads(candidate.read_text(encoding="utf-8"))
        raise FileNotFoundError(f"Pas de state.json dans {p}")

    if p.exists():
        sibling = p.parent / (p.stem + ".state.json")
        if sibling.exists():
            return json.loads(sibling.read_text(encoding="utf-8"))

        if p.suffix == ".json":
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                data = None
            if isinstance(data, dict):
                if "pages" in data and "start_url" in data:
                    return reconstruct_state_from_crawl_json(p, data)
                if "source_url" in data and "links" in data:
                    return reconstruct_state_from_single_page(p, data)

        raise FileNotFoundError(
            f"Pas de state.json près de {p} et fichier non reconnu. "
            f"Relance le scrape depuis le début."
        )

    raise FileNotFoundError(f"Chemin introuvable : {arg}")


def save_state(state_path: Path, base: dict, visited, queue, pages_data):
    state = {
        **base,
        "visited": sorted(visited),
        "queue": list(queue),
        "pages": pages_data,
    }
    state_path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic write: an interrupted save never leaves a truncated state.json
    temporary_path = state_path.with_name(state_path.name + ".tmp")
    temporary_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    # On Windows the replace fails while another program (antivirus, editor, OneDrive) holds the file:
    # retry a few times, then keep crawling (the next page saves again) instead of losing the whole run
    for attempt in range(5):
        try:
            os.replace(temporary_path, state_path)
            return
        except PermissionError as error:
            if attempt == 4:
                print(f"    ! Sauvegarde de l'état impossible pour l'instant ({error})", file=sys.stderr)
                return
            time.sleep(0.2)


# --- Main ---

def main():
    parser = argparse.ArgumentParser(
        description="Scraper flexible avec crawl parallèle, nettoyage HTML et filtrage d'URLs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("url", nargs="?", help="URL de la page de départ (omis si --resume)")
    parser.add_argument("--resume", type=str, default=None, help="Reprendre un crawl interrompu")
    parser.add_argument("--crawl", action="store_true", help="Crawler tout le site (même domaine)")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES,
                        help=f"Max de pages en mode crawl (défaut : {DEFAULT_MAX_PAGES})")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                        help=f"Pages scrapées en parallèle (défaut : {DEFAULT_WORKERS})")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY,
                        help=f"Délai en secondes entre chaque batch (défaut : {DEFAULT_DELAY})")
    parser.add_argument("--images", action="store_true", help="Télécharger aussi les images")
    parser.add_argument("--output", choices=["json", "markdown"], default="json",
                        help="Format de sortie (défaut : json)")
    parser.add_argument("--out", type=str, default=None, help="Nom du fichier de sortie")
    parser.add_argument("--select", nargs="+", default=None,
                        help="Sélecteurs CSS pour extraire des éléments précis")
    parser.add_argument("--raw", action="store_true",
                        help="Extraction brute sans nettoyage du HTML")
    parser.add_argument("--exclude", nargs="+", default=None,
                        help="Patterns regex d'URLs à exclure du crawl")
    parser.add_argument("--include", nargs="+", default=None,
                        help="Patterns regex d'URLs à inclure (seuls ceux-ci sont crawlés)")
    parser.add_argument("--ignore-robots", action="store_true",
                        help="Ignorer le robots.txt du site")
    args = parser.parse_args()
    # workers=0 made the crawl loop spin forever (empty batches)
    if args.workers < 1:
        parser.error("--workers doit être >= 1")
    if args.max_pages < 1:
        parser.error("--max-pages doit être >= 1")
    if args.delay < 0:
        parser.error("--delay doit être >= 0")

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    initial_visited = None
    initial_queue = None
    initial_pages = None
    site_dir = None
    output_file_path = None
    clean = not args.raw

    if args.resume:
        state = load_resume_state(args.resume)
        args.url = state["start_url"]
        args.output = state.get("output_format", args.output)
        args.images = state.get("images", args.images)
        args.crawl = True
        if args.max_pages == DEFAULT_MAX_PAGES:
            args.max_pages = len(state["pages"]) + len(state["queue"])
        if not args.select:
            args.select = state.get("css_selectors")
        if not args.exclude:
            args.exclude = state.get("exclude_patterns")
        if not args.include:
            args.include = state.get("include_patterns")
        clean = state.get("clean", clean)
        initial_visited = set(state["visited"])
        initial_queue = deque(state["queue"])
        initial_pages = state["pages"]
        if state.get("site_dir"):
            site_dir = Path(state["site_dir"])
        if state.get("output_file"):
            output_file_path = Path(state["output_file"])
        print(
            f"Reprise : {len(initial_pages)} déjà scrapées, {len(initial_queue)} en file "
            f"(limite {args.max_pages}).",
            file=sys.stderr,
        )
    else:
        if not args.url:
            parser.error("URL requise (sauf en mode --resume).")

    domain = urlparse(args.url).netloc.replace(":", "_") or "page"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    ext = "md" if args.output == "markdown" else "json"

    # --- robots.txt ---
    robots = None
    if args.crawl and not args.ignore_robots:
        print("Chargement du robots.txt...", file=sys.stderr)
        robots = load_robots_txt(args.url)

    # --- URL filter ---
    base_domain = urlparse(args.url).netloc.lower()
    url_filter_fn = lambda url: should_crawl_url(
        url, base_domain,
        exclude_patterns=args.exclude,
        include_patterns=args.include,
        robots=robots,
    )

    # --- Paths ---
    if args.resume:
        if site_dir:
            state_path = site_dir / "state.json"
        elif output_file_path:
            state_path = output_file_path.parent / (output_file_path.stem + ".state.json")
        else:
            state_path = None
    elif args.crawl:
        domain_dir = DATA_DIR / domain
        domain_dir.mkdir(parents=True, exist_ok=True)
        if args.images:
            site_dir = domain_dir / timestamp
            site_dir.mkdir(parents=True, exist_ok=True)
            state_path = site_dir / "state.json"
            output_file_path = None
        else:
            filename = args.out or f"{timestamp}.{ext}"
            output_file_path = domain_dir / filename
            state_path = domain_dir / f"{timestamp}.state.json"
    else:
        if args.images:
            site_dir = DATA_DIR / f"{domain}_{timestamp}"
            site_dir.mkdir(parents=True, exist_ok=True)
            state_path = None
            output_file_path = None
        else:
            filename = args.out or f"{domain}_{timestamp}.{ext}"
            output_file_path = DATA_DIR / filename
            state_path = None

    base_state = {
        "start_url": args.url,
        "max_pages": args.max_pages,
        "output_format": args.output,
        "images": args.images,
        "clean": clean,
        "css_selectors": args.select,
        "exclude_patterns": args.exclude,
        "include_patterns": args.include,
        "site_dir": str(site_dir) if site_dir else None,
        "output_file": str(output_file_path) if output_file_path else None,
    }

    def on_page_with_images(index, page_data):
        page_subdir = site_dir / f"page_{index:03d}"
        if page_subdir.exists() and page_data.get("images_downloaded"):
            return
        page_subdir.mkdir(exist_ok=True)
        images_dir = page_subdir / "images"
        print(f"    Téléchargement de {len(page_data['images'])} image(s)...", file=sys.stderr)
        downloaded = download_images(page_data["images"], images_dir)
        page_data["images_downloaded"] = [
            str(Path(p_path).relative_to(page_subdir)) for p_path in downloaded
        ]
        if args.output == "markdown":
            content = to_markdown(page_data)
        else:
            content = json.dumps(page_data, ensure_ascii=False, indent=2)
        (page_subdir / f"page.{ext}").write_text(content, encoding="utf-8")

    on_page = on_page_with_images if (args.images and args.crawl) else None
    state_saver = (
        (lambda v, q, p: save_state(state_path, base_state, v, q, p))
        if state_path else None
    )

    # --- Scraping ---
    if args.crawl:
        print(
            f"Crawl de {args.url} (max {args.max_pages} pages, "
            f"{args.workers} workers, délai {args.delay}s)...",
            file=sys.stderr,
        )
        pages_result, remaining = asyncio.run(crawl_async(
            args.url, args.max_pages,
            workers=args.workers, delay=args.delay,
            url_filter_fn=url_filter_fn,
            initial_visited=initial_visited,
            initial_queue=initial_queue,
            initial_pages=initial_pages,
            on_page=on_page,
            state_saver=state_saver,
            css_selectors=args.select,
            clean=clean,
        ))
    else:
        print(f"Scraping de {args.url} ...", file=sys.stderr)
        with get_fetcher() as fetch:
            try:
                html = fetch(args.url)
            except Exception as e:
                print(f"Erreur : {e}", file=sys.stderr)
                sys.exit(1)
            pages_result = [scrape_page(args.url, html, css_selectors=args.select, clean=clean)]
            remaining = 0

    # --- Images (mode page unique) ---
    if args.images and not args.crawl:
        page_subdir = site_dir / "page_001"
        page_subdir.mkdir(exist_ok=True)
        images_dir = page_subdir / "images"
        print(f"Téléchargement de {len(pages_result[0]['images'])} image(s)...", file=sys.stderr)
        downloaded = download_images(pages_result[0]["images"], images_dir)
        pages_result[0]["images_downloaded"] = [
            str(Path(p_path).relative_to(page_subdir)) for p_path in downloaded
        ]
        if args.output == "markdown":
            content = to_markdown(pages_result[0])
        else:
            content = json.dumps(pages_result[0], ensure_ascii=False, indent=2)
        (page_subdir / f"page.{ext}").write_text(content, encoding="utf-8")

    # --- Report (crawl + images) ---
    if args.images and args.crawl:
        report = {
            "start_url": args.url,
            "pages_scraped": len(pages_result),
            "pages_remaining_in_queue": remaining,
            "complete": remaining == 0,
        }
        (site_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    if args.images:
        print(f"\nRésultat écrit dans : {site_dir}", file=sys.stderr)
        if args.crawl:
            print(
                f"Pages scrapées : {len(pages_result)} | Restantes en file : {remaining} | "
                f"{'COMPLET' if remaining == 0 else 'LIMITE ATTEINTE - lance --resume pour continuer'}",
                file=sys.stderr,
            )
        return

    # --- Écriture fichier (sans images) ---
    if args.crawl:
        if args.output == "markdown":
            output = to_markdown_multi(pages_result, args.url, remaining)
        else:
            output = json.dumps(
                {
                    "start_url": args.url,
                    "pages_scraped": len(pages_result),
                    "pages_remaining_in_queue": remaining,
                    "complete": remaining == 0,
                    "pages": pages_result,
                },
                ensure_ascii=False,
                indent=2,
            )
    else:
        if args.output == "markdown":
            output = to_markdown(pages_result[0])
        else:
            output = json.dumps(pages_result[0], ensure_ascii=False, indent=2)

    output_file_path.write_text(output, encoding="utf-8")
    print(f"\nRésultat écrit dans : {output_file_path}", file=sys.stderr)
    if args.crawl:
        print(
            f"Pages scrapées : {len(pages_result)} | Restantes en file : {remaining} | "
            f"{'COMPLET' if remaining == 0 else 'LIMITE ATTEINTE - lance --resume pour continuer'}",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
