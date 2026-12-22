"""Check both guide indexes and local links in the generated site."""
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

docs = Path("docs").resolve()
sections = []
for name in ("guide", "ru/guide"):
    page = docs / name / "index.html"
    html = page.read_text(encoding="utf-8")
    ids = re.findall(r'<section id="([^"]+)"', html)
    assert ids and ids == re.findall(r'href="#(s\d+)"', html), name
    sections.append(ids)
    for link in re.findall(r'(?:href|src)="([^"]+)"', html):
        url = urlsplit(link)
        if url.scheme or url.netloc:
            continue
        path = unquote(url.path)
        target = (docs / path[1:] if path.startswith("/") else page.parent / path) if path else page
        if target.is_dir():
            target /= "index.html"
        assert target.is_file() and target.resolve().is_relative_to(docs), (name, link)
        if url.fragment:
            assert f'id="{url.fragment}"' in target.read_text(encoding="utf-8"), (name, link)
assert sections[0] == sections[1], "English and Russian guide sections differ"

for lang in ("", "-en"):
    for mode in ("", "-promo", "-guitar", "-vocals"):
        image = docs / "screenshots" / f"main-light{mode}{lang}.png"
        assert b"countin-footer\x00version-free" in image.read_bytes(), f"Regenerate {image.name} with docs/screenshots.py"
