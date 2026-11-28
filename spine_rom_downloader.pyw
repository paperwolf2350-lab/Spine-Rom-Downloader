"""Spine ROM Downloader: browse and download ROM collections across pluggable sources."""
import ctypes
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import tkinter as tk
import traceback
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from functools import lru_cache
from html.parser import HTMLParser
from http.client import HTTPException
from http.cookies import CookieError, SimpleCookie
from itertools import chain
from operator import itemgetter
from pathlib import Path, PurePosixPath
from queue import Empty, SimpleQueue
from time import monotonic
from tkinter import filedialog, messagebox, ttk
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

APP_NAME = "Spine ROM Downloader"
ALL_SOURCES = "__all__"
ALL_CATEGORIES = "__all__"
ALL_PLATFORMS = "All indexed platforms"

ROOT = "https://r-roms.gitlab.io/"
ARCHIVE = "https://archive.org"
ZIP_ITEM = "ni-roms"
ZIP_SCOPE = "roms/Nintendo - Game Boy.zip"
ZIP_CATEGORY = "Game Boy ZIP (Internet Archive)"

BLUE = "https://www.blueroms.ws"
BLUE_SUFFIX = " (BlueRoms)"
BLUE_PLATFORMS = {
    "Arcade", "Dreamcast", "Game Boy Advance", "Mega Drive - Genesis", "Neo Geo",
    "Nintendo 3DS", "Nintendo 64", "Nintendo DS", "Nintendo GameCube",
    "Nintendo Switch", "Nintendo Switch 2", "Nintendo Wii", "Nintendo Wii U",
    "PlayStation", "PlayStation 2", "PlayStation 3", "PlayStation 4", "PlayStation 5",
    "PlayStation Portable", "PlayStation Vita", "Saturn", "Super Nintendo",
    "Xbox", "Xbox 360",
}

EXTENSIONS = set(
    ".zip .7z .rar .iso .chd .rvz .wbfs .wua .cia .3ds .nds .gba .gbc .gb "
    ".nes .sfc .smc .n64 .z64 .v64 .bin .cue .gdi .cso .pbp .pce .a26 .a52 "
    ".a78 .pkg .vpk .cdi .ciso .nrg .cci .nsz .xcz .wud .wux .sms .gg .md .gen .smd .32x .j64 .jag .xiso .wad .nsp .xci".split()
)


def state_folder():
    """Where the app keeps its saved data. Carries over the folder from the old name."""
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    current, former = base / APP_NAME, base / "Megathread ROM Browser"
    if former.is_dir() and not current.exists():
        try:
            former.rename(current)
        except OSError:
            return former
    return current


STATE_PATH = state_folder()


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Rom:
    name: str
    collection: str
    url: str
    size: int
    sha1: str
    locked: bool
    source: str = "Internet Archive"
    archive_member: bool = False


def rom_from(entry):
    """Build a Rom from saved data, or return None if the data is unusable."""
    if not isinstance(entry, dict):
        return None
    try:
        rom = Rom(**{key: entry[key] for key in Rom.__dataclass_fields__ if key in entry})
    except TypeError:
        return None
    texts = (rom.name, rom.collection, rom.url, rom.sha1, rom.source)
    if not all(isinstance(text, str) for text in texts) or not rom.name or not rom.url:
        return None
    if not isinstance(rom.size, int) or isinstance(rom.size, bool):
        return None
    return rom


@dataclass
class DownloadJob:
    rom: Rom
    destination: str
    choose_filename: bool
    status: str = "Queued"
    detail: str = ""
    saved_path: str = ""


# ---------------------------------------------------------------------------
# ROM library console mapping
# ---------------------------------------------------------------------------

LIBRARY_PLATFORMS = {
    "Arcade": "arcade", "Dreamcast": "dreamcast", "Game Boy Advance": "gba",
    "Mega Drive - Genesis": "megadrive", "Neo Geo": "neogeo", "Nintendo 3DS": "n3ds", "Nintendo 64": "n64",
    "Nintendo DS": "nds", "Nintendo GameCube": "gc", "Nintendo Switch": "switch",
    "Nintendo Wii": "wii", "Nintendo Wii U": "wiiu", "PlayStation": "psx",
    "PlayStation 2": "ps2", "PlayStation 3": "ps3", "PlayStation 4": "ps4",
    "PlayStation 5": "ps5", "PlayStation Portable": "psp", "PlayStation Vita": "psvita",
    "Saturn": "saturn", "Super Nintendo": "snes", "Xbox": "xbox", "Xbox 360": "xbox360",
}
LIBRARY_EXTENSIONS = {
    ".gb": "gb", ".gbc": "gbc", ".gba": "gba", ".nes": "nes", ".sfc": "snes",
    ".smc": "snes", ".n64": "n64", ".z64": "n64", ".v64": "n64", ".nds": "nds",
    ".3ds": "n3ds", ".cia": "n3ds", ".wua": "wiiu", ".wbfs": "wii",
    ".a26": "atari2600", ".a52": "atari5200", ".a78": "atari7800",
    ".sms": "mastersystem", ".gg": "gamegear", ".32x": "sega32x",
}

# Other folder names people commonly use for the same console.
LIBRARY_FOLDER_NAMES = {
    "psx": ("psx", "ps1", "playstation"), "psvita": ("psvita", "vita"),
    "gc": ("gc", "gamecube", "ngc"), "n3ds": ("n3ds", "3ds"), "nds": ("nds", "ds"),
    "snes": ("snes", "sfc"), "nes": ("nes", "famicom"),
    "megadrive": ("megadrive", "genesis"), "mastersystem": ("mastersystem", "sms"),
    "gamegear": ("gamegear", "gg"), "sega32x": ("sega32x", "32x"),
    "segacd": ("segacd", "megacd"), "pcengine": ("pcengine", "tg16", "pce"),
    "arcade": ("arcade", "mame", "fbneo"),
}

# Console names as they appear in Internet Archive folder and collection names.
# Order matters: the more specific name comes first.
LIBRARY_KEYWORDS = [(re.compile(pattern), console) for pattern, console in (
    (r"playstation ?portable|\bpsp\b", "psp"),
    (r"playstation ?vita|\bps ?vita\b", "psvita"),
    (r"playstation ?2\b|\bps2\b", "ps2"), (r"playstation ?3\b|\bps3\b", "ps3"),
    (r"playstation ?4\b|\bps4\b", "ps4"), (r"playstation ?5\b|\bps5\b", "ps5"),
    (r"playstation|\bpsx\b|\bps1\b", "psx"),
    (r"xbox ?360|\bx360\b", "xbox360"), (r"\bxbox\b", "xbox"),
    (r"game ?boy ?advance|\bgba\b", "gba"), (r"game ?boy ?color|\bgbc\b", "gbc"),
    (r"game ?boy\b", "gb"),
    (r"game ?cube|\bngc\b", "gc"), (r"wii ?u\b", "wiiu"), (r"\bwii\b", "wii"),
    (r"nintendo ?64|\bn64\b", "n64"), (r"nintendo ?3ds|\b3ds\b", "n3ds"),
    (r"nintendo ?dsi?\b|\bnds\b", "nds"), (r"nintendo ?switch", "switch"),
    (r"super ?nintendo|super ?famicom|\bsnes\b", "snes"),
    (r"nintendo ?entertainment ?system|famicom|\bnes\b", "nes"),
    (r"dreamcast", "dreamcast"), (r"saturn", "saturn"),
    (r"mega ?cd|sega ?cd", "segacd"), (r"\b32x\b", "sega32x"),
    (r"mega ?drive|genesis", "megadrive"), (r"master ?system", "mastersystem"),
    (r"game ?gear", "gamegear"), (r"neo ?geo", "neogeo"),
    (r"pc ?engine|turbo ?grafx", "pcengine"),
    (r"atari ?2600", "atari2600"), (r"atari ?5200", "atari5200"), (r"atari ?7800", "atari7800"),
    (r"\bmame\b|\bfbneo\b|final ?burn|arcade", "arcade"),
)]


def archive_console(rom):
    """Work out the console from where a file sits on Internet Archive.

    The file's own name is left out, because game titles often contain
    console words ("Arcade Classics", "Genesis Collection").
    """
    match = re.match(r"/download/([^/]+)/(.*)", unquote(urlsplit(rom.url).path))
    if not match:
        return None
    path = match[2]
    marker = path.lower().find(".zip/") if rom.archive_member else -1
    folders = path[:marker + 4] if marker >= 0 else path.rpartition("/")[0]
    for text in (folders, match[1], rom.collection):
        text = re.sub(r"[^a-z0-9]+", " ", text.lower())
        for pattern, console in LIBRARY_KEYWORDS:
            if pattern.search(text):
                return console
    return None


def library_names(root):
    """Names (without the ending) of every file in the ROM library."""
    names = set()
    for _, _, files in os.walk(root):
        for name in files:
            names.add(os.path.splitext(name)[0].casefold())
        if len(names) > 1_000_000:
            break
    return names


# ---------------------------------------------------------------------------
# Pluggable Source Providers & Registry
# ---------------------------------------------------------------------------

class SourceProvider:
    """Base interface for a ROM catalog & download source.

    To add a new source later, subclass SourceProvider and append an instance
    to SOURCES below. The sidebar, category lists, refresh actions, download
    queue, and catalog details adapt automatically.
    """
    id = ""
    name = ""
    subtitle = ""
    category_heading = "CATEGORIES"
    accent = "#A7A9B3"
    supports_auth = False
    defers_filename = False
    default_access = "Public"
    open_label = "Open source page"
    download_service = ""

    def trusted_host(self, host, service):
        return False

    def matches_legacy_label(self, label):
        return False

    def category_display_name(self, label):
        return label

    def is_permanent_category(self, label):
        return False

    def item_page_url(self, rom):
        return None

    def detect_console(self, rom):
        return None

    def resolve_download(self, rom):
        return rom

    def refresh_all(self, previous, auth_cookie, post, store):
        raise NotImplementedError

    def refresh_category(self, label, previous, auth_cookie, post, store):
        raise NotImplementedError


class InternetArchiveSource(SourceProvider):
    id = "internet_archive"
    name = "Internet Archive"
    subtitle = "r/ROMs Megathread collections & Archive.org listings"
    category_heading = "ARCHIVE CATEGORIES"
    accent = "#E09F3E"
    supports_auth = True
    defers_filename = False
    default_access = "Public"
    open_label = "Open on Archive.org"
    download_service = "archive"

    def trusted_host(self, host, service):
        if service == "guide":
            return host == "r-roms.gitlab.io"
        if service == "archive":
            return host == "archive.org" or bool(re.fullmatch(
                r"(?:ia|dn)[0-9]+\.(?:[a-z0-9-]+\.)?archive\.org", host
            ))
        return False

    def category_display_name(self, label):
        if label == ZIP_CATEGORY:
            return "Game Boy ZIP"
        return label

    def is_permanent_category(self, label):
        return label == ZIP_CATEGORY

    def item_page_url(self, rom):
        if trusted(rom.url, "archive"):
            match = re.match(r"/download/([a-zA-Z0-9_.-]+)/", urlsplit(rom.url).path)
            if match:
                return f"{ARCHIVE}/details/{match[1]}"
        return None

    def detect_console(self, rom):
        return (LIBRARY_EXTENSIONS.get(PurePosixPath(rom.name).suffix.lower())
                or archive_console(rom))

    def _scan_megathread(self, only, previous, post, store):
        urls = categories()
        if not urls:
            raise ValueError("No platform categories found.")
        if only and only not in urls:
            raise ValueError("The Megathread no longer lists this category.")
        wanted = {only: urls[only]} if only else urls
        failures = 0
        for number, (label, url) in enumerate(wanted.items(), 1):
            def progress(done, total):
                post(f"Internet Archive {number}/{len(wanted)} · {label} · {done}/{total} items")

            try:
                fresh, errors, expected = scan_category(url, progress)
                if not expected:
                    raise ValueError("No supported Archive items found.")
                cached = previous.get(label, {}).get("items", {})
                items = {key: cached[key] for key in expected - fresh.keys() if key in cached}
                items.update(fresh)
                entry = {"items": items, "errors": errors, "read": len(fresh), "total": len(expected)}
            except (OSError, ValueError) as exc:
                entry = previous.get(label, {}).copy()
                entry.update(errors=[str(exc)], read=0, total=0)
            failures += store(label, entry, self.name)
        return set(urls), failures

    def _scan_zip(self, previous, auth_cookie, post, store):
        post("Internet Archive · Reading Game Boy ZIP…")
        try:
            archive, = listed_files(ZIP_ITEM, ZIP_SCOPE)
            members = archive_members(archive, auth_cookie)
            entry = {"items": {ZIP_ITEM: members}, "errors": [], "read": 1, "total": 1}
        except (OSError, ValueError) as exc:
            detail = str(exc)
            if isinstance(exc, HTTPError) and exc.code in (401, 403) and not auth_cookie:
                detail = (
                    f"Internet Archive returned HTTP {exc.code}. "
                    "Sign in to Internet Archive and refresh to try the ZIP listing."
                )
            entry = previous.get(ZIP_CATEGORY, {}).copy()
            entry.update(errors=[detail], read=0, total=1)
        return store(ZIP_CATEGORY, entry, self.name)

    def refresh_all(self, previous, auth_cookie, post, store):
        metadata.cache_clear()
        issues = []
        failures = 0
        listed = None
        try:
            listed, failures = self._scan_megathread(None, previous, post, store)
        except (OSError, ValueError) as exc:
            issues.append(f"Megathread refresh failed: {exc}")
        failures += self._scan_zip(previous, auth_cookie, post, store)
        return listed, failures, " · ".join(issues)

    def refresh_category(self, label, previous, auth_cookie, post, store):
        metadata.cache_clear()
        if label == ZIP_CATEGORY:
            return self._scan_zip(previous, auth_cookie, post, store)
        return self._scan_megathread(label, previous, post, store)[1]


class BlueRomsSource(SourceProvider):
    id = "blueroms"
    name = "BlueRoms"
    subtitle = "Direct platform catalogs from blueroms.ws"
    category_heading = "BLUEROMS PLATFORMS"
    accent = "#4C9AFF"
    supports_auth = False
    defers_filename = True
    default_access = "Check link"
    open_label = "Open on BlueRoms"
    download_service = "blue-file"

    def trusted_host(self, host, service):
        if service == "blue":
            return host == "www.blueroms.ws"
        if service == "blue-file":
            return host == "files.blueroms.ws"
        return False

    def matches_legacy_label(self, label):
        return label.endswith(BLUE_SUFFIX)

    def category_display_name(self, label):
        if label.endswith(BLUE_SUFFIX):
            return label[:-len(BLUE_SUFFIX)]
        return label

    def item_page_url(self, rom):
        if trusted(rom.url, "blue"):
            return rom.url
        return None

    def detect_console(self, rom):
        return LIBRARY_PLATFORMS.get(rom.collection)

    def resolve_download(self, rom):
        return resolve_blue(rom)

    def _scan_platforms(self, only, previous, post, store):
        platforms = blue_platforms()
        listed = {platform + BLUE_SUFFIX for platform in platforms}
        if only:
            if only not in listed:
                raise ValueError("BlueRoms no longer lists this platform.")
            platform = only[:-len(BLUE_SUFFIX)]
            platforms = {platform: platforms[platform]}
        failures = 0
        for number, (platform, url) in enumerate(platforms.items(), 1):
            label = platform + BLUE_SUFFIX

            def progress(pages, titles):
                post(f"BlueRoms {number}/{len(platforms)} · {platform} · {pages} pages · {titles} titles")

            try:
                items = blue_catalog(platform, url, progress)
                entry = {"items": items, "errors": [], "read": 1, "total": 1}
            except (OSError, ValueError) as exc:
                entry = previous.get(label, {}).copy()
                entry.update(errors=[str(exc)], read=0, total=1)
            failures += store(label, entry, self.name)
        return listed, failures

    def refresh_all(self, previous, auth_cookie, post, store):
        try:
            listed, failures = self._scan_platforms(None, previous, post, store)
            return listed, failures, ""
        except (OSError, ValueError) as exc:
            return None, 0, f"BlueRoms discovery failed: {exc}"

    def refresh_category(self, label, previous, auth_cookie, post, store):
        return self._scan_platforms(label, previous, post, store)[1]


INTERNET_ARCHIVE = InternetArchiveSource()
BLUEROMS = BlueRomsSource()
SOURCES = (INTERNET_ARCHIVE, BLUEROMS)
SOURCES_BY_ID = {provider.id: provider for provider in SOURCES}
SOURCES_BY_NAME = {provider.name: provider for provider in SOURCES}


def source_by_id(source_id):
    return SOURCES_BY_ID.get(source_id)


def source_by_name(name):
    return SOURCES_BY_NAME.get(name, INTERNET_ARCHIVE)


def category_source(label, entry=None):
    """Determine which registered SourceProvider owns a catalog category."""
    if isinstance(entry, dict):
        explicit = entry.get("source")
        if isinstance(explicit, str) and explicit in SOURCES_BY_NAME:
            return SOURCES_BY_NAME[explicit]
    for provider in SOURCES:
        if provider.matches_legacy_label(label):
            return provider
    return INTERNET_ARCHIVE


def library_destination(root, rom):
    provider = source_by_name(rom.source)
    console = provider.detect_console(rom)
    if console:
        try:
            base = root.resolve()
            found = [
                folder for folder in (root / name for name in LIBRARY_FOLDER_NAMES.get(console, (console,)))
                if folder.is_dir() and folder.resolve().is_relative_to(base)
            ]
        except OSError:
            found = []
        if len(found) == 1:
            return found[0]
    return root


# ---------------------------------------------------------------------------
# Networking, Parsing & Transfers
# ---------------------------------------------------------------------------

def trusted(url, service):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or parsed.netloc.lower() != host:
        return False
    return any(provider.trusted_host(host, service) for provider in SOURCES)


class Redirects(HTTPRedirectHandler):
    def __init__(self, service, archive_cookie=""):
        self.service = service
        self.archive_cookie = archive_cookie

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.service == "archive-login" or not trusted(newurl, self.service):
            raise ValueError(f"The server redirected to an unapproved host ({urlsplit(newurl).hostname or 'unknown'}).")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected and self.archive_cookie:
            redirected.add_unredirected_header("Cookie", self.archive_cookie)
        return redirected


def request(url, service, archive_cookie="", start=0):
    if not trusted(url, service):
        raise ValueError("URL is outside the approved hosts.")
    cookie = archive_cookie if service == "archive" else ""
    opener = build_opener(Redirects(service, cookie))
    req = Request(url, headers={"User-Agent": "Spine ROM Downloader/0.2"})
    if start:
        req.add_header("Range", f"bytes={start}-")
    if cookie:
        req.add_unredirected_header("Cookie", cookie)
    return opener.open(req, timeout=20)


def archive_sign_in(email, password):
    body = urlencode({"email": email, "password": password}).encode("ascii")
    req = Request(f"{ARCHIVE}/services/xauthn/?op=login", data=body)
    opener = build_opener(Redirects("archive-login"))
    status = 200
    try:
        try:
            response = opener.open(req, timeout=20)
        except HTTPError as exc:
            response = exc
            status = exc.code
        with response:
            result = json.loads(response.read(256 * 1024))
            headers = getattr(response, "headers", None)
            set_cookies = (headers.get_all("Set-Cookie") or []) if headers else []
    except (OSError, ValueError) as exc:
        raise ValueError(f"Internet Archive sign-in returned no usable response (HTTP {status}).") from exc

    if isinstance(result, dict):
        values = result.get("values")
        values = values if isinstance(values, dict) else {}
        if result.get("success") is True:
            names = ("logged-in-user", "logged-in-sig")
            cookies = values.get("cookies")
            cookies = cookies if isinstance(cookies, dict) else {}
            header_cookies = SimpleCookie()
            for header in set_cookies:
                try:
                    header_cookies.load(header)
                except CookieError:
                    continue

            session = {}
            for name in names:
                header_cookie = header_cookies.get(name)
                for value in (cookies.get(name), header_cookie.value if header_cookie else None):
                    if isinstance(value, str):
                        value = value.strip()
                        if re.fullmatch(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]+", value):
                            session[name] = value
                            break

            missing = [name for name in names if name not in session]
            if not missing:
                return "; ".join(f"{name}={session[name]}" for name in names)
            raise ValueError(
                "Internet Archive accepted the sign-in, but its response did not include "
                f"usable session cookies ({', '.join(missing)}). "
                "You can use Open on Archive.org to try the item in your signed-in browser."
            )

        reason = values.get("reason") or result.get("error")
        if reason == "account_not_found":
            raise ValueError("Internet Archive’s password endpoint could not find this account email.")
        if reason == "account_bad_password":
            raise ValueError("Internet Archive’s password endpoint rejected the password.")
        if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,64}", reason):
            raise ValueError(f"Internet Archive declined this sign-in (HTTP {status}, {reason}).")

    if status == 429:
        raise ValueError("Internet Archive is limiting sign-in attempts. Try again later.")
    raise ValueError(f"Internet Archive declined this sign-in (HTTP {status}).")


def read(url, service):
    limit = 64 * 1024 * 1024
    with request(url, service) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("The collection listing exceeds the size limit.")
    return data


class Links(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.links = []
        self.href = None
        self.parts = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.parts = []

    def handle_data(self, data):
        if self.href:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            self.links.append((self.href, " ".join(" ".join(self.parts).split())))
            self.href = None


def categories():
    result = {}
    for href, label in Links(read(ROOT, "guide").decode("utf-8")).links:
        url = urljoin(ROOT, href)
        parsed = urlsplit(url)
        if label and trusted(url, "guide") and re.fullmatch(r"/megathread/[^/]+/?", parsed.path):
            clean_url = ROOT.rstrip("/") + parsed.path.rstrip("/") + "/"
            if clean_url not in result.values():
                result[label] = clean_url
    return result


def collections(url):
    items = set()
    for href, _ in Links(read(url, "guide").decode("utf-8")).links:
        candidate = urljoin(url, href)
        if not trusted(candidate, "archive"):
            continue
        parsed = urlsplit(candidate)
        match = re.fullmatch(r"/(?:details|download)/([\w.-]+)(?:/(.*))?", parsed.path, re.ASCII)
        if match and match[1] not in {".", ".."}:
            items.add((match[1], unquote(match[2] or "").rstrip("/")))
    return sorted(items)


@lru_cache(maxsize=16)
def metadata(identifier):
    return json.loads(read(f"{ARCHIVE}/metadata/{quote(identifier)}", "archive"))


def listed_files(identifier, scope):
    item = metadata(identifier)
    if not item.get("metadata"):
        raise ValueError("Archive item unavailable.")
    title = item["metadata"].get("title") or identifier
    locked = item["metadata"].get("access-restricted-item") in (True, "true", "1")
    results = []
    for entry in item.get("files", []):
        name = entry.get("name", "")
        path = PurePosixPath(name)
        if scope and name != scope and not name.startswith(scope + "/"):
            continue
        if path.suffix.lower() not in EXTENSIONS or path.is_absolute() or ".." in path.parts:
            continue
        if entry.get("source") not in (None, "original"):
            continue
        size = entry.get("size", "")
        sha1 = entry.get("sha1", "")
        results.append(Rom(
            name, title, f"{ARCHIVE}/download/{quote(identifier)}/{quote(name)}",
            int(size) if str(size).isdigit() else 0,
            sha1.lower() if re.fullmatch(r"[0-9a-fA-F]{40}", sha1) else "",
            locked or entry.get("private") in (True, "true", "1"),
            source=INTERNET_ARCHIVE.name,
        ))
    return results


def archive_members(archive, cookie="", extensions=EXTENSIONS):
    prefix = urlsplit(archive.url).path.rstrip("/") + "/"
    url = ARCHIVE + prefix
    response = request(url, "archive", cookie) if cookie else request(url, "archive")
    with response:
        limit = 8 * 1024 * 1024
        page = response.read(limit + 1)
        if len(page) > limit:
            raise ValueError("The ZIP member listing exceeds the size limit.")
        base = response.url
    members = {}
    for href, label in Links(page.decode("utf-8", errors="replace")).links:
        target = urlsplit(urljoin(base, href))
        if target.netloc != "archive.org" or target.scheme != "https" or target.query:
            continue
        if not target.path.startswith(prefix):
            continue
        member = unquote(target.path[len(prefix):])
        path = PurePosixPath(member)
        if (path.is_absolute() or ".." in path.parts or "\\" in member
                or path.suffix.lower() not in extensions or label != member):
            continue
        direct = url + quote(member, safe="")
        members[direct] = asdict(Rom(
            path.name, archive.name, direct, 0, "", archive.locked,
            source=INTERNET_ARCHIVE.name, archive_member=True,
        ))
    if not members:
        raise ValueError("Internet Archive returned no supported individual file links.")
    return members


def blue_links(url):
    for href, label in Links(read(url, "blue").decode("utf-8")).links:
        candidate = urljoin(url, href)
        yield candidate, urlsplit(candidate).path, label


def blue_platforms():
    platforms = {}
    for url, path, label in blue_links(BLUE + "/"):
        if label in BLUE_PLATFORMS and trusted(url, "blue") and re.fullmatch(r"/[a-z0-9_-]+/?", path):
            platforms[label] = BLUE + path.rstrip("/")
    if not platforms:
        raise ValueError("BlueRoms returned no supported platform links.")
    return dict(sorted(platforms.items()))


def blue_catalog(platform, platform_url, progress):
    platform_path = urlsplit(platform_url).path.rstrip("/")
    next_page = platform_url
    visited = set()
    games = {}
    while next_page and next_page not in visited and len(visited) < 500:
        visited.add(next_page)
        following = None
        page_games = set()
        for url, path, label in blue_links(next_page):
            if not trusted(url, "blue"):
                continue
            if label and re.fullmatch(r"/game" + re.escape(platform_path) + r"/[^/]+/?", path):
                game = BLUE + path.rstrip("/")
                page_games.add(game)
                games.setdefault(game, asdict(Rom(
                    label, platform, game, 0, "", False, BLUEROMS.name,
                )))
            if label in {"»", "Next", "Next »"} and path.rstrip("/") == platform_path and urlsplit(url).query and url.split("#", 1)[0] != next_page:
                following = url.split("#", 1)[0]
        if not page_games:
            raise ValueError(f"BlueRoms returned a catalog page with no {platform} titles.")
        next_page = following
        progress(len(visited), len(games))
    if next_page:
        raise ValueError("BlueRoms pagination did not reach the end of the catalog.")
    return {platform_path[1:]: games}


def resolve_blue(rom):
    pages = {
        url for url, path, label in blue_links(rom.url)
        if trusted(url, "blue") and path.startswith("/download/") and label
    }
    if len(pages) != 1:
        raise ValueError("BlueRoms did not expose a single download page for this game.")
    files = {}
    for url, path, label in blue_links(pages.pop()):
        name = PurePosixPath(unquote(path)).name
        if trusted(url, "blue-file") and PurePosixPath(name).suffix.lower() in EXTENSIONS:
            files[url] = name
        elif trusted(url, "blue-file") and PurePosixPath(label).suffix.lower() in EXTENSIONS:
            files[url] = label
    if len(files) != 1:
        raise ValueError("BlueRoms did not expose a single supported direct file.")
    url, name = files.popitem()
    return replace(rom, name=name, url=url)


def scan_category(url, progress):
    groups = {}
    for identifier, scope in collections(url):
        groups.setdefault(identifier, []).append(scope)

    def scan_item(identifier, scopes):
        return [asdict(rom) for scope in scopes for rom in listed_files(identifier, scope)]

    results = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = {
            pool.submit(scan_item, identifier, scopes): identifier
            for identifier, scopes in groups.items()
        }
        failures = []
        for count, task in enumerate(as_completed(pending), 1):
            identifier = pending[task]
            try:
                results[identifier] = {rom["url"]: rom for rom in task.result()}
            except (OSError, ValueError) as exc:
                failures.append(f"{identifier} · {exc}")
            progress(count, len(groups))
    return results, failures, set(groups)


class DownloadCanceled(Exception):
    pass


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise DownloadCanceled("Canceled by user.")


class ConnectionDropped(Exception):
    """The network failed part-way. Disk problems are never reported as this."""


def free_space(folder):
    """Free bytes on the drive holding folder, or None if it cannot be told."""
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return None


def check_space(folder, size):
    free = free_space(folder)
    if size and free is not None and free < size:
        raise ValueError(
            f"Not enough free space: the file needs {size / 1073741824:,.2f} GB "
            f"and the drive has {free / 1073741824:,.2f} GB free."
        )


def download(rom, destination, progress, archive_cookie="", cancel=None, note=None):
    """Save rom to destination.

    If the connection drops part-way, reconnect and ask the host for the rest
    of the file instead of starting over. The finished file is still checked
    against the listed size and SHA-1 as a whole.
    """
    check_cancel(cancel)
    if destination.exists():
        raise FileExistsError(f"A file already exists at {destination}")
    provider = source_by_name(rom.source)
    service = provider.download_service or "archive"
    cookie = archive_cookie if provider.supports_auth else ""
    written = 0
    expected = rom.size
    digest = hashlib.sha1()
    stalls = 0
    check_space(destination.parent, expected)
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".part", delete=False) as output:
        partial = Path(output.name)
        try:
            while True:
                before = written
                try:
                    try:
                        source = request(rom.url, service, cookie, written)
                    except HTTPError:
                        raise
                    except (OSError, HTTPException) as exc:
                        raise ConnectionDropped(str(exc)) from exc
                    with source:
                        if source.headers.get_content_type() in {"text/html", "application/json", "application/xhtml+xml"}:
                            raise ValueError("The host returned a page instead of a file.")
                        resumed = (source.status == 206 and (source.headers.get("Content-Range") or "")
                                   .startswith(f"bytes {written}-"))
                        if written and not resumed:
                            if source.status == 206:
                                raise ValueError("The host resumed from the wrong place.")
                            # The host sent the whole file again: start over.
                            output.seek(0)
                            output.truncate()
                            written = before = 0
                            digest = hashlib.sha1()
                        if not written and not expected:
                            content_length = source.headers.get("Content-Length")
                            if content_length and content_length.isdecimal():
                                expected = int(content_length)
                                check_space(destination.parent, expected)
                        while True:
                            try:
                                chunk = source.read(256 * 1024)
                            except (OSError, HTTPException) as exc:
                                raise ConnectionDropped(str(exc)) from exc
                            if not chunk:
                                break
                            check_cancel(cancel)
                            written += len(chunk)
                            if expected and written > expected:
                                raise ValueError("The download exceeds the listed file size.")
                            digest.update(chunk)
                            output.write(chunk)
                            progress(written, expected)
                    if expected and written < expected:
                        raise ConnectionDropped("the host closed the connection early")
                    break
                except ConnectionDropped as exc:
                    # Keep trying while each attempt makes progress; give up
                    # after three attempts in a row that receive nothing.
                    stalls = 0 if written > before else stalls + 1
                    if not written or stalls >= 3:
                        raise OSError(f"The connection was lost ({exc}).") from exc
                    if note:
                        note(f"Connection lost at {written / 1048576:,.1f} MiB. Reconnecting…")
                    if cancel is not None:
                        cancel.wait(3 * (stalls + 1))
                    check_cancel(cancel)
            if not written or (expected and written != expected):
                raise ValueError("The download is incomplete.")
            if rom.sha1 and digest.hexdigest() != rom.sha1:
                raise ValueError("The file did not match the published SHA-1.")
            output.close()
            check_cancel(cancel)
            os.rename(partial, destination)
        finally:
            output.close()
            partial.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# State Persistence
# ---------------------------------------------------------------------------

STATE_NOTES = []
JOB_STATUSES = {
    "Queued", "Downloading", "Canceling", "Completed", "Failed", "Canceled", "Interrupted",
}


def log_problem(text):
    """Add a problem report to errors.log. Never raises."""
    try:
        STATE_PATH.mkdir(parents=True, exist_ok=True)
        with open(STATE_PATH / "errors.log", "a", encoding="utf-8") as output:
            stamp = datetime.now().astimezone().isoformat(timespec="seconds")
            output.write(f"[{stamp}]\n{text.rstrip()}\n\n")
    except OSError:
        pass


def whole_number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def clean_catalog(raw):
    if not isinstance(raw, dict):
        raise ValueError("The saved catalog has an unexpected layout.")
    catalog = {}
    for label, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        items = entry.get("items")
        items = items if isinstance(items, dict) else {}
        errors = entry.get("errors")
        checked = entry.get("checked")
        try:
            datetime.fromisoformat(checked)
        except (TypeError, ValueError):
            checked = ""
        cleaned = {
            "items": {
                identifier: {url: rom for url, rom in files.items() if isinstance(rom, dict)}
                for identifier, files in items.items() if isinstance(files, dict)
            },
            "errors": [str(error) for error in errors] if isinstance(errors, list) else [],
            "read": whole_number(entry.get("read")),
            "total": whole_number(entry.get("total")),
            "checked": checked,
        }
        source_name = entry.get("source")
        if isinstance(source_name, str) and source_name:
            cleaned["source"] = source_name
        catalog[label] = cleaned
    return catalog


def clean_settings(raw):
    if not isinstance(raw, dict):
        raise ValueError("The saved settings have an unexpected layout.")
    return {key: value for key, value in raw.items() if isinstance(value, str)}


def clean_jobs(raw):
    if not isinstance(raw, list):
        raise ValueError("The saved download history has an unexpected layout.")
    jobs = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        rom = rom_from(item.get("rom"))
        destination = item.get("destination")
        status = item.get("status")
        if rom is None or not isinstance(destination, str) or not destination or status not in JOB_STATUSES:
            continue
        detail, saved_path = item.get("detail"), item.get("saved_path")
        jobs.append(DownloadJob(
            rom, destination, item.get("choose_filename") is True, status,
            detail if isinstance(detail, str) else "",
            saved_path if isinstance(saved_path, str) else "",
        ))
    return jobs


def load_state(filename, default, clean):
    """Read a saved file. A damaged one is set aside and the default is used."""
    path = STATE_PATH / filename
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        STATE_NOTES.append(f"{filename} could not be read ({exc}).")
        log_problem(f"Could not read {path}: {exc}")
        return default
    try:
        return clean(json.loads(text))
    except Exception as exc:
        kept = path.with_name(filename + ".damaged")
        try:
            path.replace(kept)
            note = f"{filename} was damaged or from an incompatible version. A copy was kept as {kept.name}."
        except OSError:
            note = f"{filename} was damaged or from an incompatible version."
        STATE_NOTES.append(note)
        log_problem(f"Could not use {path}: {exc!r}")
        return default


def save_state(filename, value):
    STATE_PATH.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=STATE_PATH, delete=False
    ) as output:
        partial = Path(output.name)
        try:
            json.dump(value, output, ensure_ascii=False)
            output.close()
            partial.replace(STATE_PATH / filename)
        finally:
            output.close()
            partial.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Spine Midnight Theme & Native Windows Polish
# ---------------------------------------------------------------------------

# Palette aligned with Spine's Midnight theme (spine-app/ui/app.css)
BG = "#121318"
SIDEBAR_BG = "#161820"
SURFACE = "#1C1E25"
SURFACE_ALT = "#20232C"
SURFACE2 = "#262932"
CONTROL_HOVER = "#303441"
BORDER = "#2F323C"
BORDER_STRONG = "#404554"

TEXT = "#F2F0EB"
MUTED = "#A7A9B3"
SUBTLE = "#737784"

ACCENT = "#C8431F"
ACCENT_HOVER = "#DD512B"
ACCENT_PRESSED = "#AE3717"
ACCENT_DISABLED = "#5B2B1E"
ACCENT_SELECT_BG = "#3A201B"
ACCENT_SELECT_FG = "#FFF3EE"

SUCCESS = "#39B982"
WARNING = "#E09F3E"
INFO = "#4C9AFF"
PURPLE = "#A78BFA"
DANGER = "#E05A4E"

FONT_FAMILY = "Segoe UI"


def enable_windows_dpi_awareness():
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def apply_dark_titlebar(window, caption_hex=BG):
    """Apply Windows 10/11 immersive dark mode and Midnight caption color."""
    if os.name != "nt":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        if not hwnd:
            hwnd = window.winfo_id()
        dark = ctypes.c_int(1)
        for attr in (20, 19):
            res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(dark), ctypes.sizeof(dark)
            )
            if res == 0:
                break
        # DWMWA_CAPTION_COLOR = 35 (Win11) — COLORREF is 0x00BBGGRR
        hex_str = caption_hex.lstrip("#")
        if len(hex_str) == 6:
            r, g, b = int(hex_str[0:2], 16), int(hex_str[2:4], 16), int(hex_str[4:6], 16)
            colorref = ctypes.c_int((b << 16) | (g << 8) | r)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 35, ctypes.byref(colorref), ctypes.sizeof(colorref)
            )
    except Exception:
        pass


def build_app_icon(window):
    """Create a crisp in-memory Spine icon (terracotta tile with spine stripe)."""
    size = 32
    img = tk.PhotoImage(master=window, width=size, height=size)
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            # Rounded corners (radius ~6)
            dx = max(6 - x, x - (size - 7), 0)
            dy = max(6 - y, y - (size - 7), 0)
            if dx * dx + dy * dy > 36:
                row.append(BG)
            elif 8 <= x <= 11 and 7 <= y <= 24:
                row.append("#FFF3EE")
            elif 14 <= x <= 23 and (7 <= y <= 9 or 14 <= y <= 16 or 22 <= y <= 24):
                row.append("#F2D2C7")
            else:
                row.append(ACCENT)
        rows.append("{" + " ".join(row) + "}")
    img.put(" ".join(rows))
    return img


def apply_theme(window):
    window.configure(background=BG)
    style = ttk.Style(window)
    style.theme_use("clam")

    style.configure(".", font=(FONT_FAMILY, 10), background=BG, foreground=TEXT)
    style.configure("TFrame", background=BG)
    style.configure("Surface.TFrame", background=SURFACE)
    style.configure("Sidebar.TFrame", background=SIDEBAR_BG)
    style.configure("Card.TFrame", background=SURFACE)

    style.configure("TLabel", background=BG, foreground=TEXT, font=(FONT_FAMILY, 10))
    style.configure("Muted.TLabel", background=BG, foreground=MUTED, font=(FONT_FAMILY, 9))
    style.configure("Surface.TLabel", background=SURFACE, foreground=TEXT, font=(FONT_FAMILY, 10))
    style.configure("SurfaceMuted.TLabel", background=SURFACE, foreground=MUTED, font=(FONT_FAMILY, 9))
    style.configure("SurfaceTitle.TLabel", background=SURFACE, foreground=TEXT, font=(FONT_FAMILY, 14, "bold"))
    style.configure("Sidebar.TLabel", background=SIDEBAR_BG, foreground=TEXT, font=(FONT_FAMILY, 10))
    style.configure("SidebarMuted.TLabel", background=SIDEBAR_BG, foreground=MUTED, font=(FONT_FAMILY, 9))
    style.configure("Section.TLabel", background=SIDEBAR_BG, foreground=SUBTLE, font=(FONT_FAMILY, 8, "bold"))

    # Standard secondary button
    style.configure(
        "TButton",
        font=(FONT_FAMILY, 9, "bold"),
        padding=(13, 7),
        background=SURFACE2,
        foreground=TEXT,
        borderwidth=1,
        relief="flat",
        bordercolor=BORDER,
        lightcolor=SURFACE2,
        darkcolor=SURFACE2,
        focuscolor=ACCENT,
    )
    style.map(
        "TButton",
        background=[("disabled", SURFACE), ("pressed", BORDER), ("active", CONTROL_HOVER)],
        foreground=[("disabled", SUBTLE), ("active", TEXT)],
        bordercolor=[("disabled", BORDER), ("active", BORDER_STRONG)],
    )

    # Compact subtle button (for chips / inline actions)
    style.configure(
        "Subtle.TButton",
        font=(FONT_FAMILY, 9),
        padding=(10, 5),
        background=SURFACE,
        foreground=MUTED,
        borderwidth=1,
        relief="flat",
        bordercolor=BORDER,
        lightcolor=SURFACE,
        darkcolor=SURFACE,
        focuscolor=ACCENT,
    )
    style.map(
        "Subtle.TButton",
        background=[("disabled", BG), ("active", SURFACE2)],
        foreground=[("disabled", SUBTLE), ("active", TEXT)],
        bordercolor=[("active", BORDER_STRONG)],
    )

    # Active filter chip button
    style.configure(
        "ChipActive.TButton",
        font=(FONT_FAMILY, 9, "bold"),
        padding=(10, 5),
        background=ACCENT_SELECT_BG,
        foreground="#FFD4C7",
        borderwidth=1,
        relief="flat",
        bordercolor=ACCENT,
        lightcolor=ACCENT_SELECT_BG,
        darkcolor=ACCENT_SELECT_BG,
        focuscolor=ACCENT,
    )
    style.map(
        "ChipActive.TButton",
        background=[("active", "#4B2821")],
        foreground=[("active", TEXT)],
    )

    # Primary Spine terracotta button
    style.configure(
        "Primary.TButton",
        font=(FONT_FAMILY, 9, "bold"),
        padding=(16, 8),
        background=ACCENT,
        foreground="#FFFFFF",
        borderwidth=1,
        relief="flat",
        bordercolor=ACCENT,
        lightcolor=ACCENT,
        darkcolor=ACCENT,
        focuscolor="#FFFFFF",
    )
    style.map(
        "Primary.TButton",
        background=[("disabled", ACCENT_DISABLED), ("pressed", ACCENT_PRESSED), ("active", ACCENT_HOVER)],
        foreground=[("disabled", "#9E7E75"), ("active", "#FFFFFF")],
        bordercolor=[("disabled", ACCENT_DISABLED), ("active", ACCENT_HOVER)],
    )

    # Entry
    style.configure(
        "TEntry",
        padding=(10, 7),
        fieldbackground=SURFACE,
        foreground=TEXT,
        insertcolor=TEXT,
        bordercolor=BORDER,
        lightcolor=SURFACE,
        darkcolor=SURFACE,
    )
    style.map("TEntry", bordercolor=[("focus", ACCENT)])

    # Checkbutton
    style.configure(
        "TCheckbutton",
        background=SURFACE,
        foreground=MUTED,
        indicatorbackground=SURFACE2,
        indicatorforeground=TEXT,
        font=(FONT_FAMILY, 9),
    )
    style.map(
        "TCheckbutton",
        background=[("active", SURFACE)],
        foreground=[("active", TEXT)],
        indicatorbackground=[("selected", ACCENT)],
    )

    # Treeview (with Tk 8.6 tag-color fix so row tags & selection both render cleanly)
    style.configure(
        "Treeview",
        background=SURFACE,
        fieldbackground=SURFACE,
        foreground=TEXT,
        rowheight=32,
        borderwidth=0,
        relief="flat",
        font=(FONT_FAMILY, 10),
    )
    style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    style.map(
        "Treeview",
        background=[
            ("selected", ACCENT_SELECT_BG),
            *[elm for elm in style.map("Treeview", query_opt="background") if elm[:2] != ("!disabled", "!selected")],
        ],
        foreground=[
            ("selected", ACCENT_SELECT_FG),
            *[elm for elm in style.map("Treeview", query_opt="foreground") if elm[:2] != ("!disabled", "!selected")],
        ],
    )
    style.configure(
        "Treeview.Heading",
        font=(FONT_FAMILY, 9, "bold"),
        background=SURFACE2,
        foreground=MUTED,
        padding=(10, 8),
        relief="flat",
        borderwidth=0,
    )
    style.map(
        "Treeview.Heading",
        background=[("active", CONTROL_HOVER)],
        foreground=[("active", TEXT)],
    )

    # Slim dark scrollbars
    style.configure(
        "Vertical.TScrollbar",
        background=SURFACE2,
        troughcolor=SURFACE,
        arrowcolor=MUTED,
        bordercolor=SURFACE,
        lightcolor=SURFACE2,
        darkcolor=SURFACE2,
        relief="flat",
        width=11,
    )
    style.map("Vertical.TScrollbar", background=[("active", BORDER_STRONG)])

    style.configure(
        "Sidebar.Vertical.TScrollbar",
        background=SURFACE2,
        troughcolor=SIDEBAR_BG,
        arrowcolor=SUBTLE,
        bordercolor=SIDEBAR_BG,
        lightcolor=SURFACE2,
        darkcolor=SURFACE2,
        relief="flat",
        width=9,
    )
    style.map("Sidebar.Vertical.TScrollbar", background=[("active", BORDER_STRONG)])

    # Progress bars
    style.configure(
        "Spine.Horizontal.TProgressbar",
        troughcolor=SURFACE2,
        background=ACCENT,
        bordercolor=SURFACE2,
        lightcolor=ACCENT,
        darkcolor=ACCENT,
        thickness=4,
    )
    style.configure(
        "Header.Horizontal.TProgressbar",
        troughcolor=SURFACE,
        background=ACCENT,
        bordercolor=SURFACE,
        lightcolor=ACCENT,
        darkcolor=ACCENT,
        thickness=3,
    )

    style.configure("TSeparator", background=BORDER)


def format_size(num_bytes):
    if not num_bytes:
        return "—"
    if num_bytes >= 1073741824:
        return f"{num_bytes / 1073741824:,.2f} GB"
    if num_bytes >= 1048576:
        return f"{num_bytes / 1048576:,.1f} MB"
    return f"{max(1, num_bytes // 1024):,} KB"


def format_count(count):
    if count >= 100_000:
        return f"{count / 1000:.0f}k"
    if count >= 10_000:
        return f"{count / 1000:.1f}k"
    return f"{count:,}"


def center_over(dialog, parent, width, height):
    parent.update_idletasks()
    x = parent.winfo_rootx() + max(0, (parent.winfo_width() - width) // 2)
    y = parent.winfo_rooty() + max(0, (parent.winfo_height() - height) // 2)
    dialog.geometry(f"{width}x{height}+{x}+{y}")


# ---------------------------------------------------------------------------
# Custom Themed Dialogs
# ---------------------------------------------------------------------------

class SignInDialog(tk.Toplevel):
    """Dark-themed modal dialog for Internet Archive sign-in."""

    def __init__(self, parent):
        super().__init__(parent)
        self.result = None
        self.title("Connect Internet Archive")
        self.configure(background=SURFACE)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        body = tk.Frame(self, bg=SURFACE, padx=24, pady=20)
        body.pack(fill="both", expand=True)

        header = tk.Frame(body, bg=SURFACE)
        header.pack(fill="x")
        tk.Label(header, text="●", bg=SURFACE, fg=INTERNET_ARCHIVE.accent, font=(FONT_FAMILY, 11)).pack(side="left", padx=(0, 8))
        tk.Label(header, text="Connect Internet Archive", bg=SURFACE, fg=TEXT, font=(FONT_FAMILY, 13, "bold")).pack(side="left")

        tk.Label(
            body,
            text="Sign in to access restricted files on Internet Archive during this session.",
            bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 9), justify="left", wraplength=370,
        ).pack(anchor="w", pady=(6, 16))

        tk.Label(body, text="Email", bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 9, "bold")).pack(anchor="w")
        self.email_var = tk.StringVar()
        self.email_entry = ttk.Entry(body, textvariable=self.email_var, width=42)
        self.email_entry.pack(fill="x", pady=(4, 12))

        tk.Label(body, text="Password", bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 9, "bold")).pack(anchor="w")
        self.password_var = tk.StringVar()
        self.password_entry = ttk.Entry(body, textvariable=self.password_var, show="•", width=42)
        self.password_entry.pack(fill="x", pady=(4, 8))

        self.show_pw = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            body, text="Show password", variable=self.show_pw, command=self._toggle_pw,
        ).pack(anchor="w")

        tk.Label(
            body,
            text="Sent only to archive.org over HTTPS and kept in memory until you disconnect or close Spine.",
            bg=SURFACE, fg=SUBTLE, font=(FONT_FAMILY, 8), justify="left", wraplength=370,
        ).pack(anchor="w", pady=(10, 18))

        actions = tk.Frame(body, bg=SURFACE)
        actions.pack(fill="x")
        ttk.Button(actions, text="Sign in", style="Primary.TButton", command=self._submit).pack(side="right")
        ttk.Button(actions, text="Cancel", command=self.destroy).pack(side="right", padx=(0, 8))

        self.bind("<Return>", lambda _: self._submit())
        self.bind("<Escape>", lambda _: self.destroy())
        center_over(self, parent, 420, 320)
        apply_dark_titlebar(self, SURFACE)
        self.email_entry.focus_set()

    def _toggle_pw(self):
        self.password_entry.configure(show="" if self.show_pw.get() else "•")

    def _submit(self):
        email = self.email_var.get().strip()
        password = self.password_var.get()
        if not email:
            self.email_entry.focus_set()
            return
        if not password:
            self.password_entry.focus_set()
            return
        self.result = (email, password)
        self.destroy()


# ---------------------------------------------------------------------------
# Sidebar Nav Widgets
# ---------------------------------------------------------------------------

class NavItem(tk.Frame):
    """Clickable flat navigation row with optional accent stripe, dot, and count badge."""

    def __init__(self, parent, label, *, command, dot_color=None, count_text="",
                 accent_color=ACCENT, bg=SIDEBAR_BG, compact=False, warning=False):
        super().__init__(parent, bg=bg, cursor="hand2")
        self.command = command
        self.base_bg = bg
        self.accent_color = accent_color
        self.selected = False
        self.hovered = False

        self.indicator = tk.Frame(self, width=3, bg=bg)
        self.indicator.pack(side="left", fill="y")

        pady = 5 if compact else 7
        self.inner = tk.Frame(self, bg=bg, padx=10, pady=pady)
        self.inner.pack(side="left", fill="both", expand=True)

        self.dot = None
        if dot_color:
            self.dot = tk.Label(
                self.inner, text="●", bg=bg, fg=dot_color,
                font=(FONT_FAMILY, 8 if compact else 9),
            )
            self.dot.pack(side="left", padx=(0, 7))

        self.label_widget = tk.Label(
            self.inner, text=label, bg=bg, fg=MUTED if compact else TEXT,
            font=(FONT_FAMILY, 9 if compact else 10), anchor="w",
        )
        self.label_widget.pack(side="left", fill="x", expand=True)

        self.warn_widget = None
        if warning:
            self.warn_widget = tk.Label(
                self.inner, text="!", bg=bg, fg=WARNING,
                font=(FONT_FAMILY, 8, "bold"),
            )
            self.warn_widget.pack(side="right", padx=(4, 0))

        self.count_widget = tk.Label(
            self.inner, text=count_text, bg=bg, fg=SUBTLE,
            font=(FONT_FAMILY, 8),
        )
        self.count_widget.pack(side="right", padx=(6, 0))

        self._bind_tree(self)

    def _bind_tree(self, widget):
        widget.bind("<Button-1>", lambda _: self.command())
        widget.bind("<Enter>", lambda _: self._set_hover(True))
        widget.bind("<Leave>", lambda _: self._set_hover(False))
        for child in widget.winfo_children():
            self._bind_tree(child)

    def _set_hover(self, state):
        self.hovered = state
        self._apply_colors()

    def set_selected(self, selected):
        self.selected = selected
        self._apply_colors()

    def set_count(self, text):
        self.count_widget.configure(text=text)

    def _apply_colors(self):
        if self.selected:
            bg = SURFACE2
            fg = TEXT
            count_fg = MUTED
            ind = self.accent_color
        elif self.hovered:
            bg = SURFACE
            fg = TEXT
            count_fg = MUTED
            ind = SURFACE
        else:
            bg = self.base_bg
            fg = MUTED
            count_fg = SUBTLE
            ind = self.base_bg

        self.configure(bg=bg)
        self.indicator.configure(bg=ind)
        self.inner.configure(bg=bg)
        self.label_widget.configure(bg=bg, fg=fg)
        self.count_widget.configure(bg=bg, fg=count_fg)
        if self.dot is not None:
            self.dot.configure(bg=bg)
        if self.warn_widget is not None:
            self.warn_widget.configure(bg=bg)


# ---------------------------------------------------------------------------
# Main Application
# ---------------------------------------------------------------------------

COLUMNS = [
    ("file", "File or title", 370, "w"),
    ("collection", "Collection", 195, "w"),
    ("source", "Source", 130, "w"),
    ("size", "Size", 96, "e"),
    ("access", "Access", 116, "w"),
]
PAGE = 500


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        apply_theme(self)
        self.title(APP_NAME)
        self.geometry("1220x740")
        self.minsize(880, 540)
        try:
            self._app_icon = build_app_icon(self)
            self.iconphoto(True, self._app_icon)
        except Exception:
            pass
        apply_dark_titlebar(self, BG)

        # Core state
        self.events = SimpleQueue()
        self.catalog = load_state("catalog.json", {}, clean_catalog)
        self.settings = load_state("settings.json", {}, clean_settings)
        self.index = []
        self.category_rows = {}
        self.rebuild_timer = None
        self.search_timer = None
        self.coverage = ""
        self.rows = {}
        self.refreshing = False

        self.jobs = load_state("downloads.json", [], clean_jobs)
        for job in self.jobs:
            if job.status in {"Queued", "Downloading", "Canceling"}:
                job.status = "Interrupted"
                job.detail = "The app closed before this download finished."
        self.active_job = None
        self.cancel_transfer = None
        self.download_window = None
        self.catalog_window = None
        self.archive_cookie = ""

        # Navigation & filter state
        self.active_source = ALL_SOURCES
        self.active_category = ALL_CATEGORIES
        self.sort_column, self.sort_reverse = "file", False
        self.limit = PAGE
        self.owned_names = set()
        self.filter_available_only = False
        self.filter_hide_owned = False

        # StringVars
        self.search = tk.StringVar()
        self.status = tk.StringVar()
        self.sync_status = tk.StringVar()
        self.download_status = tk.StringVar()
        self.header_title = tk.StringVar()
        self.header_subtitle = tk.StringVar()
        self.account_status = tk.StringVar(value="Signed out")
        self.library_short = tk.StringVar()

        # Navigation widget registries
        self.source_nav_items = {}
        self.category_nav_items = {}

        self._build_layout()
        self._bind_shortcuts()

        self.enable_download()
        self.update_downloads_badge()
        self.update_library_label()
        self.event_timer = self.after(80, self.process_events)
        self.select_source(ALL_SOURCES, keep_category=False)
        self.scan_library()

        if STATE_NOTES:
            self.after(300, self.show_state_notes)
        if not self.catalog:
            self.reload()

    # -- Layout construction ------------------------------------------------

    def _build_layout(self):
        # Bottom action bar spans full width underneath the workspace
        self._build_bottom_bar()
        tk.Frame(self, height=1, bg=BORDER).pack(side="bottom", fill="x")

        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True)

        self._build_sidebar(body)
        tk.Frame(body, width=1, bg=BORDER).pack(side="left", fill="y")
        self._build_workspace(body)

    def _build_sidebar(self, parent):
        sidebar = tk.Frame(parent, width=256, bg=SIDEBAR_BG)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)

        # Brand header
        brand = tk.Frame(sidebar, bg=SIDEBAR_BG, padx=18, pady=18)
        brand.pack(fill="x")
        wordmark = tk.Frame(brand, bg=SIDEBAR_BG)
        wordmark.pack(anchor="w")
        tk.Label(wordmark, text="Spine", bg=SIDEBAR_BG, fg=ACCENT, font=(FONT_FAMILY, 18, "bold")).pack(side="left")
        tk.Label(wordmark, text=" ROM", bg=SIDEBAR_BG, fg=TEXT, font=(FONT_FAMILY, 18, "bold")).pack(side="left")
        tk.Label(
            brand, text="DOWNLOADER", bg=SIDEBAR_BG, fg=SUBTLE,
            font=(FONT_FAMILY, 8, "bold"),
        ).pack(anchor="w", pady=(1, 0))

        # Sources section
        tk.Label(
            sidebar, text="SOURCES", bg=SIDEBAR_BG, fg=SUBTLE,
            font=(FONT_FAMILY, 8, "bold"), padx=18,
        ).pack(anchor="w", pady=(4, 6))

        sources_box = tk.Frame(sidebar, bg=SIDEBAR_BG)
        sources_box.pack(fill="x")

        all_item = NavItem(
            sources_box, "All Sources",
            command=lambda: self.select_source(ALL_SOURCES),
            dot_color=ACCENT, accent_color=ACCENT,
        )
        all_item.pack(fill="x")
        self.source_nav_items[ALL_SOURCES] = all_item

        for provider in SOURCES:
            item = NavItem(
                sources_box, provider.name,
                command=lambda sid=provider.id: self.select_source(sid),
                dot_color=provider.accent, accent_color=provider.accent,
            )
            item.pack(fill="x")
            self.source_nav_items[provider.id] = item

        tk.Frame(sidebar, height=1, bg=BORDER).pack(fill="x", padx=14, pady=(12, 10))

        # Pinned footer utilities (packed BEFORE expandable category list so it never clips)
        footer = tk.Frame(sidebar, bg=SIDEBAR_BG, padx=14, pady=0)
        footer.pack(side="bottom", fill="x", pady=(10, 14))
        tk.Frame(sidebar, height=1, bg=BORDER).pack(side="bottom", fill="x", padx=14, pady=(8, 0))

        # ROM Library card button
        self.lib_card = tk.Frame(footer, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER, cursor="hand2")
        self.lib_card.pack(fill="x", pady=(0, 8))
        lib_inner = tk.Frame(self.lib_card, bg=SURFACE, padx=10, pady=8)
        lib_inner.pack(fill="x")
        lib_top = tk.Frame(lib_inner, bg=SURFACE)
        lib_top.pack(fill="x")
        self.lib_dot = tk.Label(lib_top, text="●", bg=SURFACE, fg=SUBTLE, font=(FONT_FAMILY, 8))
        self.lib_dot.pack(side="left", padx=(0, 6))
        tk.Label(lib_top, text="ROM LIBRARY", bg=SURFACE, fg=SUBTLE, font=(FONT_FAMILY, 8, "bold")).pack(side="left")
        self.lib_path_label = tk.Label(
            lib_inner, textvariable=self.library_short, bg=SURFACE, fg=TEXT,
            font=(FONT_FAMILY, 9), anchor="w",
        )
        self.lib_path_label.pack(fill="x", pady=(3, 0))
        self._bind_card_click(self.lib_card, self.choose_library)

        self.catalog_btn = ttk.Button(footer, text="Catalog details…", style="TButton", command=self.show_catalog)
        self.catalog_btn.pack(fill="x")

        # Categories section header
        self.cat_heading_label = tk.Label(
            sidebar, text="CATEGORIES", bg=SIDEBAR_BG, fg=SUBTLE,
            font=(FONT_FAMILY, 8, "bold"), padx=18,
        )
        self.cat_heading_label.pack(anchor="w", pady=(0, 6))

        # Scrollable categories list
        cat_container = tk.Frame(sidebar, bg=SIDEBAR_BG)
        cat_container.pack(fill="both", expand=True)

        self.cat_canvas = tk.Canvas(
            cat_container, bg=SIDEBAR_BG, highlightthickness=0, bd=0,
        )
        self.cat_scroll = ttk.Scrollbar(
            cat_container, orient="vertical", command=self.cat_canvas.yview,
            style="Sidebar.Vertical.TScrollbar",
        )
        self.cat_list = tk.Frame(self.cat_canvas, bg=SIDEBAR_BG)
        self.cat_window_id = self.cat_canvas.create_window((0, 0), window=self.cat_list, anchor="nw")
        self.cat_canvas.configure(yscrollcommand=self.cat_scroll.set)

        self.cat_scroll.pack(side="right", fill="y")
        self.cat_canvas.pack(side="left", fill="both", expand=True)

        self.cat_list.bind("<Configure>", self._on_cat_list_configure)
        self.cat_canvas.bind("<Configure>", self._on_cat_canvas_configure)
        self.cat_canvas.bind("<Enter>", lambda _: self._bind_sidebar_wheel(True))
        self.cat_canvas.bind("<Leave>", lambda _: self._bind_sidebar_wheel(False))

    def _bind_card_click(self, card, command):
        def enter(_):
            card.configure(highlightbackground=BORDER_STRONG)
        def leave(_):
            card.configure(highlightbackground=BORDER)
        def bind_all(widget):
            widget.bind("<Button-1>", lambda _: command())
            widget.bind("<Enter>", enter)
            widget.bind("<Leave>", leave)
            for child in widget.winfo_children():
                bind_all(child)
        bind_all(card)

    def _on_cat_list_configure(self, _event):
        self.cat_canvas.configure(scrollregion=self.cat_canvas.bbox("all"))

    def _on_cat_canvas_configure(self, event):
        self.cat_canvas.itemconfigure(self.cat_window_id, width=event.width)

    def _bind_sidebar_wheel(self, active):
        if active:
            self.bind_all("<MouseWheel>", self._on_sidebar_wheel)
        else:
            self.unbind_all("<MouseWheel>")

    def _on_sidebar_wheel(self, event):
        if self.cat_canvas.yview() != (0.0, 1.0):
            self.cat_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _build_workspace(self, parent):
        main = tk.Frame(parent, bg=BG)
        main.pack(side="left", fill="both", expand=True)

        # Contextual Source Header
        header_wrap = tk.Frame(main, bg=SURFACE)
        header_wrap.pack(fill="x")

        header = tk.Frame(header_wrap, bg=SURFACE, padx=24, pady=15)
        header.pack(fill="x")

        header_left = tk.Frame(header, bg=SURFACE)
        header_left.pack(side="left", fill="x", expand=True)

        title_row = tk.Frame(header_left, bg=SURFACE)
        title_row.pack(anchor="w")
        self.header_dot = tk.Label(title_row, text="●", bg=SURFACE, fg=ACCENT, font=(FONT_FAMILY, 11))
        self.header_dot.pack(side="left", padx=(0, 8))
        tk.Label(
            title_row, textvariable=self.header_title, bg=SURFACE, fg=TEXT,
            font=(FONT_FAMILY, 15, "bold"),
        ).pack(side="left")
        tk.Label(
            header_left, textvariable=self.header_subtitle, bg=SURFACE, fg=MUTED,
            font=(FONT_FAMILY, 9),
        ).pack(anchor="w", pady=(2, 0))

        header_right = tk.Frame(header, bg=SURFACE)
        header_right.pack(side="right", padx=(12, 0))

        # Source-specific Auth container (shown only when Internet Archive is relevant)
        self.auth_frame = tk.Frame(header_right, bg=SURFACE)
        self.auth_dot = tk.Label(self.auth_frame, text="●", bg=SURFACE, fg=SUBTLE, font=(FONT_FAMILY, 8))
        self.auth_dot.pack(side="left", padx=(0, 5))
        tk.Label(
            self.auth_frame, textvariable=self.account_status, bg=SURFACE, fg=MUTED,
            font=(FONT_FAMILY, 9),
        ).pack(side="left", padx=(0, 10))
        self.account_button = ttk.Button(
            self.auth_frame, text="Sign in…", style="TButton",
            command=self.toggle_archive_account,
        )
        self.account_button.pack(side="left", padx=(0, 10))

        self.refresh = ttk.Button(header_right, text="Refresh all", command=self.reload)
        self.refresh.pack(side="right")

        # Slim header progress bar (hidden unless refreshing)
        self.sync_bar = ttk.Progressbar(
            header_wrap, mode="indeterminate", style="Header.Horizontal.TProgressbar",
        )
        tk.Frame(header_wrap, height=1, bg=BORDER).pack(fill="x", side="bottom")

        # Content container
        content = tk.Frame(main, bg=BG, padx=24, pady=14)
        content.pack(fill="both", expand=True)

        # Search + filter strip
        toolbar = tk.Frame(content, bg=BG)
        toolbar.pack(fill="x", pady=(0, 10))

        self.search_box = tk.Frame(toolbar, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        self.search_box.pack(side="left", fill="x", expand=True)

        tk.Label(
            self.search_box, text="⌕", bg=SURFACE, fg=SUBTLE,
            font=(FONT_FAMILY, 13), padx=10,
        ).pack(side="left")

        entry_stack = tk.Frame(self.search_box, bg=SURFACE)
        entry_stack.pack(side="left", fill="x", expand=True)

        self.search_entry = tk.Entry(
            entry_stack, textvariable=self.search, bg=SURFACE, fg=TEXT,
            insertbackground=TEXT, selectbackground=ACCENT, selectforeground="#FFFFFF",
            relief="flat", bd=0, font=(FONT_FAMILY, 10),
        )
        self.search_entry.pack(fill="x", pady=8)
        self.search_placeholder = tk.Label(
            entry_stack, text="Search filename, region, or collection… (Ctrl+F)",
            bg=SURFACE, fg=SUBTLE, font=(FONT_FAMILY, 10), cursor="xterm",
        )
        self.search_placeholder.place(x=0, rely=0.5, anchor="w")
        self.search_placeholder.bind("<Button-1>", lambda _: self.search_entry.focus_set())

        self.clear_search_btn = tk.Label(
            self.search_box, text="✕", bg=SURFACE, fg=MUTED,
            font=(FONT_FAMILY, 9, "bold"), padx=10, cursor="hand2",
        )
        self.clear_search_btn.bind("<Button-1>", lambda _: self.clear_search())
        self.clear_search_btn.bind("<Enter>", lambda _: self.clear_search_btn.configure(fg=TEXT))
        self.clear_search_btn.bind("<Leave>", lambda _: self.clear_search_btn.configure(fg=MUTED))

        self.search_entry.bind("<FocusIn>", lambda _: self.search_box.configure(highlightbackground=ACCENT))
        self.search_entry.bind("<FocusOut>", lambda _: self.search_box.configure(highlightbackground=BORDER))
        self.search.trace_add("write", lambda *_: self._on_search_changed())

        # Quick filter toggle chips
        chips = tk.Frame(toolbar, bg=BG)
        chips.pack(side="left", padx=(10, 0))
        self.chip_available = ttk.Button(
            chips, text="Downloadable only", style="Subtle.TButton",
            command=self.toggle_available_filter,
        )
        self.chip_available.pack(side="left")
        self.chip_unowned = ttk.Button(
            chips, text="Hide in library", style="Subtle.TButton",
            command=self.toggle_unowned_filter,
        )
        self.chip_unowned.pack(side="left", padx=(6, 0))

        # Table card
        table_card = tk.Frame(content, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        table_card.pack(fill="both", expand=True)

        self.tree = ttk.Treeview(
            table_card,
            columns=tuple(col for col, *_ in COLUMNS),
            show="headings",
            selectmode="extended",
        )
        for col, label, width, anchor in COLUMNS:
            self.tree.heading(col, text=label, anchor=anchor, command=lambda col=col: self.sort_by(col))
            self.tree.column(col, width=width, minwidth=70, anchor=anchor, stretch=col in {"file", "collection"})
        self.show_sort()

        # Zebra background tags & semantic foreground tags
        self.tree.tag_configure("even", background=SURFACE)
        self.tree.tag_configure("odd", background=SURFACE_ALT)
        self.tree.tag_configure("access_owned", foreground=SUCCESS)
        self.tree.tag_configure("access_locked", foreground=WARNING)
        self.tree.tag_configure("access_blue", foreground="#B8D4FF")
        self.tree.tag_configure("access_zip", foreground="#D6C8FF")
        self.tree.tag_configure("access_public", foreground=TEXT)

        scroll = ttk.Scrollbar(table_card, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)

        self.tree.bind("<<TreeviewSelect>>", lambda _: self.enable_download())
        self.tree.bind("<Double-1>", self._on_row_double_click)
        self.tree.bind("<Button-3>", self._on_row_right_click)

        # Empty-state overlay inside table_card
        self.empty_frame = tk.Frame(table_card, bg=SURFACE)
        self.empty_title = tk.Label(
            self.empty_frame, text="", bg=SURFACE, fg=TEXT, font=(FONT_FAMILY, 12, "bold"),
        )
        self.empty_title.pack(pady=(0, 4))
        self.empty_desc = tk.Label(
            self.empty_frame, text="", bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 9),
            wraplength=420, justify="center",
        )
        self.empty_desc.pack(pady=(0, 12))
        self.empty_action = ttk.Button(self.empty_frame, text="", command=lambda: None)

        # Context menu for table rows
        self.row_menu = tk.Menu(
            self, tearoff=0, bg=SURFACE2, fg=TEXT,
            activebackground=ACCENT, activeforeground="#FFFFFF",
            bd=1, relief="solid", font=(FONT_FAMILY, 9),
        )

        # Table footer strip (match count + show more + sync status)
        meta_row = tk.Frame(content, bg=BG)
        meta_row.pack(fill="x", pady=(8, 0))
        tk.Label(
            meta_row, textvariable=self.status, bg=BG, fg=MUTED, font=(FONT_FAMILY, 9),
        ).pack(side="left")
        self.more_button = ttk.Button(
            meta_row, text=f"Show {PAGE} more", style="Subtle.TButton", command=self.show_more,
        )
        tk.Label(
            meta_row, textvariable=self.sync_status, bg=BG, fg=SUBTLE,
            font=(FONT_FAMILY, 9),
        ).pack(side="right")

    def _build_bottom_bar(self):
        bottom = tk.Frame(self, bg=SURFACE, padx=20, pady=11)
        bottom.pack(side="bottom", fill="x")

        # Left side: transfer progress + status
        left = tk.Frame(bottom, bg=SURFACE)
        left.pack(side="left", fill="x", expand=True, padx=(0, 16))

        self.transfer_track = tk.Frame(left, bg=SURFACE2, height=4)
        self.transfer_track.pack_propagate(False)
        self.transfer_fill = tk.Frame(self.transfer_track, bg=ACCENT, height=4)
        self._transfer_pulse_pos = 0.0
        self._transfer_pulse_job = None
        self.download_status_label = tk.Label(
            left, textvariable=self.download_status, bg=SURFACE, fg=MUTED,
            font=(FONT_FAMILY, 9), anchor="w",
        )
        self.download_status_label.pack(fill="x")

        # Right side: action buttons
        right = tk.Frame(bottom, bg=SURFACE)
        right.pack(side="right")

        self.downloads_button = ttk.Button(right, text="Downloads", command=self.show_downloads)
        self.downloads_button.pack(side="left", padx=(0, 8))

        self.open_source_button = ttk.Button(
            right, text="Open source page", command=self.open_source_page,
        )
        self.open_source_button.pack(side="left", padx=(0, 8))

        self.download_button = ttk.Button(
            right, text="Queue download…", style="Primary.TButton", command=self.save,
        )
        self.download_button.pack(side="left")

    def _bind_shortcuts(self):
        self.bind("<Control-f>", lambda _: self._focus_search())
        self.bind("<F5>", lambda _: self.reload() if not self.refreshing else None)
        self.bind("<Escape>", self._on_escape)

    def _focus_search(self):
        self.search_entry.focus_set()
        self.search_entry.select_range(0, "end")

    def _on_escape(self, _event):
        if self.focus_get() == self.search_entry and self.search.get():
            self.clear_search()
        elif self.tree.selection():
            self.tree.selection_remove(self.tree.selection())

    # -- Source & Category Navigation ---------------------------------------

    def _source_categories(self, source_id):
        """Return sorted catalog category labels belonging to source_id (or all)."""
        labels = []
        for label, entry in self.catalog.items():
            provider = category_source(label, entry)
            if source_id == ALL_SOURCES or provider.id == source_id:
                labels.append(label)
        return sorted(labels, key=lambda lbl: category_source(lbl, self.catalog[lbl]).category_display_name(lbl).casefold())

    def _category_item_count(self, label):
        return len(self.rows_for(label))

    def _source_item_count(self, source_id):
        if source_id == ALL_SOURCES:
            urls = set()
            for label in self.catalog:
                for row in self.rows_for(label):
                    urls.add(row[1])
            return len(urls)
        urls = set()
        for label in self._source_categories(source_id):
            for row in self.rows_for(label):
                urls.add(row[1])
        return len(urls)

    def refresh_sidebar_counts(self):
        for sid, nav in self.source_nav_items.items():
            count = self._source_item_count(sid)
            nav.set_count(format_count(count) if count else "")
            nav.set_selected(sid == self.active_source)

        gaps = sum(1 for entry in self.catalog.values() if entry.get("errors"))
        self.catalog_btn.configure(text=f"Catalog details · {gaps} gap{'s' if gaps != 1 else ''}" if gaps else "Catalog details…")

    def rebuild_category_sidebar(self, reset_scroll=False):
        top = self.cat_canvas.yview()[0]
        for widget in self.cat_list.winfo_children():
            widget.destroy()
        self.category_nav_items.clear()

        provider = source_by_id(self.active_source)
        if provider is None:
            self.cat_heading_label.configure(text="ALL CATEGORIES")
            all_label = "All indexed platforms"
            all_accent = ACCENT
        else:
            self.cat_heading_label.configure(text=provider.category_heading)
            all_label = f"All {provider.name}"
            all_accent = provider.accent

        total_count = self._source_item_count(self.active_source)
        all_nav = NavItem(
            self.cat_list, all_label,
            command=lambda: self.select_category(ALL_CATEGORIES),
            count_text=format_count(total_count) if total_count else "",
            accent_color=all_accent, compact=True,
        )
        all_nav.pack(fill="x", pady=(0, 4))
        self.category_nav_items[ALL_CATEGORIES] = all_nav

        if provider is None:
            # Grouped cleanly by source so sources never blur together
            for src in SOURCES:
                labels = self._source_categories(src.id)
                if not labels:
                    continue
                grp = tk.Frame(self.cat_list, bg=SIDEBAR_BG, padx=14, pady=4)
                grp.pack(fill="x", pady=(6, 1))
                tk.Label(grp, text="●", bg=SIDEBAR_BG, fg=src.accent, font=(FONT_FAMILY, 7)).pack(side="left", padx=(0, 5))
                tk.Label(grp, text=src.name.upper(), bg=SIDEBAR_BG, fg=SUBTLE, font=(FONT_FAMILY, 7, "bold")).pack(side="left")
                for label in labels:
                    self._add_category_nav_item(label, src)
        else:
            labels = self._source_categories(provider.id)
            if not labels:
                tk.Label(
                    self.cat_list,
                    text=f"No {provider.name} categories\nindexed yet.",
                    bg=SIDEBAR_BG, fg=SUBTLE, font=(FONT_FAMILY, 9),
                    justify="left", padx=16, pady=8,
                ).pack(anchor="w")
            for label in labels:
                self._add_category_nav_item(label, provider)

        self._highlight_active_category()
        self.cat_canvas.yview_moveto(0 if reset_scroll else top)

    def _add_category_nav_item(self, label, provider):
        count = self._category_item_count(label)
        has_error = bool(self.catalog.get(label, {}).get("errors"))
        display = provider.category_display_name(label)
        nav = NavItem(
            self.cat_list, display,
            command=lambda lbl=label: self.select_category(lbl),
            count_text=format_count(count) if count else "0",
            accent_color=provider.accent, compact=True, warning=has_error,
        )
        nav.pack(fill="x")
        self.category_nav_items[label] = nav

    def _highlight_active_category(self):
        for key, nav in self.category_nav_items.items():
            nav.set_selected(key == self.active_category)

    def select_source(self, source_id, keep_category=False):
        if source_id != ALL_SOURCES and source_id not in SOURCES_BY_ID:
            source_id = ALL_SOURCES
        self.active_source = source_id
        if not keep_category:
            self.active_category = ALL_CATEGORIES
        elif self.active_category != ALL_CATEGORIES:
            if self.active_category not in self.catalog:
                self.active_category = ALL_CATEGORIES
            elif source_id != ALL_SOURCES and category_source(self.active_category, self.catalog[self.active_category]).id != source_id:
                self.active_category = ALL_CATEGORIES

        self._update_table_columns()
        self.refresh_sidebar_counts()
        self.rebuild_category_sidebar(reset_scroll=True)
        self._update_contextual_header()
        self.rebuild_index()

    def select_category(self, label):
        if label != ALL_CATEGORIES and label not in self.catalog:
            label = ALL_CATEGORIES
        self.active_category = label
        self._highlight_active_category()
        self._update_contextual_header()
        self.rebuild_index()

    def _update_table_columns(self):
        if self.active_source == ALL_SOURCES:
            self.tree.configure(displaycolumns=("file", "collection", "source", "size", "access"))
            self.tree.column("file", width=370)
            self.tree.column("collection", width=195)
        else:
            self.tree.configure(displaycolumns=("file", "collection", "size", "access"))
            self.tree.column("file", width=470)
            self.tree.column("collection", width=225)
            if self.sort_column == "source":
                self.sort_column, self.sort_reverse = "file", False
                self.show_sort()

    def _update_contextual_header(self):
        provider = source_by_id(self.active_source)
        if self.active_category != ALL_CATEGORIES and self.active_category in self.catalog:
            entry = self.catalog[self.active_category]
            cat_src = category_source(self.active_category, entry)
            display = cat_src.category_display_name(self.active_category)
            self.header_dot.configure(fg=cat_src.accent)
            self.header_title.set(f"{cat_src.name}  /  {display}" if provider is None else display)
            checked = self._format_checked(entry.get("checked"))
            err_note = f" · {len(entry['errors'])} gap(s)" if entry.get("errors") else ""
            self.header_subtitle.set(f"{cat_src.name} · {entry['read']}/{entry['total']} listings read · {checked}{err_note}")
            self.refresh.configure(text="Refresh category")
            show_auth = cat_src.supports_auth
        elif provider is not None:
            self.header_dot.configure(fg=provider.accent)
            self.header_title.set(provider.name)
            cat_count = len(self._source_categories(provider.id))
            self.header_subtitle.set(f"{provider.subtitle} · {cat_count} categor{'ies' if cat_count != 1 else 'y'}")
            self.refresh.configure(text=f"Refresh {provider.name}")
            show_auth = provider.supports_auth
        else:
            self.header_dot.configure(fg=ACCENT)
            self.header_title.set("All Sources")
            source_names = " · ".join(src.name for src in SOURCES)
            self.header_subtitle.set(f"{source_names} · {len(self.catalog)} categories indexed")
            self.refresh.configure(text="Refresh all")
            show_auth = any(src.supports_auth for src in SOURCES)

        if show_auth:
            self._update_account_status_text()
            self.auth_frame.pack(side="left")
        else:
            self.auth_frame.pack_forget()

        # Hide "Downloadable only" filter on sources that don't have locked items
        if show_auth:
            self.chip_available.pack(side="left")
        else:
            self.chip_available.pack_forget()
            if self.filter_available_only:
                self.filter_available_only = False
                self.chip_available.configure(style="Subtle.TButton")

    @staticmethod
    def _format_checked(iso_stamp):
        try:
            return "checked " + datetime.fromisoformat(iso_stamp).strftime("%b %d %H:%M")
        except (TypeError, ValueError):
            return "not checked yet"

    # -- Search & Filter Controls -------------------------------------------

    def _on_search_changed(self):
        has_text = bool(self.search.get())
        if has_text:
            self.search_placeholder.place_forget()
            self.clear_search_btn.pack(side="right")
        else:
            self.search_placeholder.place(x=0, rely=0.5, anchor="w")
            self.clear_search_btn.pack_forget()
        self.schedule_search()

    def clear_search(self):
        self.search.set("")
        self.search_entry.focus_set()

    def clear_all_filters(self):
        self.search.set("")
        self.filter_available_only = False
        self.filter_hide_owned = False
        self.chip_available.configure(style="Subtle.TButton")
        self.chip_unowned.configure(style="Subtle.TButton")
        self.render()

    def toggle_available_filter(self):
        self.filter_available_only = not self.filter_available_only
        self.chip_available.configure(style="ChipActive.TButton" if self.filter_available_only else "Subtle.TButton")
        self.render()

    def toggle_unowned_filter(self):
        self.filter_hide_owned = not self.filter_hide_owned
        self.chip_unowned.configure(style="ChipActive.TButton" if self.filter_hide_owned else "Subtle.TButton")
        self.render()

    def schedule_search(self):
        """Search shortly after typing pauses, not on every key."""
        if self.search_timer is not None:
            self.after_cancel(self.search_timer)
        self.search_timer = self.after(180, self.render)

    # -- Lifecycle & Background Runner --------------------------------------

    def show_state_notes(self):
        notes = "\n\n".join(STATE_NOTES)
        STATE_NOTES.clear()
        messagebox.showwarning(
            "Saved data", f"Spine started fresh where it could not use its saved data.\n\n{notes}",
            parent=self,
        )

    def report_callback_exception(self, exc, value, trace):
        log_problem("".join(traceback.format_exception(exc, value, trace)))
        try:
            self.sync_status.set(f"Error logged to {STATE_PATH / 'errors.log'}")
        except Exception:
            pass

    def destroy(self):
        if self.cancel_transfer:
            self.cancel_transfer.set()
        self.after_cancel(self.event_timer)
        self._stop_transfer_pulse()
        if self.rebuild_timer is not None:
            self.after_cancel(self.rebuild_timer)
        if self.search_timer is not None:
            self.after_cancel(self.search_timer)
        super().destroy()

    def background(self, job, success, error, *, daemon=True):
        def run():
            try:
                result = job()
                self.events.put((success, result))
            except Exception as exc:
                if not isinstance(exc, (OSError, ValueError, DownloadCanceled)):
                    log_problem(traceback.format_exc())
                self.events.put((error, str(exc)))
        threading.Thread(target=run, daemon=daemon).start()

    def process_events(self):
        try:
            for _ in range(100):
                callback, value = self.events.get_nowait()
                callback(value)
        except Empty:
            pass
        finally:
            self.event_timer = self.after(80, self.process_events)

    # -- Catalog Refresh (Scoped to Category, Source, or All) ---------------

    def reload(self):
        """Refresh the active category, the active source, or all sources."""
        if self.refreshing:
            return
        only_category = None if self.active_category == ALL_CATEGORIES else self.active_category
        only_source = source_by_id(self.active_source)

        self.refreshing = True
        self.refresh.configure(state="disabled")
        self.sync_bar.pack(fill="x", side="bottom")
        self.sync_bar.start(14)

        if only_category:
            cat_src = category_source(only_category, self.catalog.get(only_category))
            self.sync_status.set(f"Refreshing {cat_src.category_display_name(only_category)}…")
        elif only_source:
            self.sync_status.set(f"Refreshing {only_source.name}…")
        else:
            self.sync_status.set("Refreshing all sources…")

        previous = self.catalog.copy()
        archive_cookie = self.archive_cookie

        def post(text):
            self.events.put((self.sync_status.set, text))

        def store(label, entry, source_name):
            entry["checked"] = datetime.now().astimezone().isoformat(timespec="minutes")
            entry["source"] = source_name
            previous[label] = entry
            self.events.put((self.update_catalog, (label, entry)))
            return bool(entry["errors"])

        def prune_source(provider, listed):
            if listed is None:
                return
            for label in list(previous):
                if category_source(label, previous[label]).id != provider.id:
                    continue
                if provider.is_permanent_category(label):
                    continue
                if label not in listed:
                    del previous[label]
                    self.events.put((self.update_catalog, (label, None)))

        def scan():
            if only_category:
                provider = category_source(only_category, previous.get(only_category))
                try:
                    failures = provider.refresh_category(only_category, previous, archive_cookie, post, store)
                except (OSError, ValueError) as exc:
                    return f"Could not refresh {provider.category_display_name(only_category)} · {exc}"
                save_state("catalog.json", previous)
                gaps = " · some listings had gaps" if failures else ""
                return f"{provider.category_display_name(only_category)} refreshed{gaps}"

            targets = (only_source,) if only_source else SOURCES
            total_failures = 0
            issues = []
            for provider in targets:
                listed, failures, issue = provider.refresh_all(previous, archive_cookie, post, store)
                total_failures += failures
                if issue:
                    issues.append(issue)
                prune_source(provider, listed)
                save_state("catalog.json", previous)

            scope_name = only_source.name if only_source else "All sources"
            checked_count = (
                sum(1 for lbl, ent in previous.items() if category_source(lbl, ent).id == only_source.id)
                if only_source else len(previous)
            )
            issue_suffix = f" · {' · '.join(issues)}" if issues else ""
            gap_suffix = f" · {total_failures} with gaps" if total_failures else ""
            return f"{scope_name} refreshed · {checked_count} categories{gap_suffix}{issue_suffix}"

        def finish(status):
            self.refreshing = False
            self.sync_bar.stop()
            self.sync_bar.pack_forget()
            self.refresh.configure(state="normal")
            self.sync_status.set(status)
            self.refresh_sidebar_counts()
            self.rebuild_category_sidebar()
            self._update_contextual_header()
            if self.rebuild_timer is not None or not self.index:
                self.rebuild_index(keep_view=True)

        self.background(scan, finish, lambda error: finish(f"Refresh failed · {error}"))

    def update_catalog(self, update):
        """Take in one refreshed category without rebuilding the whole list unnecessarily."""
        label, entry = update
        self.category_rows.pop(label, None)
        if entry is None:
            self.catalog.pop(label, None)
        else:
            self.catalog[label] = entry

        if self.active_category == label and entry is None:
            self.active_category = ALL_CATEGORIES

        if self.active_category == label:
            self.rebuild_category_sidebar()
            self.refresh_sidebar_counts()
            self._update_contextual_header()
            self.rebuild_index(keep_view=True)
        elif self.active_category == ALL_CATEGORIES and self.rebuild_timer is None:
            self.rebuild_timer = self.after(3000, self._deferred_refresh_view)

    def _deferred_refresh_view(self):
        self.rebuild_timer = None
        self.refresh_sidebar_counts()
        self.rebuild_category_sidebar()
        self._update_contextual_header()
        self.rebuild_index(keep_view=True)

    # -- Indexing & Rendering -----------------------------------------------

    def rows_for(self, label):
        """One category's files, sorted and ready to search. Kept until it changes."""
        rows = self.category_rows.get(label)
        if rows is None:
            unique = {}
            for files in self.catalog[label].get("items", {}).values():
                unique.update(files)
            rows = []
            for entry in unique.values():
                rom = rom_from(entry)
                if rom is not None:
                    rows.append((
                        rom.name.casefold(),
                        rom.url,
                        rom,
                        f"{rom.name} {rom.collection} {rom.source}".casefold(),
                    ))
            rows.sort(key=itemgetter(0, 1))
            self.category_rows[label] = rows
        return rows

    def rebuild_index(self, keep_view=False):
        if self.rebuild_timer is not None:
            self.after_cancel(self.rebuild_timer)
            self.rebuild_timer = None

        if self.active_category != ALL_CATEGORIES and self.active_category in self.catalog:
            self.index = self.rows_for(self.active_category)
            entry = self.catalog[self.active_category]
            self.coverage = f"{entry['read']}/{entry['total']} listings read"
        else:
            labels = self._source_categories(self.active_source)
            merged = sorted(
                chain.from_iterable(self.rows_for(label) for label in labels),
                key=itemgetter(0, 1),
            )
            self.index = []
            previous = None
            for row in merged:
                if row[1] != previous:
                    self.index.append(row)
                    previous = row[1]
            provider = source_by_id(self.active_source)
            scope = provider.name if provider else "all sources"
            self.coverage = f"{len(labels)} categories in {scope}"

        self.render(keep_view)

    def sort_by(self, column):
        """Click a heading to sort by it; click again to reverse."""
        if column == self.sort_column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column, self.sort_reverse = column, False
        self.show_sort()
        self.render()

    def show_sort(self):
        for col, label, _, _ in COLUMNS:
            arrow = (" ▼" if self.sort_reverse else " ▲") if col == self.sort_column else ""
            self.tree.heading(col, text=label + arrow)

    def show_more(self):
        self.limit += PAGE
        self.render(keep_view=True)

    def owned(self, rom):
        return bool(self.owned_names) and Path(self.filename(rom)).stem.casefold() in self.owned_names

    def access(self, rom):
        if self.owned(rom):
            return "In library"
        if rom.locked:
            if not self.archive_cookie:
                return "Sign in"
            return "ZIP member" if rom.archive_member else "Check access"
        if rom.archive_member:
            return "ZIP member"
        return source_by_name(rom.source).default_access

    def _access_tag(self, rom, access_label):
        if access_label == "In library":
            return "access_owned"
        if access_label == "Sign in":
            return "access_locked"
        if access_label == "ZIP member":
            return "access_zip"
        if source_by_name(rom.source).defers_filename:
            return "access_blue"
        return "access_public"

    def render(self, keep_view=False):
        """Fill the results list. keep_view keeps the selection, scroll position and length."""
        if self.search_timer is not None:
            self.after_cancel(self.search_timer)
            self.search_timer = None
        chosen = {rom.url for rom in self.selected_all()} if keep_view else set()
        top = self.tree.yview()[0] if keep_view else 0
        if not keep_view:
            self.limit = PAGE
        self.tree.delete(*self.tree.get_children())
        terms = self.search.get().casefold().split()
        self.rows.clear()

        matches = []
        for row in self.index:
            if terms and not all(term in row[3] for term in terms):
                continue
            rom = row[2]
            if self.filter_available_only and not self.downloadable(rom):
                continue
            if self.filter_hide_owned and self.owned(rom):
                continue
            matches.append(rom)

        if self.sort_column != "file":
            key = {
                "collection": lambda rom: rom.collection.casefold(),
                "source": lambda rom: rom.source.casefold(),
                "size": lambda rom: rom.size,
                "access": self.access,
            }[self.sort_column]
            matches.sort(key=key, reverse=self.sort_reverse)
        elif self.sort_reverse:
            matches.reverse()

        reselect = []
        for number, rom in enumerate(matches[:self.limit], 1):
            access_label = self.access(rom)
            zebra = "odd" if number % 2 else "even"
            acc_tag = self._access_tag(rom, access_label)
            row = self.tree.insert(
                "", "end",
                tags=(zebra, acc_tag),
                values=(rom.name, rom.collection, rom.source, format_size(rom.size) + "  ", access_label),
            )
            self.rows[row] = rom
            if rom.url in chosen:
                reselect.append(row)

        if keep_view:
            if reselect:
                self.tree.selection_set(reselect)
            self.tree.yview_moveto(top)

        count = len(matches)
        caption = f"{count:,} match{'es' if count != 1 else ''} · {self.coverage}"
        if count > self.limit:
            caption += f" · showing {self.limit:,}"
            self.more_button.pack(side="left", padx=(10, 0))
        else:
            self.more_button.pack_forget()
        self.status.set(caption)
        self._update_empty_state(count, bool(terms or self.filter_available_only or self.filter_hide_owned))
        self.enable_download()

    def _update_empty_state(self, match_count, has_filters):
        if match_count > 0:
            self.empty_frame.place_forget()
            return
        self.empty_action.pack_forget()
        provider = source_by_id(self.active_source)
        scope = provider.name if provider else "catalog"
        if not self.index:
            if self.refreshing:
                self.empty_title.configure(text=f"Indexing {scope}…")
                self.empty_desc.configure(text="Results will appear here automatically as listings are read.")
            else:
                self.empty_title.configure(text=f"No {scope} titles indexed yet")
                self.empty_desc.configure(text="Refresh this source to fetch its latest platform listings.")
                self.empty_action.configure(
                    text=f"Refresh {provider.name}" if provider else "Refresh all",
                    style="Primary.TButton",
                    command=self.reload,
                )
                self.empty_action.pack()
        elif has_filters:
            query = self.search.get().strip()
            title = f'No matches for "{query}"' if query else "No items match your active filters"
            self.empty_title.configure(text=title)
            self.empty_desc.configure(text="Try another search term, switch sources on the left, or reset your filters.")
            self.empty_action.configure(
                text="Clear search & filters", style="TButton", command=self.clear_all_filters,
            )
            self.empty_action.pack()
        else:
            self.empty_title.configure(text="No files listed in this category")
            self.empty_desc.configure(text="Check Catalog details to see if the source returned any gaps or requires sign-in.")
            self.empty_action.configure(
                text="Catalog details…", style="TButton", command=self.show_catalog,
            )
            self.empty_action.pack()

        self.empty_frame.place(relx=0.5, rely=0.52, anchor="center")

    # -- Row Selection & Context Menu ---------------------------------------

    def selected_all(self):
        return [self.rows[row] for row in self.tree.selection() if row in self.rows]

    def selected(self):
        chosen = self.selected_all()
        return chosen[0] if chosen else None

    def _on_row_double_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        rom = self.selected()
        if rom and self.downloadable(rom):
            self.save()

    def _on_row_right_click(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return
        if row not in self.tree.selection():
            self.tree.selection_set(row)
        chosen = self.selected_all()
        if not chosen:
            return
        self.row_menu.delete(0, "end")
        ready = sum(self.downloadable(rom) for rom in chosen)
        if ready:
            label = f"Queue {ready} downloads…" if ready > 1 else "Queue download…"
            self.row_menu.add_command(label=label, command=self.save)
        if len(chosen) == 1:
            rom = chosen[0]
            provider = source_by_name(rom.source)
            if provider.item_page_url(rom):
                self.row_menu.add_command(label=provider.open_label, command=self.open_source_page)
            self.row_menu.add_command(
                label="Copy title",
                command=lambda text=rom.name: self._copy_to_clipboard(text),
            )
        if self.row_menu.index("end") is not None:
            try:
                self.row_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.row_menu.grab_release()

    def _copy_to_clipboard(self, text):
        self.clipboard_clear()
        self.clipboard_append(text)
        self.sync_status.set(f"Copied: {text}")

    # -- Internet Archive Account -------------------------------------------

    def _update_account_status_text(self, state=None):
        if state is not None:
            self._auth_state_label = state
        label = getattr(self, "_auth_state_label", "Signed in" if self.archive_cookie else "Signed out")
        prefix = "Archive · " if self.active_source == ALL_SOURCES else ""
        self.account_status.set(f"{prefix}{label}")

    def toggle_archive_account(self):
        if self.archive_cookie:
            self.archive_cookie = ""
            self.account_button.configure(text="Sign in…")
            self._update_account_status_text("Signed out")
            self.auth_dot.configure(fg=SUBTLE)
            self.render(keep_view=True)
            return

        dialog = SignInDialog(self)
        self.wait_window(dialog)
        if not dialog.result:
            return
        email, password = dialog.result

        self._update_account_status_text("Signing in…")
        self.auth_dot.configure(fg=WARNING)
        self.account_button.configure(state="disabled")

        def ready(cookie):
            self.archive_cookie = cookie
            self.account_button.configure(text="Disconnect", state="normal")
            self._update_account_status_text("Signed in")
            self.auth_dot.configure(fg=SUCCESS)
            self.render(keep_view=True)

        def failed(error):
            self.account_button.configure(state="normal")
            self._update_account_status_text("Sign-in failed")
            self.auth_dot.configure(fg=DANGER)
            messagebox.showerror("Internet Archive sign-in", error, parent=self)

        self.background(lambda: archive_sign_in(email, password), ready, failed)

    # -- Source Page & Download Actions -------------------------------------

    def open_source_page(self):
        rom = self.selected()
        if not rom:
            return
        url = source_by_name(rom.source).item_page_url(rom)
        if url:
            webbrowser.open(url)

    def downloadable(self, rom):
        return not rom.locked or bool(self.archive_cookie)

    def enable_download(self):
        chosen = self.selected_all()
        rom = chosen[0] if len(chosen) == 1 else None
        if rom:
            provider = source_by_name(rom.source)
            has_page = bool(provider.item_page_url(rom))
            self.open_source_button.configure(
                text=provider.open_label,
                state="normal" if has_page else "disabled",
            )
        else:
            provider = source_by_id(self.active_source)
            self.open_source_button.configure(
                text=provider.open_label if provider else "Open source page",
                state="disabled",
            )
        ready = sum(self.downloadable(item) for item in chosen)
        self.download_button.configure(
            state="normal" if ready else "disabled",
            text=f"Queue {ready} downloads…" if ready > 1 else "Queue download…",
        )

    def save(self):
        roms = [rom for rom in self.selected_all() if self.downloadable(rom)]
        if len(roms) > 1:
            self.save_many(roms)
            return
        if not roms:
            return
        rom = roms[0]
        provider = source_by_name(rom.source)
        if provider.defers_filename:
            folder = filedialog.askdirectory(
                parent=self, title="Choose where to save the ROM",
                initialdir=self.download_folder(rom), mustexist=True,
            )
            if not folder:
                return
            self.start_download(rom, Path(folder), choose_filename=True)
        else:
            chosen = filedialog.asksaveasfilename(
                parent=self, title="Save ROM", initialfile=self.filename(rom),
                confirmoverwrite=False, initialdir=self.download_folder(rom),
            )
            if chosen:
                self.start_download(rom, Path(chosen))

    def queued(self, rom):
        return any(
            job.rom.url == rom.url and job.status in {"Queued", "Downloading", "Canceling"}
            for job in self.jobs
        )

    def save_many(self, roms):
        """Queue several files into one folder with a single confirmation."""
        folder = filedialog.askdirectory(
            parent=self, title=f"Choose where to save {len(roms)} files",
            initialdir=self.download_folder(), mustexist=True,
        )
        if not folder:
            return
        folder = Path(folder)
        root = self.settings.get("library_root")
        try:
            by_console = bool(root) and folder.resolve() == Path(root).resolve()
        except OSError:
            by_console = False
        plan, skipped, taken = [], {}, set()
        for rom in roms:
            provider = source_by_name(rom.source)
            target = library_destination(folder, rom) if by_console else folder
            choose_filename = provider.defers_filename
            destination = target if choose_filename else target / self.filename(rom)
            if self.queued(rom):
                reason = "already queued"
            elif not choose_filename and destination.exists():
                reason = "already saved there"
            elif not choose_filename and str(destination).casefold() in taken:
                reason = "same file name as another selected file"
            else:
                reason = ""
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            taken.add(str(destination).casefold())
            plan.append((rom, destination, choose_filename))
        notes = "".join(f"\n• {count} skipped: {reason}" for reason, count in skipped.items())
        if not plan:
            messagebox.showinfo("Nothing to queue", f"None of the selected files can be queued.{notes}", parent=self)
            return
        total = sum(rom.size for rom, _, _ in plan)
        free = free_space(folder)
        if total and free is not None and free < total:
            messagebox.showerror(
                "Not enough space",
                f"These files need {total / 1073741824:,.2f} GB, but that drive has "
                f"{free / 1073741824:,.2f} GB free.", parent=self,
            )
            return
        size = f" ({format_size(total)})" if total else ""
        where = f"{folder}, each in its console folder where one exists" if by_console else str(folder)
        unverified = sum(not rom.sha1 for rom, _, _ in plan)
        if unverified:
            notes += f"\n• {unverified} cannot be verified: the source publishes no checksum"
        if not messagebox.askokcancel(
            "Confirm downloads",
            f"Queue {len(plan)} files{size} into {where}?{notes}"
            "\n\nContinue if you have permission to download these files.",
            parent=self,
        ):
            self.download_status.set("Download canceled")
            return
        self.remember_folder(folder)
        for rom, destination, choose_filename in plan:
            self.jobs.append(DownloadJob(rom, str(destination), choose_filename))
        self.update_downloads()
        self.run_queue()

    # -- ROM Library --------------------------------------------------------

    def update_library_label(self):
        root = self.settings.get("library_root")
        if root:
            path = Path(root)
            short = path.name or str(path)
            if len(str(path)) <= 26:
                short = str(path)
            self.library_short.set(short)
            self.lib_dot.configure(fg=SUCCESS)
            self.chip_unowned.configure(state="normal")
        else:
            self.library_short.set("Choose folder…")
            self.lib_dot.configure(fg=SUBTLE)
            self.chip_unowned.configure(state="disabled")
            if self.filter_hide_owned:
                self.filter_hide_owned = False
                self.chip_unowned.configure(style="Subtle.TButton")

    def choose_library(self):
        root = self.settings.get("library_root")
        if root:
            choice = messagebox.askyesnocancel(
                "ROM library",
                f"Current library:\n{root}\n\nChoose Yes to change the library or No to disconnect it.",
                parent=self,
            )
            if choice is None:
                return
            if not choice:
                self.settings.pop("library_root", None)
                self.save_library()
                return
        initial = root if root and Path(root).is_dir() else self.download_folder()
        chosen = filedialog.askdirectory(
            parent=self, title="Choose the ROM library root", initialdir=initial, mustexist=True,
        )
        if chosen:
            self.settings["library_root"] = chosen
            self.save_library()

    def scan_library(self):
        """Read the library's file names in the background to mark files already saved."""
        root = self.settings.get("library_root")

        def done(names):
            if root == self.settings.get("library_root"):
                self.owned_names = names
                self.render(keep_view=True)

        if root and Path(root).is_dir():
            self.background(lambda: library_names(root), done, lambda error: None)
        else:
            done(set())

    def save_library(self):
        self.update_library_label()
        self.scan_library()
        try:
            save_state("settings.json", self.settings)
        except OSError as exc:
            self.sync_status.set(f"Could not save ROM library setting · {exc}")

    def download_folder(self, rom=None):
        root = self.settings.get("library_root")
        if root and Path(root).is_dir():
            return str(library_destination(Path(root), rom)) if rom else root
        folder = self.settings.get("download_folder")
        return folder if folder and Path(folder).is_dir() else str(Path.home())

    @staticmethod
    def filename(rom):
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", PurePosixPath(rom.name).name).rstrip(". ")
        stem = name.partition(".")[0].rstrip().upper()
        reserved = re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", stem)
        if reserved:
            name = "_" + name
        return name

    def start_download(self, rom, destination, choose_filename=False):
        folder = destination if choose_filename else destination.parent
        if self.queued(rom):
            messagebox.showinfo("Already queued", f"{rom.name} is already in the download queue.", parent=self)
            return
        if not choose_filename and destination.exists():
            messagebox.showerror(
                "File already exists",
                f"{destination} already exists. Spine does not replace files. "
                "Choose another name or folder.", parent=self,
            )
            return
        free = free_space(folder)
        if rom.size and free is not None and free < rom.size:
            messagebox.showerror(
                "Not enough space",
                f"{rom.name} needs {rom.size / 1073741824:,.2f} GB, but that drive has "
                f"{free / 1073741824:,.2f} GB free.", parent=self,
            )
            return
        unverified = "" if rom.sha1 else (
            "\n\nThis source publishes no checksum for this file, so Spine cannot confirm "
            "it is the file that was listed."
        )
        if not messagebox.askokcancel(
            "Confirm download",
            f"Download {rom.name} to {destination}?{unverified}"
            "\n\nContinue if you have permission to download this file.",
            parent=self,
        ):
            self.download_status.set("Download canceled")
            return
        self.remember_folder(folder)
        self.jobs.append(DownloadJob(rom, str(destination), choose_filename))
        self.update_downloads()
        self.run_queue()

    def remember_folder(self, folder):
        self.settings["download_folder"] = str(folder)
        try:
            save_state("settings.json", self.settings)
        except OSError as exc:
            self.sync_status.set(f"Could not remember the download folder · {exc}")

    # -- Catalog Details Window ---------------------------------------------

    def show_catalog(self):
        if self.catalog_window is not None and self.catalog_window.winfo_exists():
            self.catalog_window.lift()
            return
        window = self.catalog_window = tk.Toplevel(self)
        window.configure(background=BG)
        window.title("Catalog details")
        window.minsize(640, 380)
        center_over(window, self, 820, 500)
        apply_dark_titlebar(window, BG)

        header = tk.Frame(window, bg=SURFACE, padx=20, pady=14)
        header.pack(fill="x")
        tk.Label(header, text="Catalog details", bg=SURFACE, fg=TEXT, font=(FONT_FAMILY, 13, "bold")).pack(anchor="w")
        tk.Label(
            header,
            text="Index health and refresh timestamps grouped by source.",
            bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 9),
        ).pack(anchor="w", pady=(2, 0))
        tk.Frame(window, height=1, bg=BORDER).pack(fill="x")

        body = tk.Frame(window, bg=BG, padx=16, pady=14)
        body.pack(fill="both", expand=True)

        card = tk.Frame(body, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        card.pack(fill="both", expand=True)

        details = tk.Text(
            card, wrap="word", padx=18, pady=14, relief="flat", bd=0,
            background=SURFACE, foreground=TEXT, font=(FONT_FAMILY, 10),
            selectbackground=ACCENT, selectforeground="#FFFFFF",
        )
        scroll = ttk.Scrollbar(card, orient="vertical", command=details.yview)
        details.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        details.pack(side="left", fill="both", expand=True)

        details.tag_configure("source_title", font=(FONT_FAMILY, 11, "bold"), spacing1=8, spacing3=4)
        details.tag_configure("cat_name", font=(FONT_FAMILY, 10, "bold"), foreground=TEXT)
        details.tag_configure("meta", font=(FONT_FAMILY, 9), foreground=MUTED)
        details.tag_configure("error", font=(FONT_FAMILY, 9), foreground=DANGER)
        details.tag_configure("note", font=(FONT_FAMILY, 9), foreground=WARNING)

        if not self.catalog:
            details.insert("end", "No categories have been checked yet.", "meta")
        else:
            for provider in SOURCES:
                labels = self._source_categories(provider.id)
                tag = f"src_{provider.id}"
                details.tag_configure(tag, font=(FONT_FAMILY, 11, "bold"), foreground=provider.accent, spacing1=10, spacing3=4)
                total = self._source_item_count(provider.id)
                details.insert("end", f"●  {provider.name}  ", tag)
                details.insert("end", f"({len(labels)} categories · {total:,} indexed titles)\n", "meta")
                if not labels:
                    details.insert("end", "   Not indexed yet.\n\n", "meta")
                    continue
                for label in labels:
                    entry = self.catalog[label]
                    display = provider.category_display_name(label)
                    try:
                        checked = datetime.fromisoformat(entry["checked"]).strftime("%Y-%m-%d %H:%M")
                    except ValueError:
                        checked = "not checked yet"
                    count = self._category_item_count(label)
                    details.insert("end", f"   {display}", "cat_name")
                    details.insert(
                        "end",
                        f"  ·  {count:,} titles  ·  {entry['read']}/{entry['total']} listings read  ·  {checked}\n",
                        "meta",
                    )
                    for error in entry["errors"]:
                        details.insert("end", f"      ✕ {error}\n", "error")
                    if entry["errors"] and entry.get("items"):
                        details.insert("end", "      Search continues to include available cached listings.\n", "note")
                details.insert("end", "\n")
        details.configure(state="disabled")

    # -- Download Queue & History Window ------------------------------------

    def update_downloads_badge(self):
        active_or_queued = sum(1 for job in self.jobs if job.status in {"Queued", "Downloading", "Canceling"})
        self.downloads_button.configure(
            text=f"Downloads ({active_or_queued})" if active_or_queued else "Downloads",
        )

    def _stop_transfer_pulse(self):
        if self._transfer_pulse_job is not None:
            self.after_cancel(self._transfer_pulse_job)
            self._transfer_pulse_job = None

    def _tick_transfer_pulse(self):
        self._transfer_pulse_pos = (self._transfer_pulse_pos + 0.04) % 1.25
        start = max(0.0, self._transfer_pulse_pos - 0.25)
        width = min(0.25, 1.0 - start) if start < 1.0 else 0.0
        self.transfer_fill.place(relx=start, rely=0.0, relwidth=max(0.0, width), relheight=1.0)
        self._transfer_pulse_job = self.after(45, self._tick_transfer_pulse)

    def _set_transfer_progress(self, fraction=None, indeterminate=False):
        if fraction is None and not indeterminate:
            self._stop_transfer_pulse()
            self.transfer_track.pack_forget()
            return
        if not self.transfer_track.winfo_ismapped():
            self.transfer_track.pack(fill="x", pady=(0, 5), before=self.download_status_label)
        if indeterminate:
            if self._transfer_pulse_job is None:
                self._transfer_pulse_pos = 0.0
                self._tick_transfer_pulse()
        else:
            self._stop_transfer_pulse()
            clamped = max(0.0, min(1.0, fraction))
            self.transfer_fill.place(relx=0.0, rely=0.0, relwidth=clamped, relheight=1.0)

    def update_downloads(self, persist=True):
        self.update_downloads_badge()
        if persist:
            try:
                retained = [job for job in self.jobs if job.status not in {"Queued", "Downloading", "Canceling"}][-100:]
                pending = [job for job in self.jobs if job.status in {"Queued", "Downloading", "Canceling"}]
                save_state("downloads.json", [asdict(job) for job in pending + retained])
            except OSError as exc:
                self.sync_status.set(f"Could not save download history · {exc}")
        if self.download_window is None or not self.download_window.winfo_exists():
            return

        active = sum(1 for job in self.jobs if job.status == "Downloading")
        queued = sum(1 for job in self.jobs if job.status == "Queued")
        done = sum(1 for job in self.jobs if job.status == "Completed")
        failed = sum(1 for job in self.jobs if job.status == "Failed")
        self.download_summary.set(f"{active} active · {queued} queued · {done} completed · {failed} failed")

        tree = self.download_tree
        selected = tree.selection()
        for row in tree.get_children():
            tree.delete(row)
        status_tags = {
            "Completed": "st_ok",
            "Downloading": "st_active",
            "Queued": "st_muted",
            "Canceling": "st_warn",
            "Failed": "st_err",
            "Canceled": "st_muted",
            "Interrupted": "st_warn",
        }
        for pos, index in enumerate(range(len(self.jobs) - 1, -1, -1)):
            job = self.jobs[index]
            zebra = "odd" if pos % 2 else "even"
            tree.insert(
                "", "end", iid=str(index),
                tags=(zebra, status_tags.get(job.status, "st_muted")),
                values=(job.rom.name, job.status, job.rom.source),
            )
        if selected and tree.exists(selected[0]):
            tree.selection_set(selected[0])
        self.update_download_details()

    def show_downloads(self):
        if self.download_window is not None and self.download_window.winfo_exists():
            self.download_window.lift()
            return
        window = self.download_window = tk.Toplevel(self)
        window.title("Downloads")
        window.minsize(580, 340)
        window.configure(background=BG)
        center_over(window, self, 820, 440)
        apply_dark_titlebar(window, BG)

        header = tk.Frame(window, bg=SURFACE, padx=20, pady=14)
        header.pack(fill="x")
        tk.Label(header, text="Downloads", bg=SURFACE, fg=TEXT, font=(FONT_FAMILY, 13, "bold")).pack(anchor="w")
        self.download_summary = tk.StringVar()
        tk.Label(header, textvariable=self.download_summary, bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 9)).pack(anchor="w", pady=(2, 0))
        tk.Frame(window, height=1, bg=BORDER).pack(fill="x")

        frame = tk.Frame(window, bg=BG, padx=18, pady=14)
        frame.pack(fill="both", expand=True)

        card = tk.Frame(frame, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        card.pack(fill="both", expand=True)

        tree = self.download_tree = ttk.Treeview(
            card, columns=("file", "status", "source"), show="headings", selectmode="browse",
        )
        for column, label, width in (("file", "File or title", 440), ("status", "Status", 120), ("source", "Source", 140)):
            tree.heading(column, text=label, anchor="w")
            tree.column(column, width=width, stretch=column == "file", anchor="w")
        tree.tag_configure("even", background=SURFACE)
        tree.tag_configure("odd", background=SURFACE_ALT)
        tree.tag_configure("st_ok", foreground=SUCCESS)
        tree.tag_configure("st_active", foreground=ACCENT_HOVER)
        tree.tag_configure("st_warn", foreground=WARNING)
        tree.tag_configure("st_err", foreground=DANGER)
        tree.tag_configure("st_muted", foreground=MUTED)

        scroll = ttk.Scrollbar(card, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        tree.bind("<<TreeviewSelect>>", lambda _: self.update_download_details())

        detail_card = tk.Frame(frame, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER, padx=12, pady=8)
        detail_card.pack(fill="x", pady=(10, 10))
        self.job_detail = tk.StringVar()
        tk.Label(
            detail_card, textvariable=self.job_detail, bg=SURFACE, fg=MUTED,
            font=(FONT_FAMILY, 9), justify="left", anchor="w", wraplength=740,
        ).pack(fill="x")

        controls = tk.Frame(frame, bg=BG)
        controls.pack(fill="x")
        self.cancel_button = ttk.Button(controls, text="Cancel selected", command=self.cancel_job)
        self.cancel_button.pack(side="left")
        self.retry_button = ttk.Button(controls, text="Retry selected", command=self.retry_job)
        self.retry_button.pack(side="left", padx=8)
        self.open_folder_button = ttk.Button(controls, text="Open folder", command=self.open_job_folder)
        self.open_folder_button.pack(side="left")
        self.clear_done_button = ttk.Button(
            controls, text="Clear finished", style="Subtle.TButton", command=self.clear_finished_jobs,
        )
        self.clear_done_button.pack(side="right")

        self.update_downloads(persist=False)

    def selected_job(self):
        selected = self.download_tree.selection()
        return self.jobs[int(selected[0])] if selected else None

    def update_download_details(self):
        job = self.selected_job()
        self.job_detail.set((job.detail or job.destination) if job else "Select a download to inspect its status and destination.")
        self.cancel_button.configure(state="normal" if job and job.status in {"Queued", "Downloading"} else "disabled")
        self.retry_button.configure(state="normal" if job and job.status in {"Failed", "Canceled", "Interrupted"} else "disabled")
        can_open = bool(job and job.saved_path and Path(job.saved_path).parent.is_dir())
        self.open_folder_button.configure(state="normal" if can_open else "disabled")
        has_finished = any(item.status not in {"Queued", "Downloading", "Canceling"} for item in self.jobs)
        self.clear_done_button.configure(state="normal" if has_finished else "disabled")

    def open_job_folder(self):
        job = self.selected_job()
        if not job or not job.saved_path:
            return
        folder = Path(job.saved_path).parent
        if folder.is_dir() and hasattr(os, "startfile"):
            try:
                os.startfile(str(folder))
            except OSError:
                pass

    def clear_finished_jobs(self):
        self.jobs = [job for job in self.jobs if job.status in {"Queued", "Downloading", "Canceling"}]
        self.update_downloads()

    def cancel_job(self):
        job = self.selected_job()
        if job and job.status == "Queued":
            job.status, job.detail = "Canceled", "Canceled before the transfer began."
        elif job is not None and job is self.active_job and job.status == "Downloading":
            self.cancel_transfer.set()
            job.status, job.detail = "Canceling", "Waiting for the current network read to finish."
            self.download_status.set(job.detail)
        self.update_downloads()

    def retry_job(self):
        job = self.selected_job()
        if job and job.status in {"Failed", "Canceled", "Interrupted"}:
            if job.rom.locked and not self.archive_cookie:
                messagebox.showinfo(
                    "Internet Archive", "Sign in to Internet Archive before retrying this file.",
                    parent=self.download_window,
                )
                return
            job.status, job.detail = "Queued", ""
            self.update_downloads()
            self.run_queue()

    def run_queue(self):
        if self.active_job is not None:
            return
        job = next((item for item in self.jobs if item.status == "Queued"), None)
        if job is None:
            self._set_transfer_progress(None, False)
            return
        rom, destination, choose_filename = job.rom, Path(job.destination), job.choose_filename
        provider = source_by_name(rom.source)
        folder = destination if choose_filename else destination.parent
        self.active_job = job
        cancel = self.cancel_transfer = threading.Event()
        job.status = "Downloading"
        job.detail = (
            f"Looking up {provider.name} file…" if choose_filename
            else f"Connecting to {provider.name}…"
        )
        self.download_status.set(job.detail)
        self._set_transfer_progress(indeterminate=True)
        self.update_downloads()
        archive_cookie = self.archive_cookie if provider.supports_auth else ""
        last_update = float("-inf")

        def progress(payload):
            text, fraction = payload
            if job.status == "Downloading":
                job.detail = text
                self.download_status.set(text)
                if fraction is None:
                    self._set_transfer_progress(indeterminate=True)
                else:
                    self._set_transfer_progress(fraction=fraction)
                if self.download_window is not None and self.download_window.winfo_exists():
                    self.update_download_details()

        def report(written, expected):
            nonlocal last_update
            now = monotonic()
            if now - last_update >= 0.2:
                last_update = now
                if expected:
                    pct = min(100.0, (written / expected) * 100.0)
                    msg = f"{rom.name} · {format_size(written)} / {format_size(expected)} ({pct:.0f}%)"
                    self.events.put((progress, (msg, written / expected)))
                else:
                    msg = f"{rom.name} · {written / 1048576:,.2f} MiB received"
                    self.events.put((progress, (msg, None)))

        def finish(status, detail, saved_path=""):
            job.status, job.detail, job.saved_path = status, detail, saved_path
            self.active_job = self.cancel_transfer = None
            self.download_status.set(f"{status} · {rom.name}")
            self._set_transfer_progress(None, False)
            self.update_downloads()
            self.run_queue()

        def saved(result):
            status, detail, saved_path = result
            root = self.settings.get("library_root")
            try:
                in_library = bool(root) and Path(saved_path).resolve().is_relative_to(Path(root).resolve())
            except OSError:
                in_library = False
            if in_library:
                self.owned_names.add(Path(saved_path).stem.casefold())
                self.render(keep_view=True)
            finish(status, detail, saved_path)

        def failed(error):
            if cancel.is_set():
                finish("Canceled", "Canceled by user.")
            else:
                finish("Failed", f"{error}\nDestination folder: {folder}")

        def transfer():
            check_cancel(cancel)
            if rom.locked and not archive_cookie:
                raise ValueError("Sign in to Internet Archive and retry this file.")
            file = rom
            target = destination
            if choose_filename:
                try:
                    file = provider.resolve_download(rom)
                except (OSError, ValueError) as exc:
                    raise ValueError(f"{provider.name} link lookup failed: {exc}") from exc
                target = folder / self.filename(file)
                self.events.put((progress, (f"Connecting to save {target.name}…", None)))
            try:
                download(
                    file, target, report, archive_cookie, cancel,
                    lambda text: self.events.put((progress, (text, None))),
                )
            except HTTPError as exc:
                if archive_cookie and exc.code in (401, 403):
                    raise ValueError(
                        f"Internet Archive denied access (HTTP {exc.code}). "
                        "Reconnect if the session expired. This item may still be restricted."
                    ) from exc
                raise ValueError(f"Could not download {target.name}: HTTP {exc.code}") from exc
            except (OSError, ValueError) as exc:
                raise ValueError(f"Could not save {target.name}: {exc}") from exc
            checksum = "SHA-1 matched" if file.sha1 else "not verified (the source publishes no checksum)"
            return "Completed", f"Saved to {target} · {checksum}", str(target)

        self.background(transfer, saved, failed, daemon=False)


if __name__ == "__main__":
    enable_windows_dpi_awareness()
    try:
        App().mainloop()
    except Exception:
        # A .pyw has no console, so without this a start-up crash shows nothing at all.
        log_problem(traceback.format_exc())
        try:
            messagebox.showerror(
                APP_NAME,
                f"{APP_NAME} could not start.\n\nDetails were saved to:\n{STATE_PATH / 'errors.log'}",
            )
        except Exception:
            pass
