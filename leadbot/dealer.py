"""Dealer ZIP + platform fingerprint. Pure helpers are unit-tested."""
from __future__ import annotations

import json
import re
from typing import Any

from playwright.sync_api import Page
from .timing import timed, timed_fn  # noqa: F401

_STATES = ("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM "
           "NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY").split()
_ZIP_RX = re.compile(r"\b(?:%s)\b\.?,?\s+(\d{5})(?:-\d{4})?\b" % "|".join(_STATES))


def single_platform(fingerprints: list[str]) -> str:
    """One value: the fingerprint's name when exactly one matched, else "unknown" (zero or several is not a platform)."""
    real = [f for f in fingerprints if f != "unknown"]
    return real[0] if len(real) == 1 else "unknown"


def zip_from_jsonld(blobs: list[str]) -> str | None:
    """First 5-digit postalCode found on a PostalAddress (or any 'address' object) in JSON-LD."""
    def walk(o: Any) -> str | None:
        if isinstance(o, dict):
            if "postalCode" in o and (o.get("@type") == "PostalAddress" or "streetAddress" in o or "addressLocality" in o):
                m = re.match(r"\s*(\d{5})", str(o["postalCode"]))
                if m:
                    return m.group(1)
            for v in o.values():
                r = walk(v)
                if r:
                    return r
        elif isinstance(o, list):
            for v in o:
                r = walk(v)
                if r:
                    return r
        return None

    for b in blobs:
        try:
            r = walk(json.loads(b))
        except Exception:
            continue
        if r:
            return r
    return None


def zip_from_text(text: str) -> str | None:
    """'City, ST 12345' style match (state abbreviation required, so phone numbers don't match)."""
    m = _ZIP_RX.search(text or "")
    return m.group(1) if m else None


@timed_fn("dealer.zip")
def extract_zip(page: Page) -> tuple[str | None, str | None]:
    """(zip, source). Order: JSON-LD PostalAddress, footer text, address/contact elements, body text."""
    try:
        z = zip_from_jsonld(page.evaluate(
            "() => [...document.querySelectorAll('script[type=\"application/ld+json\"]')].map(s => s.textContent)"))
        if z:
            return z, "json-ld"
        for src, sel in (("footer", "footer, [class*=footer], [id*=footer]"),
                         ("address", "address, [itemprop=address], [class*=address], [class*=contact]")):
            text = page.evaluate("(s) => [...document.querySelectorAll(s)].map(e => e.innerText).join('\\n')", sel)
            z = zip_from_text(text)
            if z:
                return z, src
    except Exception:
        pass
    return None, None


# Reporting only (never used for behaviour): which website platform is this?
PLATFORMS: list[tuple[str, re.Pattern[str]]] = [
    ("DealerOn", re.compile(r"dealeron", re.I)),
    ("Dealer Inspire", re.compile(r"dealerinspire|dealer inspire", re.I)),
    ("Team Velocity", re.compile(r"teamvelocity", re.I)),
    ("Dealer.com", re.compile(r"cdn\.dealer\.com|ddc-|dealer\.com", re.I)),
    ("DealerFire", re.compile(r"dealerfire", re.I)),
    ("Dealer eProcess", re.compile(r"dealereprocess", re.I)),
    ("DealerSocket/Sincro", re.compile(r"sincro|dealersocket", re.I)),
    ("CDK", re.compile(r"cdkglobal|cdk digital", re.I)),
    ("Fusionzone", re.compile(r"fusionzone", re.I)),
    ("Jazel", re.compile(r"jazel", re.I)),
    ("Dealer Spike", re.compile(r"dealerspike", re.I)),
    ("AutoRevo", re.compile(r"autorevo", re.I)),
]


@timed_fn("dealer.platform")
def detect_platform(html: str) -> list[str]:
    return [n for n, rx in PLATFORMS if rx.search(html)] or ["unknown"]
