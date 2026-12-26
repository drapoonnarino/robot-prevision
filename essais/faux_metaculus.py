"""Faux site Metaculus : mêmes adresses, mêmes filtres et mêmes contrôles que le vrai (repris de son code public)."""
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

CLE = "0123456789abcdef0123456789abcdef01234567"
ORDRES = {"published_at", "open_time", "vote_score", "comment_count", "forecasts_count", "forecasters_count", "scheduled_close_time", "scheduled_resolve_time",
          "cp_reveal_time", "user_last_forecasts_date", "user_next_withdraw_time", "unread_comment_count", "weekly_movement", "divergence", "news_hotness", "hotness", "score"}


def iso(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


class Site:
    def __init__(self):
        self.remettre()

    def remettre(self):
        self.tournois = {"spring-futureeval-2027": 33232, "minibench": 40001, "bot-testing-area": 32977}
        self.fiches = {}      # informations de la liste officielle des tournois, par nom court
        self.sans_robots = set()  # tournois dont le classement exclut les robots
        self.sans_historique = False  # le site cesse de dire ce que le robot a déjà prévu
        self.posts, self.commentaires, self.demandes, self.pannes = [], [], [], 0
        self.robot, self.numero = True, 1000
        self.verrou = threading.Lock()

    def tournoi(self, slug, numero, nom=None, ferme=60 * 24 * 40, dotation="7500.00", debut=-9999, robots=True):
        self.tournois[slug] = numero
        self.fiches[slug] = {"id": numero, "type": "tournament", "name": nom or slug, "slug": slug, "prize_pool": dotation, "start_date": iso(debut), "close_date": iso(ferme),
                             "forecasting_end_date": None, "is_ongoing": ferme > 0, "score_type": "spot_peer_tournament", "bot_leaderboard_status": "exclude_and_show"}
        if not robots:
            self.sans_robots.add(numero)

    def question(self, type_, tournoi="minibench", ferme=170, ouvre=-10, statut="open", **k):
        self.numero += 2
        q = {"id": self.numero + 1, "title": f"Question {type_} {self.numero}?", "type": type_, "status": statut, "open_time": iso(ouvre), "scheduled_close_time": iso(ferme),
             "actual_close_time": iso(ferme), "spot_scoring_time": iso(ferme), "cp_reveal_time": iso(ferme), "default_score_type": "spot_peer",
             "scheduled_resolve_time": iso(ferme + 5000), "resolution": None, "options": None, "label": "", "unit": "",
             "open_lower_bound": None, "open_upper_bound": None, "inbound_outcome_count": None, "scaling": {"range_min": None, "range_max": None, "zero_point": None},
             "description": "Contexte.", "resolution_criteria": "Critères précis.", "fine_print": "", "my_forecasts": {"history": [], "latest": None, "score_data": {}}}
        e = {c: k.pop(c) for c in ("range_min", "range_max", "zero_point") if c in k}
        q.update(k)
        if type_ in ("numeric", "discrete", "date"):
            q["inbound_outcome_count"] = q["inbound_outcome_count"] or 200
            q["scaling"].update(e, inbound_outcome_count=q["inbound_outcome_count"])
        post = {"id": self.numero, "title": q["title"], "tournoi": tournoi, "question": q}
        self.posts.append(post)
        return post

    def groupe(self, sous, tournoi="minibench", titre="Groupe", criteres="Critères du groupe"):
        posts = [self.question(*a, tournoi=tournoi, **k) for a, k in sous]
        for p in posts:
            self.posts.remove(p)
        self.numero += 2
        qs = [p["question"] for p in posts]
        for i, q in enumerate(qs):
            q["label"] = q["label"] or f"cas {i + 1}"
            q["title"] = f"{titre} ({q['label']})"
        for q in qs:
            q["description"], q["resolution_criteria"], q["fine_print"] = "", "", ""
        post = {"id": self.numero, "title": titre, "tournoi": tournoi, "group_of_questions": {"description": "Contexte du groupe", "resolution_criteria": criteres, "fine_print": "", "questions": qs}}
        self.posts.append(post)
        return post

    def questions(self):
        for p in self.posts:
            for q in ([p["question"]] if p.get("question") else p["group_of_questions"]["questions"]):
                yield p, q


SITE = Site()


def vue(post, avec_cp=True, textes=True):
    """Ce que le site laisse voir à un robot : questions/serializers/common.py et la grille publiée dans docs/openapi.yml."""
    copie = json.loads(json.dumps(post))
    for q in [copie["question"]] if copie.get("question") else copie["group_of_questions"]["questions"]:
        prevue = bool(q["my_forecasts"]["latest"])
        if not avec_cp or SITE.sans_historique:
            del q["my_forecasts"]  # sans with_cp=true, la liste ne rend pas les prévisions déjà faites
        if not textes:
            for c in ("description", "resolution_criteria", "fine_print"):
                q.pop(c)
        elif q["status"] != "open" and not prevue:
            q.update(description=None, resolution_criteria=None, fine_print=None)
        if not prevue:
            q["resolution"] = None
        q.update(aggregations=None, possibilities=None, options_history=None, all_options_ever=None)
    return copie


def controler(q, d):
    """questions/serializers/common.py : ForecastWriteSerializer.validate"""
    py, pc, cdf = d.get("probability_yes"), d.get("probability_yes_per_category"), d.get("continuous_cdf")
    if q["type"] == "binary":
        assert not pc and not cdf, "champs en trop"
        assert py is not None and 0.001 <= float(py) <= 0.999, "probability_yes hors limites"
        return [1 - py, py]
    if q["type"] == "multiple_choice":
        assert not py and not cdf, "champs en trop"
        assert set(pc) == set(q["options"]), "options différentes"
        assert all(0.001 <= v <= 0.999 for v in pc.values()), "option hors limites"
        assert abs(sum(pc.values()) - 1) <= 1e-8 + 1e-5, f"somme {sum(pc.values())}"
        return [pc[o] for o in q["options"]]
    assert not py and not pc and cdf, "courbe absente"
    n = q["inbound_outcome_count"]
    cdf = [round(v, 10) for v in cdf]
    assert len(cdf) == n + 1, f"{len(cdf)} points au lieu de {n + 1}"
    pas = [round(b - a, 9) for a, b in zip(cdf, cdf[1:])]
    assert all(p >= round(0.01 / n, 9) for p in pas), "pas trop petit"
    assert all(p <= 0.2 * 200 / n for p in pas), "pas trop grand"
    assert cdf[0] >= 0.001 if q["open_lower_bound"] else cdf[0] == 0.0, "borne basse"
    assert cdf[-1] <= 0.999 if q["open_upper_bound"] else cdf[-1] == 1.0, "borne haute"
    return cdf


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def rep(self, code, obj, **entetes):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(b)))
        for k, v in entetes.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(b)

    def entree(self, corps=None):
        with SITE.verrou:
            SITE.demandes.append((self.command, self.path))
            if SITE.pannes > 0:
                SITE.pannes -= 1
                self.rep(429 if SITE.pannes % 2 else 502, {"detail": "trop de demandes"}, Retry_After="1")
                return False
        if self.headers.get("Authorization") != f"Token {CLE}":
            self.rep(403, {"detail": "Invalid token."})
            return False
        return True

    def do_GET(self):
        if not self.entree():
            return
        u = urlparse(self.path)
        p, chemin = parse_qs(u.query, keep_blank_values=True), u.path.removeprefix("/api")
        if chemin == "/users/me/":
            return self.rep(200, {"id": 7, "username": "robot-essai", "is_bot": SITE.robot})
        if m := re.fullmatch(r"/posts/(\d+)/", chemin):
            post = next((x for x in SITE.posts if x["id"] == int(m[1])), None)
            return self.rep(200, vue(post)) if post else self.rep(404, {"detail": "Not found."})
        if chemin == "/projects/minibenches/":
            return self.rep(200, [{"id": 40001, "name": "MiniBench 14 déc.", "slug": "minibench", "start_date": iso(-9999)}])
        if chemin == "/projects/tournaments/":
            return self.rep(200, list(SITE.fiches.values()))
        if m := re.fullmatch(r"/projects/tournaments/([\w-]+)/", chemin):
            return self.rep(200, {"id": SITE.tournois[m[1]]}) if m[1] in SITE.tournois else self.rep(404, {"detail": "Not found."})
        if m := re.fullmatch(r"/leaderboards/project/(\d+)/", chemin):
            if p.get("with_entries", ["true"])[0] == "false":
                return self.rep(200, [{"entries": [], "bot_exclusion_status": 2 if int(m[1]) in SITE.sans_robots else 0, "finalized": False}])
            moi = {"user": {"id": 7}, "rank": 12, "score": 345.6, "prize": 87.5}
            return self.rep(200, [{"entries": [moi] + [{"user": {"id": i}, "rank": i} for i in range(100, 250)] + [{"user": None, "rank": None}], "userEntry": moi, "finalized": False}])
        if chemin != "/posts/":
            return self.rep(404, {"detail": "Not found."})
        for t in p.get("tournaments", []):
            if t not in SITE.tournois and not (t.isdigit() and int(t) in SITE.tournois.values()):
                return self.rep(400, {"tournaments": [f"Tournament with slug `{t}` does not exist"]})
        ordre = p.get("order_by", [""])[0]
        assert ordre.lstrip("-") in ORDRES, f"tri inconnu du site : {ordre}"
        types = [x.strip() for x in p["forecast_type"][0].split(",")] if len(p.get("forecast_type", [])) == 1 else p.get("forecast_type", [])
        noms = {str(v): k for k, v in SITE.tournois.items()}
        cibles = [noms.get(t, t) for t in p.get("tournaments", [])]
        res = []
        for post in SITE.posts:
            qs = [post["question"]] if post.get("question") else post["group_of_questions"]["questions"]
            genre = post["question"]["type"] if post.get("question") else "group_of_questions"
            if post["tournoi"] not in cibles or genre not in types or not any(q["status"] in p.get("statuses", []) for q in qs):
                continue
            if "forecaster_id" in p and not any(q["my_forecasts"]["latest"] for q in qs):
                continue
            if ordre.lstrip("-") == "scheduled_resolve_time" and all(q["resolution"] for q in qs):
                continue  # posts/services/feed.py : ce tri écarte les questions résolues
            res.append(vue(post, p.get("with_cp", ["false"])[0] == "true", p.get("include_descriptions", ["true"])[0] == "true"))
        cle = ordre.lstrip("-")
        res.sort(key=lambda x: str((x.get("question") or x["group_of_questions"]["questions"][0]).get(cle) or ""), reverse=ordre.startswith("-"))
        limite, debut = min(100, int(p["limit"][0])), int(p["offset"][0])
        self.rep(200, {"next": "suite", "previous": None, "results": res[debut:debut + limite]})  # « next » est toujours rempli, même sur une page vide

    def do_POST(self):
        corps = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"null")
        if not self.entree():
            return
        chemin = urlparse(self.path).path.removeprefix("/api")
        if chemin == "/questions/forecast/":
            for d in corps:
                q = next((q for _, q in SITE.questions() if q["id"] == d["question"]), None)
                if q is None:
                    return self.rep(400, [{"question": ["does not exist"]}])
                if datetime.fromisoformat(q["scheduled_close_time"].replace("Z", "+00:00")) < datetime.now(timezone.utc) or q["status"] != "open":
                    return self.rep(405, {"error": f"Question {q['id']} is already closed to forecasting !"})
                try:
                    valeurs = controler(q, d)
                except AssertionError as e:
                    return self.rep(400, [{"non_field_errors": [str(e)]}])
                q["my_forecasts"]["latest"] = {"start_time": time.time(), "end_time": None, "forecast_values": valeurs}
                q["my_forecasts"]["history"].append(1)
            return self.rep(201, {"first_forecast_project_ids": []})
        if chemin == "/comments/create/":
            if not any(p["id"] == corps["on_post"] for p in SITE.posts):
                return self.rep(400, {"on_post": ["Post does not exist"]})
            SITE.commentaires.append(corps)
            return self.rep(201, {"id": len(SITE.commentaires)})
        self.rep(404, {"detail": "Not found."})


def demarrer():
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{s.server_port}/api"
