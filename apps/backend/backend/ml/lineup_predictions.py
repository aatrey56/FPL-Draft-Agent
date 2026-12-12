"""Predicted line-up snapshots and their accuracy against the real team sheets.

Phase 4 (news gatherer) needs to know which outlets' team news is worth
trusting. A predicted XI is the most checkable thing an outlet publishes:
take a snapshot before the lineup lock, then score it against the official
XI the fetcher already stores (``raw/<season>/gw/<N>/squads.json``, the
pulse team sheets ~1h before kickoff).

* ``ingest`` — turns a raw snapshot (outlet names as written, collected by a
  person or a Claude read of the page) into FPL element ids:
  ``data/derived/<season>/predictions/gw<N>/<source>.json``. Club names map
  to bootstrap teams; player names map within that club by accent- and
  case-insensitive match on web name, full name or surname, then on a unique
  surname/token. Anything unmatched is kept and listed, never guessed.
* ``score`` — per source, club and gameweek: how many of the 11 predicted
  starters started (``hits``), out of the predicted players that matched an
  id. A club whose team sheet is missing or partial (``full`` false) is not
  scored. Writes ``predictions/score.json`` and prints the table.

Only derived facts are stored (source, URL, timestamps, player ids, the
names that did not match) — never an outlet's article text. Personal use,
one read per source per gameweek. No network: snapshots arrive as files.

Run: ``python -m backend.ml.lineup_predictions ingest --gw 15 --raw <file>``
then ``python -m backend.ml.lineup_predictions score``.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any

from backend.ml import jsonutil, paths

logger = logging.getLogger(__name__)

PREDICTIONS_DIR = "predictions"
XI_SIZE = 11
# Outlet spellings of club names that the bootstrap's name / short name miss.
CLUB_ALIASES = {
    "manchester city": "MCI", "man city": "MCI", "manchester united": "MUN",
    "man united": "MUN", "man utd": "MUN", "tottenham": "TOT", "tottenham hotspur": "TOT",
    "spurs": "TOT", "nottingham forest": "NFO", "nott'm forest": "NFO", "forest": "NFO",
    "newcastle united": "NEW", "wolves": "WOL", "wolverhampton": "WOL",
    "brighton and hove albion": "BHA", "brighton & hove albion": "BHA",
    "leeds united": "LEE", "hull": "HUL", "ipswich": "IPS", "coventry": "COV",
    "west ham united": "WHU", "west ham": "WHU", "afc bournemouth": "BOU",
}


# Letters NFKD does not decompose to ASCII (they would otherwise be dropped).
_TRANSLITERATE = str.maketrans({"ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "ß": "ss", "ı": "i",
                                "đ": "d", "Đ": "D", "ł": "l", "Ł": "L", "þ": "th", "ð": "d"})


def _norm(text: str) -> str:
    """Lower-case, accents stripped, punctuation to spaces, single-spaced.

    "Surname (First)" is reordered to "First Surname".
    """
    text = re.sub(r"^\s*([^()]+?)\s*\(([^()]+)\)\s*$", r"\2 \1", str(text))
    plain = unicodedata.normalize("NFKD", text.translate(_TRANSLITERATE))
    plain = plain.encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", plain.lower()).strip()


def club_index(bootstrap: dict) -> dict[str, int]:
    """Normalised club name / short name / alias -> team id."""
    teams = bootstrap.get("teams") or []
    index = {}
    by_short = {t["short_name"]: t["id"] for t in teams}
    for team in teams:
        index[_norm(team["name"])] = team["id"]
        index[_norm(team["short_name"])] = team["id"]
    for alias, short in CLUB_ALIASES.items():
        if short in by_short:
            index[_norm(alias)] = by_short[short]
    return index


def match_player(name: str, roster: list[dict]) -> int | None:
    """The element id in ``roster`` (one club's elements) that ``name`` means.

    Stages, strongest first: web name; full "first second" name (also with
    spaces removed, so "Jay da Silva" finds "Dasilva"); then the weaker
    stages (every word of a multi-word name among his full-name words, so
    "Bruno Guimarães" finds "Bruno Guimarães Rodriguez Moura"; surname; the whole name as one token of
    the full name; the name's last token against web names and surnames; any
    of the name's tokens as a web name). The first stage with exactly one
    hit decides. A stage with more than one hit means the name is
    ambiguous: matching stops and returns None rather than letting a weaker
    stage pick one. In the weaker stages every other token of the name must
    also fit the candidate (be one of his name tokens, or an initial of one),
    so "Matty Longstaff" never becomes Sean Longstaff. None when nothing fits.
    """
    key = _norm(name)
    if not key:
        return None
    words = key.split()

    def full(e):
        return _norm(f"{e.get('first_name', '')} {e.get('second_name', '')}")

    def web(e):
        return _norm(e.get("web_name", ""))

    def surname(e):
        tokens = _norm(e.get("second_name", "")).split()
        return tokens[-1] if tokens else ""

    def squash(text: str) -> str:
        return text.replace(" ", "")

    def compatible(e) -> bool:
        known = set(full(e).split()) | set(web(e).split())
        return all(w in known or (len(w) == 1 and any(k.startswith(w) for k in known))
                   for w in words)

    last = words[-1]
    tokens = [t for t in words if len(t) > 3]
    strong = (lambda e: web(e) == key,
              lambda e: full(e) == key,
              lambda e: squash(full(e)) == squash(key))
    weak = (lambda e: len(words) > 1 and set(words) <= set(full(e).split()),
            lambda e: surname(e) == key,
            lambda e: key in full(e).split() and len(key) > 3,
            lambda e: web(e).split()[-1:] == [last] or surname(e) == last,
            lambda e: web(e) in tokens)
    for stage, checked in [*((p, False) for p in strong), *((p, True) for p in weak)]:
        hits = [e["id"] for e in roster if stage(e) and (not checked or compatible(e))]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return None                     # ambiguous: never let a weaker stage choose
    return None


def ingest(raw: dict, bootstrap: dict) -> list[dict[str, Any]]:
    """One normalised snapshot per source in ``raw`` (see module docstring)."""
    clubs = club_index(bootstrap)
    rosters: dict[int, list[dict]] = {}
    for element in bootstrap.get("elements") or []:
        rosters.setdefault(element["team"], []).append(element)
    out = []
    for source in raw.get("sources") or []:
        predicted, unmatched_clubs, invalid_clubs = {}, [], []
        for club_name, club in (source.get("clubs") or {}).items():
            team = clubs.get(_norm(club_name))
            if team is None:
                unmatched_clubs.append(club_name)
                continue
            xi = club.get("xi") if isinstance(club, dict) else None
            if xi is None or xi == []:
                predicted[str(team)] = {"xi": [], "unmatched": [], "listed": 0}
                continue
            if not isinstance(xi, list) or not all(isinstance(n, str) for n in xi):
                invalid_clubs.append(club_name)      # not an XI: a string, mixed types, ...
                continue
            names = [n for n in xi if n.strip()]
            if len(names) > XI_SIZE:                 # a squad, not an XI (blanks don't count)
                invalid_clubs.append(club_name)
                continue
            ids, missed = [], []
            for name in names:
                element = match_player(name, rosters.get(team, []))
                (ids if element is not None else missed).append(element if element else name)
            predicted[str(team)] = {"xi": ids, "unmatched": missed, "listed": len(names)}
        out.append({"source": source.get("source"), "url": source.get("url"),
                    "published": source.get("published"), "fetched_utc": source.get("fetched_utc"),
                    "gw": raw.get("gw"), "clubs": predicted,
                    "unmatched_clubs": unmatched_clubs, "invalid_clubs": invalid_clubs})
    return out


def _slug(source: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(source).lower()).strip("-") or "source"


def actual_xis(squads: dict) -> dict[str, dict[str, Any]]:
    """team short name -> {"xi": set of ids, "full": bool} from a squads.json.

    ``full`` follows the fetcher's ``pulse.Sheet.isFull``: the flag, or 11
    matched starters (sheets cached before the flag existed). A club with two
    fixtures in the gameweek (a double) is left out: a single predicted XI
    cannot be scored against two team sheets without knowing which match it
    meant.
    """
    out: dict[str, dict[str, Any]] = {}
    seen: dict[str, int] = {}
    for fixture in squads.get("fixtures") or []:
        for short, sheet in (fixture.get("sheets") or {}).items():
            seen[short] = seen.get(short, 0) + 1
            if sheet and sheet.get("xi"):
                xi = set(sheet["xi"])
                out[short] = {"xi": xi, "full": bool(sheet.get("full")) or len(xi) == XI_SIZE}
    return {short: sheet for short, sheet in out.items() if seen[short] == 1}


def score_snapshot(snapshot: dict, squads: dict, bootstrap: dict) -> list[dict[str, Any]]:
    """Rows of (source, gw, club, predicted, hits, unmatched) for one snapshot."""
    short = {t["id"]: t["short_name"] for t in bootstrap.get("teams") or []}
    actual = actual_xis(squads)
    rows = []
    for team, club in snapshot["clubs"].items():
        sheet = actual.get(short.get(int(team)))
        if sheet is None or not sheet["full"]:
            continue
        rows.append({"source": snapshot["source"], "gw": snapshot["gw"],
                     "club": short.get(int(team)), "predicted": len(club["xi"]),
                     "hits": len(set(club["xi"]) & sheet["xi"]),
                     "unmatched": len(club["unmatched"])})
    return rows


def summarise(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per source: clubs scored, mean starters right per XI, mean wrong per XI.

    Wrong = 11 - hits, so an unmatched name counts as wrong (pessimistic:
    a matching gap is the outlet's problem only if it named the player
    ambiguously; check ``unmatched`` before trusting a low score).
    """
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        entry = out.setdefault(row["source"], {"clubs": 0, "hits": 0, "unmatched": 0})
        entry["clubs"] += 1
        entry["hits"] += row["hits"]
        entry["unmatched"] += row["unmatched"]
    for entry in out.values():
        entry["mean_hits"] = round(entry["hits"] / entry["clubs"], 2)
        entry["mean_wrong"] = round(XI_SIZE - entry["mean_hits"], 2)
    return out


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Predicted line-up snapshots and accuracy")
    parser.add_argument("command", choices=("ingest", "score"))
    parser.add_argument("--season", default="2026-27")
    parser.add_argument("--data-root", type=Path, default=None)
    parser.add_argument("--gw", type=int, help="ingest: the gameweek the snapshot predicts")
    parser.add_argument("--raw", type=Path, help="ingest: raw snapshot JSON")
    args = parser.parse_args(argv)
    raw_root = paths.raw_root(args.season, args.data_root)
    base = paths.derived_root(args.season, args.data_root) / PREDICTIONS_DIR
    bootstrap = json.loads((raw_root / "bootstrap/bootstrap-static.json").read_text(encoding="utf-8"))
    if args.command == "ingest":
        if args.gw is None or args.raw is None:
            parser.error("ingest needs --gw and --raw")
        raw = json.loads(args.raw.read_text(encoding="utf-8"))
        raw["gw"] = args.gw
        for snapshot in ingest(raw, bootstrap):
            out = base / f"gw{args.gw}" / f"{_slug(snapshot['source'])}.json"
            jsonutil.write_atomic(out, jsonutil.dumps_strict(snapshot, indent=1) + "\n")
            missed = sum(len(c["unmatched"]) for c in snapshot["clubs"].values())
            print(f"{snapshot['source']}: {len(snapshot['clubs'])} clubs, "
                  f"{missed} unmatched names, {snapshot['unmatched_clubs'] or 'all clubs matched'} -> {out}")
        return 0
    rows = []
    for gw_dir in sorted(base.glob("gw*")):
        squads_path = raw_root / "gw" / gw_dir.name[2:] / "squads.json"
        if not squads_path.exists():
            logger.info("%s: no team sheets yet; not scored", gw_dir.name)
            continue
        squads = json.loads(squads_path.read_text(encoding="utf-8"))
        for path in sorted(gw_dir.glob("*.json")):
            rows += score_snapshot(json.loads(path.read_text(encoding="utf-8")), squads, bootstrap)
    summary = summarise(rows)
    jsonutil.write_atomic(base / "score.json",
                          jsonutil.dumps_strict({"summary": summary, "rows": rows}, indent=1) + "\n")
    for source, entry in sorted(summary.items(), key=lambda kv: kv[1]["mean_wrong"]):
        print(f"{source:<28} clubs {entry['clubs']:>3}  right/11 {entry['mean_hits']:>5}  "
              f"wrong/11 {entry['mean_wrong']:>5}  unmatched {entry['unmatched']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
