#!/usr/bin/env python3
"""Keep Raindrop and GoodLinks in step: the same bookmarks, tags and unread status.

    python3 raindrop_goodlinks_sync.py setup       store both API tokens in the Keychain
    python3 raindrop_goodlinks_sync.py --dry-run   show what a sync would change
    python3 raindrop_goodlinks_sync.py             sync once
    python3 raindrop_goodlinks_sync.py install     sync every 5 minutes (launchd)
    python3 raindrop_goodlinks_sync.py uninstall   stop the scheduled sync

Rules
    Bookmark in one app only              -> add it to the other
    Tags, first time a pair is matched    -> both apps get the union
    Tag added or removed later            -> same change in the other app
    "_readlater" tag in Raindrop          <-> unread in GoodLinks
    Bookmark deleted in one app           -> moved to the Trash in the other
    New favorite in News Explorer         -> added to both apps as unread, or marked
                                             unread once if it's already there

Bookmarks are matched by address, ignoring http/https, "www.", a trailing slash
and utm-style tracking parameters. Duplicates of an address are kept in step with
each other, and a delete only carries over once the last copy in an app is gone.

Bookmarks whose address is on api.raindrop.io are left alone.

Favorites are read through the "News Explorer Favorites" shortcut, and only ever read:
nothing is changed in News Explorer. Without that shortcut, favorites are skipped.

GoodLinks and News Explorer are opened in the background if they aren't open.

Needs GoodLinks 3.2+ with its API enabled, Python 3.9+, and no third-party packages.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

# ---- Settings ---------------------------------------------------------------
UNREAD_TAG = "_readlater"
INTERVAL_SECONDS = 300    # how often the scheduled job runs
MAX_DELETED = 25          # refuse to delete more bookmarks than this without --force
MAX_CLEARED = 25          # refuse to mark more bookmarks read than this without --force
STARTUP_SECONDS = float(os.environ.get("RGS_STARTUP_SECONDS", 10))  # for News Explorer to open
FAVORITES_SHORTCUT = "News Explorer Favorites"
# -----------------------------------------------------------------------------

NAME = "raindrop-goodlinks-sync"
LABEL = f"local.{NAME}"
RAINDROP_API = os.environ.get("RAINDROP_API", "https://api.raindrop.io/rest/v1")
GOODLINKS_API = os.environ.get("GOODLINKS_API", "http://localhost:9428/api/v1")
SHORTCUTS = os.environ.get("SHORTCUTS_COMMAND", "/usr/bin/shortcuts")
OSASCRIPT = os.environ.get("OSASCRIPT_COMMAND", "/usr/bin/osascript")
PGREP = os.environ.get("PGREP_COMMAND", "/usr/bin/pgrep")
OPEN = os.environ.get("OPEN_COMMAND", "/usr/bin/open")
HOME = Path.home()
DATA_DIR = Path(os.environ.get(
    "RGS_DATA_DIR", HOME / "Library/Application Support" / NAME))
STATE_FILE = DATA_DIR / "library.json"
OLD_STATE_FILE = DATA_DIR / "state.json"  # from the version that only synced unread items
LOG_FILE = HOME / "Library/Logs" / f"{NAME}.log"
PLIST = HOME / "Library/LaunchAgents" / f"{LABEL}.plist"


class SyncError(Exception):
    """Something the user needs to know about. Nothing further is changed."""


class Unreachable(SyncError):
    """An app or the network is unavailable; just try again next time."""


class ApiError(SyncError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def log(message: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {message}", flush=True)


def open_app(name: str) -> bool:
    """Open an app hidden, in the background, unless it's already open.
    True if it had to be opened."""
    try:
        # 0 means it's open, 1 that it isn't; anything else is a failed check.
        if subprocess.run([PGREP, "-x", name], capture_output=True).returncode != 1:
            return False
        return subprocess.run([OPEN, "-g", "-j", "-a", name],
                              capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# ---- API clients ------------------------------------------------------------

class Api:
    def __init__(self, name: str, base: str, token: str):
        self.name, self.base, self.token = name, base.rstrip("/"), token

    def call(self, method: str, path: str, query=None, body=None):
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Authorization": f"Bearer {self.token}",
                   "Accept": "application/json",
                   "User-Agent": NAME}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"

        for attempt in range(4):
            request = urllib.request.Request(
                url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    raw = response.read()
                return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as error:
                detail = error.read().decode("utf-8", "replace")[:200]
                if error.code == 429 and attempt < 3:
                    time.sleep(self._wait_time(error.headers))
                    continue
                if error.code == 401:
                    raise ApiError(401, f"{self.name} rejected the API token. "
                                        "Run 'setup' again.") from None
                if error.code >= 500:
                    raise Unreachable(
                        f"{self.name} returned an error ({error.code}).") from None
                raise ApiError(error.code, f"{self.name}: {method} {path} failed "
                                           f"({error.code}) {detail}") from None
            except json.JSONDecodeError:
                raise SyncError(f"{self.name} sent a reply that isn't JSON.") from None
            except OSError as error:  # includes URLError and timeouts
                reason = getattr(error, "reason", error)
                raise Unreachable(f"Can't reach {self.name}: {reason}") from None
        raise Unreachable(f"{self.name} is still rate limiting requests.")

    @staticmethod
    def _wait_time(headers) -> float:
        try:
            wait = float(headers.get("X-RateLimit-Reset")) - time.time()
        except (TypeError, ValueError):
            wait = 10
        return min(max(wait, 1), 65)


def is_unread_tag(tag: str) -> bool:
    return tag.casefold() == UNREAD_TAG.casefold()


def is_ignored(url: str) -> bool:
    """Raindrop's own API addresses: uploaded files, which only open in Raindrop, and
    bookmarks saved with the API's address by mistake. The sync leaves these alone."""
    return re.match(r"https?://api\.raindrop\.io(?=[:/?#]|$)", url.strip(), re.I) is not None


def implied(key: str, tags) -> bool:
    """GoodLinks drops "fonts" from a link that also has "fonts/sans"."""
    return any(other.startswith(key + "/") for other in tags)


def text_tags(tags) -> dict[str, str]:
    """Tags other than the unread tag, keyed without regard to upper/lower case."""
    return {t.casefold(): t for t in reversed(tags or [])
            if t.strip() and not is_unread_tag(t)}


class Raindrop(Api):
    side = "rd"

    @staticmethod
    def url(item: dict) -> str:
        return item["link"]

    @staticmethod
    def is_unread(item: dict) -> bool:
        return any(is_unread_tag(t) for t in item.get("tags") or [])

    def all(self) -> dict[str, dict]:
        """Every bookmark outside the Trash, oldest first."""
        found, page = {}, 0
        while True:
            reply = self.call("GET", "/raindrops/0", {
                "sort": "created", "perpage": 50, "page": page})
            items = reply.get("items")
            if reply.get("result") is False or not isinstance(items, list):
                raise SyncError("Raindrop sent an incomplete list. Nothing was changed.")
            for item in items:
                found[str(item["_id"])] = item
            if len(items) < 50:
                break
            page += 1
        if len(found) < (reply.get("count") or 0):
            raise Unreachable("Raindrop's list changed while it was being read.")
        return {i: item for i, item in found.items() if not is_ignored(item["link"])}

    def get(self, item_id: str) -> dict | None:
        """The bookmark as it is right now, or None if deleted or in the Trash."""
        try:
            item = self.call("GET", f"/raindrop/{item_id}").get("item")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        if not isinstance(item, dict):
            raise SyncError("Raindrop sent an incomplete bookmark.")
        collection = (item.get("collection") or {}).get("$id", item.get("collectionId"))
        return None if item.get("removed") or collection == -99 else item

    def create(self, url: str, title: str, tags: list[str], unread: bool, added: str) -> dict:
        body = {"link": url, "tags": tags + ([UNREAD_TAG] if unread else []),
                "collection": {"$id": -1}, "pleaseParse": {}}
        if title:
            body["title"] = title
        if added:
            body["created"] = added
        item = self.call("POST", "/raindrop", body=body).get("item")
        if not isinstance(item, dict) or "_id" not in item:
            raise SyncError(f"Raindrop didn't confirm saving {url}. Stopping.")
        return item

    def update(self, item_id: str, add: dict, remove: dict, unread: bool) -> dict | None:
        # A PUT replaces all tags, so start from the ones it has at this moment.
        item = self.get(item_id)
        if item is None:
            return None
        current = item.get("tags") or []
        have = text_tags(current)
        wanted = [t for t in current if not is_unread_tag(t) and t.casefold() not in remove]
        wanted += [t for key, t in add.items() if key not in have]
        wanted += [UNREAD_TAG] if unread else []
        if set(wanted) == set(current):
            return item
        saved = self.call("PUT", f"/raindrop/{item_id}", body={"tags": wanted}).get("item")
        if not isinstance(saved, dict) or self.is_unread(saved) != unread:
            raise SyncError(f"Raindrop didn't save the tags for {item['link']}. Stopping.")
        return saved

    def delete(self, item_id: str) -> None:
        # Deleting something already in the Trash would erase it for good, so check.
        if self.get(item_id) is not None:
            self.call("DELETE", f"/raindrop/{item_id}")


class GoodLinks(Api):
    side = "gl"

    @staticmethod
    def url(item: dict) -> str:
        return item["url"]

    @staticmethod
    def is_unread(item: dict) -> bool:
        return not item.get("readAt")

    def all(self) -> dict[str, dict]:
        found, offset = {}, 0
        while True:
            reply = self.call("GET", "/lists/all", {"limit": 1000, "offset": offset})
            links = reply.get("data")
            if not isinstance(links, list) or "hasMore" not in reply:
                raise SyncError("GoodLinks sent an incomplete list. Nothing was changed.")
            found.update((link["id"], link) for link in links)
            if not reply["hasMore"]:
                return {i: link for i, link in found.items() if not is_ignored(link["url"])}
            if not links:
                raise SyncError("GoodLinks sent an incomplete list. Nothing was changed.")
            offset += len(links)

    def open(self) -> None:
        """Open GoodLinks if needed, and wait until its API answers."""
        if not open_app("GoodLinks"):
            return
        for _ in range(30):
            try:
                self.call("GET", "/lists/all", {"limit": 1, "offset": 0})
                return
            except Unreachable:
                time.sleep(1)

    def by_url(self, url: str) -> dict | None:
        try:
            return self.call("GET", "/links", {"url": url})
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def create(self, url: str, title: str, tags: list[str], unread: bool, added: str) -> dict:
        body = {"url": url, "read": not unread, "tags": [t for t in tags if len(t) <= 100]}
        if title:
            body["title"] = title
        if added:
            body["addedAt"] = re.sub(r"\.\d+", "", added)
        reply = self.call("POST", "/links", body=body)
        if not (isinstance(reply, dict) and reply.get("id")):
            reply = self.by_url(url)
        if not reply:
            raise SyncError(f"GoodLinks didn't confirm saving {url}. Stopping.")
        return reply

    def update(self, item_id: str, add: dict, remove: dict, unread: bool) -> dict | None:
        body = {}
        if add:
            body["addedTags"] = [t for t in add.values() if len(t) <= 100]
        if remove:
            body["removedTags"] = sorted(remove.values())
        path = f"/links/{urllib.parse.quote(item_id, safe='')}"
        try:
            if self.is_unread(self.call("GET", path)) != unread:
                body["read"] = not unread  # only then, as it also resets the read date
            if body:
                self.call("PATCH", path, body=body)
            return self.call("GET", path)
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def delete(self, item_id: str) -> None:
        try:
            self.call("DELETE", "/links", {"id": item_id})
        except ApiError as error:
            if error.status != 404:  # already deleted: nothing to do
                raise


# ---- News Explorer ----------------------------------------------------------

def read_favorites() -> list[tuple[str, str]] | None:
    """(address, title) of every News Explorer favorite; None without the shortcut."""
    def run(*arguments: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([SHORTCUTS, *arguments], capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=60)
        except subprocess.TimeoutExpired:
            raise SyncError("News Explorer's favorites took too long to read.") from None
        except OSError as error:
            raise SyncError(f"Can't run shortcuts: {error}") from None

    listed = run("list")
    if listed.returncode == 0 and FAVORITES_SHORTCUT not in listed.stdout.splitlines():
        return None
    if open_app("News Explorer"):
        time.sleep(STARTUP_SECONDS)
    with tempfile.TemporaryDirectory() as folder:
        output = Path(folder) / "favorites"
        result = run("run", FAVORITES_SHORTCUT, "--output-path", str(output),
                     "--output-type", "public.plain-text")
        # Shortcuts saves a list as a folder with a file for each item.
        files = sorted(output.iterdir()) if output.is_dir() else [output]
        lines = [line for file in files if file.is_file()
                 for line in file.read_text("utf-8", "replace").splitlines()]
    if result.returncode != 0 or "BEGIN" not in lines or "END" not in lines:
        # Leave out debug lines: their times would make each repeat look like a new problem.
        reason = " ".join(line.strip() for line in result.stderr.splitlines()
                          if not re.search(r"shortcuts\[\d+:", line))
        raise SyncError(f"Can't read News Explorer's favorites. {reason[:200]}".strip())
    favorites = []
    for line in lines:
        if not line.startswith("FAVORITE\t"):
            continue                       # BEGIN, END, or the rest of a title with a line break
        _, starred, url, title = (line.split("\t", 3) + ["", "", ""])[:4]
        if starred.casefold() not in ("yes", "true", "1"):
            raise SyncError("The News Explorer shortcut returned articles that aren't favorites.")
        if re.match(r"https?://", url.strip(), re.I) and not is_ignored(url):
            favorites.append((url.strip(), title.strip()))
    return favorites


# ---- State ------------------------------------------------------------------
# links: one record per address, as of the last sync:
#   {"url", "rd": {Raindrop ID: {"tags", "unread"}}, "gl": {GoodLinks ID: same}}
#   "refused" holds an address the other app wouldn't save, so it isn't retried forever.
# favorites: addresses of the News Explorer favorites already dealt with. Each is applied
#   once, so reading the article later isn't undone. Removing a favorite forgets it here.

def load_state() -> dict:
    try:
        state = json.loads(STATE_FILE.read_text())
        for link in state["links"]:
            link["url"], link["rd"], link["gl"]  # raises KeyError if damaged
        return state
    except FileNotFoundError:
        pass
    except (ValueError, KeyError, TypeError):
        raise SyncError(f"The sync record is damaged: {STATE_FILE}") from None
    links: dict[str, dict] = {}
    try:
        for item_id, pair in json.loads(OLD_STATE_FILE.read_text())["pairs"].items():
            link = links.setdefault(pair["goodlinks_id"], {
                "url": pair["url"], "rd": {},
                "gl": {pair["goodlinks_id"]: {"tags": [], "unread": pair["unread"]}}})
            link["rd"][item_id] = {"tags": [], "unread": pair["unread"]}
    except FileNotFoundError:
        pass
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SyncError(f"The sync record is damaged: {OLD_STATE_FILE}") from None
    return {"links": list(links.values()), "notified": None}


def save_state(state: dict) -> None:
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False))
    os.replace(temporary, STATE_FILE)


# ---- Sync -------------------------------------------------------------------

TRACKING = re.compile(r"(utm_\w+|fbclid|gclid|mc_cid|mc_eid|igshid)(=|$)", re.I)


def address(url: str) -> str:
    """What two URLs must have in common to count as the same bookmark."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return url
    host = re.sub(r"^www\.", "", parts.netloc.lower())
    query = "&".join(q for q in parts.query.split("&") if q and not TRACKING.match(q))
    return "\n".join((host, parts.path.rstrip("/"), query, parts.fragment))


def sync(raindrop: Raindrop, goodlinks: GoodLinks, state: dict,
         dry_run: bool, force: bool, favorites=None) -> int:
    """Compare both apps with the last known state. Returns the number of changes."""
    apps = {"rd": raindrop, "gl": goodlinks}
    names = {"rd": "Raindrop", "gl": "GoodLinks"}
    other = {"rd": "gl", "gl": "rd"}
    live = {"rd": raindrop.all(), "gl": goodlinks.all()}

    # Anything that seems to have vanished is looked up a second time.
    links = state["links"]
    for link in links:
        for item_id in link["rd"].keys() - live["rd"].keys():
            item = raindrop.get(item_id)
            if item:
                live["rd"][item_id] = item
    if any(link["gl"].keys() - live["gl"].keys() for link in links):
        live["gl"] = {**live["gl"], **goodlinks.all()}

    # Put every bookmark with its record: by ID if it's known, otherwise by address.
    present = []   # [record, {"rd": {id: item}, "gl": {id: item}}]
    known = {"rd": set(), "gl": set()}
    by_address = {}
    for link in links:
        items = {s: {i: live[s][i] for i in link[s] if i in live[s]} for s in apps}
        if not items["rd"] and not items["gl"]:
            continue                                    # gone from both apps
        entry = [link, items]
        present.append(entry)
        by_address.setdefault(address(link["url"]), entry)
        for s in apps:
            known[s].update(items[s])
            for item in items[s].values():
                by_address.setdefault(address(apps[s].url(item)), entry)
    for s in apps:
        for item_id, item in live[s].items():
            if item_id in known[s]:
                continue
            url = apps[s].url(item)
            entry = by_address.get(address(url))
            if entry is None:
                entry = [{"url": url, "rd": {}, "gl": {}}, {"rd": {}, "gl": {}}]
                by_address[address(url)] = entry
                present.append(entry)
            entry[1][s][item_id] = item

    # Favorites that are new since the last sync.
    handled = set(state.get("favorites", []))
    if favorites:  # an empty list may just mean News Explorer wasn't ready
        handled &= {address(url) for url, _ in favorites}
    favorited = {}      # record id -> addresses of its new favorites
    new_favorites = []  # [record, items, stand-in for the Raindrop bookmark]
    for url, title in favorites or []:
        key = address(url)
        if key in handled:
            continue
        entry = by_address.get(key)
        if entry is None:
            entry = by_address[key] = [{"url": url, "rd": {}, "gl": {}}, {"rd": {}, "gl": {}}]
            new_favorites.append((*entry, {"link": url, "title": title}))
        favorited.setdefault(id(entry[0]), set()).add(key)

    deletes, creates, updates, unchanged = [], [], [], []
    cleared = 0
    for link, items in present:
        # Gone from one app: a delete, unless a new copy was saved in the other.
        gone = next((s for s in apps if link[s] and not items[s]), None)
        if (gone and id(link) not in favorited
                and items[other[gone]].keys() <= link[other[gone]].keys()):
            deletes.append((other[gone], link, items))
            continue

        # What changed since the last sync? New copies count as all new, which
        # makes the first match a union.
        def changes_of(s, item_id, item):
            before = link[s].get(item_id, {"tags": [], "unread": None})
            now, then = text_tags(item.get("tags")), text_tags(before["tags"])
            return ({k: t for k, t in now.items() if k not in then},
                    {k for k in then.keys() - now.keys()
                     if not (s == "gl" and implied(k, now))},
                    before["unread"] is None or before["unread"] != apps[s].is_unread(item))

        add, remove, votes = {}, set(), []
        for s in apps:
            for item_id, item in list(items[s].items()):
                added, removed, voted = changes_of(s, item_id, item)
                if s == "rd" and item_id in link[s] and (removed or voted):
                    # Raindrop's lists can lag behind, so look at the bookmark itself.
                    item = raindrop.get(item_id) or item
                    items[s][item_id] = item
                    added, removed, voted = changes_of(s, item_id, item)
                for key, tag in added.items():
                    add.setdefault(key, tag)
                remove |= removed
                if voted:
                    first_seen = link[s].get(item_id, {}).get("unread") is None
                    votes.append((first_seen, apps[s].is_unread(item)))
        remove -= add.keys()
        everything = [(s, i, item) for s in apps for i, item in items[s].items()]
        if any(first_seen for first_seen, _ in votes):  # a new copy gets the union too
            for _, _, item in everything:
                for key, tag in text_tags(item.get("tags")).items():
                    if key not in remove:
                        add.setdefault(key, tag)
        decided = [v for first_seen, v in votes if not first_seen]
        new = [v for first_seen, v in votes if first_seen]
        if decided or new:
            # A new copy can make a bookmark unread, but never marks one read.
            unread = any(decided + new) or (not decided and any(
                apps[s].is_unread(item) for s, _, item in everything))
        else:
            unread = any(apps[s].is_unread(item) for s, _, item in everything)
        unread = unread or id(link) in favorited

        work = []
        for s, item_id, item in everything:
            have = text_tags(item.get("tags"))
            missing = {k: t for k, t in add.items()
                       if k not in have and (s == "rd" or len(t) <= 100)}
            extra = {k: have[k] for k in remove if k in have}
            if s == "gl":
                after = (have.keys() | missing.keys()) - extra.keys()
                missing = {k: t for k, t in missing.items() if not implied(k, after)}
            if missing or extra or apps[s].is_unread(item) != unread:
                work.append((s, item_id, item, missing, extra))
        if not unread and any(apps[s].is_unread(item) for s, _, item in everything):
            cleared += 1

        empty = next((s for s in apps if not items[s]), None)
        source = next(iter(items[other[empty]].values())) if empty else None
        if empty and link.get("refused") != apps[other[empty]].url(source):
            tags = {k: t for item in items[other[empty]].values()
                    for k, t in text_tags(item.get("tags")).items() if k not in remove}
            creates.append((empty, link, items, source, {**tags, **add}, unread, work))
        elif work:
            updates.append((link, items, unread, work))
        else:
            unchanged.append((link, items))

    for link, items, source in new_favorites:
        present.append([link, items])
        creates.append(("gl", link, items, source, {}, True, []))
    missing_in_raindrop = {id(link) for link, _, _ in new_favorites}

    # ---- Report the plan
    mark = "[dry run] " if dry_run else ""
    totals: dict[str, int] = {}

    def announce(what: str, detail: str) -> None:
        totals[what] = totals.get(what, 0) + 1
        log(f"{mark}{what}: {detail}")

    def announce_work(work, unread) -> None:
        for s, _, item, missing, extra in work:
            notes = [f"+{t}" for t in missing.values()] + [f"-{t}" for t in extra.values()]
            if apps[s].is_unread(item) != unread:
                notes.append("unread" if unread else "read")
            announce(f"Update in {names[s]}", f"{apps[s].url(item)} ({', '.join(notes)})")

    for s, link, items in deletes:
        for item in items[s].values():
            announce(f"Move to Trash in {names[s]}", apps[s].url(item))
    for s, link, items, source, tags, unread, work in creates:
        if id(link) in missing_in_raindrop:
            announce("Add to Raindrop", f"{source['link']} (unread, News Explorer favorite)")
        announce(f"Add to {names[s]}", f"{apps[other[s]].url(source)}{' (unread)' if unread else ''}")
        announce_work(work, unread)
    for link, items, unread, work in updates:
        announce_work(work, unread)
    if dry_run:
        for what, count in totals.items():
            log(f"[dry run] Total - {what}: {count}")

    changes = sum(totals.values())
    for count, limit, action in ((len(deletes), MAX_DELETED, "delete"),
                                 (cleared, MAX_CLEARED, "mark as read")):
        if count > limit and not force:
            warning = (f"This sync would {action} {count} bookmarks, over the limit of "
                       f"{limit}. If that's right, run it once with --force.")
            if not dry_run:
                raise SyncError(warning + " Nothing was changed.")
            log(warning)
    if dry_run:
        return changes

    # ---- Make the changes. Repeating any of them after an interruption is harmless,
    # so a record is only updated once all the work on that bookmark is done.
    if not state.get("started") or (favorited and "favorites" not in state):
        backup = DATA_DIR / f"backup-{datetime.now():%Y%m%d-%H%M%S}.json"
        backup.write_text(json.dumps({"raindrop": live["rd"], "goodlinks": live["gl"]},
                                     ensure_ascii=False))
        log(f"Saved a copy of both libraries as they were: {backup}")
        state["started"] = True

    def remember(link, items) -> None:
        handled.update(favorited.get(id(link), ()))
        link["url"] = next(apps[s].url(item) for s in apps for item in items[s].values())
        for s in apps:
            link[s] = {i: {"tags": sorted(text_tags(item.get("tags")).values()),
                           "unread": apps[s].is_unread(item)} for i, item in items[s].items()}

    def do_work(items, work, unread) -> bool:
        for s, item_id, _, missing, extra in work:
            saved = apps[s].update(item_id, missing, extra, unread)
            if saved is None:
                return False       # deleted meanwhile: the next sync deals with it
            items[s][item_id] = saved
        return True

    records = [link for link, _ in present]
    state["links"] = records
    dropped: set[int] = set()
    created_links, joined = [], []

    def save() -> None:
        state["links"] = [link for link in records if id(link) not in dropped
                          and (link["rd"] or link["gl"])]
        if favorites is not None:
            state["favorites"] = sorted(handled)
        save_state(state)

    try:
        for link, items in unchanged:
            remember(link, items)
        save()
        for s, link, items in deletes:
            for item_id in items[s]:
                apps[s].delete(item_id)
            dropped.add(id(link))
            save()
        for done, (link, items, unread, work) in enumerate(updates, 1):
            if do_work(items, work, unread):
                remember(link, items)
            if done % 25 == 0:
                save()
        owner = {i: link for link, items in present for i in items["gl"]}
        for done, (s, link, items, source, tags, unread, work) in enumerate(creates, 1):
            url = apps[other[s]].url(source)
            title = " ".join((source.get("title") or "").split())[:200]
            added = source.get("created" if s == "gl" else "addedAt") or ""
            if id(link) in missing_in_raindrop:
                try:
                    saved = raindrop.create(url, title, [], True, "")
                except ApiError as error:
                    if error.status != 400:
                        raise
                    log(f"Raindrop can't save this favorite, skipping it: {url}")
                    handled.update(favorited[id(link)])
                    continue
                items["rd"][str(saved["_id"])] = saved
            if s == "gl":
                # GoodLinks also finds links by the address they were saved with, before
                # any redirect. Pair up with that link; the next sync merges the tags.
                match = goodlinks.by_url(url)
                if match and match["id"] in owner:
                    dropped.add(id(link))
                    joined.append((url, owner[match["id"]], match["id"], items["rd"]))
                    handled.update(favorited.get(id(link), ()))
                    continue
            try:
                item = apps[s].create(url, title, list(tags.values()), unread, added)
            except ApiError as error:
                if error.status != 400:
                    raise
                log(f"{names[s]} can't save this link, skipping it: {url}")
                link["refused"] = url
                if do_work(items, work, unread):
                    remember(link, items)
                continue
            item_id = str(item["_id"] if s == "rd" else item["id"])
            if not do_work(items, work, unread):
                continue
            if s == "gl":
                owner[item_id] = link
                created_links.append((link, items, item_id))
            else:
                items[s][item_id] = item
                remember(link, items)
            if done % 25 == 0:
                save()
    finally:
        # Only record links GoodLinks really lists. Otherwise the next run would take
        # a missing link for a deleted one and delete it from Raindrop.
        try:
            listed = goodlinks.all() if created_links else {}
        except SyncError:
            listed = {}
        for link, items, item_id in created_links:
            if item_id in listed:
                items["gl"][item_id] = listed[item_id]
                remember(link, items)
            else:
                log(f"GoodLinks doesn't list this yet, will retry: {link['url']}")
        for url, link, match_id, items in joined:
            if len(link["gl"]) > 1 and match_id in link["gl"]:
                # Old pages that now redirect to one address: each keeps its own link.
                link = {"url": url, "rd": {}, "gl": {match_id: link["gl"].pop(match_id)}}
                records.append(link)
            for item_id in items:
                link["rd"].setdefault(item_id, {"tags": [], "unread": None})
        save()
    return changes


# ---- Commands ---------------------------------------------------------------

def token(account: str) -> str:
    from_environment = os.environ.get(f"{account.upper()}_TOKEN")
    if from_environment:
        return from_environment
    result = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", NAME, "-a", account, "-w"],
        capture_output=True, text=True)
    if result.returncode != 0 or not result.stdout.strip():
        raise SyncError(f"No {account} token available from the Keychain. Run 'setup'.")
    return result.stdout.strip()


def command_setup() -> int:
    for account, where in (
            ("raindrop", "Raindrop > Settings > Integrations > your app > Test token"),
            ("goodlinks", "GoodLinks > Settings > API")):
        print(f"\nPaste the {account} token ({where}).\nIt won't be shown as you type.")
        # With -w last, 'security' asks for the token itself, so it is never
        # visible in the process list or shell history.
        subprocess.run(["/usr/bin/security", "add-generic-password", "-U",
                        "-s", NAME, "-a", account, "-w"], check=True)
    raindrop = Raindrop("Raindrop", RAINDROP_API, token("raindrop"))
    goodlinks = GoodLinks("GoodLinks", GOODLINKS_API, token("goodlinks"))
    print(f"\nRaindrop: connected, {len(raindrop.all())} bookmarks.")
    print(f"GoodLinks: connected, {len(goodlinks.all())} links.")
    return 0


def launchctl(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/launchctl", *arguments], capture_output=True, text=True)


def command_install() -> int:
    # launchd jobs can't read Documents, Desktop or Downloads, so run a copy.
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    installed = DATA_DIR / "raindrop_goodlinks_sync.py"
    source = Path(__file__).resolve()
    if source != installed.resolve():
        shutil.copyfile(source, installed)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(installed), "--scheduled"],
        "StartInterval": INTERVAL_SECONDS,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": str(LOG_FILE),
        "StandardErrorPath": str(LOG_FILE)}))
    domain = f"gui/{os.getuid()}"
    launchctl("bootout", f"{domain}/{LABEL}")
    for _ in range(10):  # bootout can take a moment to finish
        result = launchctl("bootstrap", domain, str(PLIST))
        if result.returncode == 0:
            print(f"Installed. Syncing every {INTERVAL_SECONDS // 60} minutes.\nLog: {LOG_FILE}")
            return 0
        time.sleep(0.5)
    raise SyncError(f"launchd refused the job: {result.stderr.strip()}")


def command_uninstall() -> int:
    launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
    PLIST.unlink(missing_ok=True)
    print("Scheduled sync removed. Your tokens and sync record were kept.")
    return 0


def notify(message: str) -> None:
    if sys.platform == "darwin":
        subprocess.run(
            [OSASCRIPT, "-e", "on run argv", "-e",
             'display notification (item 1 of argv) with title "Raindrop-GoodLinks sync"',
             "-e", "end run", message], capture_output=True)


def favorites_or_none(state: dict, dry_run: bool, scheduled: bool):
    """The favorites. A problem with them is reported once and never stops the sync."""
    try:
        favorites, problem = read_favorites(), None
    except SyncError as error:
        favorites, problem = None, str(error)
    if problem and (not scheduled or state.get("favorites_problem") != problem):
        log(f"{problem} Syncing without them.")
        if scheduled:
            notify(problem)
            state["favorites_problem"] = problem
            save_state(state)  # now, as the sync itself may not get to it
    if not dry_run:
        state["favorites_problem"] = problem
    return favorites


def command_sync(dry_run: bool, force: bool, scheduled: bool) -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(DATA_DIR / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not scheduled:
                print("Another sync is already running.")
            return 0
        state = load_state()
        try:
            favorites = favorites_or_none(state, dry_run, scheduled)
            goodlinks = GoodLinks("GoodLinks", GOODLINKS_API, token("goodlinks"))
            goodlinks.open()
            changes = sync(Raindrop("Raindrop", RAINDROP_API, token("raindrop")), goodlinks,
                           state, dry_run, force, favorites)
        except Unreachable as error:
            if scheduled:  # Mac offline or GoodLinks not answering: normal, stay quiet
                return 0
            log(f"{error} Is GoodLinks open, with its API enabled?"
                if "GoodLinks" in str(error) else str(error))
            return 1
        except SyncError as error:
            if not scheduled:
                raise
            if state.get("notified") != str(error):  # report each problem once
                log(f"Error: {error}")
                notify(str(error))
                state["notified"] = str(error)
                save_state(state)
            return 1
        if not dry_run and state.get("notified"):
            state["notified"] = None
            save_state(state)
        if not scheduled:
            log(f"{changes} change{'' if changes == 1 else 's'} "
                f"{'would be made' if dry_run else 'made'}.")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="sync",
                        choices=["sync", "setup", "install", "uninstall"])
    parser.add_argument("--dry-run", action="store_true", help="show changes, make none")
    parser.add_argument("--force", action="store_true",
                        help="allow an unusually large number of deletes or read marks")
    parser.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    try:
        if options.command == "sync":
            return command_sync(options.dry_run, options.force, options.scheduled)
        return {"setup": command_setup, "install": command_install,
                "uninstall": command_uninstall}[options.command]()
    except SyncError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError:
        print("Error: the token wasn't saved to the Keychain.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
