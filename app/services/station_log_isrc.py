"""Enrich the station log without holding up DJ submissions."""
from collections import defaultdict
from datetime import datetime, timedelta
import json
import re
import time
import unicodedata

import requests
from flask import current_app

from app.models import StationLogAiring, StationLogSubmission, db
from app.services.library.music_search import read_existing_music_index
from app.services.runtime_state import locked_state


def track_key(title, artist):
    return tuple(" ".join(unicodedata.normalize("NFKC", value or "").casefold().split())
                 for value in (title, artist))


def normalize_isrc(value):
    code = re.sub(r"[\s-]", "", str(value or "")).upper()
    return code if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", code) else None


def musicbrainz_isrc(title, artist, user_agent):
    def phrase(value):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    response = requests.get(
        "https://musicbrainz.org/ws/2/recording",
        params={"query": f"recording:{phrase(title)} AND artist:{phrase(artist)}", "fmt": "json", "limit": 25},
        headers={"User-Agent": user_agent}, timeout=(2, 4),
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("count", 0) > 25:
        return None
    matches = []
    for item in payload.get("recordings", []):
        credit = "".join((part.get("name") or part.get("artist", {}).get("name") or "")
                         + part.get("joinphrase", "") for part in item.get("artist-credit", []))
        if track_key(item.get("title"), credit) == track_key(title, artist):
            matches.append(item)
    if len(matches) != 1:
        return None
    codes = {code for value in matches[0].get("isrcs", []) if (code := normalize_isrc(value))}
    return next(iter(codes)) if len(codes) == 1 else None


def enrich_recent_submissions():
    """Update recent playlist rows in place and keep successful/missed lookups cached."""
    now = time.time()
    cutoff = datetime.utcnow() - timedelta(days=30)
    latest = db.session.query(db.func.max(StationLogSubmission.id)).group_by(StationLogSubmission.airing_id)
    submissions = StationLogSubmission.query.filter(
        StationLogSubmission.submitted_at >= cutoff, StationLogSubmission.id.in_(latest)
    ).order_by(StationLogSubmission.id).all()
    pending = []
    for submission in submissions:
        for index, row in enumerate(submission.entries):
            if row.get("entry_type") == "music" and not row.get("isrc"):
                key = track_key(row.get("title"), row.get("artist"))
                if all(key):
                    pending.append((submission, index, row, key))
    if not pending:
        return

    keys = {key for _, _, _, key in pending}
    library = defaultdict(set)
    for item in read_existing_music_index().get("files", {}).values():
        key = track_key(item.get("title"), item.get("artist"))
        if key in keys and (code := normalize_isrc(item.get("isrc"))):
            library[key].add(code)

    lookup_limit = 3
    user_agent = current_app.config.get("MUSICBRAINZ_USER_AGENT") or "RAMS (https://github.com/owlu985/RadioAdminSystem)"
    with locked_state("station-log-isrc") as state:
        cache = state.setdefault("matches", {})
        for key in list(cache):
            if cache[key]["expires"] <= now:
                del cache[key]
        for submission, index, row, key in pending:
            codes = library[key]
            if len(codes) > 1:
                continue
            cache_key = json.dumps(key, ensure_ascii=False)
            match = cache.get(cache_key)
            if not codes and match is None and lookup_limit and time.time() >= state.get("request_after", 0):
                try:
                    code = musicbrainz_isrc(row["title"], row["artist"], user_agent)
                except (requests.RequestException, ValueError):
                    state["request_after"] = time.time() + 60
                else:
                    match = cache[cache_key] = {"code": code, "expires": now + 30 * 86400}
                    state["request_after"] = time.time() + 1.1
                    lookup_limit -= 1
                    if lookup_limit:
                        time.sleep(1.1)
            code = next(iter(codes)) if codes else (match or {}).get("code")
            if code:
                entries = list(submission.entries)
                entries[index] = dict(row, isrc=code, isrc_source="WLMC library" if codes else "MusicBrainz")
                submission.entries = entries
                airing = db.session.get(StationLogAiring, submission.airing_id)
                airing.updated_at = datetime.utcnow()
        db.session.commit()
