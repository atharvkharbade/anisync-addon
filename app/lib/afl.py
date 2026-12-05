import re
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser

SHOW_LINK = re.compile(r"/shows/((?:[A-Za-z0-9-]|%[89A-Fa-f][0-9A-Fa-f])+)")
_EPISODE_ID = re.compile(r"eps-([1-9][0-9]*)")
_TYPES = {
    "anime_canon": "canon",
    "manga_canon": "canon",
    "mixed_canon/filler": "mixed",
    "filler": "filler",
}


@dataclass(frozen=True)
class Episode:
    number: int
    kind: str
    aired: date | None


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = ""
        self.in_title = False
        self.slugs = set()
        self.episodes = []
        self.invalid_episode = False
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self.in_title = True
        if tag == "a" and (match := SHOW_LINK.fullmatch(attrs.get("href") or "")):
            self.slugs.add(match[1])
        if tag == "tr" and (attrs.get("id") or "").startswith("eps-"):
            match = _EPISODE_ID.fullmatch(attrs["id"])
            kinds = [_TYPES[value] for value in (attrs.get("class") or "").split() if value in _TYPES]
            if not match or len(kinds) != 1 or self.row is not None:
                self.invalid_episode = True
            else:
                self.row = (int(match[1]), kinds[0], {})
        if tag == "td" and self.row:
            self.cell = (attrs.get("class") or "").lower()
            self.row[2][self.cell] = ""

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        if self.row and self.cell is not None:
            self.row[2][self.cell] += data

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag == "td":
            self.cell = None
        if tag == "tr" and self.row:
            number, kind, cells = self.row
            raw_date = cells.get("date", "").strip()
            try:
                aired = date.fromisoformat(raw_date) if raw_date else None
            except ValueError:
                aired = None
            if cells.get("number", "").strip() != str(number):
                self.invalid_episode = True
            self.episodes.append(Episode(number, kind, aired))
            self.row = self.cell = None


def _parse(html: str) -> _Page:
    page = _Page()
    page.feed(html)
    page.close()
    return page


def parse_show_list(html: str) -> list[str]:
    return sorted(_parse(html).slugs)


def parse_show(html: str) -> tuple[str, list[Episode]]:
    page = _parse(html)
    title = page.title.split(" Filler List |", 1)[0].strip()
    if not title or not page.episodes or page.invalid_episode or page.row is not None:
        raise ValueError("unrecognized AFL episode page")
    return title, page.episodes
