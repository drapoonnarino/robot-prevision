# Robot de prévision

Ce robot répond tout seul aux questions de tournois [Metaculus](https://www.metaculus.com/futureeval/) où les robots peuvent gagner.
Il cherche les informations sur Internet avec Claude, donne une probabilité et l'envoie. Il tourne gratuitement sur GitHub.

| Tournoi | Quand | Comment il joue |
|---|---|---|
| Saison des robots (printemps 2027) | à partir du 25 janvier 2027 | deux enquêtes par question, dès l'ouverture |
| MiniBench | toutes les deux semaines environ | une enquête par question, dès l'ouverture |
| Market Pulse | une édition par trimestre | une première prévision dix jours avant la limite, la vraie dans les trente dernières heures |

Quand une question cite Yahoo Finance, FRED ou l'indice VIX, le robot lit lui-même la série et mesure de combien elle bouge
d'habitude sur la même durée. Ce calcul est ensuite mélangé à l'avis de Claude.

- **Voir les résultats** : le fichier [BILAN.md](BILAN.md), mis à jour chaque lundi.
- **Voir ce qu'il fait** : onglet *Actions*. Le journal ne montre jamais ses prévisions tant que les questions sont ouvertes.
- **L'arrêter** : *Actions* > *Robot* > bouton « ... » > *Disable workflow*. Même chemin pour le relancer (*Enable workflow*, puis *Run workflow*).
- **Changer un réglage** : le fichier `reglages.json` (tournois suivis, nombre de questions par jour, part du forfait à ne pas dépasser).
- **Un seul compte par tournoi** : c'est ce robot qui joue. Ne fais aucune prévision dans ces tournois avec ton compte personnel, le règlement l'interdit.

## Ce qu'il coûte

Rien de plus que l'abonnement Claude déjà payé. Le robot utilise seulement la clé d'abonnement, ralentit quand le forfait est
bien entamé et se met en pause avant la limite. S'il voit que des crédits payants allaient être utilisés, il s'arrête.

## En cas de problème

Le robot ouvre un message dans l'onglet *Issues* (GitHub l'envoie aussi par e-mail) avec la marche à suivre. Les deux clés
sont dans *Settings* > *Secrets and variables* > *Actions*. Elles ne doivent jamais être écrites ailleurs.

## Pour les développeurs

Python seul, aucune bibliothèque. Contrôles automatiques : `python3 essais/test_robot.py` (demande le programme `claude`, sans compte).
