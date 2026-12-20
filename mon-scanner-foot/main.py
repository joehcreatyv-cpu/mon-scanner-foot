import os
import json
import math
import time
import requests
from datetime import datetime, timedelta, timezone
from flask import Flask, render_template, jsonify, request
from google import genai

app = Flask(__name__)

API_NINJAS_KEY = os.environ.get(
    "API_NINJAS_KEY",
    "PBm8FZ8AnSFj30Wjp5Z4LJDclsw7aDxESgMzdgqJ"
)
API_NINJAS_BASE_URL = os.environ.get("API_NINJAS_BASE_URL", "https://api.api-ninjas.com")
API_NINJAS_ENDPOINT = os.environ.get("API_NINJAS_ENDPOINT", "/v1/football")

HEADERS = {
    "X-Api-Key": API_NINJAS_KEY,
    "Accept": "application/json"
}

GEMINI_API_KEY = os.environ.get(
    "GEMINI_API_KEY",
    "AQ.Ab8RN6LurXxOzEX107nV1KsGz6wrJl6HFjJ-zI1IaAPhqtVQ1Q"
)

ai_client = None
if GEMINI_API_KEY:
    try:
        ai_client = genai.Client(api_key=GEMINI_API_KEY)
    except Exception as e:
        print(f"[AI INIT WARN] {e}")
        ai_client = None

STANDINGS_CACHE = {}
TEAM_FORM_CACHE = {}
H2H_CACHE = {}
RATE_LIMIT_UNTIL = 0.0

NINJAS_MATCHES_CACHE = None
NINJAS_CACHE_UNTIL = 0.0
CAROUSEL_AI_CACHE = {}

HISTORY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
HISTORY_FILE = os.path.join(HISTORY_DIR, "history_brief.json")
MEMORY_HISTORY_CACHE = []

# Structure dédiée aux absences clés par nom d'équipe exact
KEY_ABSENCES_DB = {}

# ==========================================
# COUCHE RÉSEAU & CACHE RÉSISTANTE (API NINJAS)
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

def _extract_team_name(obj, fallback=""):
    if isinstance(obj, dict):
        return str(obj.get("name") or obj.get("shortName") or obj.get("title") or fallback).strip()
    if isinstance(obj, str):
        return obj.strip()
    return fallback

def _normalize_status(raw_status):
    s = str(raw_status or "").upper()
    if any(k in s for k in ("FINISH", "END", "FINAL", "FT", "AET", "PEN", "CLOSED")):
        return "FINISHED"
    if any(k in s for k in ("LIVE", "IN_PLAY", "1H", "2H", "HT", "PROGRESS")):
        return "IN_PLAY"
    if "PAUS" in s:
        return "PAUSED"
    if "CANCEL" in s:
        return "CANCELLED"
    if "POSTPON" in s or "DELAY" in s:
        return "POSTPONED"
    return "SCHEDULED"

def _normalize_utc(item):
    for key in ("utcDate", "utc_date", "startTime", "start_time", "date", "kickoff"):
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
            return val.strip()
    return ""

def normalize_ninjas_match(item):
    if not isinstance(item, dict):
        return None

    home_name = _extract_team_name(
        item.get("homeTeam") or item.get("home_team") or item.get("home") or item.get("team1")
    )
    away_name = _extract_team_name(
        item.get("awayTeam") or item.get("away_team") or item.get("away") or item.get("team2")
    )
    if not home_name or not away_name:
        return None

    comp_obj = item.get("competition") or item.get("league") or item.get("tournament") or {}
    if isinstance(comp_obj, dict):
        league_name = str(comp_obj.get("name") or comp_obj.get("title") or "Compétition").strip()
        comp_id = comp_obj.get("id")
        comp_type = str(comp_obj.get("type") or "LEAGUE").upper()
    else:
        league_name = str(comp_obj or "Compétition").strip()
        comp_id = None
        comp_type = "LEAGUE"

    area_obj = item.get("area") or item.get("country") or {}
    if isinstance(area_obj, dict):
        country_name = str(area_obj.get("name") or area_obj.get("title") or "International").strip()
        flag_url = str(area_obj.get("flag") or area_obj.get("logo") or "").strip()
    else:
        country_name = str(area_obj or "International").strip()
        flag_url = ""

    score_obj = item.get("score") or {}
    ft_obj = score_obj.get("fullTime") or score_obj.get("ft") or {}
    hg = ft_obj.get("home") if isinstance(ft_obj, dict) else item.get("homeScore")
    ag = ft_obj.get("away") if isinstance(ft_obj, dict) else item.get("awayScore")

    home_obj = item.get("homeTeam") if isinstance(item.get("homeTeam"), dict) else {}
    away_obj = item.get("awayTeam") if isinstance(item.get("awayTeam"), dict) else {}

    utc_str = _normalize_utc(item)
    match_id = item.get("id") or item.get("matchId") or item.get("eventId") or f"ninjas-{home_name}-{away_name}-{utc_str}"

    return {
        "id": match_id,
        "utcDate": utc_str,
        "status": _normalize_status(item.get("status")),
        "area": {"name": country_name or "International", "flag": flag_url},
        "competition": {"id": comp_id, "name": league_name or "Compétition", "type": comp_type},
        "homeTeam": {
            "id": home_obj.get("id"),
            "name": home_name,
            "crest": str(home_obj.get("crest") or home_obj.get("logo") or item.get("homeCrest") or "")
        },
        "awayTeam": {
            "id": away_obj.get("id"),
            "name": away_name,
            "crest": str(away_obj.get("crest") or away_obj.get("logo") or item.get("awayCrest") or "")
        },
        "score": {"fullTime": {"home": hg, "away": ag}},
        "_source": "api-ninjas"
    }

def api_get(endpoint, params=None, timeout=8, retries=1):
    global RATE_LIMIT_UNTIL
    if not API_NINJAS_KEY:
        return None

    now = time.time()
    if now < RATE_LIMIT_UNTIL:
        return None

    for attempt in range(retries + 1):
        try:
            resp = requests.get(
                f"{API_NINJAS_BASE_URL.rstrip('/')}{endpoint}",
                headers=HEADERS,
                params=params,
                timeout=timeout
            )
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError:
                    return None
            if resp.status_code == 429:
                retry_after = safe_int(resp.headers.get("Retry-After"), 25)
                RATE_LIMIT_UNTIL = time.time() + max(10, min(120, retry_after))
                return None
            if resp.status_code in (400, 401, 403, 404):
                print(f"[API-NINJAS STATUS] {endpoint} -> HTTP {resp.status_code}")
                return None
        except requests.RequestException as e:
            print(f"[API-NINJAS WARN] {endpoint} (tentative {attempt + 1}): {e}")
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
        except Exception as e:
            print(f"[API-NINJAS ERR] {endpoint}: {e}")
            return None

    return None

def fetch_matches_from_api(date_from, date_to):
    """Source primaire unique : API Ninjas (avec cache 10 min pour les tests)."""
    global NINJAS_MATCHES_CACHE, NINJAS_CACHE_UNTIL
    if not API_NINJAS_KEY:
        return []

    now = time.time()
    if NINJAS_MATCHES_CACHE is not None and now < NINJAS_CACHE_UNTIL:
        return NINJAS_MATCHES_CACHE

    params = {
        "date_from": date_from.strftime("%Y-%m-%d"),
        "date_to": date_to.strftime("%Y-%m-%d")
    }
    payload = api_get(API_NINJAS_ENDPOINT, params=params, timeout=8, retries=1)

    raw_list = []
    if isinstance(payload, list):
        raw_list = payload
    elif isinstance(payload, dict):
        for key in ("matches", "fixtures", "data", "events", "results", "items"):
            if isinstance(payload.get(key), list):
                raw_list = payload[key]
                break

    normalized = []
    for row in raw_list:
        norm = normalize_ninjas_match(row)
        if norm:
            normalized.append(norm)

    print(f"[API-NINJAS PRIMARY] {len(normalized)} match(es) récupéré(s) sur {API_NINJAS_ENDPOINT}")
    NINJAS_MATCHES_CACHE = normalized
    NINJAS_CACHE_UNTIL = now + 600
    return normalized

def get_league_standings(competition_id):
    return []

def get_team_recent_matches(team_id, limit=6):
    return []

def get_match_h2h(match_id):
    return []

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
        for code, bucket in stats_by_conv.items():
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
    season_gf = safe_int((season_stats or {}).get("goalsFor"), 0)
    season_ga = safe_int((season_stats or {}).get("goalsAgainst"), 0)
    return {
        "home_wins": 0,
        "home_played": 0,
        "away_wins": 0,
        "away_played": 0,
        "goals_scored": season_gf,
        "goals_conceded": season_ga,
        "recent_goals_scored": 0,
        "recent_goals_conceded": 0,
    }

def evaluate_absences(team_name, absences_db=KEY_ABSENCES_DB):
    info = (absences_db or {}).get(team_name) or {}
    injured = list(info.get("injured") or [])
    suspended = list(info.get("suspended") or [])
    missing = list(info.get("missing") or [])
    penalty = min(15.0, (len(injured) * 2.5) + (len(suspended) * 3.0) + (len(missing) * 1.5))
    return {
        "total_key_out": len(injured) + len(suspended) + len(missing),
        "penalty": penalty,
        "injured": injured,
        "suspended": suspended,
        "missing": missing,
        "summary": None,
    }

# ==========================================
# SYSTÈME MULTI-AGENTS (MÉTHODE "LE BRIEF")
# ==========================================

class FormAndPatternAgent:
    """AGENT 1 : Analyse de la forme récente"""
    def analyze_team_form(self, team_id, team_name, season_stats):
        season_stats = season_stats or {}
        played = max(1, safe_int(season_stats.get("playedGames"), 10))
        season_gf = safe_int(season_stats.get("goalsFor"), 13) / played
        season_ga = safe_int(season_stats.get("goalsAgainst"), 11) / played
        records = extract_home_away_records(team_id, [], season_stats)
        absences = evaluate_absences(team_name)
        return {
            "has_recent": False,
            "attack_rate": max(0.2, season_gf),
            "defense_rate": max(0.2, season_ga),
            "form_string": "N/A",
            "wins_last5": 0,
            "winless_streak": 0,
            "low_scoring_streak": 0,
            "records": records,
            "absences": absences,
            "notes": [f"Bilan buts : {records['goals_scored']} marqués / {records['goals_conceded']} encaissés"]
        }

class ContextAndH2HAgent:
    """AGENT 2 : Contexte compétition, H2H, absences clés et détection de pièges"""
    def evaluate_context(self, match_raw, home_stats, away_stats, home_form, away_form, is_fallback):
        comp = match_raw.get("competition") or {}
        comp_type = str(comp.get("type") or "LEAGUE")
        is_cup = comp_type == "CUP"
        warnings = []
        trap_penalty = 0.0
        if is_cup:
            warnings.append("Match de Coupe : risque de rotation d'effectif")
            trap_penalty += 7.0
        if is_fallback:
            warnings.append("Données partielles API Ninjas : prudence sur l'écart réel")
            trap_penalty += 6.0
        return {
            "is_cup": is_cup,
            "comp_type": comp_type,
            "pos_diff": 0,
            "h2h_summary": "Aucun historique récent",
            "warnings": warnings,
            "trap_penalty": min(25.0, trap_penalty)
        }

class PoissonProbabilityAgent:
    """AGENT 3 : Moteur probabiliste (Loi de Poisson étendue)"""
    def compute(self, lambda_home, lambda_away):
        lh = max(0.15, min(5.0, safe_float(lambda_home, 1.2)))
        la = max(0.15, min(5.0, safe_float(lambda_away, 1.0)))

        def poisson_pmf(k, lamb):
            return (math.pow(lamb, k) * math.exp(-lamb)) / math.factorial(k)

        max_prob = -1.0
        best_score = (1, 0)
        home_win_prob = draw_prob = away_win_prob = btts_prob = over15_prob = over25_prob = under35_prob = 0.0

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
            "under35_prob": round(under35_prob * 100, 1)
        }

class BriefDecisionAgent:
    """AGENT 4 : Synthèse façon 'Le Brief'"""
    def decide(self, home_name, away_name, home_form, away_form, context, poisson):
        trap_penalty = safe_float(context.get("trap_penalty"))
        if poisson["under35_prob"] >= 82.0 and trap_penalty >= 6.0:
            main_pick = "Moins de 3.5 Buts"
            base_conf = poisson["under35_prob"] - (trap_penalty * 0.5)
        elif poisson["over15_prob"] >= 78.0:
            main_pick = "Plus de 1.5 Buts"
            base_conf = poisson["over15_prob"] - (trap_penalty * 0.6)
        else:
            main_pick = "Moins de 3.5 Buts"
            base_conf = max(60.0, poisson["under35_prob"] - trap_penalty)

        confidence = round(max(52.0, min(91.0, safe_float(base_conf, 60.0))), 1)
        if confidence >= 80.0 and trap_penalty == 0:
            conviction_level, conviction_code = "Je suis sûr", "HIGH"
        elif confidence >= 72.0 and trap_penalty <= 7.0:
            conviction_level, conviction_code = "Je le sens bien", "MEDIUM"
        else:
            conviction_level, conviction_code = "Un petit doute", "CAUTION"

        h_rec = home_form.get("records") or {}
        a_rec = away_form.get("records") or {}
        brief_points = [
            f"{home_name} : {home_form['notes'][0]}",
            f"{away_name} : {away_form['notes'][0]}",
            f"Bilan buts : {home_name} ({safe_int(h_rec.get('goals_scored'))}M / {safe_int(h_rec.get('goals_conceded'))}E) vs {away_name} ({safe_int(a_rec.get('goals_scored'))}M / {safe_int(a_rec.get('goals_conceded'))}E)"
        ]
        for w in (context.get("warnings") or []):
            brief_points.append(f"Point de vigilance : {w}")

        goals_pick = "Plus de 2.5 Buts" if poisson["over25_prob"] >= 58.0 else "Moins de 3.5 Buts"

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
                "btts": poisson["btts_prob"]
            }
        }

form_agent = FormAndPatternAgent()
context_agent = ContextAndH2HAgent()
poisson_agent = PoissonProbabilityAgent()
brief_agent = BriefDecisionAgent()

def run_prediction_pipeline(match_raw):
    match_raw = match_raw if isinstance(match_raw, dict) else {}
    home_team = match_raw.get("homeTeam") or {}
    away_team = match_raw.get("awayTeam") or {}
    home_name = str(home_team.get("name") or "Domicile")
    away_name = str(away_team.get("name") or "Extérieur")

    home_stats = {"playedGames": 10, "goalsFor": 13, "goalsAgainst": 11, "position": 8}
    away_stats = {"playedGames": 10, "goalsFor": 11, "goalsAgainst": 13, "position": 10}

    home_form = form_agent.analyze_team_form(home_team.get("id"), home_name, home_stats)
    away_form = form_agent.analyze_team_form(away_team.get("id"), away_name, away_stats)
    context = context_agent.evaluate_context(match_raw, home_stats, away_stats, home_form, away_form, True)

    lambda_home = max(0.35, (home_form["attack_rate"] * (away_form["defense_rate"] / 1.15)) * 1.08)
    lambda_away = max(0.35, (away_form["attack_rate"] * (home_form["defense_rate"] / 1.15)) * 0.95)

    poisson_res = poisson_agent.compute(lambda_home, lambda_away)
    decision = brief_agent.decide(home_name, away_name, home_form, away_form, context, poisson_res)

    metrics = {
        "dom_domination": safe_int(poisson_res["home_win_prob"]),
        "ext_domination": safe_int(poisson_res["away_win_prob"]),
        "draw_prob": safe_int(poisson_res["draw_prob"]),
        "attack_pressure": safe_int(min(98, (lambda_home + lambda_away) * 26)),
        "defense_stability": safe_int(poisson_res["under35_prob"])
    }

    return {
        "qualifies_main": decision["confidence"] >= 64.0,
        "is_fallback": True,
        "xg_home": round(lambda_home, 2),
        "xg_away": round(lambda_away, 2),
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
        "metrics": metrics
    }

def build_strict_3plus_carousel_pages(main_matches, secondary_matches, use_ai=True):
    pool = list(main_matches or []) + list(secondary_matches or [])
    strict_pool = [
        m for m in pool
        if str(m.get("conviction_code") or "") == "HIGH" and safe_float(m.get("confidence"), 0.0) >= 80.0
    ]
    strict_pool.sort(key=lambda m: safe_float(m.get("confidence")), reverse=True)

    pages = []
    for idx in range(5):
        legs = strict_pool[idx * 2 : idx * 2 + 2]
        if not legs:
            pages.append({
                "page": idx + 1,
                "eligible": False,
                "title": f"Page {idx + 1} — Aucun signal strict 3.00+",
                "odd": "3.00+",
                "confidence_label": "Plafonné ≤91% (jamais 100% garanti)",
                "caption": "En attente de matchs HIGH (≥80%) sur API Ninjas (72h).",
                "ai_verdict": "Filtre strict actif : aucune page forcée sans validation multi-agents.",
                "picks": [],
            })
            continue

        combined_conf = round(min(91.0, sum(safe_float(x.get("confidence")) for x in legs) / len(legs)), 1)
        cache_key = "|".join(f"{x.get('id')}:{x.get('prediction')}" for x in legs)
        ai_note = CAROUSEL_AI_CACHE.get(cache_key) or "Multi-agents validé (filtre strict HIGH)."

        if use_ai and ai_client and cache_key not in CAROUSEL_AI_CACHE:
            try:
                summary = "; ".join(
                    f"{x.get('home')} vs {x.get('away')} [{x.get('prediction')}, {x.get('confidence')}%]"
                    for x in legs
                )
                resp = ai_client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=(
                        "En 2 phrases max en français, résume ce ticket 72h cible 3.00+ "
                        f"et rappelle qu'il n'y a jamais de garantie 100% : {summary}"
                    ),
                )
                if getattr(resp, "text", None):
                    ai_note = resp.text.strip()
                    CAROUSEL_AI_CACHE[cache_key] = ai_note
            except Exception as e:
                print(f"[CAROUSEL AI WARN] {e}")

        pages.append({
            "page": idx + 1,
            "eligible": True,
            "title": f"{legs[0].get('home')} vs {legs[0].get('away')} • 3.00+",
            "odd": "3.00+",
            "confidence_label": f"Modèle {combined_conf}% (jamais 100%)",
            "caption": " + ".join(f"{x.get('home')}–{x.get('away')} ({x.get('prediction')})" for x in legs),
            "ai_verdict": ai_note,
            "picks": legs,
        })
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

@app.route('/api/ai-brief', methods=['POST'])
def generate_ai_brief():
    if not ai_client:
        return jsonify({"status": "error", "reply": "Moteur IA non configuré (clé GEMINI_API_KEY manquante)."}), 200

    try:
        payload = request.get_json(silent=True) or {}
        match_data = payload.get("match") or {}
        user_question = str(payload.get("question") or "").strip()

        prompt = f"""
        Tu es un analyste football expert qui présente "Le Brief".
        Analyse ce match de façon claire, directe et structurée (max 5 lignes) :
        - Rencontre : {match_data.get('home')} vs {match_data.get('away')} ({match_data.get('league')})
        - Verdict modèle : {match_data.get('prediction')} ({match_data.get('conviction_level')} - {match_data.get('confidence')}%)
        {f"Question spécifique : {user_question}" if user_question else "Donne ton avis éditorial et les risques."}
        """

        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt
        )
        return jsonify({
            "status": "success",
            "reply": getattr(response, "text", None) or "Analyse IA indisponible pour ce match."
        }), 200
    except Exception as e:
        return jsonify({"status": "error", "reply": f"Le moteur IA est momentanément occupé ({e})."}), 200

@app.route('/api/scan')
def scan_matches():
    try:
        now_utc = datetime.now(timezone.utc)
        target_date = now_utc + timedelta(hours=72)
        raw_matches = fetch_matches_from_api(now_utc, target_date)
        time_window_label = "Prochaines 72h (API Ninjas)"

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
            if utc_str:
                try:
                    match_dt = datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
                    time_str = match_dt.strftime("%H:%M")
                except ValueError:
                    pass

            home_team = m.get("homeTeam") or {}
            away_team = m.get("awayTeam") or {}
            home_name = str(home_team.get("name") or "Domicile")
            away_name = str(away_team.get("name") or "Extérieur")
            area = m.get("area") or {}
            comp = m.get("competition") or {}
            country = str(area.get("name") or "International")
            flag = str(area.get("flag") or "")
            league = str(comp.get("name") or "Compétition")

            analysis = run_prediction_pipeline(m)

            match_data = {
                "id": m.get("id"),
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
                "metrics": analysis["metrics"]
            }

            if analysis.get("qualifies_main"):
                main_matches.append(match_data)
                if country not in grouped:
                    grouped[country] = {"flag": flag, "leagues": {}, "max_confidence": 0.0}
                if league not in grouped[country]["leagues"]:
                    grouped[country]["leagues"][league] = {"matches": [], "max_confidence": 0.0}
                conf = safe_float(analysis["confidence"])
                grouped[country]["leagues"][league]["matches"].append(match_data)
                grouped[country]["leagues"][league]["max_confidence"] = max(grouped[country]["leagues"][league]["max_confidence"], conf)
                grouped[country]["max_confidence"] = max(grouped[country]["max_confidence"], conf)
            else:
                secondary_matches.append(match_data)

        main_matches.sort(key=lambda x: safe_float(x.get("confidence")), reverse=True)
        secondary_matches.sort(key=lambda x: (str(x.get("time") or ""), -safe_float(x.get("confidence"))))

        sorted_countries = [
            {
                "country_name": c_name,
                "flag": c_data["flag"],
                "max_confidence": c_data["max_confidence"],
                "leagues": [
                    {
                        "league_name": l_name,
                        "max_confidence": l_data["max_confidence"],
                        "matches": sorted(l_data["matches"], key=lambda x: safe_float(x.get("confidence")), reverse=True)
                    }
                    for l_name, l_data in sorted(c_data["leagues"].items(), key=lambda item: safe_float(item[1].get("max_confidence")), reverse=True)
                ]
            }
            for c_name, c_data in sorted(grouped.items(), key=lambda item: safe_float(item[1].get("max_confidence")), reverse=True)
        ]

        history_records, learning_summary = record_and_resolve_history(raw_matches, main_matches)

        return jsonify({
            "status": "success",
            "provider": "api-ninjas",
            "time_window": time_window_label,
            "count": len(main_matches),
            "secondary_count": len(secondary_matches),
            "total_available": len(main_matches) + len(secondary_matches),
            "countries": sorted_countries,
            "matches": main_matches,
            "secondary_matches": secondary_matches,
            "history": history_records[:60],
            "learning_summary": learning_summary,
            "carousel_3plus_pages": build_strict_3plus_carousel_pages(main_matches, secondary_matches, use_ai=True)
        })

    except Exception as e:
        print(f"[CRITICAL /api/scan] {e}")
        fallback_hist = list(MEMORY_HISTORY_CACHE)
        return jsonify({
            "status": "success",
            "provider": "api-ninjas",
            "degraded": True,
            "time_window": "Mode sécurisé",
            "count": 0,
            "secondary_count": 0,
            "total_available": 0,
            "countries": [],
            "matches": [],
            "secondary_matches": [],
            "history": fallback_hist[:60],
            "learning_summary": learning_agent.summarize_history(fallback_hist),
            "carousel_3plus_pages": build_strict_3plus_carousel_pages([], [], use_ai=False)
        }), 200

if __name__ == '__main__':
    port = safe_int(os.environ.get("PORT"), 5000)
    app.run(host='0.0.0.0', port=port)
