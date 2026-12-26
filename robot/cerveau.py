"""Fait travailler Claude Code avec l'abonnement, sans jamais déclencher de facturation.

Trois protections contre un supplément :
  1. le programme ne reçoit que la clé d'abonnement ; une clé payante présente par erreur
     (ANTHROPIC_API_KEY) ne lui est jamais transmise ;
  2. s'il annonce qu'il puise dans des crédits d'utilisation, il est arrêté aussitôt ;
  3. le robot se met en pause avant d'atteindre la limite du forfait.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field

# Seules ces variables sont transmises au programme claude (ni clé Metaculus, ni accès GitHub).
TRANSMISES = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "HTTPS_PROXY", "NO_PROXY",
              "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "ANTHROPIC_BASE_URL")


class EchecAgent(RuntimeError):
    """Cette recherche n'a pas abouti ; une autre peut réussir."""


class LimiteForfait(RuntimeError):
    """Le forfait est épuisé pour l'instant (ou un supplément allait être facturé)."""


class CleClaudeRefusee(RuntimeError):
    """La clé d'abonnement est absente, fausse ou expirée."""


class Forfait:
    """Suit la part du forfait déjà utilisée, telle que Claude Code la communique."""

    def __init__(self, regles: dict):
        self.regles = regles
        self.fenetres: dict = {}
        self.credits_actives = False
        self.epuise = False
        self._verrou = threading.Lock()

    def noter(self, info: dict) -> None:
        with self._verrou:
            for nom, f in (info.get("unifiedWindows") or {}).items():
                if isinstance(f, dict):
                    self.fenetres[nom] = f
            if info.get("overageStatus") in ("allowed", "allowed_warning"):
                self.credits_actives = True
            if info.get("status") == "rejected" or info.get("isUsingOverage"):
                self.epuise = True

    def _part(self, nom: str) -> float:
        return float((self.fenetres.get(nom) or {}).get("utilization") or 0.0)

    def niveau(self) -> str:
        """normal, economie (recherche plus légère) ou pause (on n'appelle plus Claude)."""
        r = self.regles
        with self._verrou:
            cinq, semaine = self._part("five_hour"), self._part("seven_day")
            pause5, pause7 = r["pause_5h"], r["pause_semaine"]
            if self.credits_actives:
                pause5, pause7 = min(pause5, r["pause_si_credits_actives"]), min(pause7, r["pause_si_credits_actives"])
            if self.epuise or cinq >= pause5 or semaine >= pause7:
                return "pause"
            fin = (self.fenetres.get("seven_day") or {}).get("resetsAt")
            ecoule = 1 - max(0.0, min(1.0, (fin - time.time()) / (7 * 86400))) if fin else 1.0
            en_avance = semaine >= 0.4 and semaine > ecoule + r["avance_max_sur_la_semaine"]
            if cinq >= r["economie_5h"] or semaine >= r["economie_semaine"] or en_avance:
                return "economie"
            return "normal"


@dataclass
class Reponse:
    donnees: dict
    modele: str
    pages: list[str] = field(default_factory=list)
    recherches: int = 0


def _environnement(dossier: str) -> dict:
    cle = "".join((os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "").split())
    if not cle:
        raise CleClaudeRefusee("la clé CLAUDE_CODE_OAUTH_TOKEN est absente des secrets GitHub")
    env = {k: os.environ[k] for k in TRANSMISES if os.environ.get(k)}
    env.update(CLAUDE_CODE_OAUTH_TOKEN=cle, CLAUDE_CONFIG_DIR=os.path.join(dossier, "config"),
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1")
    return env


def _arreter(processus: subprocess.Popen) -> None:
    try:
        os.killpg(processus.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _lancer(arguments: list[str], consigne: str, minutes: float, forfait: Forfait | None) -> tuple[dict | None, list[dict], str]:
    """Lance claude et lit ses messages au fil de l'eau. Renvoie (résultat, outils utilisés, raison d'arrêt)."""
    resultat, outils, raison = None, [], ""
    with tempfile.TemporaryDirectory(prefix="robot-") as dossier:
        travail = os.path.join(dossier, "travail")
        os.mkdir(travail)
        programme = os.environ.get("CLAUDE_PROGRAMME", "claude")
        with open(os.path.join(dossier, "erreurs.txt"), "w+") as erreurs:
            try:
                p = subprocess.Popen([programme, *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=erreurs,
                                     text=True, encoding="utf-8", errors="replace", cwd=travail, env=_environnement(dossier), start_new_session=True)
            except FileNotFoundError:
                raise EchecAgent("le programme claude n'est pas installé") from None
            depasse = threading.Event()

            def au_bout_du_temps():
                depasse.set()
                _arreter(p)
            minuteur = threading.Timer(minutes * 60, au_bout_du_temps)
            minuteur.start()
            try:
                try:
                    p.stdin.write(consigne)
                    p.stdin.close()
                except BrokenPipeError:
                    pass
                for ligne in p.stdout:
                    try:
                        m = json.loads(ligne)
                    except ValueError:
                        continue
                    if m.get("type") == "rate_limit_event":
                        info = m.get("rate_limit_info") or {}
                        if forfait:
                            forfait.noter(info)
                        if info.get("isUsingOverage"):
                            raison = "credits"
                            _arreter(p)
                            break
                    elif m.get("type") == "assistant":
                        for bloc in (m.get("message") or {}).get("content") or []:
                            if isinstance(bloc, dict) and bloc.get("type") == "tool_use":
                                outils.append({"nom": bloc.get("name"), "entree": bloc.get("input") or {}})
                    elif m.get("type") == "result":
                        resultat = m
                p.wait(timeout=30)
            except subprocess.TimeoutExpired:
                _arreter(p)
            finally:
                minuteur.cancel()
                if p.poll() is None:
                    _arreter(p)
                    p.wait()
                p.stdout.close()
            if depasse.is_set() and resultat is None:
                raison = "temps"
            if resultat is None and not raison:
                erreurs.seek(0)
                raison = "arret : " + " ".join(erreurs.read().split())[-300:]
    return resultat, outils, raison


def _verifier(resultat: dict | None, raison: str, forfait: Forfait | None) -> dict:
    if raison == "credits":
        raise LimiteForfait("des crédits d'utilisation allaient être consommés : arrêt immédiat")
    if raison == "temps":
        raise EchecAgent("temps dépassé")
    if resultat is None:
        raise EchecAgent(raison or "aucune réponse")
    if resultat.get("is_error"):
        texte = str(resultat.get("result") or resultat.get("errors") or "")[:200]
        code, genre = resultat.get("api_error_status"), str(resultat.get("api_error") or "")
        if genre == "usage_limit_reached" or "credits_required" in genre or (code == 429 and "limit" in texte.lower() and "reset" in texte.lower()):
            if forfait:
                forfait.epuise = True
            raise LimiteForfait("limite du forfait atteinte")
        if code == 401 or resultat.get("api_error_type") == "authentication_error" or "Not logged in" in texte or "/login" in texte:
            raise CleClaudeRefusee(texte)
        raise EchecAgent(f"erreur {code or ''} {texte}".strip())
    return resultat


BASE = ["-p", "--output-format", "stream-json", "--verbose", "--strict-mcp-config", "--setting-sources", "",
        "--permission-mode", "dontAsk", "--no-session-persistence"]


def sonder(forfait: Forfait) -> None:
    """Tout petit appel, avant de travailler : la clé est-elle bonne, combien de forfait reste-t-il ?"""
    resultat, _, raison = _lancer(BASE + ["--model", "haiku", "--tools", "", "--max-turns", "1", "--system-prompt", "Reply with the word OK."],
                                  "OK?", 2, forfait)
    _verifier(resultat, raison, forfait)


def demander(consigne: str, systeme: str, schema: dict, *, modele: str, effort: str, secours: str | None,
             recherches: int, minutes: float, forfait: Forfait | None) -> Reponse:
    """Une enquête complète. recherches = 0 : Claude répond sans aller sur Internet."""
    outils = "WebSearch,WebFetch" if recherches else ""
    arguments = BASE + ["--model", modele, "--effort", effort, "--tools", outils, "--max-turns", str(recherches * 3 + 8),
                        "--json-schema", json.dumps(schema), "--system-prompt", systeme]
    if outils:
        arguments += ["--allowedTools", outils]
    if secours and secours != modele:
        arguments += ["--fallback-model", secours]
    resultat, utilises, raison = _lancer(arguments, consigne, minutes, forfait)
    resultat = _verifier(resultat, raison, forfait)
    donnees = resultat.get("structured_output")
    if not isinstance(donnees, dict):
        raise EchecAgent(f"pas de réponse chiffrée ({resultat.get('subtype')})")
    pages = []
    for u in utilises:
        url = str(u["entree"].get("url") or "") if u["nom"] == "WebFetch" else ""
        if url.startswith("http") and url not in pages:
            pages.append(url)
    vrai_modele = max((resultat.get("modelUsage") or {modele: {}}).items(), key=lambda e: (e[1] or {}).get("outputTokens", 0))[0]
    return Reponse(donnees=donnees, modele=vrai_modele, pages=pages,
                   recherches=sum(1 for u in utilises if u["nom"] in ("WebSearch", "WebFetch")))
