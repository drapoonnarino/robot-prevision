"""Bilan hebdomadaire en français, écrit dans BILAN.md. Ne parle que des questions déjà résolues."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from . import courbes
from .metaculus import Client, ErreurMetaculus, Question


def _propre(texte: str, longueur: int = 90) -> str:
    texte = " ".join(texte.replace("|", "/").replace("[", "(").replace("]", ")").split())
    return texte if len(texte) <= longueur else texte[:longueur - 1].rstrip() + "…"


def _points(v) -> str:
    return f"{v:+.1f}".replace(".", ",") if isinstance(v, (int, float)) else "à venir"


def _reponse(q: Question) -> str:
    fixes = {"yes": "oui", "no": "non", "above_upper_bound": "au-dessus de l'échelle", "below_lower_bound": "en dessous de l'échelle"}
    texte = _propre(str(q.resultat), 30)
    return fixes.get(q.resultat) or (texte.replace(".", ",") if re.fullmatch(r"-?\d+\.\d+", texte) else texte)


def _dollars(v) -> str:
    return f"{v:,.0f} $".replace(",", " ") if isinstance(v, (int, float)) else "0 $"


def _calibration(questions: list[Question]) -> list[str]:
    """Quand le robot dit 70 %, est-ce que ça arrive 7 fois sur 10 ?"""
    cas = []
    for q in questions:
        v = q.derniere_prevision.get("forecast_values")
        if q.type == "binary" and q.resultat in ("yes", "no") and isinstance(v, list) and len(v) == 2:
            cas.append((v[1], q.resultat == "yes"))
    if len(cas) < 20:
        return []
    lignes = ["", "### Le robot est-il fiable quand il donne une probabilité ?", "", "| Il disait | Questions | C'est arrivé |", "|---|---|---|"]
    for a, b in ((0, .1), (.1, .3), (.3, .5), (.5, .7), (.7, .9), (.9, 1.01)):
        lot = [oui for p, oui in cas if a <= p < b]
        if lot:
            lignes.append(f"| {a:.0%} à {min(b, 1):.0%} | {len(lot)} | {sum(lot) / len(lot):.0%} |")
    return lignes


def _fourchettes(questions: list[Question]) -> list[str]:
    """La réponse tombe-t-elle 8 fois sur 10 dans la fourchette que le robot donnait à 80 % ?"""
    places = []
    for q in questions:
        v = q.derniere_prevision.get("forecast_values")
        if q.type not in ("numeric", "discrete") or not isinstance(v, list) or len(v) < 3 or None in (q.borne_min, q.borne_max):
            continue
        if q.resultat in ("below_lower_bound", "above_upper_bound"):
            places.append(v[0] / 2 if q.resultat == "below_lower_bound" else (1 + v[-1]) / 2)
            continue
        try:
            x = min(1.0, max(0.0, courbes.vers_position(float(q.resultat), q.borne_min, q.borne_max, q.point_zero))) * (len(v) - 1)
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        i = min(int(x), len(v) - 2)
        places.append(v[i] + (v[i + 1] - v[i]) * (x - i))
    if len(places) < 20:
        return []
    dedans = sum(0.1 <= p <= 0.9 for p in places) / len(places)
    avis = "ses fourchettes sont trop étroites" if dedans < 0.7 else "ses fourchettes sont trop larges" if dedans > 0.9 else "c'est la bonne largeur"
    return ["", f"Questions chiffrées : la réponse est tombée {dedans:.0%} du temps dans la fourchette que le robot donnait à 80 % ({len(places)} questions). Autrement dit, {avis}."]


def _autres_tournois(client: Client, reglages: dict, dire) -> list[str]:
    """Tournois en cours où le classement paie aussi les robots et que celui-ci ne joue pas."""
    suivis, lignes = [str(t["id"]) for t in reglages["tournois"]], []
    try:
        for t in client.tournois():
            nom, dotation = str(t.get("slug") or t["id"]), float(t.get("prize_pool") or 0)
            joue = any(nom.startswith(s[:-1]) if s.endswith("*") else s in (nom, str(t["id"])) for s in suivis)
            if t.get("is_ongoing") and dotation > 0 and not joue and client.gains_pour_robots(t["id"]):
                fin = f", jusqu'au {t['close_date'][8:10]}/{t['close_date'][5:7]}/{t['close_date'][:4]}" if t.get("close_date") else ""
                lignes.append(f"- [{_propre(str(t.get('name') or nom), 70)}](https://www.metaculus.com/tournament/{nom}/) : {_dollars(dotation)}{fin}")
    except (ErreurMetaculus, KeyError, TypeError, ValueError) as e:
        dire(f"autres tournois : liste illisible ({e})")
    if not lignes:
        return []
    return ["", "### Autres tournois avec des gains, ouverts aux robots", "", *lignes, "",
            "Le robot n'y joue pas : chaque tournoi a ses propres règles. Envoie cette liste à Claude pour qu'il les vérifie."]


def ecrire(client: Client, reglages: dict, fichier: Path, dire) -> int:
    moi = client.moi()
    lignes = ["# Bilan du robot", "", f"Compte Metaculus : {moi.get('username')}. Mis à jour le {datetime.now(timezone.utc):%d/%m/%Y}.", "",
              "| Tournoi | Prévues | Résolues | Points | Rang | Gain provisoire |", "|---|---|---|---|---|---|"]
    a_lire = []
    for t in reglages["tournois"]:
        if str(t["id"]).endswith("*"):
            try:
                a_lire += [(e.get("name") or t["nom"], e["slug"]) for e in client.editions(t["id"][:-1], en_cours=False)[:4]]
            except ErreurMetaculus as e:
                dire(f"{t['nom']} : liste illisible ({e})")
        elif t["id"] != "minibench":
            a_lire.append((t["nom"], t["id"]))
    if any(t["id"] == "minibench" for t in reglages["tournois"]):
        try:
            series = sorted(client.minibenchs(), key=lambda m: str(m.get("start_date") or ""), reverse=True)
            a_lire += [(m.get("name") or "MiniBench", m["id"]) for m in series[:6]]
        except (ErreurMetaculus, KeyError, TypeError) as e:
            dire(f"MiniBench : liste illisible ({e})")
    resolues_toutes: list[Question] = []
    for nom, tournoi in a_lire:
        try:
            prevues = client.questions_prevues(str(tournoi), moi["id"])
            if not prevues:
                continue
            rang = client.classement(tournoi) or {}
        except ErreurMetaculus as e:
            dire(f"{nom} : bilan impossible ({e})")
            continue
        resolues = [q for q in prevues if q.resultat not in (None, "", "annulled", "ambiguous")]
        resolues_toutes += resolues
        scores = [q.score for q in resolues if isinstance(q.score, (int, float))]
        place = f"{rang['rang']} sur {rang['participants']}" if rang.get("rang") else "à venir"
        lignes.append(f"| {_propre(nom, 60)} | {len(prevues)} | {len(resolues)} | {_points(sum(scores)) if scores else 'à venir'} | {place} | {_dollars(rang.get('gain'))} |")
        dire(f"{nom} : {len(prevues)} prévue(s), {len(resolues)} résolue(s)")
    if len(lignes) == 6:
        lignes = lignes[:4] + ["Aucune prévision pour l'instant."]
    else:
        lignes += ["", "Points : au-dessus de 0, le robot fait mieux que la moyenne des autres participants. "
                       "Le gain est provisoire : il bouge jusqu'à la fin du tournoi, et une part de moins de 50 $ n'est pas payée."]
    if resolues_toutes:
        resolues_toutes.sort(key=lambda q: q.resolution_prevue or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        lignes += ["", "### Dernières questions résolues", "", "| Question | Réponse | Points |", "|---|---|---|"]
        lignes += [f"| [{_propre(q.titre)}]({q.adresse}) | {_reponse(q)} | {_points(q.score)} |" for q in resolues_toutes[:20]]
    lignes += _calibration(resolues_toutes) + _fourchettes(resolues_toutes) + _autres_tournois(client, reglages, dire)
    fichier.write_text("\n".join(lignes) + "\n", encoding="utf-8")
    dire("bilan écrit")
    return 0
