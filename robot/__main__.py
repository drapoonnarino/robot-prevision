"""Commandes : python3 -m robot veille | prevoir | essai | bilan"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import bilan, cerveau, donnees, prevision
from .metaculus import CleMetaculusRefusee, Client, ErreurMetaculus, HistoriqueAbsent, Question

RACINE = Path(__file__).resolve().parent.parent
TOURNOI_ESSAI = "bot-testing-area"
ESSAIS_MAX = 3  # après 3 échecs, la question se repose : on n'y dépense plus de forfait pendant un moment
_verrou = threading.Lock()


def dire(texte: str) -> None:
    """Le journal est public : il ne contient ni prévision, ni raisonnement, ni clé."""
    with _verrou:
        print(f"{datetime.now(timezone.utc):%H:%M:%S}  {texte}", flush=True)


def lire_reglages() -> dict:
    return json.loads((RACINE / "reglages.json").read_text(encoding="utf-8"))


def prevenir(titre: str, texte: str) -> None:
    """Dépose un avis que le robot transforme en message GitHub (donc en e-mail) pour le propriétaire."""
    Path(os.environ.get("FICHIER_ALERTE", "alerte.md")).write_text(f"{titre}\n{texte}\n", encoding="utf-8")
    dire(f"ALERTE : {titre}")


def sortie(nom: str, valeur) -> None:
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"{nom}={valeur}\n")


Echecs = dict[int, tuple[int, int]]  # question -> (nombre d'échecs, heure du dernier)


def heure() -> int:
    return int(time.time() // 3600)


def lire_echecs() -> Echecs:
    """Échecs déjà subis par question (« 123:2:496500 »), transmis d'un passage au suivant."""
    echecs: Echecs = {}
    for bout in os.environ.get("ECHECS", "").split(","):
        morceaux = [m.strip() for m in bout.split(":")]
        if len(morceaux) in (2, 3) and all(m.isdigit() for m in morceaux):
            echecs[int(morceaux[0])] = (int(morceaux[1]), int(morceaux[2]) if len(morceaux) == 3 else heure())
    return {n: v for n, v in echecs.items() if heure() - v[1] < 14 * 24}


def ecrire_echecs(echecs: Echecs) -> None:
    sortie("echecs", ",".join(f"{n}:{fois}:{h}" for n, (fois, h) in sorted(echecs.items())[-60:]))


def au_repos(q: Question, echecs: Echecs) -> bool:
    """Trois échecs : pause de 12 heures si la question ferme bientôt, d'une semaine sinon."""
    fois, h = echecs.get(q.question_id, (0, 0))
    return fois >= ESSAIS_MAX and heure() - h < (12 if q.minutes_restantes() < 72 * 60 else 7 * 24)


def alerte_metaculus(e: Exception) -> None:
    prevenir("La clé Metaculus ne marche plus",
             "Le robot n'arrive plus à entrer sur Metaculus.\n\n"
             "1. Ouvre https://www.metaculus.com/accounts/settings/bots/ et copie la clé du robot (« Reveal API Key »).\n"
             "2. Dans ce dépôt : Settings > Secrets and variables > Actions > METACULUS_TOKEN > crayon, puis colle la clé.\n\n"
             "Le robot repart tout seul au passage suivant.")


def alerte_claude(e: Exception) -> None:
    prevenir("La clé Claude est à renouveler",
             "La clé qui relie le robot à ton abonnement Claude est refusée ou a expiré (elle dure un an).\n\n"
             "1. Sur ton ordinateur, ouvre un terminal et tape : claude setup-token\n"
             "2. Dans ce dépôt : Settings > Secrets and variables > Actions > CLAUDE_CODE_OAUTH_TOKEN > crayon, puis colle la nouvelle clé.\n\n"
             "Ne colle jamais cette clé ailleurs. Le robot repart tout seul au passage suivant.")


def alerte_historique(e: Exception) -> None:
    prevenir("Metaculus a changé quelque chose",
             "Le site ne dit plus au robot quelles questions il a déjà prévues. Pour ne pas refaire sans fin les mêmes et vider ton forfait, "
             "il s'arrête sur les tournois concernés.\n\nCopie ce message à Claude pour qu'il adapte le robot.")


def tournois_suivis(client: Client, reglages: dict) -> list[dict]:
    """Remplace un tournoi qui revient chaque trimestre (« market-pulse-* ») par ses éditions en cours."""
    suivis = []
    for t in reglages["tournois"]:
        if not str(t["id"]).endswith("*"):
            suivis.append({**t, "id": str(t["id"])})
            continue
        prefixe, jour = t["id"][:-1], datetime.now(timezone.utc)
        try:
            editions = [{**t, "id": e["slug"], "nom": e.get("name") or t["nom"]} for e in client.editions(prefixe)]
        except CleMetaculusRefusee:
            raise
        except ErreurMetaculus:  # liste illisible : on tente l'édition du trimestre
            editions = [{**t, "id": f"{prefixe}{jour:%y}q{(jour.month + 2) // 3}"}]
        if not editions:
            dire(f"{t['nom']} : pas d'édition en cours, le robot attend la prochaine")
        suivis += editions
    return suivis


def etape_due(q: Question, etapes: list[float]) -> float | None:
    """Faut-il prévoir maintenant ? Renvoie l'étape atteinte, en heures avant la limite, ou None.

    Sans étapes : une seule prévision, dès l'ouverture. Avec [240, 30] : une première à dix jours de la limite,
    par précaution, puis la vraie dans les trente dernières heures, avec les chiffres du moment.
    """
    if not etapes:
        return None if q.deja_prevue else 0.0
    atteintes = [e for e in etapes if q.minutes_restantes() <= e * 60]
    if not atteintes or q.limite is None:
        return None
    if q.prevue_le and q.prevue_le >= q.limite - timedelta(hours=min(atteintes)):
        return None
    return min(atteintes)


def a_prevoir(client: Client, reglages: dict) -> tuple[list[Question], Echecs]:
    """Questions à prévoir maintenant, les plus urgentes d'abord."""
    marge, choix, echecs = reglages["marge_avant_fermeture_minutes"], [], lire_echecs()
    debut_creux, fin_creux = reglages.get("heures_creuses_utc", [0, 24])
    creux = debut_creux <= datetime.now(timezone.utc).hour < fin_creux
    for t in tournois_suivis(client, reglages):
        try:
            ouvertes = client.questions_ouvertes(t["id"], t["mode"])
        except CleMetaculusRefusee:
            raise
        except ErreurMetaculus as e:
            dire(f"{t['nom']} : lecture impossible pour l'instant ({e})")
            if isinstance(e, HistoriqueAbsent):
                alerte_historique(e)
            continue
        nouvelles, etapes = [], t.get("etapes_heures") or []
        for q in ouvertes:
            etape = etape_due(q, etapes)
            if etape is None or q.minutes_restantes() <= marge or au_repos(q, echecs):
                continue
            q.angle, q.avance = t.get("angle", ""), bool(etapes) and etape > min(etapes)
            if q.avance:
                q.mode = "express"
                if not creux:
                    continue
            nouvelles.append(q)
        if nouvelles:
            faites = client.previsions_dernieres_24h(t["id"])
            reste = max(0, t["max_par_jour"] - faites)
            nouvelles.sort(key=lambda q: q.minutes_restantes())
            if len(nouvelles) > reste:
                dire(f"{t['nom']} : maximum du jour atteint, {len(nouvelles) - reste} question(s) laissée(s)")
            nouvelles = nouvelles[:reste]
        dire(f"{t['nom']} : {len(ouvertes)} question(s) ouverte(s), {len(nouvelles)} à prévoir")
        choix += nouvelles
    return sorted(choix, key=lambda q: q.minutes_restantes()), echecs


def choisir_mode(q: Question, niveau: str, reglages: dict) -> tuple[str, float] | None:
    """Le mode de recherche dépend du forfait restant et du temps avant la fermeture."""
    dispo = q.minutes_restantes() - reglages["marge_avant_fermeture_minutes"]
    voulu = q.mode if niveau == "normal" or q.mode == "express" else "leger"
    for mode in [voulu] + [m for m in ("leger", "express") if m != voulu]:
        duree = reglages["modes"][mode]["minutes_max"]
        if dispo >= duree + 6 or (mode == "express" and dispo >= 3):
            return mode, min(duree, dispo)
    return None


def traiter(client: Client, q: Question, mode: str, minutes: float, reglages: dict, forfait, essai: bool = False) -> None:
    dire(f"question {q.post_id} ({q.type}) : recherche en mode {mode}")
    valeur, texte = prevision.enqueter(q, reglages["modes"][mode], reglages["modele_de_secours"], minutes, forfait, dire)
    actuelle = client.relire(q)
    if actuelle is None or actuelle.statut not in ("open", ""):
        raise cerveau.EchecAgent("la question a fermé pendant la recherche")
    if actuelle.prevue_le != q.prevue_le and not essai:
        dire(f"question {q.post_id} : prévue entre-temps, rien à envoyer")
        return
    client.envoyer_prevision(q, valeur)
    dire(f"question {q.post_id} : prévision envoyée")
    try:
        client.envoyer_commentaire(q, texte)
        dire(f"question {q.post_id} : explication privée envoyée")
    except ErreurMetaculus as e:
        dire(f"question {q.post_id} : l'explication n'est pas passée ({e})")


def passer(client: Client, questions: list[Question], reglages: dict, echecs: Echecs, essai: bool = False) -> tuple[int, int, int]:
    """Traite les questions. Renvoie (réussies, ratées, remises à plus tard)."""
    debut = time.monotonic()
    forfait = cerveau.Forfait(reglages["forfait"])
    cerveau.sonder(forfait)
    niveau = forfait.niveau()
    dire({"normal": "forfait Claude : de la marge, recherche normale",
          "economie": "forfait Claude : déjà bien utilisé, recherche allégée",
          "pause": "forfait Claude : presque épuisé, le robot attend"}[niveau])
    if forfait.credits_actives:
        dire("attention : les crédits d'utilisation sont activés sur le compte ; le robot s'arrêtera plus tôt pour ne jamais y toucher")
    reussies = ratees = remises = 0
    cle_refusee: list[Exception] = []

    def un(q: Question) -> str:
        niveau = forfait.niveau()
        if cle_refusee or niveau == "pause" or (time.monotonic() - debut) / 60 > reglages["minutes_max_par_passage"]:
            return "remise"
        if q.avance and niveau != "normal":  # une simple précaution ne justifie pas d'entamer la réserve
            return "remise"
        choix = ("express", reglages["modes"]["express"]["minutes_max"]) if essai else choisir_mode(q, niveau, reglages)
        if choix is None:
            dire(f"question {q.post_id} : ferme trop tôt, laissée")
            return "ratee"
        try:
            traiter(client, q, *choix, reglages, forfait, essai)
            return "reussie"
        except cerveau.LimiteForfait as e:
            dire(f"question {q.post_id} : remise à plus tard ({e})")
            return "remise"
        except cerveau.CleClaudeRefusee as e:
            cle_refusee.append(e)
            return "remise"
        except (cerveau.EchecAgent, ErreurMetaculus, ValueError) as e:
            dire(f"question {q.post_id} : échec ({e})")
            return "ratee"
        except Exception as e:  # noqa: BLE001 - une panne imprévue sur une question ne doit ni bloquer les autres, ni se répéter sans fin
            dire(f"question {q.post_id} : panne imprévue ({type(e).__name__} : {str(e)[:150]})")
            return "ratee"

    with ThreadPoolExecutor(max_workers=reglages["questions_en_parallele"]) as equipe:
        taches = {equipe.submit(un, q): q for q in questions}
        for t in as_completed(taches):
            etat, numero = t.result(), taches[t].question_id
            if etat == "ratee":
                echecs[numero] = (echecs.get(numero, (0, 0))[0] + 1, heure())
            elif etat == "reussie":
                echecs.pop(numero, None)
            reussies, ratees, remises = reussies + (etat == "reussie"), ratees + (etat == "ratee"), remises + (etat == "remise")
    if cle_refusee:
        raise cle_refusee[0]
    return reussies, ratees, remises


def commande_veille(reglages: dict) -> int:
    questions, echecs = a_prevoir(Client(), reglages)
    sortie("a_faire", len(questions))
    ecrire_echecs(echecs)
    if not questions:
        dire("rien à prévoir : Claude n'est pas appelé, le forfait n'est pas touché")
    return 0


def commande_prevoir(reglages: dict) -> int:
    client = Client()
    questions, echecs = a_prevoir(client, reglages)
    if not questions:
        return 0
    try:
        r, e, p = passer(client, questions, reglages, echecs)
    finally:
        ecrire_echecs(echecs)
    dire(f"passage terminé : {r} prévision(s) envoyée(s), {e} échec(s), {p} remise(s) à plus tard")
    return 0


def commande_essai(reglages: dict) -> int:
    """Une question de chaque type, dans la zone d'essai de Metaculus (aucun point, aucun gain)."""
    client = Client()
    moi = client.moi()
    dire(f"clé Metaculus acceptée : compte « {moi.get('username')} »")
    if not moi.get("is_bot"):
        dire("PROBLÈME : cette clé est celle de ton compte personnel, pas celle du robot. Prends la clé sur https://www.metaculus.com/accounts/settings/bots/")
        return 1
    par_type: dict[str, Question] = {}
    for q in client.questions_ouvertes(TOURNOI_ESSAI, "express"):
        if q.minutes_restantes() > 30 and (q.type not in par_type or par_type[q.type].deja_prevue and not q.deja_prevue):
            par_type[q.type] = q
    for ligne in donnees.etat():
        dire(ligne)
    try:
        for t in tournois_suivis(client, reglages):
            try:
                dire(f"{t['nom']} : {len(client.questions_ouvertes(t['id']))} question(s) ouverte(s)")
            except ErreurMetaculus:
                dire(f"{t['nom']} : pas encore ouvert")
    except ErreurMetaculus as e:
        dire(f"liste des tournois illisible pour l'instant ({e})")
    if not par_type:
        dire("la zone d'essai n'a aucune question ouverte en ce moment : réessaie plus tard")
        return 1
    dire(f"essai sur {len(par_type)} question(s) : {', '.join(par_type)}")
    r, e, p = passer(client, list(par_type.values()), reglages, {}, essai=True)
    if r == len(par_type):
        dire(f"ESSAI RÉUSSI : {r} prévision(s) sur {len(par_type)} acceptée(s) par Metaculus")
        return 0
    dire(f"{'ESSAI PARTIEL' if r else 'ESSAI RATÉ'} : {r} réussie(s), {e} échec(s), {p} remise(s) à plus tard. Montre ces lignes à Claude.")
    return 0 if r > len(par_type) / 2 else 1


def main() -> int:
    commande = sys.argv[1] if len(sys.argv) > 1 else ""
    actions = {"veille": commande_veille, "prevoir": commande_prevoir, "essai": commande_essai,
               "bilan": lambda r: bilan.ecrire(Client(), r, RACINE / "BILAN.md", dire)}
    if commande not in actions:
        print(__doc__)
        return 2
    try:
        return actions[commande](lire_reglages())
    except CleMetaculusRefusee as e:
        dire(f"Metaculus refuse la clé ({e})")
        sortie("a_faire", 0)
        alerte_metaculus(e)
    except cerveau.CleClaudeRefusee as e:
        dire(f"Claude refuse la clé ({e})")
        alerte_claude(e)
    except cerveau.LimiteForfait as e:
        dire(f"{e} : le robot réessaiera au passage suivant")
        return 1 if commande == "essai" else 0
    except (ErreurMetaculus, cerveau.EchecAgent) as e:
        dire(f"passage interrompu : {e}")
        sortie("a_faire", 0)
        return 1 if commande == "essai" else 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
