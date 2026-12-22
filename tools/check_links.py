#!/usr/bin/env python3
"""Ask every web link in the README, docs/ and demo/ whether it still opens. Maintainers only.

It asks for each page's header, and for the page itself where a site won't answer that. Every link that
doesn't open is printed with the files it is in:

    DEAD       the site says there is no such page
    NO ANSWER  three tries failed, so the site is down today or gone for good: try again later
    REFUSED    the site is there but turns programs away, as many publishers do: open it by hand

The first two make the exit code 1. A refusal doesn't, since it says nothing about the link.

The sample report repeats the same few sites for every variant, so one link of each kind is asked for.
It needs only Python, and never touches a data folder.

    python tools/check_links.py
"""

from __future__ import annotations

import html
import re
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urldefrag, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SUFFIXES = {".md", ".html", ".svg", ".txt", ".tsv"}
TRIES = 3
WAIT = 5  # seconds before the second try, and twice that before the third
TIMEOUT = 15
SITES_AT_ONCE = 12

OPENS, REFUSED, SILENT, DEAD = "opens", "refused", "no answer", "dead"
_GONE = {404, 410}
_TURNED_AWAY = {401, 403, 405, 406, 418, 429, 451, 999}  # there, but not for a program
_URL = re.compile(r"https?://(?:(?!\]\()[^\s\"'<>`\\])+")  # up to a "](", where a badge's own link starts
_NAMESPACE = re.compile(r"xmlns(?::\w+)?=\"[^\"]*\"")  # an SVG's xmlns is a name, not a page


def links_in(text: str) -> list[str]:
    """Every web address in a page's text, without the Markdown or the sentence around it, or its #heading."""
    found = []
    for match in _URL.findall(_NAMESPACE.sub("", text)):
        depth = 0
        for at, letter in enumerate(match):
            depth += {"(": 1, ")": -1}.get(letter, 0)
            if depth < 0:  # the bracket that closes a Markdown link, not one in the address
                match = match[:at]
                break
        found.append(urldefrag(html.unescape(match).rstrip(".,;:!?*|]"))[0])
    return found


def collect(root: Path) -> dict[str, list[str]]:
    """Each address, with the files it is in."""
    where = defaultdict(set)
    sample_kinds = {}
    pages = [root / "README.md"] + sorted(path for folder in ("docs", "demo") for path in (root / folder).rglob("*") if path.is_file())
    for path in pages:
        name = path.relative_to(root).as_posix()
        if path.suffix not in SUFFIXES or name.startswith("demo/sources/"):  # the sources are other people's files
            continue
        for url in sorted(set(links_in(path.read_text(encoding="utf-8")))):
            if name.startswith("docs/sample/"):
                kind = "/".join(url.split("?")[0].split("/")[:4])  # the site and the first part of the path
                url = sample_kinds.setdefault(kind, url)
            where[url].add(name)
    return {url: sorted(names) for url, names in sorted(where.items())}


def _status(url: str, method: str) -> int:
    request = urllib.request.Request(url, method=method, headers={"User-Agent": "Mozilla/5.0 (compatible; link-check/1.0)", "Accept": "*/*"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as answer:
            return answer.status
    except urllib.error.HTTPError as error:
        error.close()
        return error.code


def ask(url: str) -> tuple[str, str]:
    """What became of a link, and why. Only a site in trouble is asked again, and then for the page itself."""
    reason = ""
    for attempt in range(TRIES):
        if attempt:
            time.sleep(WAIT * attempt)
        try:
            status = _status(url, "GET" if attempt else "HEAD")
            if not attempt and 400 <= status < 500:  # some servers only answer a request for the page itself
                status = _status(url, "GET")
        except (OSError, ValueError) as error:  # no such site, no answer, or a certificate that isn't valid
            reason = str(getattr(error, "reason", "") or error) or type(error).__name__
            continue
        if status < 400:
            return OPENS, ""
        if status in _GONE:
            return DEAD, f"answers {status}"
        if status in _TURNED_AWAY:
            return REFUSED, f"answers {status}"
        reason = f"answers {status}"
    return SILENT, f"{reason}, {TRIES} times"


def check(urls: list[str]) -> dict[str, tuple[str, str]]:
    """Ask for every link: several sites at once, but one link at a time from each."""
    sites = defaultdict(list)
    for url in urls:
        sites[urlsplit(url).netloc].append(url)
    with ThreadPoolExecutor(SITES_AT_ONCE) as pool:
        answers = pool.map(lambda links: [(url, ask(url)) for url in links], sites.values())
        return {url: answer for group in answers for url, answer in group}


def main() -> int:
    where = collect(ROOT)
    answers = check(list(where))
    counts = {OPENS: 0, REFUSED: 0, SILENT: 0, DEAD: 0}
    for url, names in where.items():
        verdict, reason = answers[url]
        counts[verdict] += 1
        if verdict != OPENS:
            print(f"{verdict.upper():10} {url}\n           {reason}; in {', '.join(names)}")
    print(f"{len(where)} links: {counts[OPENS]} open, {counts[DEAD]} dead, {counts[SILENT]} with no answer, {counts[REFUSED]} refused to a program")
    return 1 if counts[DEAD] or counts[SILENT] else 0


if __name__ == "__main__":
    sys.exit(main())
