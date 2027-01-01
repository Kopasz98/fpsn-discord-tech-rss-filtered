# -*- coding: utf-8 -*-
"""RSS -> Discord. A négy szűrt repóban ugyanez a fájl van; az eltérés a config.json.

Próbafuttatás küldés és mentés nélkül:  python rss_to_discord.py --dry-run
"""
import calendar
import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from html import unescape
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import requests

CONFIG_FILE = "config.json"
POSTED_FILE = "posted.json"

KEEP_DAYS = 30            # ennyi napig emlékszünk egy hírre, miután eltűnt a forrásból
REFRESH_DAYS = 7          # ilyen gyakran frissül egy még látható hír dátuma
MAX_AGE_HOURS = 48        # ennél régebbi hírt nem küldünk
NEW_FEED_LIMIT = 5        # új forrásból (és az átálláskor) legfeljebb ennyi hír mehet ki
UNDATED_LIMIT = 5         # dátum nélküli hírekből csak a lista eleje számít
FETCH_TIMEOUT = (10, 20)
FETCH_WORKERS = 12
SEND_ATTEMPTS = 5
# Van oldal, amelyik csak az egyik azonosítót engedi be, ezért tiltáskor a másikkal is próbáljuk.
USER_AGENTS = (feedparser.USER_AGENT, "Mozilla/5.0 (compatible; rss-to-discord/2.0)")
ACCEPT = ("application/atom+xml,application/rdf+xml,application/rss+xml,"
          "application/xml;q=0.9,text/xml;q=0.2,*/*;q=0.1")

# Gyakori magyar ragok és angol többes szám: "Steamre", "Nintendóval", "leaks".
SUFFIX = (
    r"(?:['’]?s|-?(?:ban|ben|ba|be|nak|nek|val|vel|ra|re|on|en|ön|ról|ről|ból|ből|"
    r"tól|től|hoz|hez|höz|nál|nél|ig|ért|ot|et|öt|ok|ek|ök|os|es|ös|t|k|n))?"
)


class DiscordError(Exception):
    """Olyan hiba, ami után nincs értelme több üzenetet küldeni."""


# ---------- kulcsszavak ----------

def same_quotes(text):
    return text.replace("’", "'")


def build_pattern(words, flags=0):
    if not words:
        return None
    # A szó végi * bármilyen folytatást elfogad: "megjelen*" -> megjelent, megjelenés.
    alternatives = "|".join(
        re.escape(same_quotes(w[:-1])) + r"\w*" if w.endswith("*")
        else re.escape(same_quotes(w)) + SUFFIX
        for w in sorted(set(words), key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", flags)


def build_filter(config):
    """Sajtóhírek szűrője. Ha van "events" lista, a címben téma ÉS esemény is kell."""
    include = build_pattern(config.get("include"), re.IGNORECASE)
    include_case = build_pattern(config.get("include_case_sensitive"))
    events = build_pattern(config.get("events"), re.IGNORECASE)
    exclude = build_pattern(config.get("exclude"), re.IGNORECASE)
    exclude_title = build_pattern(config.get("exclude_title"), re.IGNORECASE)
    wanted = [p for p in (include, include_case) if p]

    def is_relevant(title, summary=""):
        title = same_quotes(title)
        text = f"{title} {same_quotes(summary)}"
        topic_text = title if events else text
        if wanted and not any(p.search(topic_text) for p in wanted):
            return False
        if events and not events.search(title):
            return False
        return not ((exclude and exclude.search(text)) or
                    (exclude_title and exclude_title.search(title)))

    return is_relevant


def build_official(config):
    """Hivatalos források: cím -> (szűrő, a hír elé írt név). Itt nem kell téma és esemény."""
    noise = build_pattern(config.get("official_exclude"), re.IGNORECASE)

    def make(feed):
        only = build_pattern(feed.get("only"), re.IGNORECASE)

        def is_relevant(title, summary=""):
            title = same_quotes(title)
            return not (only and not only.search(title)) and not (noise and noise.search(title))

        return is_relevant, feed.get("name", "")

    return {feed["url"]: make(feed) for feed in config.get("official_feeds", [])}


def plain_text(value):
    """HTML nélküli szöveg, hogy a linkek és képcímek ne számítsanak találatnak."""
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", value or "")).split())


# ---------- azonosítók ----------

def short_hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def normalize_link(link):
    parts = urlsplit(link)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_")]
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path, urlencode(query), ""))


def entry_keys(entry):
    """Az első az új kulcs, a többi a régi posted.json kulcsaival egyezik."""
    link = entry["link"]
    return [short_hash(normalize_link(link)), short_hash(link),
            short_hash(entry.get("id") or link)]


# ---------- tároló ----------

def load_state(today):
    """Visszaadja: (hír -> utolsó dátum, ismert források, átállás-e)."""
    if not os.path.exists(POSTED_FILE):
        return {}, set(), True
    # Sérült fájlnál szándékosan leállunk: üres listával minden hír újra kimenne.
    with open(POSTED_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):  # régi formátum: linkek vagy sha256 azonosítók
        items = {(x[:16] if re.fullmatch(r"[0-9a-f]{64}", x) else short_hash(x)): today
                 for x in data}
        return items, set(), True
    return data["items"], set(data["feeds"]), False


def save_state(items, feeds, today):
    oldest = (date.fromisoformat(today) - timedelta(days=KEEP_DAYS)).isoformat()
    data = {"feeds": sorted(feeds),
            "items": {k: v for k, v in sorted(items.items()) if v >= oldest}}
    temp = POSTED_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=0)
        f.write("\n")
    os.replace(temp, POSTED_FILE)


# ---------- források ----------

def fetch(url):
    """Egy forrás hibája nem állíthatja le a többit."""
    try:
        for agent in USER_AGENTS:
            response = requests.get(url, headers={"User-Agent": agent, "Accept": ACCEPT},
                                    timeout=FETCH_TIMEOUT)
            if response.status_code not in (401, 403, 406, 429):
                break
        response.raise_for_status()
        entries = feedparser.parse(response.content, response_headers={
            "content-type": response.headers.get("content-type", ""),
            "content-location": response.url}).entries
        return url, entries, None if entries else "nincs benne hír"
    except Exception as error:
        status = getattr(getattr(error, "response", None), "status_code", None)
        return url, [], f"HTTP {status}" if status else type(error).__name__


def published_at(entry):
    stamp = entry.get("published_parsed") or entry.get("updated_parsed")
    return calendar.timegm(stamp) if stamp else None


def collect(results, items, known_feeds, migrating, is_relevant, per_feed, now, today,
            official=None):
    """Kiválogatja a küldendő híreket; a már ismerteket frissíti a tárolóban."""
    refresh_before = (date.fromisoformat(today) - timedelta(days=REFRESH_DAYS)).isoformat()
    candidates, queued = [], set()
    for url, entries, _ in results:
        new_feed = migrating or url not in known_feeds
        relevant, name = (official or {}).get(url, (is_relevant, ""))
        for position, entry in enumerate(entries):
            link, title = entry.get("link"), plain_text(entry.get("title"))
            if not link or not title:
                continue
            keys = entry_keys(entry)
            last_seen = max((items[k] for k in keys if k in items), default=None)
            if last_seen:
                if last_seen < refresh_before or keys[0] not in items:
                    items[keys[0]] = today
                continue
            stamp = published_at(entry)
            if stamp is not None and now - stamp > MAX_AGE_HOURS * 3600:
                continue  # már csak öregszik, tárolni sem kell
            if (stamp is None and position >= UNDATED_LIMIT) or \
                    (new_feed and position >= NEW_FEED_LIMIT):
                items[keys[0]] = today  # csendben megjegyezzük, nem küldjük
                continue
            if position >= per_feed or keys[0] in queued:
                continue
            if not relevant(title, plain_text(entry.get("summary"))):
                continue
            if name and name.lower() not in title.lower():
                title = f"{name}: {title}"  # a Steam-címekből hiányzik a játék neve
            queued.add(keys[0])
            candidates.append({"key": keys[0], "title": title, "link": link,
                               "time": min(stamp or now, now)})
    return candidates


# ---------- Discord ----------

def send(session, webhook, post):
    """True, ha a Discord elfogadta; False, ha ezt az egy üzenetet utasította el."""
    title = post["title"] if len(post["title"]) <= 300 else post["title"][:299] + "…"
    data = {"content": f"🎮 **{title}**\n{post['link']}", "allowed_mentions": {"parse": []}}
    for attempt in range(SEND_ATTEMPTS):
        try:
            response = session.post(webhook, json=data, timeout=20)
        except requests.RequestException as error:
            # A hiba szövegét nem írjuk ki, mert benne lehet a webhook címe.
            print(f"  Discord hálózati hiba: {type(error).__name__}")
            time.sleep(2 ** attempt)
            continue
        if response.status_code == 429:
            try:
                wait = float(response.json().get("retry_after", 5))
            except ValueError:
                wait = float(response.headers.get("Retry-After", 5))
            if wait > 120:
                raise DiscordError(f"túl hosszú korlátozás ({wait:.0f} mp)")
            time.sleep(wait + 0.5)
            continue
        if response.status_code in (401, 403, 404):
            raise DiscordError(f"a webhook nem használható (HTTP {response.status_code})")
        if response.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        if not response.ok:
            print(f"  Elutasított üzenet (HTTP {response.status_code}): {post['link']}")
            return False
        if response.headers.get("X-RateLimit-Remaining") == "0":
            time.sleep(min(float(response.headers.get("X-RateLimit-Reset-After", 1)), 60))
        return True
    raise DiscordError("többszöri próbálkozás után sem sikerült küldeni")


# ---------- futás ----------

def main():
    dry_run = "--dry-run" in sys.argv
    webhook = None if dry_run else os.environ["DISCORD_WEBHOOK"]
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        config = json.load(f)

    now, today = time.time(), date.today().isoformat()
    items, known_feeds, migrating = load_state(today)
    official = build_official(config)
    feeds = list(dict.fromkeys([*official, *config["feeds"]]))

    with ThreadPoolExecutor(FETCH_WORKERS) as pool:
        results = list(pool.map(fetch, feeds))
    failed = [(url, error) for url, _, error in results if error]
    for url, error in failed:
        print(f"Nem elérhető forrás: {url} ({error})")

    candidates = collect(results, items, known_feeds, migrating, build_filter(config),
                         config["max_per_feed"], now, today, official)
    # Ha túl sok a hír, a legfrissebbek mennek ki; a többi a következő futásra marad.
    candidates.sort(key=lambda p: p["time"], reverse=True)
    posts = sorted(candidates[:config["max_per_run"]], key=lambda p: p["time"])
    print(f"Források: {len(feeds) - len(failed)}/{len(feeds)} | új hír: {len(candidates)} | "
          f"most kimegy: {len(posts)}")

    if dry_run:
        for post in posts:
            print(f"  {post['title']}\n    {post['link']}")
        return 0

    # Csak a sikeresen elért forrás számít ismertnek.
    known_feeds = (known_feeds | {u for u, _, e in results if not e}) & set(feeds)
    sent, problem = 0, None
    try:
        with requests.Session() as session:
            for post in posts:
                accepted = send(session, webhook, post)
                items[post["key"]] = today
                sent += accepted
    except DiscordError as error:
        problem = str(error)
    finally:
        save_state(items, known_feeds, today)

    print(f"Elküldve: {sent}/{len(posts)}")
    if problem:
        print(f"::error::Discord: {problem}")
        return 1
    if len(failed) == len(feeds):
        print("::error::Egyik forrás sem volt elérhető")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
