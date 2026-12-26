"""Échanges avec le site Metaculus."""
from __future__ import annotations

import json
import os
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone

BASE = os.environ.get("METACULUS_API", "https://www.metaculus.com/api").rstrip("/")
TYPES = ("binary", "multiple_choice", "numeric", "discrete", "date")


class ErreurMetaculus(RuntimeError):
    """Le site n'a pas répondu ou a refusé une demande."""


class CleMetaculusRefusee(ErreurMetaculus):
    """La clé du robot est absente, fausse ou n'a plus accès."""


class HistoriqueAbsent(ErreurMetaculus):
    """Le site répond, mais sans l'historique du robot : mieux vaut s'arrêter que refaire les mêmes questions."""


def lire_date(valeur) -> datetime | None:
    if valeur in (None, ""):
        return None
    if isinstance(valeur, (int, float)):
        return datetime.fromtimestamp(valeur, timezone.utc)
    d = datetime.fromisoformat(str(valeur).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


@dataclass
class Question:
    post_id: int
    question_id: int
    type: str
    titre: str
    contexte: str
    criteres: str
    details: str
    unite: str
    statut: str
    ouverture: datetime | None
    fermeture: datetime | None
    resolution_prevue: datetime | None
    options: list[str] = field(default_factory=list)
    borne_min: float | None = None
    borne_max: float | None = None
    min_ouvert: bool = True
    max_ouvert: bool = True
    point_zero: float | None = None
    nb_valeurs: int = 200
    tournoi: str = ""
    mode: str = ""
    angle: str = ""          # consigne particulière du tournoi (« marche »), à la place de l'enquête habituelle
    avance: bool = False     # prévision de précaution, faite bien avant la limite : elle n'est jamais prioritaire
    brut: dict = field(default_factory=dict)

    @property
    def adresse(self) -> str:
        return f"https://www.metaculus.com/questions/{self.post_id}/"

    @property
    def derniere_prevision(self) -> dict:
        return (self.brut.get("my_forecasts") or {}).get("latest") or {}

    @property
    def deja_prevue(self) -> bool:
        return self.derniere_prevision.get("forecast_values") is not None

    @property
    def prevue_le(self) -> datetime | None:
        return lire_date(self.derniere_prevision.get("start_time"))

    @property
    def score(self) -> float | None:
        points = (self.brut.get("my_forecasts") or {}).get("score_data") or {}
        return points.get(f"{self.brut.get('default_score_type') or 'spot_peer'}_score")

    @property
    def resultat(self) -> str | None:
        return self.brut.get("resolution")

    @property
    def limite(self) -> datetime | None:
        """Dernier moment où une prévision compte : la fermeture, ou l'heure de notation quand elle tombe avant."""
        dates = [self.fermeture]
        if "spot" in str(self.brut.get("default_score_type") or ""):
            dates.append(lire_date(self.brut.get("spot_scoring_time")))
        return min((d for d in dates if d), default=None)

    def minutes_restantes(self, maintenant: datetime | None = None) -> float:
        if self.limite is None:
            return float("inf")
        return (self.limite - (maintenant or datetime.now(timezone.utc))).total_seconds() / 60


def questions_du_post(post: dict, tournoi: str = "", mode: str = "") -> list[Question]:
    """Un post contient soit une question, soit un groupe de sous-questions."""
    if post.get("question"):
        paires = [(post["question"], {})]
    elif post.get("group_of_questions"):
        groupe = post["group_of_questions"]
        paires = [(q, groupe) for q in groupe.get("questions") or []]
    else:
        return []
    resultat = []
    for q, groupe in paires:
        if q.get("type") not in TYPES:
            continue
        titre, commun = str(q.get("title") or q.get("label") or post.get("title") or ""), str(post.get("title") or "")
        if groupe and commun.rstrip(" ?") not in titre:  # sous-question réduite à « Oct 12 - Oct 23 » : on remet la question commune
            titre = f"{commun} ({titre})"
        if groupe and q.get("label") and q["label"] not in titre:
            titre = f"{titre} ({q['label']})"
        echelle = q.get("scaling") or {}
        fermetures = [d for d in (lire_date(q.get("scheduled_close_time")), lire_date(q.get("actual_close_time"))) if d]
        resultat.append(Question(
            post_id=post["id"], question_id=q["id"], type=q["type"], titre=titre.strip(),
            contexte=(q.get("description") or groupe.get("description") or "").strip(),
            criteres=(q.get("resolution_criteria") or groupe.get("resolution_criteria") or "").strip(),
            details=(q.get("fine_print") or groupe.get("fine_print") or "").strip(),
            unite=(q.get("unit") or "").strip(),
            statut=q.get("status") or "",
            ouverture=lire_date(q.get("open_time")),
            fermeture=min(fermetures) if fermetures else None,
            resolution_prevue=lire_date(q.get("scheduled_resolve_time")),
            options=list(q.get("options") or []),
            borne_min=echelle.get("range_min"), borne_max=echelle.get("range_max"),
            min_ouvert=bool(q.get("open_lower_bound")), max_ouvert=bool(q.get("open_upper_bound")),
            point_zero=echelle.get("zero_point"),
            nb_valeurs=int(q.get("inbound_outcome_count") or echelle.get("inbound_outcome_count") or 200),
            tournoi=tournoi, mode=mode, brut=q,
        ))
    return resultat


class Client:
    def __init__(self, cle: str | None = None, pause: float | None = None):
        self.cle = (cle or os.environ.get("METACULUS_TOKEN") or "").strip()
        if self.cle.lower().startswith("token "):
            self.cle = self.cle[6:].strip()
        if not self.cle:
            raise CleMetaculusRefusee("la clé METACULUS_TOKEN est absente des secrets GitHub")
        self.pause = float(os.environ.get("METACULUS_PAUSE", "2.5")) if pause is None else pause
        self._verrou = threading.Lock()
        self._dernier = 0.0
        self._tournois: list[dict] | None = None

    def _requete(self, methode: str, chemin: str, params: dict | None = None, corps=None, essais: int = 5):
        adresse = BASE + chemin + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        donnees = None if corps is None else json.dumps(corps).encode()
        erreur = ""
        for essai in range(essais):
            with self._verrou:  # jamais deux demandes trop rapprochées
                time.sleep(max(0.0, self._dernier + self.pause - time.monotonic()))
                self._dernier = time.monotonic()
            demande = urllib.request.Request(adresse, data=donnees, method=methode, headers={
                "Authorization": f"Token {self.cle}", "Content-Type": "application/json",
                "Accept": "application/json", "User-Agent": "robot-prevision/1.1"})
            attente = 4.0 * 2 ** essai
            try:
                with urllib.request.urlopen(demande, timeout=60) as reponse:
                    texte = reponse.read().decode("utf-8", "replace")
                    return json.loads(texte) if texte.strip() else {}
            except urllib.error.HTTPError as e:
                detail = " ".join(e.read().decode("utf-8", "replace").split())[:300]
                erreur = f"code {e.code} : {detail}"
                if e.code in (401, 403):
                    raise CleMetaculusRefusee(erreur) from None
                if e.code < 500 and e.code not in (408, 425, 429):
                    raise ErreurMetaculus(erreur) from None
                delai = (e.headers.get("Retry-After") or "") if e.headers else ""
                attente = max(attente, float(delai)) if delai.isdigit() else attente
            except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
                erreur = f"pas de réponse correcte ({e})"
            if essai < essais - 1 and self.pause:
                time.sleep(min(attente, 90) + random.random())
        raise ErreurMetaculus(f"le site ne répond pas après {essais} essais ({erreur})")

    # --- lecture ---------------------------------------------------------
    def moi(self) -> dict:
        return self._requete("GET", "/users/me/")

    def _posts(self, tournoi: str, statuts: list[str], ordre: str, maximum: int, textes: bool, **extra) -> list[dict]:
        posts: list[dict] = []
        while len(posts) < maximum:
            combien = min(100, maximum - len(posts))
            page = self._requete("GET", "/posts/", {
                "tournaments": tournoi, "statuses": statuts, "order_by": ordre,
                "forecast_type": ",".join(TYPES + ("group_of_questions",)),
                # sans with_cp, le site ne dit pas quelles questions le robot a déjà prévues ; le reste allège la réponse
                "with_cp": "true", "include_cp_history": "false", "include_cp_scores": "false", "include_movements": "false",
                "include_coherence": "false", "include_descriptions": "true" if textes else "false",
                "limit": combien, "offset": len(posts), **extra})
            lot = page.get("results") or []
            posts += lot
            if len(lot) < combien:
                break
        return posts

    def _questions(self, posts: list[dict], tournoi: str, mode: str = "") -> list[Question]:
        """Refuse de continuer si le site ne rend pas l'historique du robot : il referait sans fin les mêmes questions."""
        questions = []
        for post in posts:
            lot = questions_du_post(post, tournoi, mode)
            if any(not isinstance(q.brut.get("my_forecasts"), dict) for q in lot):
                lot = questions_du_post(self._requete("GET", f"/posts/{post['id']}/"), tournoi, mode)
                if any(not isinstance(q.brut.get("my_forecasts"), dict) for q in lot):
                    raise HistoriqueAbsent("le site ne dit plus quelles questions sont déjà prévues")
            questions += lot
        return questions

    def questions_ouvertes(self, tournoi: str, mode: str = "") -> list[Question]:
        posts = self._posts(tournoi, ["open"], "scheduled_close_time", 200, True)
        return [q for q in self._questions(posts, tournoi, mode) if q.statut == "open"]

    def tournois(self) -> list[dict]:
        """La liste officielle des tournois visibles, lue une seule fois par passage."""
        if self._tournois is None:
            self._tournois = [t for t in self._requete("GET", "/projects/tournaments/") if isinstance(t, dict)]
        return self._tournois

    def editions(self, prefixe: str, en_cours: bool = True) -> list[dict]:
        """Éditions d'un tournoi qui revient (market-pulse-26q4, market-pulse-27q1...), la plus récente d'abord."""
        liste = [t for t in self.tournois() if str(t.get("slug") or "").startswith(prefixe) and (t.get("is_ongoing") or not en_cours)]
        return sorted(liste, key=lambda t: str(t.get("start_date") or ""), reverse=True)

    def gains_pour_robots(self, projet: int) -> bool:
        """Le classement de ce tournoi donne-t-il droit à des gains aux robots ?"""
        tableaux = self._requete("GET", f"/leaderboards/project/{projet}/", {"primary_only": "true", "with_entries": "false"})
        return bool(tableaux) and tableaux[0].get("bot_exclusion_status") == 0

    def previsions_dernieres_24h(self, tournoi: str) -> int:
        limite = time.time() - 24 * 3600
        posts = self._posts(tournoi, ["open", "closed", "resolved"], "-open_time", 80, False)
        return sum(1 for p in posts for q in questions_du_post(p, tournoi) if q.prevue_le and q.prevue_le.timestamp() > limite)

    def questions_prevues(self, tournoi: str, mon_id: int) -> list[Question]:
        # surtout pas de tri par date de résolution : le site écarterait les questions déjà résolues
        posts = self._posts(tournoi, ["open", "closed", "resolved"], "-open_time", 600, False, forecaster_id=mon_id)
        return [q for q in self._questions(posts, tournoi) if q.deja_prevue]

    def relire(self, question: Question) -> Question | None:
        post = self._requete("GET", f"/posts/{question.post_id}/")
        for q in questions_du_post(post, question.tournoi, question.mode):
            if q.question_id == question.question_id:
                return q
        return None

    def classement(self, tournoi: str | int) -> dict | None:
        """Ma ligne au classement : rang, points, gain provisoire et nombre de participants."""
        projet = tournoi if isinstance(tournoi, int) else self._requete("GET", f"/projects/tournaments/{tournoi}/")["id"]
        tableaux = self._requete("GET", f"/leaderboards/project/{projet}/", {"primary_only": "true"})
        if not tableaux or not tableaux[0].get("userEntry"):
            return None
        moi = tableaux[0]["userEntry"]
        return {"rang": moi.get("rank"), "points": moi.get("score"), "gain": moi.get("prize"),
                "participants": sum(1 for e in tableaux[0].get("entries", []) if e.get("user")),
                "definitif": bool(tableaux[0].get("finalized"))}

    def minibenchs(self) -> list[dict]:
        return self._requete("GET", "/projects/minibenches/")

    # --- envoi -----------------------------------------------------------
    def envoyer_prevision(self, question: Question, valeur) -> None:
        champ = {"binary": "probability_yes", "multiple_choice": "probability_yes_per_category"}.get(question.type, "continuous_cdf")
        self._requete("POST", "/questions/forecast/", corps=[{
            "question": question.question_id, "source": "api", "probability_yes": None,
            "probability_yes_per_category": None, "continuous_cdf": None, champ: valeur}])

    def envoyer_commentaire(self, question: Question, texte: str) -> None:
        """Toujours privé : le règlement demande une explication, pas de la rendre publique."""
        self._requete("POST", "/comments/create/", corps={
            "on_post": question.post_id, "text": texte, "parent": None, "included_forecast": True, "is_private": True})
