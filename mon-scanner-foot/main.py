import os
import math
import time
import requests
from datetime import datetime, timedelta, timezone
from flask import Flask, render_template, jsonify

app = Flask(__name__)

API_KEY = os.environ.get("FOOTBALL_DATA_KEY", "6a7f0cc1d0594fe48481f70b3dc9cfe7")
BASE_URL = "https://api.football-data.org/v4"
HEADERS = {"X-Auth-Token": API_KEY}

STANDINGS_CACHE = {}
TEAM_FORM_CACHE = {}
H2H_CACHE = {}

# Structure dédiée aux absences clés par nom d'équipe exact de l'API
# Exemple :
# KEY_ABSENCES_DB = {
#     "Tottenham Hotspur": {
#         "injured": ["Simons", "Odobert"],
#         "suspended": [],
#         "missing": ["Savio"]
#     }
# }
KEY_ABSENCES_DB = {}

# ==========================================
# FONCTIONS REQUÊTES & CACHE
# ==========================================

def api_get(endpoint, params=None, timeout=8):
    if not API_KEY:
        return None
    try:
        req = requests.get(f"{BASE_URL}{endpoint}", headers=HEADERS, params=params, timeout=timeout)
        if req.status_code == 200:
            return req.json()
    except Exception as e:
        print(f"Erreur API {endpoint}: {e}")
    return None

def fetch_matches_from_api(date_from, date_to):
    params = {
        "dateFrom": date_from.strftime("%Y-%m-%d"),
        "dateTo": date_to.strftime("%Y-%m-%d")
    }
    data = api_get("/matches", params=params, timeout=10)
    return data.get("matches", []) if data else []

def get_league_standings(competition_id):
    now = time.time()
    if competition_id in STANDINGS_CACHE:
        cached_data, timestamp = STANDINGS_CACHE[competition_id]
        if now - timestamp < 3600:
            return cached_data

    data = api_get(f"/competitions/{competition_id}/standings", timeout=6)
    if data:
        standings_data = data.get("standings", [])
        STANDINGS_CACHE[competition_id] = (standings_data, now)
        return standings_data
    return []

def get_team_recent_matches(team_id, limit=6):
    now = time.time()
    if team_id in TEAM_FORM_CACHE:
        cached_data, timestamp = TEAM_FORM_CACHE[team_id]
        if now - timestamp < 3600:
            return cached_data

    data = api_get(f"/teams/{team_id}/matches", params={"status": "FINISHED", "limit": limit}, timeout=6)
    matches = data.get("matches", []) if data else []
    TEAM_FORM_CACHE[team_id] = (matches, now)
    return matches

def get_match_h2h(match_id):
    now = time.time()
    if match_id in H2H_CACHE:
        cached_data, timestamp = H2H_CACHE[match_id]
        if now - timestamp < 7200:
            return cached_data

    data = api_get(f"/matches/{match_id}/head2head", params={"limit": 5}, timeout=6)
    matches = data.get("matches", []) if data else []
    H2H_CACHE[match_id] = (matches, now)
    return matches

def extract_home_away_records(team_id, recent_matches, season_stats):
    home_played = 0
    home_wins = 0
    away_played = 0
    away_wins = 0
    recent_gf = 0
    recent_ga = 0

    for m in recent_matches:
        score = m.get("score", {}).get("fullTime", {})
        hg, ag = score.get("home"), score.get("away")
        if hg is None or ag is None:
            continue

        is_home = m.get("homeTeam", {}).get("id") == team_id
        gf = hg if is_home else ag
        ga = ag if is_home else hg
        recent_gf += gf
        recent_ga += ga

        if is_home:
            home_played += 1
            if hg > ag:
                home_wins += 1
        else:
            away_played += 1
            if ag > hg:
                away_wins += 1

    season_gf = season_stats.get("goalsFor", recent_gf)
    season_ga = season_stats.get("goalsAgainst", recent_ga)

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
    info = absences_db.get(team_name, {})
    injured = info.get("injured", [])
    suspended = info.get("suspended", [])
    missing = info.get("missing", [])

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
# SYSTÈME MULTI-AGENTS (MÉTHODE "LE BRIEF")
# ==========================================

class FormAndPatternAgent:
    """AGENT 1 : Analyse de la forme récente, victoires dom/ext, buts et séries"""
    def analyze_team_form(self, team_id, team_name, season_stats):
        recent = get_team_recent_matches(team_id, limit=6)
        played = max(1, season_stats.get("playedGames", 1))
        season_gf = season_stats.get("goalsFor", 0) / played
        season_ga = season_stats.get("goalsAgainst", 0) / played

        sorted_recent = sorted(recent, key=lambda x: x.get("utcDate", ""), reverse=True)[:5]
        records = extract_home_away_records(team_id, sorted_recent, season_stats)
        absences = evaluate_absences(team_name)

        if not sorted_recent:
            notes = [f"Bilan buts saison : {records['goals_scored']} marqués / {records['goals_conceded']} encaissés"]
            if absences["summary"]:
                notes.append(f"Absences : {absences['summary']}")
            return {
                "has_recent": False,
                "attack_rate": season_gf,
                "defense_rate": season_ga,
                "form_string": season_stats.get("form", "N/A"),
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
            score = m.get("score", {}).get("fullTime", {})
            h_g = score.get("home")
            a_g = score.get("away")
            if h_g is None or a_g is None:
                continue

            is_home = m.get("homeTeam", {}).get("id") == team_id
            gf = h_g if is_home else a_g
            ga = a_g if is_home else h_g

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

        blended_attack = (recent_gf * 0.55) + (season_gf * 0.45)
        blended_defense = (recent_ga * 0.55) + (season_ga * 0.45)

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
            "form_string": "-".join(form_chars),
            "wins_last5": wins,
            "winless_streak": winless,
            "low_scoring_streak": low_scoring,
            "records": records,
            "absences": absences,
            "notes": notes
        }

class ContextAndH2HAgent:
    """AGENT 2 : Contexte compétition, H2H, absences clés et détection de pièges"""
    def evaluate_context(self, match_raw, home_stats, away_stats, home_form, away_form, is_fallback):
        comp_type = match_raw.get("competition", {}).get("type", "LEAGUE")
        is_cup = comp_type == "CUP"
        match_id = match_raw.get("id")

        h2h_matches = get_match_h2h(match_id) if match_id else []
        home_id = match_raw.get("homeTeam", {}).get("id")
        away_id = match_raw.get("awayTeam", {}).get("id")

        h2h_home_wins = 0
        h2h_away_wins = 0
        h2h_draws = 0

        for hm in h2h_matches:
            sc = hm.get("score", {}).get("fullTime", {})
            hg, ag = sc.get("home"), sc.get("away")
            if hg is None or ag is None:
                continue
            hm_home_id = hm.get("homeTeam", {}).get("id")
            if hg == ag:
                h2h_draws += 1
            elif (hg > ag and hm_home_id == home_id) or (ag > hg and hm_home_id == away_id):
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

        pos_diff = away_stats.get("position", 10) - home_stats.get("position", 10)

        if pos_diff >= 3 and h2h_away_wins >= 2 and h2h_away_wins > h2h_home_wins:
            warnings.append(f"Piège H2H : l'outsider a remporté {h2h_away_wins} des {len(h2h_matches)} dernières confrontations")
            trap_penalty += 8.0
        elif pos_diff <= -3 and h2h_home_wins >= 2 and h2h_home_wins > h2h_away_wins:
            warnings.append(f"Piège H2H : l'équipe à domicile pose problème au favori ({h2h_home_wins} victoires H2H)")
            trap_penalty += 8.0

        if pos_diff >= 4 and home_form["winless_streak"] >= 3:
            warnings.append("Favori domicile en panne de résultats récents")
            trap_penalty += 7.0
        if pos_diff <= -4 and away_form["winless_streak"] >= 3:
            warnings.append("Favori extérieur en difficulté récemment")
            trap_penalty += 7.0

        h_abs = home_form["absences"]
        a_abs = away_form["absences"]
        if h_abs["summary"]:
            warnings.append(f"Absents domicile : {h_abs['summary']}")
            trap_penalty += h_abs["penalty"]
        if a_abs["summary"]:
            warnings.append(f"Absents extérieur : {a_abs['summary']}")
            trap_penalty += a_abs["penalty"]

        h2h_summary = f"{h2h_home_wins}V - {h2h_draws}N - {h2h_away_wins}D" if h2h_matches else "Aucun historique récent"

        return {
            "is_cup": is_cup,
            "comp_type": comp_type,
            "pos_diff": pos_diff,
            "h2h_summary": h2h_summary,
            "warnings": warnings,
            "trap_penalty": min(25.0, trap_penalty)
        }

class PoissonProbabilityAgent:
    """AGENT 3 : Moteur probabiliste (Loi de Poisson étendue)"""
    def compute(self, lambda_home, lambda_away):
        def poisson_pmf(k, lamb):
            return (math.pow(lamb, k) * math.exp(-lamb)) / math.factorial(k)

        max_prob = 0.0
        best_score = (1, 0)
        home_win_prob = 0.0
        draw_prob = 0.0
        away_win_prob = 0.0
        btts_prob = 0.0
        over15_prob = 0.0
        over25_prob = 0.0
        under35_prob = 0.0

        for h in range(7):
            for a in range(7):
                p = poisson_pmf(h, lambda_home) * poisson_pmf(a, lambda_away)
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
    """AGENT 4 : Synthèse façon 'Le Brief' (Verdict, Conviction & Arguments)"""
    def decide(self, home_name, away_name, home_form, away_form, context, poisson):
        trap_penalty = context["trap_penalty"]
        is_cup = context["is_cup"]
        pos_diff = context["pos_diff"]

        if poisson["under35_prob"] >= 82.0 and (home_form["low_scoring_streak"] >= 3 or away_form["low_scoring_streak"] >= 3 or trap_penalty >= 7.0):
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
            base_conf = max(65.0, poisson["under35_prob"] - trap_penalty)

        confidence = round(max(55.0, min(91.0, base_conf)), 1)

        if confidence >= 80.0 and trap_penalty == 0:
            conviction_level = "Je suis sûr"
            conviction_code = "HIGH"
        elif confidence >= 72.0 and trap_penalty <= 7.0:
            conviction_level = "Je le sens bien"
            conviction_code = "MEDIUM"
        else:
            conviction_level = "Un petit doute"
            conviction_code = "CAUTION"

        brief_points = []
        if home_form["notes"]:
            brief_points.append(f"{home_name} : {home_form['notes'][0]}")
        if away_form["notes"]:
            brief_points.append(f"{away_name} : {away_form['notes'][0]}")
        brief_points.append(
            f"Bilan buts : {home_name} ({home_form['records']['goals_scored']}M / {home_form['records']['goals_conceded']}E) "
            f"vs {away_name} ({away_form['records']['goals_scored']}M / {away_form['records']['goals_conceded']}E)"
        )
        if context["h2h_summary"] != "Aucun historique récent":
            brief_points.append(f"Face-à-face récent : {context['h2h_summary']}")
        for w in context["warnings"]:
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
            "warnings": context["warnings"],
            "h2h_summary": context["h2h_summary"],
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

# Initialisation des Agents
form_agent = FormAndPatternAgent()
context_agent = ContextAndH2HAgent()
poisson_agent = PoissonProbabilityAgent()
brief_agent = BriefDecisionAgent()

def run_prediction_pipeline(match_raw):
    home_team = match_raw.get("homeTeam", {})
    away_team = match_raw.get("awayTeam", {})
    home_id = home_team.get("id")
    away_id = away_team.get("id")
    home_name = home_team.get("name", "Domicile")
    away_name = away_team.get("name", "Extérieur")
    comp_id = match_raw.get("competition", {}).get("id")

    standings = get_league_standings(comp_id)
    home_stats = None
    away_stats = None

    for table_group in standings:
        for entry in table_group.get("table", []):
            tid = entry.get("team", {}).get("id")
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

    # Ajustement des xG selon l'attaque, la défense et l'impact des absences clés
    home_absence_factor = max(0.75, 1.0 - (home_form["absences"]["penalty"] * 0.015))
    away_absence_factor = max(0.75, 1.0 - (away_form["absences"]["penalty"] * 0.015))

    lambda_home = max(0.35, (home_form["attack_rate"] * (away_form["defense_rate"] / 1.15)) * 1.08 * home_absence_factor)
    lambda_away = max(0.35, (away_form["attack_rate"] * (home_form["defense_rate"] / 1.15)) * 0.95 * away_absence_factor)

    poisson_res = poisson_agent.compute(lambda_home, lambda_away)
    decision = brief_agent.decide(
        home_name,
        away_name,
        home_form,
        away_form,
        context,
        poisson_res
    )

    if decision["confidence"] < 64.0:
        return None

    xg_h = round(lambda_home, 2)
    xg_a = round(lambda_away, 2)

    metrics = {
        "dom_domination": int(poisson_res["home_win_prob"]),
        "ext_domination": int(poisson_res["away_win_prob"]),
        "draw_prob": int(poisson_res["draw_prob"]),
        "attack_pressure": int(min(98, (xg_h + xg_a) * 26)),
        "defense_stability": int(poisson_res["under35_prob"])
    }

    return {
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
        "metrics": metrics
    }

# ==========================================
# ROUTES FLASK
# ==========================================

@app.route('/')
def home():
    return render_template('index.html')

@app.route('/api/scan')
def scan_matches():
    try:
        now_utc = datetime.now(timezone.utc)
        target_date = now_utc + timedelta(hours=12)
        raw_matches = fetch_matches_from_api(now_utc, target_date)
        time_window_label = "Prochaines 12h"

        if not raw_matches:
            target_date = now_utc + timedelta(hours=48)
            raw_matches = fetch_matches_from_api(now_utc, target_date)
            time_window_label = "Prochaines 48h (Le Brief Étendu)"

        flat_matches = []
        grouped = {}

        for m in raw_matches:
            status = m.get("status", "")
            if status in ["FINISHED", "IN_PLAY", "PAUSED", "CANCELLED", "POSTPONED"]:
                continue

            utc_str = m.get("utcDate", "")
            if not utc_str:
                continue
            try:
                match_dt = datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
            except ValueError:
                continue

            home_team = m.get("homeTeam", {})
            away_team = m.get("awayTeam", {})
            if not home_team.get("id") or not away_team.get("id") or not m.get("competition", {}).get("id"):
                continue

            analysis = run_prediction_pipeline(m)
            if analysis is None:
                continue

            home_name = home_team.get("name", "Domicile")
            away_name = away_team.get("name", "Extérieur")
            country = m.get("area", {}).get("name", "International")
            flag = m.get("area", {}).get("flag", "")
            league = m.get("competition", {}).get("name", "Championnat")

            match_data = {
                "id": m.get("id"),
                "home": home_name,
                "away": away_name,
                "home_crest": home_team.get("crest", ""),
                "away_crest": away_team.get("crest", ""),
                "league": league,
                "country": country,
                "flag": flag,
                "utc_date": utc_str,
                "time": match_dt.strftime("%H:%M"),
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

            flat_matches.append(match_data)

            if country not in grouped:
                grouped[country] = {"flag": flag, "leagues": {}, "max_confidence": 0}
            if league not in grouped[country]["leagues"]:
                grouped[country]["leagues"][league] = {"matches": [], "max_confidence": 0}

            conf = analysis["confidence"]
            grouped[country]["leagues"][league]["matches"].append(match_data)

            if conf > grouped[country]["leagues"][league]["max_confidence"]:
                grouped[country]["leagues"][league]["max_confidence"] = conf
            if conf > grouped[country]["max_confidence"]:
                grouped[country]["max_confidence"] = conf

        flat_matches.sort(key=lambda x: x["confidence"], reverse=True)

        sorted_countries = []
        for c_name, c_data in sorted(grouped.items(), key=lambda item: item[1]["max_confidence"], reverse=True):
            sorted_leagues = []
            for l_name, l_data in sorted(c_data["leagues"].items(), key=lambda item: item[1]["max_confidence"], reverse=True):
                l_data["matches"].sort(key=lambda x: x["confidence"], reverse=True)
                sorted_leagues.append({
                    "league_name": l_name,
                    "max_confidence": l_data["max_confidence"],
                    "matches": l_data["matches"]
                })

            sorted_countries.append({
                "country_name": c_name,
                "flag": c_data["flag"],
                "max_confidence": c_data["max_confidence"],
                "leagues": sorted_leagues
            })

        return jsonify({
            "status": "success",
            "time_window": time_window_label,
            "count": len(flat_matches),
            "countries": sorted_countries,
            "matches": flat_matches
        })

    except Exception as e:
        print(f"Erreur globale dans /api/scan: {e}")
        return jsonify({
            "status": "error",
            "message": str(e),
            "countries": [],
            "matches": []
        }), 200

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    app.run(host='0.0.0.0', port=port)
