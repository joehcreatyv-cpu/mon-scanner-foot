import os
import json
import math
import time
import base64
import requests
from datetime import datetime, timedelta, timezone
from flask import Flask, render_template, jsonify, request
from google import genai
from google.genai import types

app = Flask(__name__)

# ==========================================
# CONFIGURATION FOOTBALL-DATA.ORG + API-NINJAS GLOBAL + MOTEUR IA
# ==========================================

FOOTBALL_DATA_API_KEY = os.environ.get(
    "FOOTBALL_DATA_API_KEY",
    os.environ.get("FD_API_KEY", "6a7f0cc1d0594fe48481f70b3dc9cfe7")
).strip()
FOOTBALL_DATA_BASE_URL = os.environ.get(
    "FOOTBALL_DATA_BASE_URL",
    "https://api.football-data.org/v4"
).rstrip("/")

NINJAS_API_KEY = os.environ.get(
    "NINJAS_API_KEY",
    os.environ.get("API_NINJAS_KEY", "PBm8FZ8AnSFj30Wjp5Z4LJDclsw7aDxESgMzdgqJ")
).strip()
NINJAS_BASE_URL = os.environ.get(
    "NINJAS_BASE_URL",
    "https://api.api-ninjas.com/v1"
).rstrip("/")

# Fenêtre par défaut en heures (48h pour inclure les ligues majeures de demain dès maintenant)
DEFAULT_SCAN_HOURS = int(os.environ.get("DEFAULT_SCAN_HOURS", "48"))
EXTENDED_SCAN_HOURS = int(os.environ.get("EXTENDED_SCAN_HOURS", "72"))

GLOBAL_SECONDARY_SPORTS = (
    "BASKETBALL",
    "HOCKEY",
    "BASEBALL",
    "AMERICAN_FOOTBALL",
    "NBA",
    "NHL",
    "MLB",
    "NFL",
)

SPORT_LEAGUE_BAR = [
    {"key": "ALL", "label": "Toutes les ligues", "sport": "MULTI"},
    {"key": "FOOTBALL", "label": "Football", "sport": "FOOTBALL"},
    {"key": "BASKETBALL", "label": "Basket (Global)", "sport": "BASKETBALL"},
    {"key": "NBA", "label": "NBA", "sport": "NBA"},
    {"key": "HOCKEY", "label": "Hockey (Global)", "sport": "HOCKEY"},
    {"key": "NHL", "label": "NHL", "sport": "NHL"},
    {"key": "NFL", "label": "NFL", "sport": "NFL"},
    {"key": "MLB", "label": "MLB", "sport": "MLB"},
]

# Liste prioritaire Football-Data.org (généralement accessibles en Free / Paid Tier)
PRIORITY_FD_COMPETITIONS = [
    "PL",    # Premier League (Angleterre)
    "PD",    # La Liga (Espagne)
    "SA",    # Serie A (Italie)
    "BL1",   # Bundesliga (Allemagne)
    "FL1",   # Ligue 1 (France)
    "DED",   # Eredivisie (Pays-Bas)
    "PPL",   # Primeira Liga (Portugal)
    "CL",    # UEFA Champions League
    "ELC",   # Championship (Angleterre D2)
    "BSA",   # Brasileirão Série A (Brésil)
    "EC",    # UEFA European Championship
    "WC",    # FIFA World Cup
    "CLI",   # Copa Libertadores
    "EL",    # UEFA Europa League
    "ECL",   # UEFA Conference League
    "BEL1",  # Jupiler Pro League (Belgique)
    "SCO1",  # Scottish Premiership (Écosse)
    "TUR1",  # Süper Lig (Turquie)
    "GRC1",  # Super League (Grèce)
    "AUT1",  # Bundesliga (Autriche)
    "CHE1",  # Super League (Suisse)
    "DNK1",  # Superliga (Danemark)
    "NOR1",  # Eliteserien (Norvège)
    "SWE1",  # Allsvenskan (Suède)
    "POL1",  # Ekstraklasa (Pologne)
    "CZE1",  # First League (Tchéquie)
    "MLS",   # Major League Soccer (USA)
    "ARG1",  # Liga Profesional (Argentine)
    "MEX1",  # Liga MX (Mexique)
    "JPN1",  # J1 League (Japon)
]

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

ai_client = None
if GEMINI_API_KEY:
    try:
        ai_client = genai.Client(api_key=GEMINI_API_KEY)
    except Exception as e:
        print(f"[AI INIT WARN] {e}")
        ai_client = None

IMAGE_MODELS = (
    os.environ.get("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image"),
    "gemini-nano-banana-2.1",
    "gemini-3-pro-image",
)

# Caches mémoire avec TTL
COMPETITIONS_CACHE = None
COMPETITIONS_CACHE_UNTIL = 0.0

FD_MATCHES_CACHE = {}
FD_CACHE_UNTIL = {}
FD_RATE_LIMIT_UNTIL = 0.0

NINJAS_MATCHES_CACHE = {}
NINJAS_CACHE_UNTIL = {}
NINJAS_RATE_LIMIT_UNTIL = 0.0

STANDINGS_CACHE = {}
TEAM_FORM_CACHE = {}
H2H_CACHE = {}

CAROUSEL_3PLUS_CACHE = None
CAROUSEL_3PLUS_CACHE_UNTIL = 0.0

HISTORY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
HISTORY_FILE = os.path.join(HISTORY_DIR, "history_brief.json")
MEMORY_HISTORY_CACHE = []

# Structure dédiée aux absences clés par nom d'équipe exact de l'API
KEY_ABSENCES_DB = {
    # "Tottenham Hotspur FC": {
    #     "injured": ["Player A", "Player B"],
    #     "suspended": [],
    #     "missing": [],
    # }
}

# ==========================================
# UTILITAIRES & COUCHE RÉSEAU (FOOTBALL-DATA + API-NINJAS GLOBAL)
# ==========================================

def safe_int(val, default=0):
    try:
        if val is None or isinstance(val, bool):
            return default
        return int(float(val))
    except (ValueError, TypeError):
        return default

def safe_float(val, default=0.0):
    try:
        if val is None or isinstance(val, bool):
            return default
        res = float(val)
        return default if (math.isnan(res) or math.isinf(res)) else res
    except (ValueError, TypeError):
        return default

def parse_iso_utc(raw_str):
    if not raw_str:
        return None
    s = str(raw_str).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None

def _fd_headers():
    return {
        "X-Auth-Token": FOOTBALL_DATA_API_KEY,
        "Accept": "application/json",
    }

def _fd_get(path, params=None, timeout=10):
    """Wrapper HTTP sécurisé pour Football-Data.org v4 avec gestion du rate-limit (429)."""
    global FD_RATE_LIMIT_UNTIL
    if not FOOTBALL_DATA_API_KEY:
        return None

    now = time.time()
    if now < FD_RATE_LIMIT_UNTIL:
        return None

    url = f"{FOOTBALL_DATA_BASE_URL}/{path.lstrip('/')}"
    try:
        resp = requests.get(url, headers=_fd_headers(), params=params, timeout=timeout)
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 429:
            retry_after = safe_int(resp.headers.get("Retry-After"), 60)
            cooldown = max(15, min(180, retry_after))
            FD_RATE_LIMIT_UNTIL = time.time() + cooldown
            print(f"[FOOTBALL-DATA 429] Rate limit atteint -> cooldown {cooldown}s")
            return None
        print(f"[FOOTBALL-DATA HTTP {resp.status_code}] {path}")
        return None
    except requests.RequestException as e:
        print(f"[FOOTBALL-DATA REQ WARN] {path}: {e}")
        return None
    except Exception as e:
        print(f"[FOOTBALL-DATA ERR] {path}: {e}")
        return None

def _ninjas_headers():
    return {
        "X-Api-Key": NINJAS_API_KEY,
        "Accept": "application/json",
    }

def _ninjas_get(path, params=None, timeout=8):
    """Wrapper HTTP sécurisé pour API-Ninjas (global, hors football)."""
    global NINJAS_RATE_LIMIT_UNTIL
    if not NINJAS_API_KEY:
        return None

    now = time.time()
    if now < NINJAS_RATE_LIMIT_UNTIL:
        return None

    url = f"{NINJAS_BASE_URL}/{path.lstrip('/')}"
    try:
        resp = requests.get(url, headers=_ninjas_headers(), params=params, timeout=timeout)
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 429:
            retry_after = safe_int(resp.headers.get("Retry-After"), 30)
            cooldown = max(15, min(180, retry_after))
            NINJAS_RATE_LIMIT_UNTIL = time.time() + cooldown
            print(f"[NINJAS 429] Rate limit atteint -> cooldown {cooldown}s")
            return None
        print(f"[NINJAS HTTP {resp.status_code}] {path}")
        return None
    except requests.RequestException as e:
        print(f"[NINJAS REQ WARN] {path}: {e}")
        return None
    except Exception as e:
        print(f"[NINJAS ERR] {path}: {e}")
        return None

def _extract_team_name(obj, fallback=""):
    if isinstance(obj, dict):
        return str(obj.get("name") or obj.get("shortName") or obj.get("title") or fallback).strip()
    if isinstance(obj, str):
        return obj.strip()
    return fallback

def _normalize_ninjas_status(raw_status):
    s = str(raw_status or "").upper()
    if any(k in s for k in ("FINISH", "END", "FINAL", "FT", "AET", "PEN", "CLOSED")):
        return "FINISHED"
    if any(k in s for k in ("LIVE", "IN_PLAY", "IN_PROGRESS", "1H", "2H", "HT", "PROGRESS")):
        return "IN_PLAY"
    if "PAUS" in s:
        return "PAUSED"
    if "CANCEL" in s:
        return "CANCELLED"
    if "POSTPON" in s or "DELAY" in s:
        return "POSTPONED"
    return "SCHEDULED"

def _normalize_ninjas_utc(item):
    for key in ("start_time", "date", "utcDate", "utc_date", "startTime", "timestamp", "kickoff"):
        val = item.get(key)
        if isinstance(val, (int, float)):
            try:
                ts = float(val)
                if ts > 1e12:
                    ts /= 1000.0
                return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
            except Exception:
                pass
        elif isinstance(val, str) and val.strip():
            raw = val.strip()
            if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
                return f"{raw}T00:00:00+00:00"
            dt = parse_iso_utc(raw)
            return dt.isoformat() if dt else raw
    return ""

def normalize_ninjas_global_game(item, sport_key):
    """Normalise une rencontre API-Ninjas en préservant le pays et la ligue d'origine."""
    if not isinstance(item, dict):
        return None

    sport = str(sport_key or "OTHER").upper().strip()
    home_obj = item.get("home_team") if isinstance(item.get("home_team"), dict) else item.get("homeTeam")
    away_obj = item.get("away_team") if isinstance(item.get("away_team"), dict) else item.get("awayTeam")

    home_name = _extract_team_name(home_obj or item.get("home") or item.get("team1"))
    away_name = _extract_team_name(away_obj or item.get("away") or item.get("team2"))
    if not home_name or not away_name:
        return None

    hg = item.get("home_score") if item.get("home_score") is not None else item.get("home_points")
    ag = item.get("away_score") if item.get("away_score") is not None else item.get("away_points")
    if hg is None and isinstance(home_obj, dict):
        hg = home_obj.get("score") or home_obj.get("points")
    if ag is None and isinstance(away_obj, dict):
        ag = away_obj.get("score") or away_obj.get("points")

    country = str(
        item.get("country")
        or item.get("region")
        or (item.get("area") or {}).get("name")
        or "Global"
    ).strip()
    league_name = str(
        item.get("league")
        or item.get("competition")
        or item.get("tournament")
        or sport
    ).strip()

    utc_str = _normalize_ninjas_utc(item)
    match_id = item.get("game_id") or item.get("id") or f"ninjas-{sport}-{home_name}-{away_name}-{utc_str}"

    return {
        "id": match_id,
        "utcDate": utc_str,
        "status": _normalize_ninjas_status(item.get("status") or item.get("status_detail")),
        "area": {"name": country, "flag": str((item.get("area") or {}).get("flag") or "")},
        "competition": {"id": f"NINJAS_{sport}", "code": sport, "name": league_name, "type": "LEAGUE"},
        "homeTeam": {"id": f"{sport}_H_{home_name}", "name": home_name, "crest": ""},
        "awayTeam": {"id": f"{sport}_A_{away_name}", "name": away_name, "crest": ""},
        "score": {"fullTime": {"home": hg, "away": ag}},
        "_sport": sport,
        "_source": "api-ninjas",
    }

def fetch_ninjas_global_matches(date_from, date_to, sports=GLOBAL_SECONDARY_SPORTS):
    """API-Ninjas secondaire globale (hors Football-Data.org)."""
    global NINJAS_MATCHES_CACHE, NINJAS_CACHE_UNTIL
    if not NINJAS_API_KEY:
        return []

    start_day = date_from.astimezone(timezone.utc).date()
    end_day = date_to.astimezone(timezone.utc).date()
    requested = tuple(sorted(
        s.upper().strip() for s in (sports or GLOBAL_SECONDARY_SPORTS)
        if s.upper().strip() not in ("FOOTBALL", "SOCCER")
    ))
    if not requested:
        return []

    cache_key = (start_day.isoformat(), end_day.isoformat(), requested)
    now = time.time()
    if cache_key in NINJAS_MATCHES_CACHE and now < NINJAS_CACHE_UNTIL.get(cache_key, 0.0):
        return NINJAS_MATCHES_CACHE[cache_key]

    endpoints_by_sport = {
        "BASKETBALL": ("basketballgames", "nbagames"),
        "NBA": ("basketballgames", "nbagames"),
        "HOCKEY": ("hockeygames", "nhlgames"),
        "NHL": ("nhlgames", "hockeygames"),
        "BASEBALL": ("baseballgames", "mlbgames"),
        "MLB": ("mlbgames", "baseballgames"),
        "AMERICAN_FOOTBALL": ("nflgames",),
        "NFL": ("nflgames",),
    }

    normalized = []
    for sport in requested:
        payload = None
        for ep in endpoints_by_sport.get(sport, ()):
            params = {}
            if start_day == end_day:
                params["date"] = start_day.isoformat()
            if ep == "basketballgames" and sport == "NBA":
                params["league"] = "nba"
            payload = _ninjas_get(f"/{ep}", params=params or None)
            if payload is not None:
                break

        rows = payload if isinstance(payload, list) else (
            (payload or {}).get("games") or (payload or {}).get("matches") or (payload or {}).get("data") or []
        )
        for row in rows:
            norm = normalize_ninjas_global_game(row, sport)
            if not norm:
                continue
            dt = parse_iso_utc(norm.get("utcDate"))
            # Tolérance ±1 jour pour décalage UTC/EST
            if dt and not ((start_day - timedelta(days=1)) <= dt.date() <= (end_day + timedelta(days=1))):
                continue
            normalized.append(norm)

    print(f"[NINJAS GLOBAL] {len(normalized)} match(es) {requested} entre {start_day} et {end_day}")
    NINJAS_MATCHES_CACHE[cache_key] = normalized
    NINJAS_CACHE_UNTIL[cache_key] = time.time() + 900
    return normalized

def fetch_all_available_competitions(force_refresh=False):
    """Récupère dynamiquement TOUTES les ligues disponibles sur votre clé Football-Data.org."""
    global COMPETITIONS_CACHE, COMPETITIONS_CACHE_UNTIL
    now = time.time()
    if not force_refresh and COMPETITIONS_CACHE is not None and now < COMPETITIONS_CACHE_UNTIL:
        return COMPETITIONS_CACHE

    data = _fd_get("/competitions")
    comps = []
    if isinstance(data, dict) and isinstance(data.get("competitions"), list):
        for c in data["competitions"]:
            if not isinstance(c, dict):
                continue
            code = str(c.get("code") or "").strip()
            comps.append({
                "id": c.get("id"),
                "code": code,
                "name": str(c.get("name") or code or "Competition").strip(),
                "type": str(c.get("type") or "LEAGUE").upper(),
                "plan": str(c.get("plan") or ""),
                "area": str((c.get("area") or {}).get("name") or "International").strip(),
                "emblem": str(c.get("emblem") or ""),
            })
        print(f"[FOOTBALL-DATA] {len(comps)} compétition(s) disponible(s) détectée(s) via /v4/competitions")
    else:
        comps = [
            {"id": None, "code": code, "name": code, "type": "LEAGUE", "plan": "", "area": "International", "emblem": ""}
            for code in PRIORITY_FD_COMPETITIONS
        ]

    COMPETITIONS_CACHE = comps
    COMPETITIONS_CACHE_UNTIL = time.time() + 21600  # 6 heures
    return comps

def fetch_football_data_matches(date_from, date_to):
    """
    Récupère les matchs de TOUTES les ligues disponibles sur votre compte Football-Data.org
    via /v4/matches?dateFrom=YYYY-MM-DD&dateTo=YYYY-MM-DD (fenêtre 48h–72h pour inclure
    les ligues majeures européennes et sud-américaines du lendemain).
    """
    global FD_MATCHES_CACHE, FD_CACHE_UNTIL
    if not FOOTBALL_DATA_API_KEY:
        print("[FOOTBALL-DATA WARN] FOOTBALL_DATA_API_KEY manquante.")
        return []

    start_day = date_from.astimezone(timezone.utc).date()
    end_day = date_to.astimezone(timezone.utc).date()
    cache_key = (start_day.isoformat(), end_day.isoformat())

    now = time.time()
    if cache_key in FD_MATCHES_CACHE and now < FD_CACHE_UNTIL.get(cache_key, 0.0):
        return FD_MATCHES_CACHE[cache_key]

    by_id = {}
    payload = _fd_get(
        "/matches",
        params={
            "dateFrom": start_day.isoformat(),
            "dateTo": end_day.isoformat(),
        },
        timeout=12,
    )

    if isinstance(payload, dict) and isinstance(payload.get("matches"), list):
        for m in payload["matches"]:
            if not isinstance(m, dict):
                continue
            mid = m.get("id")
            if mid is None:
                continue
            m["_sport"] = "FOOTBALL"
            m["_source"] = "football-data"
            by_id[mid] = m

    # Vérifie la liste des compétitions prioritaires : si certaines ligues ouvertes ne sont
    # pas encore apparues dans /v4/matches, complète via /v4/matches?competitions=...
    present_codes = {
        str((m.get("competition") or {}).get("code") or "").upper()
        for m in by_id.values()
    }
    available_codes = {
        str(c.get("code") or "").upper()
        for c in fetch_all_available_competitions()
        if c.get("code")
    }
    missing_priority = [
        code for code in PRIORITY_FD_COMPETITIONS
        if code in available_codes and code not in present_codes
    ]
    if missing_priority:
        extra_payload = _fd_get(
            "/matches",
            params={
                "dateFrom": start_day.isoformat(),
                "dateTo": end_day.isoformat(),
                "competitions": ",".join(missing_priority[:10]),
            },
            timeout=12,
        )
        if isinstance(extra_payload, dict) and isinstance(extra_payload.get("matches"), list):
            for m in extra_payload["matches"]:
                if not isinstance(m, dict):
                    continue
                mid = m.get("id")
                if mid is not None and mid not in by_id:
                    m["_sport"] = "FOOTBALL"
                    m["_source"] = "football-data"
                    by_id[mid] = m

    matches = list(by_id.values())
    print(
        f"[FOOTBALL-DATA] {len(matches)} match(es) récupéré(s) entre {start_day} et {end_day} "
        f"(ligues: {sorted({str((m.get('competition') or {}).get('code') or '') for m in matches})})"
    )
    FD_MATCHES_CACHE[cache_key] = matches
    FD_CACHE_UNTIL[cache_key] = time.time() + 900  # 15 minutes
    return matches

def fetch_matches_for_league_filter(date_from, date_to, league_filter="ALL"):
    """Orchestre Football-Data.org (Football) et API-Ninjas secondaire (Global)."""
    key = str(league_filter or "ALL").upper().strip()
    if key in ("FOOTBALL", "SOCCER"):
        return fetch_football_data_matches(date_from, date_to)
    if key in GLOBAL_SECONDARY_SPORTS:
        return fetch_ninjas_global_matches(date_from, date_to, sports=(key,))

    fd_matches = fetch_football_data_matches(date_from, date_to)
    ninjas_matches = fetch_ninjas_global_matches(date_from, date_to, sports=GLOBAL_SECONDARY_SPORTS)
    return list(fd_matches) + list(ninjas_matches)

def get_league_standings(competition_id):
    if not competition_id or isinstance(competition_id, str):
        return []

    now = time.time()
    cached = STANDINGS_CACHE.get(competition_id)
    if cached and now < cached[1]:
        return cached[0]

    data = _fd_get(f"/competitions/{competition_id}/standings")
    standings = data.get("standings", []) if isinstance(data, dict) else []
    STANDINGS_CACHE[competition_id] = (standings, time.time() + 3600)
    return standings

def get_team_recent_matches(team_id, limit=6):
    if not team_id or isinstance(team_id, str):
        return []

    now = time.time()
    cached = TEAM_FORM_CACHE.get(team_id)
    if cached and now < cached[1]:
        return cached[0]

    data = _fd_get(f"/teams/{team_id}/matches", params={"status": "FINISHED", "limit": limit})
    matches = data.get("matches", []) if isinstance(data, dict) else []
    TEAM_FORM_CACHE[team_id] = (matches, time.time() + 3600)
    return matches

def get_match_h2h(match_id):
    if not match_id or isinstance(match_id, str):
        return []

    now = time.time()
    cached = H2H_CACHE.get(match_id)
    if cached and now < cached[1]:
        return cached[0]

    data = _fd_get(f"/matches/{match_id}/head2head", params={"limit": 6})
    matches = data.get("matches", []) if isinstance(data, dict) else []
    H2H_CACHE[match_id] = (matches, time.time() + 7200)
    return matches

# ==========================================
# HISTORIQUE RÉSILIENT & AUTO-APPRENTISSAGE
# ==========================================

def load_history_store():
    global MEMORY_HISTORY_CACHE
    try:
        if os.path.exists(HISTORY_FILE):
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    MEMORY_HISTORY_CACHE = data
                    return list(data)
    except OSError as e:
        print(f"[HISTORY READ WARN - DISK] {e}")
    except Exception as e:
        print(f"[HISTORY LOAD WARN] {e}")
    return list(MEMORY_HISTORY_CACHE)

def save_history_store(records):
    global MEMORY_HISTORY_CACHE
    safe_records = (records or [])[-300:]
    MEMORY_HISTORY_CACHE = list(safe_records)
    try:
        os.makedirs(HISTORY_DIR, exist_ok=True)
        tmp_file = f"{HISTORY_FILE}.tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(safe_records, f, ensure_ascii=False, indent=2)
        os.replace(tmp_file, HISTORY_FILE)
    except OSError as e:
        print(f"[HISTORY WRITE WARN - READONLY/DISK] {e}")
    except Exception as e:
        print(f"[HISTORY SAVE WARN] {e}")

def evaluate_pick_outcome(prediction_label, home_goals, away_goals):
    if home_goals is None or away_goals is None:
        return "PENDING", None

    hg = safe_int(home_goals)
    ag = safe_int(away_goals)
    total_goals = hg + ag
    pred = str(prediction_label or "").lower()
    score_str = f"{hg} - {ag}"

    if "moins de 3.5" in pred or "under 3.5" in pred:
        return ("WIN" if total_goals < 3.5 else "LOSS"), score_str
    if "plus de 3.5" in pred or "over 3.5" in pred:
        return ("WIN" if total_goals > 3.5 else "LOSS"), score_str
    if "plus de 2.5" in pred or "over 2.5" in pred:
        return ("WIN" if total_goals > 2.5 else "LOSS"), score_str
    if "moins de 2.5" in pred or "under 2.5" in pred:
        return ("WIN" if total_goals < 2.5 else "LOSS"), score_str
    if "plus de 1.5" in pred or "over 1.5" in pred:
        return ("WIN" if total_goals > 1.5 else "LOSS"), score_str
    if "1x" in pred:
        return ("WIN" if hg >= ag else "LOSS"), score_str
    if "x2" in pred:
        return ("WIN" if ag >= hg else "LOSS"), score_str

    return "PENDING", score_str

class LearningFeedbackAgent:
    """Apprend des réussites et échecs passés par niveau de conviction."""
    def summarize_history(self, records):
        stats_by_conv = {
            "HIGH": {"label": "Je suis sûr", "wins": 0, "losses": 0, "pending": 0},
            "MEDIUM": {"label": "Je le sens bien", "wins": 0, "losses": 0, "pending": 0},
            "CAUTION": {"label": "Un petit doute", "wins": 0, "losses": 0, "pending": 0},
        }

        for r in (records or []):
            if not isinstance(r, dict):
                continue
            code = r.get("conviction_code") if r.get("conviction_code") in stats_by_conv else "CAUTION"
            outcome = r.get("outcome", "PENDING")
            if outcome == "WIN":
                stats_by_conv[code]["wins"] += 1
            elif outcome == "LOSS":
                stats_by_conv[code]["losses"] += 1
            else:
                stats_by_conv[code]["pending"] += 1

        total_wins = 0
        total_losses = 0
        for _, bucket in stats_by_conv.items():
            resolved = bucket["wins"] + bucket["losses"]
            bucket["win_rate"] = round((bucket["wins"] / resolved) * 100, 1) if resolved > 0 else None
            total_wins += bucket["wins"]
            total_losses += bucket["losses"]

        total_resolved = total_wins + total_losses
        global_win_rate = round((total_wins / total_resolved) * 100, 1) if total_resolved > 0 else None

        learned_adjustments = {}
        for code, bucket in stats_by_conv.items():
            rate = bucket["win_rate"]
            if rate is not None and (bucket["wins"] + bucket["losses"]) >= 5:
                if rate < 55.0:
                    learned_adjustments[code] = -3.0
                elif rate >= 75.0:
                    learned_adjustments[code] = 1.5
                else:
                    learned_adjustments[code] = 0.0
            else:
                learned_adjustments[code] = 0.0

        return {
            "total_tracked": len(records or []),
            "total_wins": total_wins,
            "total_losses": total_losses,
            "global_win_rate": global_win_rate,
            "by_conviction": stats_by_conv,
            "learned_adjustments": learned_adjustments
        }

learning_agent = LearningFeedbackAgent()

def record_and_resolve_history(raw_matches, main_matches):
    try:
        records = load_history_store()
        by_id = {str(r.get("id")): dict(r) for r in records if isinstance(r, dict) and r.get("id") is not None}

        for m in (raw_matches or []):
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "")
            if mid in by_id and str(m.get("status") or "") == "FINISHED":
                ft = ((m.get("score") or {}).get("fullTime") or {})
                outcome, final_score = evaluate_pick_outcome(
                    by_id[mid].get("prediction"),
                    ft.get("home"),
                    ft.get("away")
                )
                if outcome in ("WIN", "LOSS"):
                    by_id[mid]["outcome"] = outcome
                    by_id[mid]["final_score"] = final_score
                    by_id[mid]["status"] = "FINISHED"

        for item in (main_matches or []):
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "")
            if not mid:
                continue
            if mid not in by_id:
                by_id[mid] = {
                    "id": item.get("id"),
                    "sport": item.get("sport", "FOOTBALL"),
                    "home": item.get("home"),
                    "away": item.get("away"),
                    "league": item.get("league"),
                    "country": item.get("country"),
                    "time": item.get("time"),
                    "utc_date": item.get("utc_date"),
                    "prediction": item.get("prediction"),
                    "conviction_level": item.get("conviction_level"),
                    "conviction_code": item.get("conviction_code"),
                    "confidence": item.get("confidence"),
                    "exact_score": item.get("exact_score"),
                    "status": item.get("status", "SCHEDULED"),
                    "outcome": "PENDING",
                    "final_score": None,
                    "recorded_at": datetime.now(timezone.utc).isoformat()
                }

        updated_records = list(by_id.values())
        updated_records.sort(
            key=lambda x: str(x.get("utc_date") or x.get("recorded_at") or ""),
            reverse=True
        )
        save_history_store(updated_records)
        return updated_records, learning_agent.summarize_history(updated_records)
    except Exception as e:
        print(f"[HISTORY PIPELINE ERR] {e}")
        fallback = list(MEMORY_HISTORY_CACHE)
        return fallback, learning_agent.summarize_history(fallback)

# ==========================================
# EXTRACTION STATS & ABSENCES
# ==========================================

def extract_home_away_records(team_id, recent_matches, season_stats):
    home_played = 0
    home_wins = 0
    away_played = 0
    away_wins = 0
    recent_gf = 0
    recent_ga = 0

    for m in (recent_matches or []):
        if not isinstance(m, dict):
            continue
        score = m.get("score") or {}
        ft = score.get("fullTime") or {}
        hg, ag = ft.get("home"), ft.get("away")
        if hg is None or ag is None:
            continue

        hg_i = safe_int(hg)
        ag_i = safe_int(ag)
        is_home = (m.get("homeTeam") or {}).get("id") == team_id
        gf = hg_i if is_home else ag_i
        ga = ag_i if is_home else hg_i
        recent_gf += gf
        recent_ga += ga

        if is_home:
            home_played += 1
            if hg_i > ag_i:
                home_wins += 1
        else:
            away_played += 1
            if ag_i > hg_i:
                away_wins += 1

    season_gf = safe_int((season_stats or {}).get("goalsFor"), recent_gf)
    season_ga = safe_int((season_stats or {}).get("goalsAgainst"), recent_ga)

    return {
        "home_wins": home_wins,
        "home_played": home_played,
        "away_wins": away_wins,
        "away_played": away_played,
        "goals_scored": season_gf,
        "goals_conceded": season_ga,
        "recent_goals_scored": recent_gf,
        "recent_goals_conceded": recent_ga,
    }

def evaluate_absences(team_name, absences_db=KEY_ABSENCES_DB):
    info = (absences_db or {}).get(team_name) or {}
    injured = list(info.get("injured") or [])
    suspended = list(info.get("suspended") or [])
    missing = list(info.get("missing") or [])

    total_key_out = len(injured) + len(suspended) + len(missing)
    penalty = (len(injured) * 2.5) + (len(suspended) * 3.0) + (len(missing) * 1.5)

    parts = []
    if injured:
        parts.append(f"blessés clés : {', '.join(injured)}")
    if suspended:
        parts.append(f"suspendus clés : {', '.join(suspended)}")
    if missing:
        parts.append(f"manquants : {', '.join(missing)}")

    summary = f"{team_name} — " + " | ".join(parts) if parts else None
    return {
        "total_key_out": total_key_out,
        "penalty": min(15.0, penalty),
        "injured": injured,
        "suspended": suspended,
        "missing": missing,
        "summary": summary,
    }

# ==========================================
# SYSTÈME MULTI-AGENTS (MÉTHODE "LE BRIEF" — PLAFOND 98%)
# ==========================================

class FormAndPatternAgent:
    def analyze_team_form(self, team_id, team_name, season_stats):
        season_stats = season_stats or {}
        recent = get_team_recent_matches(team_id, limit=6)
        played = max(1, safe_int(season_stats.get("playedGames"), 1))
        season_gf = safe_int(season_stats.get("goalsFor"), 0) / played
        season_ga = safe_int(season_stats.get("goalsAgainst"), 0) / played

        sorted_recent = sorted(
            [m for m in (recent or []) if isinstance(m, dict)],
            key=lambda x: str(x.get("utcDate") or ""),
            reverse=True
        )[:5]

        records = extract_home_away_records(team_id, sorted_recent, season_stats)
        absences = evaluate_absences(team_name)

        if not sorted_recent:
            notes = [f"Bilan buts : {records['goals_scored']} marqués / {records['goals_conceded']} encaissés"]
            if absences["summary"]:
                notes.append(f"Absences : {absences['summary']}")
            return {
                "has_recent": False,
                "attack_rate": max(0.2, season_gf),
                "defense_rate": max(0.2, season_ga),
                "form_string": str(season_stats.get("form") or "N/A"),
                "wins_last5": 0,
                "winless_streak": 0,
                "low_scoring_streak": 0,
                "records": records,
                "absences": absences,
                "notes": notes
            }

        wins = 0
        winless = 0
        low_scoring = 0
        gf_sum = 0
        ga_sum = 0
        form_chars = []

        for idx, m in enumerate(sorted_recent):
            ft = ((m.get("score") or {}).get("fullTime") or {})
            h_g, a_g = ft.get("home"), ft.get("away")
            if h_g is None or a_g is None:
                continue

            hg_i = safe_int(h_g)
            ag_i = safe_int(a_g)
            is_home = ((m.get("homeTeam") or {}).get("id")) == team_id
            gf = hg_i if is_home else ag_i
            ga = ag_i if is_home else hg_i

            gf_sum += gf
            ga_sum += ga

            if gf <= 1:
                low_scoring += 1

            if gf > ga:
                wins += 1
                form_chars.append("V")
            elif gf == ga:
                form_chars.append("N")
                if idx == winless:
                    winless += 1
            else:
                form_chars.append("D")
                if idx == winless:
                    winless += 1

        n = max(1, len(form_chars))
        recent_gf = gf_sum / n
        recent_ga = ga_sum / n

        blended_attack = max(0.2, (recent_gf * 0.55) + (season_gf * 0.45))
        blended_defense = max(0.2, (recent_ga * 0.55) + (season_ga * 0.45))

        notes = []
        if wins >= 4:
            notes.append(f"Excellente dynamique ({wins} victoires sur les {n} derniers matchs)")
        if winless >= 4:
            notes.append(f"Série négative en cours ({winless} matchs sans victoire)")
        if low_scoring >= 4:
            notes.append(f"Attaque prudente ({low_scoring}/{n} matchs récents avec 1 but max)")
        if recent_ga >= 2.2:
            notes.append(f"Défense friable récemment ({round(recent_ga, 1)} buts encaissés/match)")

        notes.append(
            f"Buts : {records['goals_scored']} marqués / {records['goals_conceded']} encaissés "
            f"(Victoires récentes : {records['home_wins']}/{records['home_played']} dom, "
            f"{records['away_wins']}/{records['away_played']} ext)"
        )

        if absences["summary"]:
            notes.append(f"Absents : {absences['summary']}")

        return {
            "has_recent": True,
            "attack_rate": blended_attack,
            "defense_rate": blended_defense,
            "form_string": "-".join(form_chars) if form_chars else "N/A",
            "wins_last5": wins,
            "winless_streak": winless,
            "low_scoring_streak": low_scoring,
            "records": records,
            "absences": absences,
            "notes": notes
        }

class ContextAndH2HAgent:
    def evaluate_context(self, match_raw, home_stats, away_stats, home_form, away_form, is_fallback):
        comp = match_raw.get("competition") or {}
        comp_type = str(comp.get("type") or "LEAGUE")
        is_cup = comp_type == "CUP"
        match_id = match_raw.get("id")

        h2h_matches = get_match_h2h(match_id) if match_id else []
        home_id = (match_raw.get("homeTeam") or {}).get("id")
        away_id = (match_raw.get("awayTeam") or {}).get("id")

        h2h_home_wins = 0
        h2h_away_wins = 0
        h2h_draws = 0

        for hm in (h2h_matches or []):
            if not isinstance(hm, dict):
                continue
            ft = ((hm.get("score") or {}).get("fullTime") or {})
            hg, ag = ft.get("home"), ft.get("away")
            if hg is None or ag is None:
                continue
            hg_i, ag_i = safe_int(hg), safe_int(ag)
            hm_home_id = (hm.get("homeTeam") or {}).get("id")
            if hg_i == ag_i:
                h2h_draws += 1
            elif (hg_i > ag_i and hm_home_id == home_id) or (ag_i > hg_i and hm_home_id == away_id):
                h2h_home_wins += 1
            else:
                h2h_away_wins += 1

        warnings = []
        trap_penalty = 0.0

        if is_cup:
            warnings.append("Match de Coupe : risque de rotation d'effectif et motivation accrue du petit poucet")
            trap_penalty += 7.0

        if is_fallback:
            warnings.append("Écart de division ou classement incomplet : prudence sur l'écart réel")
            trap_penalty += 6.0

        pos_diff = safe_int((away_stats or {}).get("position"), 10) - safe_int((home_stats or {}).get("position"), 10)

        if pos_diff >= 3 and h2h_away_wins >= 2 and h2h_away_wins > h2h_home_wins:
            warnings.append(f"Piège H2H : l'outsider a remporté {h2h_away_wins} des {len(h2h_matches)} dernières confrontations")
            trap_penalty += 8.0
        elif pos_diff <= -3 and h2h_home_wins >= 2 and h2h_home_wins > h2h_away_wins:
            warnings.append(f"Piège H2H : l'équipe à domicile pose problème au favori ({h2h_home_wins} victoires H2H)")
            trap_penalty += 8.0

        if pos_diff >= 4 and safe_int(home_form.get("winless_streak")) >= 3:
            warnings.append("Favori domicile en panne de résultats récents")
            trap_penalty += 7.0
        if pos_diff <= -4 and safe_int(away_form.get("winless_streak")) >= 3:
            warnings.append("Favori extérieur en difficulté récemment")
            trap_penalty += 7.0

        h_abs = home_form.get("absences") or {}
        a_abs = away_form.get("absences") or {}
        if h_abs.get("summary"):
            warnings.append(f"Absents domicile : {h_abs['summary']}")
            trap_penalty += safe_float(h_abs.get("penalty"))
        if a_abs.get("summary"):
            warnings.append(f"Absents extérieur : {a_abs['summary']}")
            trap_penalty += safe_float(a_abs.get("penalty"))

        h2h_summary = f"{h2h_home_wins}V - {h2h_draws}N - {h2h_away_wins}D" if h2h_matches else "Aucun historique récent"

        return {
            "is_cup": is_cup,
            "comp_type": comp_type,
            "pos_diff": pos_diff,
            "h2h_summary": h2h_summary,
            "warnings": warnings,
            "trap_penalty": min(25.0, trap_penalty),
        }

class PoissonProbabilityAgent:
    def compute(self, lambda_home, lambda_away):
        lh = max(0.15, min(5.0, safe_float(lambda_home, 1.2)))
        la = max(0.15, min(5.0, safe_float(lambda_away, 1.0)))

        def poisson_pmf(k, lamb):
            return (math.pow(lamb, k) * math.exp(-lamb)) / math.factorial(k)

        max_prob = -1.0
        best_score = (1, 0)
        home_win_prob = 0.0
        draw_prob = 0.0
        away_win_prob = 0.0
        btts_prob = 0.0
        over15_prob = 0.0
        over25_prob = 0.0
        under35_prob = 0.0

        for h in range(7):
            ph = poisson_pmf(h, lh)
            for a in range(7):
                p = ph * poisson_pmf(a, la)
                if p > max_prob:
                    max_prob = p
                    best_score = (h, a)

                if h > a:
                    home_win_prob += p
                elif h == a:
                    draw_prob += p
                else:
                    away_win_prob += p

                if h > 0 and a > 0:
                    btts_prob += p
                if (h + a) > 1.5:
                    over15_prob += p
                if (h + a) > 2.5:
                    over25_prob += p
                if (h + a) < 3.5:
                    under35_prob += p

        return {
            "exact_score": f"{best_score[0]} - {best_score[1]}",
            "home_win_prob": round(home_win_prob * 100, 1),
            "draw_prob": round(draw_prob * 100, 1),
            "away_win_prob": round(away_win_prob * 100, 1),
            "prob_1x": round((home_win_prob + draw_prob) * 100, 1),
            "prob_x2": round((away_win_prob + draw_prob) * 100, 1),
            "btts_prediction": "Oui" if btts_prob >= 0.52 else "Non",
            "btts_prob": round(btts_prob * 100, 1),
            "over15_prob": round(over15_prob * 100, 1),
            "over25_prob": round(over25_prob * 100, 1),
            "under35_prob": round(under35_prob * 100, 1),
        }

class BriefDecisionAgent:
    def decide(self, home_name, away_name, home_form, away_form, context, poisson, learning_summary=None):
        trap_penalty = safe_float(context.get("trap_penalty"))
        is_cup = bool(context.get("is_cup"))
        pos_diff = safe_int(context.get("pos_diff"))

        if poisson["under35_prob"] >= 82.0 and (
            safe_int(home_form.get("low_scoring_streak")) >= 3
            or safe_int(away_form.get("low_scoring_streak")) >= 3
            or trap_penalty >= 7.0
        ):
            main_pick = "Moins de 3.5 Buts"
            base_conf = poisson["under35_prob"] - (trap_penalty * 0.5)
        elif poisson["prob_1x"] >= 76.0 and pos_diff >= 3:
            main_pick = f"Qualification / 1X ({home_name})" if is_cup else f"1X ({home_name} ou Nul)"
            base_conf = poisson["prob_1x"] - trap_penalty
        elif poisson["prob_x2"] >= 76.0 and pos_diff <= -3:
            main_pick = f"Qualification / X2 ({away_name})" if is_cup else f"X2 ({away_name} ou Nul)"
            base_conf = poisson["prob_x2"] - trap_penalty
        elif poisson["over15_prob"] >= 78.0:
            main_pick = "Plus de 1.5 Buts"
            base_conf = poisson["over15_prob"] - (trap_penalty * 0.6)
        else:
            main_pick = "Moins de 3.5 Buts"
            base_conf = max(60.0, poisson["under35_prob"] - trap_penalty)

        # Calibration multi-agents (plafonnée à 98.0% sur consensus fort sans piège)
        agent_bonus = 0.0
        if not context.get("is_fallback") and home_form.get("has_recent") and away_form.get("has_recent"):
            agent_bonus += 3.0
        if trap_penalty == 0.0 and not is_cup:
            agent_bonus += 2.5
        if abs(pos_diff) >= 5:
            agent_bonus += 1.5

        learned_adj = 0.0
        if isinstance(learning_summary, dict):
            adj_map = learning_summary.get("learned_adjustments") or {}
            if base_conf >= 80.0 and trap_penalty == 0:
                learned_adj = safe_float(adj_map.get("HIGH"))
            elif base_conf >= 72.0 and trap_penalty <= 7.0:
                learned_adj = safe_float(adj_map.get("MEDIUM"))
            else:
                learned_adj = safe_float(adj_map.get("CAUTION"))

        confidence = round(max(52.0, min(98.0, safe_float(base_conf + agent_bonus + learned_adj, 60.0))), 1)

        if confidence >= 80.0 and trap_penalty == 0:
            conviction_level = "Je suis sûr"
            conviction_code = "HIGH"
        elif confidence >= 72.0 and trap_penalty <= 7.0:
            conviction_level = "Je le sens bien"
            conviction_code = "MEDIUM"
        else:
            conviction_level = "Un petit doute"
            conviction_code = "CAUTION"

        h_rec = home_form.get("records") or {}
        a_rec = away_form.get("records") or {}

        brief_points = []
        if home_form.get("notes"):
            brief_points.append(f"{home_name} : {home_form['notes'][0]}")
        if away_form.get("notes"):
            brief_points.append(f"{away_name} : {away_form['notes'][0]}")
        brief_points.append(
            f"Bilan buts : {home_name} ({safe_int(h_rec.get('goals_scored'))}M / {safe_int(h_rec.get('goals_conceded'))}E) "
            f"vs {away_name} ({safe_int(a_rec.get('goals_scored'))}M / {safe_int(a_rec.get('goals_conceded'))}E)"
        )
        if context.get("h2h_summary") and context["h2h_summary"] != "Aucun historique récent":
            brief_points.append(f"Face-à-face récent : {context['h2h_summary']}")
        for w in (context.get("warnings") or []):
            brief_points.append(f"Point de vigilance : {w}")

        goals_pick = "Plus de 2.5 Buts" if poisson["over25_prob"] >= 58.0 else (
            "Moins de 3.5 Buts" if poisson["under35_prob"] >= 80.0 else "Plus de 1.5 Buts"
        )

        return {
            "main_prediction": main_pick,
            "confidence": confidence,
            "conviction_level": conviction_level,
            "conviction_code": conviction_code,
            "brief_points": brief_points[:5],
            "warnings": list(context.get("warnings") or []),
            "h2h_summary": context.get("h2h_summary") or "Aucun historique récent",
            "exact_score": poisson["exact_score"],
            "btts": poisson["btts_prediction"],
            "goals_pick": goals_pick,
            "probabilities": {
                "1": poisson["home_win_prob"],
                "N": poisson["draw_prob"],
                "2": poisson["away_win_prob"],
                "1X": poisson["prob_1x"],
                "X2": poisson["prob_x2"],
                "over15": poisson["over15_prob"],
                "over25": poisson["over25_prob"],
                "under35": poisson["under35_prob"],
                "btts": poisson["btts_prob"],
            },
        }

form_agent = FormAndPatternAgent()
context_agent = ContextAndH2HAgent()
poisson_agent = PoissonProbabilityAgent()
brief_agent = BriefDecisionAgent()

def run_prediction_pipeline(match_raw):
    match_raw = match_raw if isinstance(match_raw, dict) else {}
    home_team = match_raw.get("homeTeam") or {}
    away_team = match_raw.get("awayTeam") or {}
    home_id = home_team.get("id")
    away_id = away_team.get("id")
    home_name = str(home_team.get("name") or "Domicile")
    away_name = str(away_team.get("name") or "Extérieur")
    comp = match_raw.get("competition") or {}
    comp_id = comp.get("id")
    sport_code = str(match_raw.get("_sport") or comp.get("code") or "FOOTBALL").upper()

    standings = get_league_standings(comp_id)
    home_stats = None
    away_stats = None

    for table_group in (standings or []):
        if not isinstance(table_group, dict):
            continue
        for entry in (table_group.get("table") or []):
            if not isinstance(entry, dict):
                continue
            tid = (entry.get("team") or {}).get("id")
            if tid == home_id:
                home_stats = entry
            elif tid == away_id:
                away_stats = entry

    is_fallback = False
    if not home_stats or not away_stats:
        is_fallback = True
        home_stats = home_stats or {"playedGames": 10, "goalsFor": 13, "goalsAgainst": 11, "position": 8}
        away_stats = away_stats or {"playedGames": 10, "goalsFor": 11, "goalsAgainst": 13, "position": 10}

    home_form = form_agent.analyze_team_form(home_id, home_name, home_stats)
    away_form = form_agent.analyze_team_form(away_id, away_name, away_stats)
    context = context_agent.evaluate_context(match_raw, home_stats, away_stats, home_form, away_form, is_fallback)

    h_pen = safe_float(((home_form.get("absences") or {}).get("penalty")))
    a_pen = safe_float(((away_form.get("absences") or {}).get("penalty")))
    home_absence_factor = max(0.75, 1.0 - (h_pen * 0.015))
    away_absence_factor = max(0.75, 1.0 - (a_pen * 0.015))

    scale_map = {
        "BASKETBALL": 0.045,
        "NBA": 0.045,
        "AMERICAN_FOOTBALL": 0.11,
        "NFL": 0.11,
        "HOCKEY": 0.85,
        "NHL": 0.85,
        "BASEBALL": 0.65,
        "MLB": 0.65,
    }
    rate_scale = scale_map.get(sport_code, 1.0)
    base_norm = 1.15 if sport_code == "FOOTBALL" else 1.0

    lambda_home = max(0.35, ((home_form["attack_rate"] * rate_scale) * (max(0.2, away_form["defense_rate"] * rate_scale) / base_norm)) * 1.08 * home_absence_factor)
    lambda_away = max(0.35, ((away_form["attack_rate"] * rate_scale) * (max(0.2, home_form["defense_rate"] * rate_scale) / base_norm)) * 0.95 * away_absence_factor)

    poisson_res = poisson_agent.compute(lambda_home, lambda_away)
    learning_summary = learning_agent.summarize_history(MEMORY_HISTORY_CACHE)
    decision = brief_agent.decide(home_name, away_name, home_form, away_form, context, poisson_res, learning_summary=learning_summary)

    xg_h = round(lambda_home, 2)
    xg_a = round(lambda_away, 2)

    metrics = {
        "dom_domination": safe_int(poisson_res["home_win_prob"]),
        "ext_domination": safe_int(poisson_res["away_win_prob"]),
        "draw_prob": safe_int(poisson_res["draw_prob"]),
        "attack_pressure": safe_int(min(98, (xg_h + xg_a) * 26)),
        "defense_stability": safe_int(poisson_res["under35_prob"]),
    }

    qualifies_main = decision["confidence"] >= 64.0

    return {
        "qualifies_main": qualifies_main,
        "is_fallback": is_fallback,
        "xg_home": xg_h,
        "xg_away": xg_a,
        "home_form": home_form["form_string"],
        "away_form": away_form["form_string"],
        "home_records": home_form["records"],
        "away_records": away_form["records"],
        "home_absences": home_form["absences"],
        "away_absences": away_form["absences"],
        "h2h_summary": decision["h2h_summary"],
        "selected_pick": decision["main_prediction"],
        "conviction_level": decision["conviction_level"],
        "conviction_code": decision["conviction_code"],
        "brief_points": decision["brief_points"],
        "warnings": decision["warnings"],
        "exact_score": decision["exact_score"],
        "btts": decision["btts"],
        "goals_pick": decision["goals_pick"],
        "confidence": decision["confidence"],
        "reliability_score": decision["confidence"],
        "is_priority": decision["conviction_code"] == "HIGH",
        "probabilities": decision["probabilities"],
        "metrics": metrics,
    }

def build_safe_secondary_fallback(m, home_name, away_name, country, flag, league, utc_str, time_str):
    return {
        "id": m.get("id"),
        "sport": str(m.get("_sport") or "FOOTBALL").upper(),
        "home": home_name,
        "away": away_name,
        "home_crest": ((m.get("homeTeam") or {}).get("crest") or ""),
        "away_crest": ((m.get("awayTeam") or {}).get("crest") or ""),
        "league": league,
        "country": country,
        "flag": flag,
        "utc_date": utc_str,
        "time": time_str,
        "status": str(m.get("status") or "SCHEDULED"),
        "prediction": "Moins de 3.5 Buts",
        "conviction_level": "Un petit doute",
        "conviction_code": "CAUTION",
        "brief_points": ["Rencontre disponible dans la fenêtre de scan (analyse rapide / données partielles)."],
        "warnings": ["Analyse secondaire : données limitées ou confiance sous le seuil principal."],
        "home_form": "N/A",
        "away_form": "N/A",
        "h2h_summary": "N/A",
        "exact_score": "1 - 1",
        "btts": "Non",
        "goals_pick": "Plus de 1.5 Buts",
        "confidence": 55.0,
        "is_priority": False,
        "probabilities": {"1": 35.0, "N": 30.0, "2": 35.0, "1X": 65.0, "X2": 65.0, "over15": 68.0, "over25": 42.0, "under35": 78.0, "btts": 44.0},
        "metrics": {"dom_domination": 35, "ext_domination": 35, "draw_prob": 30, "attack_pressure": 50, "defense_stability": 78},
    }

def build_strict_3plus_carousel_pages(main_matches, secondary_matches, use_ai=True):
    """5 pages strictes (HIGH >= 80%) avec cache 15 min pour Gemini."""
    global CAROUSEL_3PLUS_CACHE, CAROUSEL_3PLUS_CACHE_UNTIL

    pool = list(main_matches or []) + list(secondary_matches or [])
    strict_pool = [
        m for m in pool
        if str(m.get("conviction_code") or "") == "HIGH" and safe_float(m.get("confidence"), 0.0) >= 80.0
    ]
    strict_pool.sort(key=lambda m: safe_float(m.get("confidence")), reverse=True)

    now = time.time()
    cache_key = tuple(str(m.get("id")) for m in strict_pool[:10])
    if (
        CAROUSEL_3PLUS_CACHE is not None
        and now < CAROUSEL_3PLUS_CACHE_UNTIL
        and CAROUSEL_3PLUS_CACHE.get("key") == cache_key
    ):
        return CAROUSEL_3PLUS_CACHE["pages"]

    pages = []
    for idx in range(5):
        legs = strict_pool[idx * 2 : idx * 2 + 2]
        if not legs:
            pages.append({
                "page": idx + 1,
                "eligible": False,
                "title": f"Page {idx + 1} — Aucun signal strict 3.00+",
                "odd": "3.00+",
                "confidence_label": "0% (Jamais 100% garanti)",
                "caption": "En attente de matchs HIGH (≥80%) sur Football-Data.org / API-Ninjas (72h).",
                "ai_verdict": "Filtre strict actif : aucune page forcée sans validation multi-agents.",
                "mediaType": "animation",
                "mediaUrl": "",
                "picks": [],
            })
            continue

        combined_conf = round(
            min(98.0, sum(safe_float(x.get("confidence")) for x in legs) / len(legs)),
            1,
        )
        ai_note = "Multi-agents validé (filtre strict HIGH)."
        if use_ai and ai_client:
            try:
                summary = "; ".join(
                    f"{x.get('home')} vs {x.get('away')} [{x.get('prediction')}, {x.get('confidence')}%]"
                    for x in legs
                )
                resp = ai_client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=(
                        "En 2 phrases max en français, résume ce ticket 72h cible 3.00+ "
                        f"et rappelle le risque réel (jamais 100% sûr) : {summary}"
                    ),
                )
                if getattr(resp, "text", None):
                    ai_note = resp.text.strip()
            except Exception as e:
                print(f"[CAROUSEL AI WARN] {e}")

        pages.append({
            "page": idx + 1,
            "eligible": True,
            "title": f"{legs[0].get('home')} vs {legs[0].get('away')} • 3.00+",
            "odd": "3.00+",
            "confidence_label": f"Modèle {combined_conf}% (plafonné 98%, jamais 100%)",
            "caption": " + ".join(f"{x.get('home')}–{x.get('away')} ({x.get('prediction')})" for x in legs),
            "ai_verdict": ai_note,
            "mediaType": "image",
            "mediaUrl": "",
            "picks": [
                {
                    "id": p.get("id"),
                    "sport": p.get("sport", "FOOTBALL"),
                    "home": p.get("home"),
                    "away": p.get("away"),
                    "league": p.get("league"),
                    "prediction": p.get("prediction"),
                    "confidence": p.get("confidence"),
                    "conviction_code": p.get("conviction_code"),
                }
                for p in legs
            ],
        })

    CAROUSEL_3PLUS_CACHE = {"key": cache_key, "pages": pages}
    CAROUSEL_3PLUS_CACHE_UNTIL = now + 900
    return pages

# ==========================================
# ROUTES FLASK & MOTEUR IA GEMINI
# ==========================================

@app.route('/')
def home():
    try:
        return render_template('index.html')
    except Exception as e:
        return f"FootScan AI opérationnel — Interface en cours de chargement ({e})", 200

@app.route('/api/competitions')
def list_competitions():
    force = request.args.get("refresh") in ("1", "true", "yes")
    comps = fetch_all_available_competitions(force_refresh=force)
    return jsonify({
        "status": "success",
        "count": len(comps),
        "competitions": comps,
        "priority_codes": PRIORITY_FD_COMPETITIONS,
        "league_bar": SPORT_LEAGUE_BAR,
    }), 200

@app.route('/api/ai-brief', methods=['POST'])
def generate_ai_brief():
    if not ai_client:
        return jsonify({
            "status": "error",
            "reply": "Moteur IA non configuré (clé GEMINI_API_KEY manquante)."
        }), 200

    try:
        payload = request.get_json(silent=True) or {}
        match_data = payload.get("match") or {}
        user_question = str(payload.get("question") or "").strip()

        prompt = f"""
        Tu es un analyste sportif expert qui présente "Le Brief".
        Analyse ce match de façon claire, directe et structurée (max 5 lignes) en te basant UNIQUEMENT sur ces données :
        - Rencontre : {match_data.get('home')} vs {match_data.get('away')} ({match_data.get('league')})
        - Forme domicile : {match_data.get('home_form')} | Forme extérieur : {match_data.get('away_form')}
        - Bilan buts domicile : {match_data.get('home_records')}
        - Bilan buts extérieur : {match_data.get('away_records')}
        - Face-à-face (H2H) : {match_data.get('h2h_summary')}
        - Alertes / Absents : {match_data.get('warnings')}
        - Probabilités Poisson : {match_data.get('probabilities')}
        - Verdict modèle : {match_data.get('prediction')} ({match_data.get('conviction_level')} - {match_data.get('confidence')}%)

        {f"Question spécifique de l'utilisateur : {user_question}" if user_question else "Donne ton avis éditorial façon 'Le Brief', les risques éventuels et la conclusion."}
        """

        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )

        return jsonify({
            "status": "success",
            "reply": getattr(response, "text", None) or "Analyse IA indisponible pour ce match.",
        }), 200

    except Exception as e:
        return jsonify({
            "status": "error",
            "reply": f"Le moteur IA est momentanément occupé ({e}).",
        }), 200

@app.route('/api/generate-flyer-image', methods=['POST'])
def generate_flyer_image():
    if not ai_client:
        return jsonify({"status": "error", "error": "GEMINI_API_KEY manquante."}), 200

    payload = request.get_json(silent=True) or {}
    page = payload.get("page") or {}
    title = str(page.get("title") or "FootScan AI 72h Flyer").strip()
    odd = str(page.get("odd") or "3.00").strip()
    caption = str(page.get("caption") or "").strip()
    picks = page.get("picks") or []

    picks_txt = "; ".join(
        f"{p.get('home')} v {p.get('away')} ({p.get('prediction')})"
        for p in picks if isinstance(p, dict)
    )
    prompt = (
        "Minimalist luxury sports editorial flyer on obsidian dark background (#0C0C0F) "
        "with symmetrical tuxedo-inspired framing and burnt orange accent (#FF4D1C). "
        f"Header badge: '72H TARGET {odd}+'. Title: '{title}'. "
        f"Matches: {picks_txt or caption}. Clean typography, stadium light flares, no clutter."
    )

    for model_name in IMAGE_MODELS:
        try:
            resp = ai_client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE"],
                    image_config=types.ImageConfig(aspect_ratio="16:9"),
                ),
            )
            candidates = getattr(resp, "candidates", None) or []
            for cand in candidates:
                content = getattr(cand, "content", None)
                for part in getattr(content, "parts", None) or []:
                    inline = getattr(part, "inline_data", None)
                    if inline and getattr(inline, "data", None):
                        mime = getattr(inline, "mime_type", None) or "image/png"
                        raw = inline.data
                        b64 = raw if isinstance(raw, str) else base64.b64encode(raw).decode("ascii")
                        return jsonify({
                            "status": "success",
                            "model": model_name,
                            "mediaUrl": f"data:{mime};base64,{b64}",
                        }), 200
        except Exception as e:
            print(f"[IMAGE GEN WARN] {model_name}: {e}")

    return jsonify({"status": "error", "error": "Génération d'image indisponible sur ce compte/modèle."}), 200

@app.route('/api/scan')
def scan_matches():
    try:
        league_filter = str(request.args.get("league") or request.args.get("sport") or "ALL").upper().strip()
        view_mode = str(request.args.get("view") or "complete").strip()
        search_q = str(request.args.get("q") or "").strip().lower()
        req_hours = safe_int(request.args.get("hours"), DEFAULT_SCAN_HOURS)
        scan_hours = max(12, min(96, req_hours))

        now_utc = datetime.now(timezone.utc)
        target_date = now_utc + timedelta(hours=scan_hours)
        raw_matches = fetch_matches_for_league_filter(now_utc, target_date, league_filter)
        time_window_label = f"Prochaines {scan_hours}h ({league_filter})"

        # Élargit automatiquement à 72h si trop peu de matchs ou une seule ligue détectée
        unique_leagues = {
            str((m.get("competition") or {}).get("code") or "")
            for m in (raw_matches or [])
            if isinstance(m, dict)
        }
        if (not raw_matches or (league_filter in ("ALL", "FOOTBALL", "SOCCER") and len(unique_leagues) <= 2)) and scan_hours < EXTENDED_SCAN_HOURS:
            target_date = now_utc + timedelta(hours=EXTENDED_SCAN_HOURS)
            raw_matches = fetch_matches_for_league_filter(now_utc, target_date, league_filter)
            time_window_label = f"Prochaines {EXTENDED_SCAN_HOURS}h ({league_filter})"

        main_matches = []
        secondary_matches = []
        grouped = {}

        for m in (raw_matches or []):
            if not isinstance(m, dict):
                continue

            status = str(m.get("status") or "")
            if status in ["FINISHED", "IN_PLAY", "PAUSED", "CANCELLED", "POSTPONED"]:
                continue

            utc_str = str(m.get("utcDate") or "")
            time_str = "--:--"
            parsed_dt = parse_iso_utc(utc_str)
            if parsed_dt:
                time_str = parsed_dt.strftime("%H:%M")

            home_team = m.get("homeTeam") or {}
            away_team = m.get("awayTeam") or {}
            home_name = str(home_team.get("name") or "Domicile")
            away_name = str(away_team.get("name") or "Extérieur")
            area = m.get("area") or {}
            comp = m.get("competition") or {}
            country = str(area.get("name") or "Global")
            flag = str(area.get("flag") or "")
            league = str(comp.get("name") or "Championnat")
            sport_code = str(m.get("_sport") or comp.get("code") or "FOOTBALL").upper()

            if search_q and search_q not in f"{home_name} {away_name} {league} {country} {sport_code}".lower():
                continue

            try:
                analysis = run_prediction_pipeline(m)
            except Exception as match_err:
                print(f"[MATCH ERR] {home_name} vs {away_name}: {match_err}")
                analysis = None

            if analysis is None:
                sec_item = build_safe_secondary_fallback(
                    m, home_name, away_name, country, flag, league, utc_str, time_str
                )
                secondary_matches.append(sec_item)
                continue

            match_data = {
                "id": m.get("id"),
                "sport": sport_code,
                "home": home_name,
                "away": away_name,
                "home_crest": str(home_team.get("crest") or ""),
                "away_crest": str(away_team.get("crest") or ""),
                "league": league,
                "country": country,
                "flag": flag,
                "utc_date": utc_str,
                "time": time_str,
                "status": status or "SCHEDULED",
                "analysis": analysis,
                "prediction": analysis["selected_pick"],
                "conviction_level": analysis["conviction_level"],
                "conviction_code": analysis["conviction_code"],
                "brief_points": analysis["brief_points"],
                "warnings": analysis["warnings"],
                "home_form": analysis["home_form"],
                "away_form": analysis["away_form"],
                "home_records": analysis["home_records"],
                "away_records": analysis["away_records"],
                "home_absences": analysis["home_absences"],
                "away_absences": analysis["away_absences"],
                "h2h_summary": analysis["h2h_summary"],
                "exact_score": analysis["exact_score"],
                "btts": analysis["btts"],
                "goals_pick": analysis["goals_pick"],
                "confidence": analysis["confidence"],
                "is_priority": analysis["is_priority"],
                "probabilities": analysis["probabilities"],
                "metrics": analysis["metrics"],
            }

            if analysis.get("qualifies_main"):
                main_matches.append(match_data)

                if country not in grouped:
                    grouped[country] = {"flag": flag, "leagues": {}, "max_confidence": 0.0}
                if league not in grouped[country]["leagues"]:
                    grouped[country]["leagues"][league] = {"matches": [], "max_confidence": 0.0}

                conf = safe_float(analysis["confidence"])
                grouped[country]["leagues"][league]["matches"].append(match_data)

                if conf > grouped[country]["leagues"][league]["max_confidence"]:
                    grouped[country]["leagues"][league]["max_confidence"] = conf
                if conf > grouped[country]["max_confidence"]:
                    grouped[country]["max_confidence"] = conf
            else:
                secondary_matches.append(match_data)

        main_matches.sort(key=lambda x: safe_float(x.get("confidence")), reverse=True)
        secondary_matches.sort(key=lambda x: (str(x.get("time") or ""), -safe_float(x.get("confidence"))))

        sorted_countries = []
        for c_name, c_data in sorted(grouped.items(), key=lambda item: safe_float(item[1].get("max_confidence")), reverse=True):
            sorted_leagues = []
            for l_name, l_data in sorted(c_data["leagues"].items(), key=lambda item: safe_float(item[1].get("max_confidence")), reverse=True):
                l_data["matches"].sort(key=lambda x: safe_float(x.get("confidence")), reverse=True)
                sorted_leagues.append({
                    "league_name": l_name,
                    "max_confidence": l_data["max_confidence"],
                    "matches": l_data["matches"],
                })

            sorted_countries.append({
                "country_name": c_name,
                "flag": c_data["flag"],
                "max_confidence": c_data["max_confidence"],
                "leagues": sorted_leagues,
            })

        history_records, learning_summary = record_and_resolve_history(raw_matches, main_matches)
        carousel_3plus_pages = build_strict_3plus_carousel_pages(main_matches, secondary_matches, use_ai=True)

        ui_layout = {
            "below_search_bar": ["Vue Complete", "Selection le Brief"],
            "league_bar": SPORT_LEAGUE_BAR,
            "active_league": league_filter,
            "active_view": view_mode,
        }

        return jsonify({
            "status": "success",
            "time_window": time_window_label,
            "ui_layout": ui_layout,
            "count": len(main_matches),
            "secondary_count": len(secondary_matches),
            "total_available": len(main_matches) + len(secondary_matches),
            "countries": sorted_countries,
            "matches": main_matches,
            "secondary_matches": secondary_matches,
            "carousel_3plus_pages": carousel_3plus_pages,
            "history": history_records[:60],
            "learning_summary": learning_summary,
        })

    except Exception as e:
        print(f"[CRITICAL /api/scan] {e}")
        fallback_hist = list(MEMORY_HISTORY_CACHE)
        return jsonify({
            "status": "success",
            "degraded": True,
            "time_window": "Mode sécurisé",
            "ui_layout": {
                "below_search_bar": ["Vue Complete", "Selection le Brief"],
                "league_bar": SPORT_LEAGUE_BAR,
                "active_league": "ALL",
                "active_view": "complete",
            },
            "count": 0,
            "secondary_count": 0,
            "total_available": 0,
            "countries": [],
            "matches": [],
            "secondary_matches": [],
            "carousel_3plus_pages": build_strict_3plus_carousel_pages([], [], use_ai=False),
            "history": fallback_hist[:60],
            "learning_summary": learning_agent.summarize_history(fallback_hist),
        }), 200

if __name__ == '__main__':
    port = safe_int(os.environ.get("PORT"), 5000)
    app.run(host='0.0.0.0', port=port)
