#!/usr/bin/env python3
"""Scrape les pages cataphilie protegees par mot de passe -> markdown + images.

Usage:
    export CATA_PASS='le_mot_de_passe'
    python3 scrape_cata.py        # lit les URLs depuis urls_cata.txt
"""
import os
import sys
import pathlib
import requests
from bs4 import BeautifulSoup
from markdownify import markdownify as to_md
from urllib.parse import urljoin, urlparse

PASSWORD = os.environ.get("CATA_PASS")
if not PASSWORD:
    sys.exit("Definis d'abord le mot de passe : export CATA_PASS='...'")

OUT = pathlib.Path("data/cataphilie")
(OUT / "images").mkdir(parents=True, exist_ok=True)

session = requests.Session()
session.headers["User-Agent"] = "Mozilla/5.0"

PASSWORD_PROMPT = "entrer le mot de passe"

# Image URL -> local file name, so two different images with the same name never overwrite each other
image_names = {}


def fetch(url):
    """GET la page ; si elle demande un mot de passe, renvoie un POST authentifie."""
    r = session.get(url, timeout=30)
    if PASSWORD_PROMPT in r.text.lower():
        r = session.post(
            url,
            data={"password": PASSWORD, "Identification": "go"},
            timeout=30,
        )
        # Still on the login form: wrong password, do not save the login page as content
        if PASSWORD_PROMPT in r.text.lower():
            raise PermissionError("mot de passe refuse (CATA_PASS incorrect ?)")
    return r


def unique_image_name(full_url):
    """Return a local file name for this image URL, unique across the whole run."""
    if full_url in image_names:
        return image_names[full_url]
    name = os.path.basename(urlparse(full_url).path) or "img"
    stem, suffix = os.path.splitext(name)
    used = set(image_names.values())
    counter = 1
    while name in used:
        name = f"{stem}_{counter}{suffix}"
        counter += 1
    image_names[full_url] = name
    return name


def grab_images(soup, base_url, folder):
    """Telecharge les images et reecrit les src vers le dossier local."""
    for img in soup.find_all("img"):
        src = img.get("src")
        if not src:
            continue
        full = urljoin(base_url, src)
        name = unique_image_name(full)
        try:
            response = session.get(full, timeout=30)
            response.raise_for_status()
            folder.joinpath(name).write_bytes(response.content)
            img["src"] = f"images/{name}"
        except Exception as exc:
            print(f"   image KO {full}: {exc}")


def main():
    urls = [
        line.strip()
        for line in open("urls_cata.txt", encoding="utf-8")
        if line.strip() and not line.startswith("#")
    ]
    if not urls:
        sys.exit("urls_cata.txt est vide.")
    for url in urls:
        print(f"-> {url}")
        try:
            r = fetch(url)
        except PermissionError as exc:
            sys.exit(f"   {exc}")
        except requests.RequestException as exc:
            # Network down or timeout on one page: report it and go on with the others
            print(f"   reseau KO, ignore : {exc}")
            continue
        if r.status_code != 200:
            print(f"   HTTP {r.status_code}, ignore")
            continue
        soup = BeautifulSoup(r.content, "html.parser")
        grab_images(soup, url, OUT / "images")
        slug = urlparse(url).path.strip("/").replace("/", "_") or "index"
        (OUT / f"{slug}.md").write_text(to_md(str(soup)), encoding="utf-8")
        print(f"   OK -> {OUT}/{slug}.md")


if __name__ == "__main__":
    main()
