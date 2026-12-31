[![CI](https://github.com/Calvin-Enos/fichier-doublons/actions/workflows/ci.yml/badge.svg)](https://github.com/Calvin-Enos/fichier-doublons/actions/workflows/ci.yml)

Installation : `git clone https://github.com/Calvin-Enos/fichier-doublons.git`

# Fichiers doublons

Retrouve les **fichiers en double**, quel que soit leur type, d'après leur **contenu** : jamais d'après le nom ni la date. Deux fichiers renommés mais identiques sont reconnus ; deux fichiers de même nom mais de contenu différent ne le sont pas.

Auteur : Calvin Enos. Python 3.10 ou plus récent, bibliothèque standard uniquement.

## Installation

| Système | Installation | Lancement |
|---|---|---|
| Windows | double-clic sur `setup.bat` | double-clic sur `run.bat`, ou glisser un dossier sur `run.bat` |
| Linux / macOS | `./setup.sh` | `./run.sh` |

`setup` vérifie Python, crée l'environnement `.venv` et installe `pytest` (seulement pour les tests). `run` lance `setup` tout seul au premier lancement. Sans argument, `run` ouvre le menu interactif.

## Utilisation

```bat
run.bat                                   menu interactif
run.bat "D:\Documents"                    analyse, sans rien modifier (simulation)
run.bat "D:\Documents" --deplacer         range les doublons dans _doublons
run.bat --comparer "D:\Photos" "E:\Sauvegarde"
run.bat --annuler "journaux\journal_deplacer_20261231-171802.json"
run.bat --nettoyer-cache
```

```bash
./run.sh "/home/calvin/Documents"
./run.sh "/home/calvin/Documents" --export rapport.md rapport.csv rapport.json
python3 fichier_doublons.py "/home/calvin/Documents" --strict --garder court
```

### Menu interactif

1. Analyser un dossier (simulation)
2. Comparer deux dossiers
3. Déplacer les doublons vers `_doublons` (après un aperçu, confirmation demandée)
4. Annuler un déplacement à partir de son journal
5. Nettoyer le cache des empreintes
6. Aide : options de la ligne de commande
0. Quitter

## Comment l'unicité est décidée

La comparaison se fait en quatre étapes, de la plus rapide à la plus sûre :

1. **Taille exacte.** Deux fichiers de tailles différentes ne peuvent pas être identiques. Un fichier dont la taille est unique est écarté sans être lu. Les fichiers vides sont ignorés par défaut (`--inclure-vides` pour les inclure).
2. **Empreinte partielle.** BLAKE2b des 64 premiers Ko, des 64 derniers Ko et de la taille. Deux fichiers de même taille dont le début ou la fin diffère sont écartés après une lecture très courte.
3. **Empreinte complète.** BLAKE2b de tout le fichier, lu par blocs de 1 Mo (`--algo sha256` pour utiliser SHA-256). Même taille et même empreinte : même contenu.
4. **Comparaison octet par octet** (`--strict`). Relit les fichiers candidats et les compare octet par octet avant de les déclarer identiques. C'est une sécurité supplémentaire, utile avant une suppression.

Les lectures se font en parallèle (threads), avec un nombre de workers automatique ou fixé par `--workers N`.

## Idempotence et cache

Les empreintes sont enregistrées dans une base SQLite : chemin absolu, taille, date de modification (`mtime_ns`), empreinte partielle, empreinte complète.

- Une entrée n'est réutilisée que si la taille **et** la date de modification du fichier sont inchangées. Un fichier modifié est relu.
- Relancer l'analyse sans changement ne relit aucun fichier et donne exactement le même résultat.
- Emplacement par défaut : `%LOCALAPPDATA%\fichier_doublons\cache.sqlite3` sous Windows, `~/.cache/fichier_doublons/cache.sqlite3` ailleurs. `--cache FICHIER` choisit un autre fichier.
- `--no-cache` analyse sans lire ni écrire le cache.
- `--nettoyer-cache` retire les entrées des fichiers disparus. `--vider-cache` efface tout le cache.

## Choix de l'original conservé

Dans chaque groupe, un fichier est désigné comme original et reste en place ; les autres sont les doublons. Le choix est déterministe, avec départage par chemin :

| `--garder` | Original conservé |
|---|---|
| `ancien` (défaut) | le fichier modifié le moins récemment |
| `recent` | le fichier modifié le plus récemment |
| `court` | le chemin le plus court |
| `premier-dossier` | en mode `--comparer`, un fichier du dossier A |

## Comparer deux dossiers

`--comparer A B` indique :

- ce qui est **dans B et déjà dans A** (même contenu) ;
- ce qui existe **seulement dans A** ;
- ce qui existe **seulement dans B** ;
- les doublons internes à un seul des deux dossiers (signalés, jamais déplacés).

Avec `--deplacer`, seuls les fichiers de B déjà présents dans A sont rangés dans `B/_doublons`.

## Actions

Par défaut, **rien n'est modifié** : le programme liste les doublons et montre les déplacements prévus (simulation, `--dry-run`).

| Option | Effet |
|---|---|
| `--deplacer` | déplace les doublons dans `_doublons` à la racine analysée, en gardant l'arborescence relative. Un fichier existant n'est jamais écrasé : un suffixe `(2)`, `(3)`… est ajouté. |
| `--supprimer` | supprime définitivement les doublons. Demande de taper `SUPPRIMER` ; hors mode interactif, il faut `--oui`. |
| `--hardlink` | remplace chaque doublon par un lien physique vers l'original, s'ils sont sur le même volume. L'espace est libéré, le fichier reste visible à sa place. |
| `--annuler JOURNAL` | remet à leur place les fichiers déplacés (ou défait les liens physiques) d'après le journal. Ne remplace jamais un fichier qui occupe déjà l'emplacement d'origine. |

Chaque action réelle écrit un journal `.json` dans le dossier `journaux` à côté du script (`--dossier-journaux` pour changer). Une suppression définitive ne peut pas être annulée.

Le dossier `_doublons` est ignoré lors des analyses suivantes.

## Filtres

| Option | Effet |
|---|---|
| `--extensions .jpg .png` | ne garde que ces extensions |
| `--exclure-extensions .tmp` | ignore ces extensions |
| `--taille-min 10Ko`, `--taille-max 2Go` | bornes de taille (`o`, `Ko`, `Mo`, `Go`) |
| `--exclure-dossier NOM` | dossiers ignorés en plus de `_doublons`, `.git` et `node_modules` |
| `--suivre-liens` | suit les liens symboliques (ignorés par défaut) |
| `--caches` | inclut les fichiers et dossiers cachés |
| `--non-recursif` | n'analyse pas les sous-dossiers |

## Exports

`--export rapport.json rapport.csv rapport.md` écrit le rapport dans un ou plusieurs formats : groupes, original, doublons, statistiques, et les trois listes du mode comparaison.

## Couleurs

| Couleur | Signification |
|---|---|
| Vert | original conservé, fichier unique, action réussie |
| Jaune | avertissement, simulation, doublons internes |
| Orange | doublon trouvé |
| Rouge | erreur, suppression |
| Bleu | titres, informations, statistiques |

Les couleurs sont activées automatiquement sous Windows. `--no-color` ou la variable `NO_COLOR` les désactive. Les tableaux s'adaptent à la largeur de la console (96 colonnes au plus) ; `--largeur N` force une largeur.

## Tests

```bash
.venv/bin/python -m pytest -v
```

```bat
.venv\Scripts\python -m pytest -v
```
