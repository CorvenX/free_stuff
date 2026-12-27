#!/usr/bin/env python3
"""Check Steam and Epic Games for paid games that are temporarily free.

  free_games.py              list current freebies, desktop-notify about new ones
  free_games.py --no-notify  only list them (doesn't mark anything as seen)
  free_games.py --install    check every hour with a systemd user timer
  free_games.py --uninstall  remove that timer
"""
import argparse
import html
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

EPIC_URL = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
STEAM_URL = "https://store.steampowered.com/search/results/"
HOME = Path.home()
STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state") / "free-games/seen.json"
UNITS = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "systemd/user"


def get_json(url, params):
    req = urllib.request.Request(
        f"{url}?{urllib.parse.urlencode(params)}",
        headers={"User-Agent": "Mozilla/5.0 (free-games-checker)"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def epic_link(game):
    mappings = (game.get("offerMappings") or []) + (
        (game.get("catalogNs") or {}).get("mappings") or [])
    slugs = [m.get("pageSlug") for m in mappings] + [game.get("productSlug")]
    for slug in slugs:
        if slug and slug != "[]":  # Epic really does send the string "[]"
            return "https://store.epicgames.com/p/" + slug.removesuffix("/home")
    return "https://store.epicgames.com/free-games"


def parse_epic(data, now):
    deals = []
    for game in data["data"]["Catalog"]["searchStore"]["elements"]:
        groups = (game.get("promotions") or {}).get("promotionalOffers") or []
        for offer in (o for g in groups for o in g["promotionalOffers"]):
            # discountPercentage is the percentage you still pay: 0 means free.
            if offer["discountSetting"]["discountPercentage"] != 0:
                continue
            start = datetime.fromisoformat(offer["startDate"])
            end = datetime.fromisoformat(offer["endDate"]) if offer.get("endDate") else None
            if start <= now and (end is None or now < end):
                deals.append({
                    "key": f"epic:{game['id']}:{offer['startDate']}",
                    "store": "Epic",
                    "title": game["title"],
                    "url": epic_link(game),
                    "until": end.astimezone().strftime("%a %d %b %H:%M") if end else None,
                })
                break
    return deals


def parse_steam(page):
    """Return (number of rows, deals) for one page of search results."""
    rows = re.findall(r'<a\s[^>]*?href="[^"]*".*?</a>', page, re.S)
    deals = []
    for row in rows:
        # The search also returns merely discounted items, so insist on -100%.
        if 'data-discount="100"' not in row:
            continue
        url = html.unescape(re.search(r'href="([^"]*)"', row)[1]).split("?")[0]
        title = html.unescape(re.search(r'class="title">(.*?)</span>', row, re.S)[1]).strip()
        item = re.search(r'data-ds-itemkey="([^"]+)"', row)
        deals.append({
            "key": f"steam:{item[1] if item else url}",
            "store": "Steam", "title": title, "url": url, "until": None,
        })
    return len(rows), deals


def check_epic(country):
    data = get_json(EPIC_URL, {"locale": "en-US", "country": country, "allowCountries": country})
    return parse_epic(data, datetime.now(timezone.utc))


def check_steam(country):
    deals, start = [], 0
    while True:
        data = get_json(STEAM_URL, {
            "query": "", "start": start, "count": 100, "maxprice": "free",
            "specials": 1, "infinite": 1, "cc": country.lower(), "l": "english"})
        if data.get("success") != 1:
            raise RuntimeError("Steam search reported failure")
        count, found = parse_steam(data["results_html"])
        deals += found
        start += count
        if start >= data["total_count"]:
            return deals
        if not count:
            raise RuntimeError("no rows recognised; Steam's page layout may have changed")


def notify(deal):
    body = deal["url"] + (f"\nFree until {deal['until']}" if deal["until"] else "")
    try:
        subprocess.run(
            ["notify-send", "--app-name=Free games", "--icon=applications-games", "--",
             f"Free on {deal['store']}: {deal['title']}", html.escape(body)],
            check=True, timeout=15)
        return True
    except (OSError, subprocess.SubprocessError) as err:
        print(f"Could not send notification: {err}", file=sys.stderr)
        return False


def load_seen():
    try:
        return set(json.loads(STATE.read_text()))
    except (FileNotFoundError, ValueError):
        return set()


def save_seen(seen):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(seen), indent=2))
    tmp.replace(STATE)


def run(country, send):
    seen, failed = load_seen(), False
    for store, check in (("epic", check_epic), ("steam", check_steam)):
        try:
            deals = check(country)
        except Exception as err:  # one store being down mustn't hide the other
            print(f"{store.title()} check failed: {err!r}", file=sys.stderr)
            failed = True
            continue
        print(f"{store.title()}: {len(deals) or 'nothing'} free right now")
        for deal in deals:
            until = f"  (until {deal['until']})" if deal["until"] else ""
            print(f"  {deal['title']}{until}\n    {deal['url']}")
        if send:
            keys = {d["key"] for d in deals}
            # Forget expired deals, so a repeat giveaway notifies again.
            seen = {k for k in seen if not k.startswith(store + ":") or k in keys}
            seen |= {d["key"] for d in deals if d["key"] not in seen and notify(d)}
    if send:
        save_seen(seen)
    return 1 if failed else 0


def systemctl(*args):
    subprocess.run(["systemctl", "--user", *args], check=True)


def install(country):
    UNITS.mkdir(parents=True, exist_ok=True)
    script = str(Path(__file__).resolve()).replace("%", "%%")
    (UNITS / "free-games.service").write_text(f"""[Unit]
Description=Check Steam and Epic for free games

[Service]
Type=oneshot
ExecStart=/usr/bin/env python3 "{script}" --country {country}
""")
    (UNITS / "free-games.timer").write_text("""[Unit]
Description=Check for free games every hour

[Timer]
OnStartupSec=2min
OnCalendar=hourly
RandomizedDelaySec=5min
Persistent=true

[Install]
WantedBy=timers.target
""")
    systemctl("daemon-reload")
    systemctl("enable", "--now", "free-games.timer")
    print("Installed: checking every hour. Logs: journalctl --user -u free-games")


def uninstall():
    if (UNITS / "free-games.timer").exists():
        systemctl("disable", "--now", "free-games.timer")
    for name in ("free-games.timer", "free-games.service"):
        (UNITS / name).unlink(missing_ok=True)
    systemctl("daemon-reload")
    print("Timer removed.")


def country_code(value):
    if not re.fullmatch(r"[A-Za-z]{2}", value):
        raise argparse.ArgumentTypeError("use a two-letter code, e.g. US or GB")
    return value.upper()


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--country", type=country_code, default="US",
                        help="store region, two-letter code (default: US)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--no-notify", action="store_true")
    mode.add_argument("--install", action="store_true")
    mode.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()
    if args.install:
        return install(args.country)
    if args.uninstall:
        return uninstall()
    return run(args.country, not args.no_notify)


if __name__ == "__main__":
    sys.exit(main())
