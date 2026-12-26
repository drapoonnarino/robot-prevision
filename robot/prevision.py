"""De la réponse de Claude à la prévision envoyée : contrôle, correction, moyenne, explication."""
from __future__ import annotations

from datetime import datetime, timezone

from . import cerveau, consignes, courbes, donnees
from .metaculus import Question

PLANCHER, PLAFOND = 0.01, 0.99  # on ne parie jamais au-delà : une certitude fausse coûte trop cher


class PrevisionInvalide(ValueError):
    pass


def _nombre(v) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        raise PrevisionInvalide(f"{v!r} is not a number")
    return float(v)


def normer(probas: list[float], plancher: float) -> list[float]:
    """Somme exacte de 1, chaque valeur au moins égale au plancher, 6 décimales."""
    p = [max(0.0, v) for v in probas]
    total = sum(p)
    if total <= 0:
        raise PrevisionInvalide("all probabilities are zero")
    plancher = min(plancher, 0.5 / len(p))
    p = [v / total for v in p]
    bas = {i for i, v in enumerate(p) if v < plancher}
    while True:
        reste = 1 - plancher * len(bas)
        somme = sum(v for i, v in enumerate(p) if i not in bas)
        q = [plancher if i in bas else v / somme * reste for i, v in enumerate(p)]
        nouveaux = {i for i, v in enumerate(q) if v < plancher and i not in bas}
        if not nouveaux:
            break
        bas |= nouveaux
    q = [round(v, 6) for v in q]
    i = max(range(len(q)), key=lambda k: q[k])
    q[i] = round(q[i] + 1 - sum(q), 6)
    return q


def lire(q: Question, donnees: dict, seule: bool = False):
    """Réponse de Claude -> valeur au format du site. PrevisionInvalide si elle est inutilisable."""
    try:
        if q.type == "binary":
            p = _nombre(donnees["probability_yes"])
            if not 0 <= p <= 1:
                raise PrevisionInvalide("the probability must be between 0 and 1")
            return min(PLAFOND, max(PLANCHER, p))
        if q.type == "multiple_choice":
            p = [_nombre(donnees["probabilities"][f"option_{i}"]) for i in range(1, len(q.options) + 1)]
            if not 0.9 <= sum(p) <= 1.1:
                raise PrevisionInvalide(f"the probabilities add up to {sum(p):.3f} instead of 1")
            return normer(p, 0.01)
        if consignes.par_valeurs(q):
            p = donnees["probabilities"]
            return courbes.depuis_valeurs([_nombre(p[f"value_{i}"]) for i in range(1, q.nb_valeurs + 1)],
                                          _nombre(p.get("below_range", 0)), _nombre(p.get("above_range", 0)), q.min_ouvert, q.max_ouvert)
        bruts = {c: donnees["percentiles"][consignes.cle_centile(c)] for c in consignes.CENTILES}
        if q.type == "date":
            centiles = {}
            for c, v in bruts.items():
                d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
                centiles[c] = (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
        else:
            centiles = {c: _nombre(v) for c, v in bruts.items()}
        args = (q.borne_min, q.borne_max, q.min_ouvert, q.max_ouvert, q.point_zero, q.nb_valeurs)
        courbe = courbes.depuis_centiles(centiles, *args)
        if seule:  # un seul avis : un peu de prudence en plus sur les extrêmes
            courbe = courbes.moyenne([courbe, courbes.depuis_centiles(courbes.elargir(centiles, 2.0), *args)], [0.95, 0.05])
        return courbe
    except (KeyError, TypeError) as e:
        raise PrevisionInvalide(f"missing or unreadable field: {e}") from None
    except (courbes.CourbeInvalide, PrevisionInvalide):
        raise
    except ValueError as e:
        raise PrevisionInvalide(str(e)) from None


def combiner(q: Question, valeurs: list):
    """Moyenne simple : c'est ce qui marche le mieux chez les robots bien classés."""
    if q.type == "binary":
        return round(min(PLAFOND, max(PLANCHER, sum(valeurs) / len(valeurs))), 4)
    if q.type == "multiple_choice":
        return dict(zip(q.options, normer([sum(v) / len(valeurs) for v in zip(*valeurs)], 0.01)))
    courbe = courbes.moyenne(valeurs)
    courbes.verifier(courbe, q.min_ouvert, q.max_ouvert)
    return courbe


def resume(q: Question, valeur) -> str:
    """La prévision en une ligne, pour l'explication privée (en anglais, comme le tournoi)."""
    if q.type == "binary":
        return f"{valeur:.1%} YES"
    if q.type == "multiple_choice":
        paires = valeur.items() if isinstance(valeur, dict) else zip(q.options, valeur)
        return ", ".join(f"{o}: {p:.1%}" for o, p in sorted(paires, key=lambda x: -x[1])[:8])
    def f(p):
        v = courbes.quantile(valeur, p, q.borne_min, q.borne_max, q.point_zero)
        return consignes._valeur(q, v if q.type == "date" else float(f"{v:.4g}"))
    return f"median {f(0.5)}, 80% interval {f(0.1)} to {f(0.9)}" + (f" {q.unite}" if q.unite else "")


def explication(q: Question, valeur, avis: list[tuple[cerveau.Reponse, object, str]], reference=None) -> str:
    """Commentaire privé demandé par le règlement."""
    noms = {"enquete": "evidence first", "contre-enquete": "base rates first", "marche": "market analyst"}
    lignes = [f"**{q.brut['label']}**", ""] if q.brut.get("label") else []
    lignes += [f"**Forecast:** {resume(q, valeur)}", "",
               f"Fully automated. {'Average of ' + str(len(avis)) + ' independent analyses' if len(avis) > 1 else 'One analysis'} by Claude with web research"
               + (f", averaged with a statistical baseline built from past moves of the cited series ({resume(q, reference)})." if reference else ".")]
    sources = []
    for i, (r, v, angle) in enumerate(avis, 1):
        lignes += ["", f"**Analysis {i}** ({noms.get(angle, angle)}, {r.modele}): {resume(q, v)}", "", str(r.donnees.get("analysis") or "").strip()[:2600]]
        for s in [str(x) for x in (r.donnees.get("sources") or [])] + r.pages:
            if s.startswith("http") and s not in sources:
                sources.append(s)
    if sources:
        lignes += ["", "**Sources**"] + [f"- {s[:300]}" for s in sources[:12]]
    return "\n".join(lignes)


def _references(q: Question, fiche) -> dict[str, list[float]]:
    """Les tables statistiques au format du site. Celles qui ne collent pas à la question (autre unité...) sont retirées de la fiche."""
    if not consignes.avec_reference(q, fiche):
        return {}
    courbes_lues = {}
    for nom, c in fiche.tables.items():
        try:
            courbes_lues[nom] = courbes.depuis_centiles(c, q.borne_min, q.borne_max, q.min_ouvert, q.max_ouvert, q.point_zero, q.nb_valeurs)
        except (courbes.CourbeInvalide, TypeError):
            continue
    fiche.tables = {n: c for n, c in fiche.tables.items() if n in courbes_lues}
    return courbes_lues


def enqueter(q: Question, reglage: dict, secours: str, minutes: float, forfait, journal) -> tuple[object, str]:
    """Lance les enquêtes prévues, en parallèle, puis renvoie la prévision et son explication."""
    from concurrent.futures import ThreadPoolExecutor
    agents, seule = [dict(a) for a in reglage["agents"]], len(reglage["agents"]) == 1
    if q.angle:
        agents[0]["angle"] = q.angle
    fiche = donnees.fiche(q, journal)
    references = _references(q, fiche)

    def un_avis(agent: dict, recherches: int, limite: float):
        r = cerveau.demander(consignes.consigne(q, agent["angle"], recherches, fiche=fiche), consignes.SYSTEME, consignes.schema(q, fiche),
                             modele=agent["modele"], effort=agent["effort"], secours=secours, recherches=recherches, minutes=limite, forfait=forfait)
        try:
            return r, lire(q, r.donnees, seule), agent["angle"]
        except ValueError as e:  # réponse mal formée : on la fait corriger, sans nouvelle recherche
            r2 = cerveau.demander(consignes.consigne_correction(q, r.donnees, str(e)), consignes.SYSTEME, consignes.schema(q, fiche),
                                  modele=secours, effort="low", secours=None, recherches=0, minutes=min(4, limite), forfait=forfait)
            r.donnees = {**r.donnees, **{k: v for k, v in r2.donnees.items() if k not in ("analysis", "sources")}}
            return r, lire(q, r.donnees, seule), agent["angle"]

    avis, erreurs = [], []
    with ThreadPoolExecutor(max_workers=len(agents)) as equipe:
        for t in [equipe.submit(un_avis, a, reglage["recherches"], minutes) for a in agents]:
            try:
                avis.append(t.result())
            except (cerveau.EchecAgent, cerveau.LimiteForfait, cerveau.CleClaudeRefusee, ValueError) as e:
                erreurs.append(e)
    graves = [e for e in erreurs if isinstance(e, (cerveau.LimiteForfait, cerveau.CleClaudeRefusee))]
    if not avis:
        if graves:
            raise graves[0]
        journal(f"  enquête ratée ({erreurs[0]}) : nouvel essai plus court")
        reste = min(6.0, q.minutes_restantes() - 2)
        if reste < 2:
            raise cerveau.EchecAgent("plus assez de temps pour un nouvel essai")
        avis.append(un_avis({"angle": q.angle or "enquete", "modele": secours, "effort": "low"}, 5, reste))
    elif erreurs:
        journal(f"  un avis sur {len(agents)} a manqué ({type(erreurs[0]).__name__})")
    # le calcul statistique compte comme un avis de plus, sauf si Claude signale qu'il ne mesure pas la bonne chose
    tables = {str(r.donnees.get("data_sheet")) for r, _, _ in avis}
    reference = references.get(tables.pop()) if len(tables) == 1 else None
    valeur = combiner(q, [v for _, v, _ in avis] + ([reference] if reference else []))
    return valeur, explication(q, valeur, avis, reference)
