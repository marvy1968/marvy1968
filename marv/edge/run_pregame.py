"""Pregame edge scan (paper): sharp-book consensus from The Odds API vs Kalshi / Polymarket game-winner prices.

python -m marv edge pregame --sport nba [--hours 24] [--dry-run]
  1. Odds API h2h odds for the sport, regions us + eu (2 credits per call), every book it returns (Pinnacle is in eu)
  2. per game: devigged sharp consensus (marv.edge.pregame.consensus); thin consensus (no sharp book) -> skipped
  3. Kalshi KX<league>GAME contracts (YES and NO) and Polymarket moneyline outcomes for the same game
  4. pregame.evaluate -> buy / post / skip per contract; every record -> state/edge/pregame.jsonl (fields for CLV)
Nothing is ordered. Telegram only with --send.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from . import pregame as PG
from .. import exchange_paper as X

ODDS_SPORT = {"nba": "basketball_nba", "ncaab": "basketball_ncaab", "ncaaw": "basketball_wncaab",
              "nfl": "americanfootball_nfl", "cfb": "americanfootball_ncaaf", "nhl": "icehockey_nhl"}
KALSHI_LEAGUE = {**X.KALSHI_LEAGUE, "nfl": "NFL", "cfb": "NCAAF", "nhl": "NHL"}


def odds(api_key: str, sport: str) -> list[dict]:
    r = requests.get(f"https://api.the-odds-api.com/v4/sports/{ODDS_SPORT[sport]}/odds",
                     params={"apiKey": api_key, "regions": "us,eu", "markets": "h2h", "oddsFormat": "american"}, timeout=30)
    r.raise_for_status()
    return r.json()


def books_for(event: dict) -> dict[str, list[float]]:
    """{book: [home price, away price]} from an Odds API event (two-way h2h only)."""
    out = {}
    for b in event.get("bookmakers", []):
        for m in b.get("markets", []):
            if m.get("key") != "h2h":
                continue
            px = {o["name"]: o["price"] for o in m.get("outcomes", [])}
            if event["home_team"] in px and event["away_team"] in px and len(px) == 2:
                out[b["key"]] = [px[event["home_team"]], px[event["away_team"]]]
    return out


def exchange_quotes(sport: str, home: str, away: str, start: datetime) -> list[dict]:
    """Kalshi / Polymarket moneyline contracts as quotes on outcome 'home' / 'away'."""
    X.KALSHI_LEAGUE.update(KALSHI_LEAGUE)  # game-winner series for nfl / cfb / nhl too (read-only use)
    contracts = []
    for fetch in (X.kalshi_game, X.pm_game):
        try:
            contracts += [c for c in fetch(sport, home, away, start) if c["kind"] == "ml"]
        except Exception:
            continue
    out = []
    for c in contracts:
        team_home = X._is_home(c["team"], home, away)
        wins_home = team_home if c["direction"] != "not" else not team_home  # Kalshi NO on a team = the other team
        out.append({"venue": c["venue"], "outcome": "home" if wins_home else "away", "bid": c["bid"], "ask": c["ask"],
                    "ref": c["id"], "title": c["title"]})
    return out


def scan(settings, sport: str, hours: float = 24, dry_run: bool = True, cfg: PG.Config = PG.Config()) -> list[dict]:
    now = datetime.now(timezone.utc)
    recs = []
    for ev in odds(settings.odds_api_key, sport):
        start = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
        if not now < start <= now + timedelta(hours=hours):
            continue
        quotes = exchange_quotes(sport, ev["home_team"], ev["away_team"], start)
        if not quotes:
            continue
        for r in PG.evaluate(["home", "away"], books_for(ev), quotes, cfg=cfg):
            r.update(sport=sport, game=f"{ev['away_team']} @ {ev['home_team']}", start=ev["commence_time"],
                     event_id=ev["id"], team=ev["home_team"] if r["outcome"] == "home" else ev["away_team"])
            recs.append(r)
    if not dry_run:
        PG.log(Path(settings.state_dir) / "edge" / "pregame.jsonl", recs)
    return recs


def text(recs: list[dict]) -> str:
    acts = [r for r in recs if r["decision"] in ("buy", "post")]
    lines = [f"📐 <b>PREGAME EDGE (paper)</b> · {len(acts)} of {len(recs)} contracts"]
    for r in sorted(acts, key=lambda r: -r.get("edge", 0))[:10]:
        verb = "take" if r["decision"] == "buy" else "rest a bid at"
        lines.append(f"• {r['venue'].title()}: {r['team']} ({r['game']}) {verb} {r['price'] * 100:.0f}¢ · fair "
                     f"{r['fair']:.0%} · edge {r['edge'] * 100:+.1f}¢ · stake ${r.get('stake', 0):.0f}")
    lines.append("<i>Fair = devigged sharp-book consensus. Paper only; judged by closing-line value.</i>")
    return "\n".join(lines)
