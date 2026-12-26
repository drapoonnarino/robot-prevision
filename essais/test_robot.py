"""Contrôles automatiques : python3 essais/test_robot.py
Le vrai programme claude tourne contre un faux serveur local ; le faux site Metaculus applique les vraies règles."""
import contextlib
import io
import os
import re
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

ICI = Path(__file__).resolve().parent
sys.path[:0] = [str(ICI), str(ICI.parent)]
import fausses_donnees
import faux_claude
import faux_metaculus as fm

os.environ.update(METACULUS_API=fm.demarrer(), METACULUS_TOKEN=fm.CLE, METACULUS_PAUSE="0", ANTHROPIC_BASE_URL=faux_claude.demarrer(),
                  CLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat01-FAUSSE\n", ANTHROPIC_API_KEY="cle-payante-a-ne-jamais-utiliser", NO_PROXY="127.0.0.1",
                  DONNEES_PAUSE="0", **fausses_donnees.demarrer())
from robot import __main__ as robot, cerveau, consignes, courbes, donnees, prevision
from robot.metaculus import questions_du_post

SITE, IA, SOURCES = fm.SITE, faux_claude.S, fausses_donnees.SOURCES
YAHOO = "Resolves as the return of [CL](https://finance.yahoo.com/quote/CL%3DF/history/) minus that of [ES](https://finance.yahoo.com/quote/ES%3DF/history/)."
OPTIONS = ["Oui, avant mars", "Non : « jamais » (100 %)", 'Autre / "divers"', "Zoé & Cie"]


REGLAGES = robot.lire_reglages


def dans(heures):
    """Question du tournoi trimestriel qui ferme dans tant d'heures."""
    return dict(ferme=heures * 60, ouvre=-60 * 24, range_min=-15, range_max=15, open_lower_bound=True, open_upper_bound=True, unit="pp")


def une_de_chaque(tournoi):
    q = SITE.question
    return [q("binary", tournoi), q("multiple_choice", tournoi, options=OPTIONS),
            q("numeric", tournoi, range_min=0, range_max=500, open_lower_bound=False, open_upper_bound=True, unit="M$"),
            q("numeric", tournoi, range_min=-2.5, range_max=7.5, open_lower_bound=True, open_upper_bound=True),
            q("numeric", tournoi, range_min=10, range_max=1e6, zero_point=0, open_lower_bound=True, open_upper_bound=False),
            q("discrete", tournoi, range_min=-0.5, range_max=12.5, inbound_outcome_count=13, open_lower_bound=False, open_upper_bound=True),
            q("discrete", tournoi, range_min=-0.5, range_max=90.5, inbound_outcome_count=91, open_lower_bound=False, open_upper_bound=False),
            q("date", tournoi, range_min=1798761600, range_max=1814400000, open_lower_bound=False, open_upper_bound=True),
            SITE.groupe([(("binary",), {}), (("binary",), {}), (("binary",), {}), (("numeric",), dict(range_min=0, range_max=10, open_lower_bound=False, open_upper_bound=False))], tournoi)]


class Essais(unittest.TestCase):
    def setUp(self):
        SITE.remettre()
        IA.remettre()
        SOURCES.remettre()
        donnees._memoire.clear()
        donnees._muettes.clear()
        self.reglages(heures_creuses_utc=[0, 24])
        self.dossier = tempfile.TemporaryDirectory()
        os.environ["FICHIER_ALERTE"] = str(Path(self.dossier.name) / "alerte.md")
        os.environ["GITHUB_OUTPUT"] = str(Path(self.dossier.name) / "sortie")
        os.environ["ECHECS"] = ""

    def tearDown(self):
        self.dossier.cleanup()

    def reglages(self, **changes):
        lus = {**REGLAGES(), **changes}
        robot.lire_reglages = lambda: lus

    def lancer(self, commande):
        sys.argv = ["robot", commande]
        tampon = io.StringIO()
        with contextlib.redirect_stdout(tampon):
            code = robot.main()
        self.journal = tampon.getvalue()
        return code

    def alerte(self):
        f = Path(os.environ["FICHIER_ALERTE"])
        return f.read_text(encoding="utf-8") if f.exists() else ""

    def sortie(self):
        return Path(os.environ["GITHUB_OUTPUT"]).read_text() if Path(os.environ["GITHUB_OUTPUT"]).exists() else ""

    def prevues(self):
        return sum(1 for _, q in SITE.questions() if q["my_forecasts"]["latest"])

    def agents(self):
        return [a for a in IA.appels if a["structure"]]

    def test_01_saison_tous_les_types(self):
        une_de_chaque("spring-futureeval-2027")
        self.assertEqual(self.lancer("prevoir"), 0, self.journal)
        self.assertEqual(self.prevues(), 12, self.journal)
        self.assertEqual(len(SITE.commentaires), 12)
        self.assertTrue(all(c["is_private"] and c["included_forecast"] for c in SITE.commentaires))
        self.assertEqual({a["modele"] for a in self.agents()}, {"claude-opus-5-6", "claude-sonnet-5-6"})
        self.assertEqual(len(self.agents()), 24)
        self.assertEqual({a["effort"] for a in self.agents()}, {"high"})
        # Claude n'a que la recherche web : aucun outil capable d'exécuter ou de lire des fichiers
        for a in self.agents():
            self.assertLessEqual(set(a["outils"]), {"StructuredOutput", "WebFetch", "WebSearch", "DeferredToolPlaceholder"})
        # jamais la clé payante, toujours la clé d'abonnement (nettoyée)
        self.assertEqual({a["auth"] for a in IA.appels}, {"Bearer sk-ant-oat01-FAUSSE"})
        self.assertEqual({a["cle_api"] for a in IA.appels}, {None})
        # journal public : ni prévision, ni raisonnement, ni clé
        sans_heures = re.sub(r"(?m)^\d\d:\d\d:\d\d", "", self.journal)
        for interdit in ("SECRET-RAISONNEMENT", "37", "%", fm.CLE, "FAUSSE", "cle-payante"):
            self.assertNotIn(interdit, sans_heures)
        self.assertNotIn(fm.CLE, "".join(a["texte"] for a in IA.appels))

    def test_02_rien_a_faire_ne_touche_pas_au_forfait(self):
        p = SITE.question("binary")
        p["question"]["my_forecasts"]["latest"] = {"start_time": time.time(), "forecast_values": [.5, .5]}
        SITE.question("binary", statut="closed", ferme=-5)
        self.assertEqual(self.lancer("veille"), 0)
        self.assertIn("a_faire=0", self.sortie())
        self.assertEqual(self.lancer("prevoir"), 0)
        self.assertEqual(IA.appels, [])

    def test_03_deuxieme_passage_ne_refait_rien(self):
        SITE.question("binary")
        self.lancer("prevoir")
        n = len(IA.appels)
        self.lancer("prevoir")
        self.assertEqual((len(IA.appels), len(SITE.commentaires)), (n, 1))

    def test_04_minibench_plus_leger(self):
        SITE.question("binary", "minibench")
        self.lancer("prevoir")
        self.assertEqual([(a["modele"], a["effort"]) for a in self.agents()], [("claude-sonnet-5-6", "medium")])

    def test_05_forfait_epuise(self):
        IA.mode = "limite"
        SITE.question("binary")
        self.assertEqual(self.lancer("prevoir"), 0)
        self.assertEqual((self.prevues(), self.agents(), self.alerte()), (0, [], ""))
        self.assertIn("réessaiera", self.journal)

    def test_06_cle_claude_expiree(self):
        IA.mode = "cle"
        SITE.question("binary")
        self.assertEqual(self.lancer("prevoir"), 1)
        self.assertIn("La clé Claude est à renouveler", self.alerte())

    def test_07_cle_metaculus_refusee(self):
        os.environ["METACULUS_TOKEN"] = "fausse"
        try:
            self.assertEqual(self.lancer("veille"), 1)
        finally:
            os.environ["METACULUS_TOKEN"] = fm.CLE
        self.assertIn("La clé Metaculus ne marche plus", self.alerte())
        self.assertIn("a_faire=0", self.sortie())

    def test_08_jamais_de_credits(self):
        IA.mode = "credits"
        SITE.question("binary")
        self.assertEqual(self.lancer("prevoir"), 0)
        self.assertEqual((self.prevues(), len(IA.appels)), (0, 1), self.journal)

    def test_09_credits_actives_arret_plus_tot(self):
        IA.mode, IA.u5 = "credits_actifs", 0.72
        SITE.question("binary")
        self.lancer("prevoir")
        self.assertEqual((self.prevues(), self.agents()), (0, []))
        self.assertIn("crédits d'utilisation sont activés", self.journal)

    def test_10_economie_puis_pause(self):
        for u5, u7, fin7, agents in [(.65, .2, 3 * 86400, 1), (.1, .85, 3 * 86400, 1), (.1, .6, 5 * 86400, 1), (.1, .6, 2 * 86400, 2), (.9, .2, 3 * 86400, 0), (.1, .95, 3 * 86400, 0)]:
            SITE.remettre()
            IA.remettre(u5=u5, u7=u7, fin7=fin7)
            SITE.question("binary", "spring-futureeval-2027")
            self.lancer("prevoir")
            self.assertEqual(len(self.agents()), agents, (u5, u7, fin7, self.journal))
            self.assertEqual(self.prevues(), min(agents, 1))

    def test_11_reponse_fausse_corrigee(self):
        for genre in (dict(type_="numeric", range_min=0, range_max=10, open_lower_bound=False, open_upper_bound=False), dict(type_="multiple_choice", options=OPTIONS)):
            SITE.remettre()
            IA.remettre(invalides=1)
            SITE.question(**genre)
            self.lancer("prevoir")
            self.assertEqual((self.prevues(), len(self.agents())), (1, 2), self.journal)
            self.assertIn("A forecast was refused", self.agents()[1]["texte"])

    def test_12_un_modele_en_panne(self):
        IA.modeles_en_panne = ("opus",)
        SITE.question("binary", "spring-futureeval-2027")
        self.lancer("prevoir")
        self.assertEqual(self.prevues(), 1, self.journal)

    def test_13_fermeture_proche(self):
        SITE.question("binary", "spring-futureeval-2027", ferme=12)
        SITE.question("binary", "spring-futureeval-2027", ferme=3)
        self.lancer("prevoir")
        self.assertEqual([a["effort"] for a in self.agents()], ["low"])
        self.assertEqual(self.prevues(), 1)

    def test_14_site_en_difficulte(self):
        SITE.question("binary")
        SITE.pannes = 3
        self.lancer("prevoir")
        self.assertEqual(self.prevues(), 1, self.journal)

    def test_15_question_fermee_pendant_la_recherche(self):
        p = SITE.question("binary")
        original = prevision.enqueter

        def et_ferme(*a, **k):
            r = original(*a, **k)
            p["question"]["status"] = "closed"
            return r
        prevision.enqueter = et_ferme
        try:
            self.assertEqual(self.lancer("prevoir"), 0)
        finally:
            prevision.enqueter = original
        self.assertEqual(self.prevues(), 0)
        self.assertIn("a fermé pendant la recherche", self.journal)

    def test_16_enquete_bloquee_est_coupee(self):
        IA.lenteur = 60
        post = SITE.question("binary")
        q = questions_du_post(post)[0]
        debut = time.time()
        with self.assertRaises(cerveau.EchecAgent):
            cerveau.demander("?", "x", consignes.schema(q), modele="sonnet", effort="low", secours=None, recherches=2, minutes=0.1, forfait=None)
        self.assertLess(time.time() - debut, 15)

    def test_17_maximum_par_jour(self):
        for _ in range(15):
            SITE.question("binary")
        self.lancer("prevoir")
        self.assertEqual(self.prevues(), 12)
        self.lancer("prevoir")
        self.assertEqual(self.prevues(), 12, "le maximum du jour doit tenir d'un passage à l'autre")

    def test_18_essai(self):
        une_de_chaque("bot-testing-area")
        self.assertEqual(self.lancer("essai"), 0, self.journal)
        self.assertIn("ESSAI RÉUSSI : 5", self.journal)
        self.assertEqual(self.lancer("essai"), 0, "l'essai doit pouvoir être refait")
        SITE.robot = False
        self.assertEqual(self.lancer("essai"), 1)
        self.assertIn("celle de ton compte personnel", self.journal)

    def test_19_bilan(self):
        import random
        random.seed(1)
        for i in range(30):
            p = SITE.question("binary", "spring-futureeval-2027", statut="resolved", ferme=-500, title=f"Un | titre [piégé] {i}")
            y = random.random()
            p["question"].update(resolution=random.choice(["yes", "no"]), my_forecasts={"latest": {"start_time": time.time() - 9e5, "forecast_values": [1 - y, y]}, "score_data": {"spot_peer_score": 12.3}})
        p = SITE.question("binary", "minibench", ferme=-9)
        p["question"].update(status="closed", my_forecasts={"latest": {"start_time": time.time() - 9e5, "forecast_values": [.5, .5]}, "score_data": {}})
        racine, robot.RACINE = robot.RACINE, Path(self.dossier.name)
        try:
            (robot.RACINE / "reglages.json").write_text((racine / "reglages.json").read_text())
            self.assertEqual(self.lancer("bilan"), 0)
            self.texte = (robot.RACINE / "BILAN.md").read_text(encoding="utf-8")
        finally:
            robot.RACINE = racine
        self.assertIn("| Saison printemps 2027 | 30 | 30 | +369,0 | 12 sur 151 | 88 $ |", self.texte)
        self.assertIn("| MiniBench 14 déc. | 1 | 0 | à venir |", self.texte)
        self.assertIn("fiable", self.texte)
        if os.environ.get("MONTRER"):
            print(self.texte)

    def test_21_trois_echecs_puis_on_arrete(self):
        IA.modeles_en_panne = ("opus", "sonnet")
        bonne, q = SITE.question("binary"), SITE.question("binary")["question"]["id"]
        bonne["question"]["my_forecasts"]["latest"] = {"start_time": 1, "forecast_values": [.5, .5]}
        for n in (1, 2, 3):
            self.lancer("prevoir")
            os.environ["ECHECS"] = self.sortie().split("echecs=")[-1].strip()
            self.assertEqual(os.environ["ECHECS"], f"{q}:{n}:{robot.heure()}")
        IA.appels.clear()
        self.lancer("veille")
        self.assertIn(f"a_faire=0\nechecs={q}:3:", self.sortie(), "la mémoire doit survivre aux passages sans travail")
        self.lancer("prevoir")
        self.assertEqual(IA.appels, [])
        # après 12 heures de repos, une question encore ouverte a droit à une nouvelle chance, et la réussite efface l'ardoise
        IA.remettre()
        os.environ["ECHECS"] = f"{q}:3:{robot.heure() - 13},bizarre,7:x"
        self.lancer("prevoir")
        self.assertEqual(len(self.agents()), 1, self.journal)
        self.assertTrue(self.sortie().endswith("echecs=\n"), self.sortie())

    # --- tournoi trimestriel sur les marchés ---------------------------------
    def trimestre(self, *heures, **k):
        SITE.tournoi("market-pulse-27q1", 33500, "Market Pulse Challenge 27Q1")
        SITE.tournoi("market-pulse-26q4", 33131, "Market Pulse Challenge 26Q4", ferme=-60)
        return SITE.groupe([(("numeric",), {**dans(h), "label": f"Période {h}", **k}) for h in heures], "market-pulse-27q1", titre="How much will CL returns exceed ES?", criteres=YAHOO)

    def etat_questions(self, post):
        return [bool(q["my_forecasts"]["latest"]) for q in post["group_of_questions"]["questions"]]

    def test_22_groupe_lu_en_une_fois(self):
        SITE.groupe([(("binary",), {}) for _ in range(6)])
        self.lancer("prevoir")
        self.assertEqual(self.prevues(), 6)
        details = [c for m, c in SITE.demandes if m == "GET" and c.startswith("/api/posts/") and "?" not in c]
        self.assertEqual(len(details), 6, "une seule relecture par question, juste avant l'envoi")

    def test_23_site_sans_historique(self):
        SITE.question("binary")
        SITE.sans_historique = True
        self.lancer("prevoir")
        self.assertEqual((self.prevues(), IA.appels), (0, []), self.journal)
        self.assertIn("Metaculus a changé quelque chose", self.alerte())

    def test_24_trimestriel_au_bon_moment(self):
        post = self.trimestre(20, 100, 400)
        self.lancer("prevoir")
        self.assertEqual(self.etat_questions(post), [True, True, False], self.journal)
        faits = {(a["modele"], a["effort"]) for a in self.agents()}
        self.assertEqual(faits, {("claude-opus-5-6", "medium"), ("claude-sonnet-5-6", "low")})
        self.assertTrue(all("the market analyst" in a["texte"] for a in self.agents()))
        self.assertIn("**Période 20**", "".join(c["text"] for c in SITE.commentaires))
        n = len(IA.appels)
        self.lancer("prevoir")
        self.assertEqual(len(IA.appels), n, "rien à refaire au passage suivant")
        # trois jours plus tard, la deuxième question entre dans ses trente dernières heures : elle est refaite, une seule fois
        q = post["group_of_questions"]["questions"][1]
        q.update(scheduled_close_time=fm.iso(25 * 60), actual_close_time=fm.iso(25 * 60), spot_scoring_time=fm.iso(25 * 60))
        q["my_forecasts"]["latest"]["start_time"] -= 75 * 3600
        IA.appels.clear()
        self.lancer("prevoir")
        self.assertEqual([(a["modele"], a["effort"]) for a in self.agents()], [("claude-opus-5-6", "medium")], self.journal)
        self.lancer("prevoir")
        self.assertEqual(len(self.agents()), 1)

    def test_25_trimestriel_pas_ouvert(self):
        self.lancer("prevoir")
        self.assertIn("pas d'édition en cours", self.journal)
        SITE.tournoi("market-pulse-26q4", 33131, ferme=-60)
        self.lancer("prevoir")
        self.assertIn("pas d'édition en cours", self.journal)
        self.assertEqual(IA.appels, [])

    def test_26_precaution_seulement_quand_c_est_calme(self):
        post = self.trimestre(20, 100)
        h = datetime.now(timezone.utc).hour
        self.reglages(heures_creuses_utc=[(h + 1) % 24, (h + 1) % 24])
        self.lancer("prevoir")
        self.assertEqual(self.etat_questions(post), [True, False], self.journal)
        self.reglages(heures_creuses_utc=[0, 24])
        IA.remettre(u5=0.65)
        post = self.trimestre(20, 100)
        self.lancer("prevoir")
        self.assertEqual(self.etat_questions(post), [True, False], self.journal)
        self.assertEqual([(a["modele"], a["effort"]) for a in self.agents()], [("claude-sonnet-5-6", "medium")])

    def test_27_heure_de_notation_avant_la_fermeture(self):
        post = self.trimestre(100, spot_scoring_time=fm.iso(20 * 60))
        passee = self.trimestre(100, spot_scoring_time=fm.iso(-20))
        self.lancer("prevoir")
        self.assertEqual((self.etat_questions(post), self.etat_questions(passee)), ([True], [False]), self.journal)
        self.assertEqual([a["effort"] for a in self.agents()], ["medium"])

    def test_28_tableau_de_donnees_melange(self):
        for valable in (True, False):
            SITE.remettre()
            IA.remettre(table=0 if valable else -1)
            post = self.trimestre(20, title="How much will CL returns exceed ES?")
            self.lancer("prevoir")
            texte = self.agents()[0]["texte"]
            self.assertIn("# Data sheet", texte)
            self.assertIn("100 x (end / start - 1) for CL=F, minus the same for ES=F", texte)
            self.assertIn("Implied volatility for CL=F (FRED OVXCLS)", texte)
            q = questions_du_post(post)[0]
            recu = q.derniere_prevision["forecast_values"]
            seule = prevision.lire(q, {"percentiles": {consignes.cle_centile(c): -15 + 30 * (0.25 + 0.5 * i / 14) for i, c in enumerate(consignes.CENTILES)}}, True)
            ecart = max(abs(a - b) for a, b in zip(recu, seule))
            (self.assertGreater if valable else self.assertLess)(ecart, 1e-3 if valable else 1e-6)
            if valable:
                ref = courbes.depuis_centiles(donnees.fiche(q).tables["table"], -15, 15, True, True)
                self.assertLess(max(abs(r - (a + b) / 2) for r, a, b in zip(recu, seule, ref)), 1e-6)
            self.assertEqual("statistical baseline" in SITE.commentaires[-1]["text"], valable)
            self.assertIn("données lues à la source (Yahoo Finance CL=F, Yahoo Finance ES=F)", self.journal)

    def test_35_action_qui_publie_pendant_la_periode(self):
        largeurs = []
        for table in (0, 1):
            SITE.remettre()
            IA.remettre(table=table)
            p = SITE.question("numeric", range_min=-40, range_max=40, open_lower_bound=True, open_upper_bound=True, title="How much will NVDA returns exceed MSFT?", resolution_criteria=YAHOO.replace("CL%3DF", "NVDA").replace("ES%3DF", "MSFT"),
                              scheduled_resolve_time=fm.iso(14 * 1440))
            self.lancer("prevoir")
            v = p["question"]["my_forecasts"]["latest"]["forecast_values"]
            largeurs.append(courbes.quantile(v, .9, -40, 40, None) - courbes.quantile(v, .1, -40, 40, None))
            self.assertIn("Table results_NVDA (NVDA has quarterly results", self.agents()[0]["texte"])
        self.assertGreater(largeurs[1], largeurs[0] + 1)

    def test_29_sources_en_panne(self):
        SOURCES.en_panne = {"yahoo"}
        self.trimestre(20)
        self.lancer("prevoir")
        self.assertIn("STAND-IN for CL=F", self.agents()[0]["texte"])
        # l'or n'a pas de remplaçant correct : il reste au moins la volatilité implicite
        SITE.remettre()
        IA.remettre()
        donnees._memoire.clear()
        SITE.question("numeric", range_min=-9, range_max=9, open_lower_bound=True, open_upper_bound=True, title="How much will gold returns exceed ES?", resolution_criteria=YAHOO.replace("CL", "GC"))
        self.lancer("prevoir")
        self.assertIn("Implied volatility for GC=F (FRED GVZCLS)", self.agents()[0]["texte"])
        self.assertNotIn("Percentiles:", self.agents()[0]["texte"])
        self.assertEqual(self.prevues(), 1)
        for panne in ("en_panne", "casse"):
            SITE.remettre()
            IA.remettre()
            donnees._memoire.clear()
            setattr(SOURCES, panne, {"yahoo", "fred", "nasdaq", "cboe"})
            self.trimestre(20)
            self.assertEqual(self.lancer("prevoir"), 0)
            self.assertEqual(self.prevues(), 1, self.journal)
            self.assertIn("Claude cherchera lui-même", self.journal)
            self.assertNotIn("# Data sheet", self.agents()[0]["texte"])

    def test_36_panne_imprevue_sur_une_question(self):
        mauvaise, _ = SITE.question("binary")["question"]["id"], SITE.question("binary")
        original = prevision.enqueter

        def casse(q, *a, **k):
            if q.question_id == mauvaise:
                raise AttributeError("imprévu")
            return original(q, *a, **k)
        prevision.enqueter = casse
        try:
            self.assertEqual(self.lancer("prevoir"), 0, self.journal)
        finally:
            prevision.enqueter = original
        self.assertEqual(self.prevues(), 1)
        self.assertIn(f"echecs={mauvaise}:1:", self.sortie())
        self.assertIn("panne imprévue (AttributeError", self.journal)

    def test_34_source_muette_attendue_une_seule_fois(self):
        ancien, donnees.YAHOO = donnees.YAHOO, "http://10.255.255.1:9"
        lecteur, donnees._lire = donnees._lire, None
        appels = []

        def lent(adresse):
            appels.append(adresse)
            if "10.255" in adresse:
                raise donnees.SourceMuette("pas de réponse")
            return lecteur(adresse)
        donnees._lire = lent
        try:
            self.trimestre(20, 21, 22)
            SITE.question("numeric", range_min=-9, range_max=9, open_lower_bound=True, open_upper_bound=True, title="How much will NQ returns exceed ES?", resolution_criteria=YAHOO.replace("CL", "NQ"))
            self.lancer("prevoir")
        finally:
            donnees.YAHOO, donnees._lire = ancien, lecteur
        self.assertEqual(self.prevues(), 4, self.journal)
        self.assertEqual(sum("10.255" in a for a in appels), 1, appels)

    def fiche(self, type_="numeric", titre="", criteres="", resout=14, **k):
        p = SITE.question(type_, title=titre, resolution_criteria=criteres, scheduled_resolve_time=fm.iso(resout * 1440), **{**dict(range_min=0, range_max=100, open_lower_bound=True, open_upper_bound=True), **k})
        return donnees.fiche(questions_du_post(p)[0])

    def test_30_tableaux_selon_la_question(self):
        fred, cboe, y = "https://fred.stlouisfed.org/series/", "https://www.cboe.com/tradable_products/vix/", "https://finance.yahoo.com/quote/"
        f = self.fiche(titre="What will the UST 10Y Yield be?", criteres=f"({fred}DGS10)")
        self.assertIn("Quantity: value of FRED DGS10 on", f.texte)
        dernier = fausses_donnees.marche("DGS10", 700, 0.01, 4.0)[-1][1]
        self.assertLess(abs(f.tables["table"][50] - dernier), 0.05)
        self.assertEqual(sorted(f.tables["table"].values()), list(f.tables["table"].values()))
        v = self.fiche(titre="What will be the maximum intraday value of the VIX?", criteres=cboe)
        self.assertIn("highest value of CBOE VIX", v.texte)
        self.assertGreaterEqual(v.tables["table"][10], fausses_donnees.marche("VIX", 2000, 0.05, 18.0)[-1][1] * 0.9)
        b = self.fiche("binary", "Will NVDA close above $150 by January 9?", y + "NVDA/")
        self.assertEqual((b.tables, b.texte.count("Percentiles:"), b.texte.count("Table results_NVDA")), ({}, 2, 1))
        self.assertTrue(self.fiche(titre="What will CPI be?", criteres=fred + "MENSUELLE", resout=60).tables)
        n = self.fiche(titre="How much will Nvidia's returns exceed Microsoft's?", criteres=y + "NVDA " + y + "MSFT", range_min=-20, range_max=20)
        etendue = lambda t: t[90] - t[10]
        self.assertEqual(list(n.tables), ["no_results", "results_NVDA", "results_MSFT"])
        self.assertTrue(1.1 < etendue(n.tables["results_NVDA"]) / etendue(n.tables["no_results"]) < 1.8)
        self.assertEqual(list(self.fiche(titre="What will NVDA be?", criteres=y + "NVDA", resout=200).tables), ["table"], "période longue : une seule table")
        self.assertEqual(list(self.fiche(titre="What will QQQ be?", criteres=y + "QQQ").tables), ["table"], "un fonds ne publie pas de résultats")
        self.assertEqual(list(self.fiche(titre="What will SOFR be?", criteres=fred + "SOFR").tables), ["table"], "une série FRED n'est pas une action")
        self.assertEqual(list(self.fiche(titre="What will the VIX close at?", criteres=cboe).tables), ["table"])
        self.assertIsNone(self.fiche(titre="?", criteres="Selon la presse."))
        self.assertIsNone(self.fiche(titre="?", criteres=fred + "INCONNUE"))
        self.assertIsNone(self.fiche(titre="?", criteres=" ".join(y + c for c in ("AAPL", "MSFT", "NVDA"))), "trop de titres cités : pas de tableau")
        self.assertIsNone(self.fiche(titre="?", criteres=y + "..%2F..%2Fadmin"), "code de titre refusé")
        SOURCES.en_panne = {"yahoo"}
        donnees._memoire.clear()
        self.assertIn("- Nasdaq NVDA:", self.fiche(titre="What will NVDA be?", criteres=y + "NVDA").texte)

    def test_31_periodes_ecrites(self):
        def p(titre, resolution):
            q = questions_du_post(SITE.question("numeric", title=titre, scheduled_resolve_time=resolution, range_min=0, range_max=1))[0]
            return donnees.periode(q)
        j = date
        self.assertEqual(p("HY OAS (Dec 21 - Jan 1 (wider range))", "2027-01-04T12:00:00Z"), (j(2026, 12, 21), j(2027, 1, 1)))
        self.assertEqual(p("HY OAS (Nov 9-20 (wider range))", "2026-11-23T12:00:00Z"), (j(2026, 11, 9), j(2026, 11, 20)))
        self.assertEqual(p("NQ vs ES (Jan 4 – Jan 15, 2027)?", "2027-01-16T12:00:00Z"), (j(2027, 1, 4), j(2027, 1, 15)))
        self.assertEqual(p("Between December 28, 2026 and January 8, 2027, how much?", "2027-01-09T00:00:00Z"), (j(2026, 12, 28), j(2027, 1, 8)))
        self.assertEqual(p("VIX on Friday?", "2027-01-09T00:00:00Z"), (None, j(2027, 1, 9)))
        self.assertEqual(p("Deal signed by May 3 - 5 months late?", "2027-01-09T00:00:00Z"), (None, j(2027, 1, 9)))
        self.assertEqual(donnees.jours_ouvres(j(2026, 12, 18), j(2027, 1, 1)), 10)

    def test_32_bilan_du_trimestriel_et_autres_tournois(self):
        SITE.tournoi("market-pulse-26q4", 33131, "Market Pulse Challenge 26Q4", ferme=-60)
        SITE.tournoi("animal", 33016, "Animal Futures", robots=False)
        SITE.tournoi("nouveau", 33700, "Nouveau tournoi", dotation="12000.00")
        SITE.tournoi("sans-gain", 33701, "Sans gain", dotation=None)
        SITE.tournoi("minibench", 40001, "MiniBench")
        plate = [round(0.001 + 0.998 * i / 200, 6) for i in range(201)]
        for i in range(24):
            p = SITE.question("numeric", "market-pulse-26q4", statut="resolved", ferme=-500, range_min=0, range_max=100, open_lower_bound=True, open_upper_bound=True, default_score_type="spot_peer" if i % 2 else "peer")
            p["question"].update(resolution=["50.5", "above_upper_bound", "20", "7.5"][i % 4], my_forecasts={"latest": {"start_time": time.time() - 9e5, "forecast_values": plate}, "score_data": {"spot_peer_score": 10.0, "peer_score": 1.0}})
        racine, robot.RACINE = robot.RACINE, Path(self.dossier.name)
        try:
            self.assertEqual(self.lancer("bilan"), 0)
            texte = (robot.RACINE / "BILAN.md").read_text(encoding="utf-8")
        finally:
            robot.RACINE = racine
        self.assertIn("| Market Pulse Challenge 26Q4 | 24 | 24 | +132,0 | 12 sur 151 | 88 $ |", texte)
        self.assertIn("50% du temps dans la fourchette", texte)
        self.assertIn("| au-dessus de l'échelle | +10,0 |", texte)
        self.assertIn("[Nouveau tournoi](https://www.metaculus.com/tournament/nouveau/) : 12 000 $", texte)
        for absent in ("Animal Futures", "Sans gain", "(MiniBench)", "[MiniBench]"):
            self.assertNotIn(absent, texte)
        if os.environ.get("MONTRER"):
            print(texte)

    def test_33_prevue_entre_temps(self):
        p = SITE.question("binary")
        original = prevision.enqueter

        def quelqu_un_d_autre(*a, **k):
            r = original(*a, **k)
            p["question"]["my_forecasts"]["latest"] = {"start_time": time.time(), "forecast_values": [.2, .8]}
            return r
        prevision.enqueter = quelqu_un_d_autre
        try:
            self.lancer("prevoir")
        finally:
            prevision.enqueter = original
        self.assertIn("rien à envoyer", self.journal)
        self.assertEqual(p["question"]["my_forecasts"]["latest"]["forecast_values"], [.2, .8])

    def test_20_tournoi_inconnu_ne_bloque_pas_les_autres(self):
        del SITE.tournois["spring-futureeval-2027"]
        SITE.question("binary")
        self.lancer("prevoir")
        self.assertEqual(self.prevues(), 1, self.journal)


if __name__ == "__main__":
    unittest.main(verbosity=1)
