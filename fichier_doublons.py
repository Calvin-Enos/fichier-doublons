#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fichier_doublons.py - Retrouver les fichiers en double d'après leur contenu
=========================================================================

Auteur : Calvin Enos

Les doublons sont reconnus sur le contenu, jamais sur le nom ni sur la date :
  1. regroupement par taille exacte (une taille unique est écartée sans lecture) ;
  2. empreinte partielle : BLAKE2b des 64 premiers et des 64 derniers Ko, plus la taille ;
  3. empreinte complète : BLAKE2b (ou SHA-256 avec --algo sha256), lecture par blocs de 1 Mo ;
  4. --strict : comparaison octet par octet avant de déclarer deux fichiers identiques.

Les empreintes sont gardées dans un cache SQLite (chemin, taille, date de modification).
Une relance ne relit que les fichiers nouveaux ou modifiés et donne le même résultat.

Par défaut, rien n'est modifié : les doublons sont seulement listés (simulation).
--deplacer les range dans « _doublons » en gardant l'arborescence, sans rien écraser ;
--annuler <journal> les remet à leur place.

Utilisation
  python fichier_doublons.py                      menu interactif
  python fichier_doublons.py "D:\\Documents"       analyse un dossier (simulation)
  python fichier_doublons.py --comparer A B       compare deux dossiers
  python fichier_doublons.py --help               toutes les options

Python 3.10 ou plus récent, bibliothèque standard uniquement.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat as stat_mod
import sys
import threading
import time
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

VERSION = "1.0.0"
NOM_PROGRAMME = "FICHIERS DOUBLONS"

BLOC_PARTIEL = 64 * 1024
BLOC_LECTURE = 1024 * 1024
DOSSIERS_EXCLUS_DEFAUT = ("_doublons", ".git", "node_modules")
NOM_DOSSIER_DOUBLONS = "_doublons"
LARGEUR_MAX = 96
LARGEUR_MIN = 40

CODE_OK = 0
CODE_ERREUR = 1
CODE_USAGE = 2
CODE_INTERRUPTION = 130


# ---------------------------------------------------------------------------
# Couleurs et affichage
# ---------------------------------------------------------------------------

class Couleurs:
    """Codes ANSI : vert, jaune, orange, rouge, bleu."""

    def __init__(self, actif: bool) -> None:
        self.actif = actif

    def _c(self, code: str, texte: str) -> str:
        if not self.actif or not texte:
            return texte
        return "\x1b[" + code + "m" + texte + "\x1b[0m"

    def vert(self, t: str) -> str:
        return self._c("32", t)

    def jaune(self, t: str) -> str:
        return self._c("33", t)

    def orange(self, t: str) -> str:
        return self._c("38;5;208", t)

    def rouge(self, t: str) -> str:
        return self._c("31", t)

    def bleu(self, t: str) -> str:
        return self._c("94", t)

    def gras(self, t: str) -> str:
        return self._c("1", t)


def activer_ansi_windows() -> None:
    """Active les séquences ANSI dans la console Windows."""
    if os.name != "nt":
        return
    try:
        import ctypes

        noyau = ctypes.windll.kernel32  # type: ignore[attr-defined]
        for identifiant in (-11, -12):
            poignee = noyau.GetStdHandle(identifiant)
            mode = ctypes.c_uint32()
            if noyau.GetConsoleMode(poignee, ctypes.byref(mode)):
                noyau.SetConsoleMode(poignee, mode.value | 0x0004)
    except Exception:
        try:
            os.system("")
        except Exception:
            pass


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def sans_ansi(texte: str) -> str:
    return _ANSI.sub("", texte)


def largeur_visible(texte: str) -> int:
    total = 0
    for ch in sans_ansi(texte):
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def tronquer(texte: str, largeur: int, milieu: bool = False) -> str:
    """Coupe un texte pour qu'il tienne dans « largeur » colonnes."""
    if largeur <= 0:
        return ""
    if largeur_visible(texte) <= largeur:
        return texte
    if largeur == 1:
        return "…"
    if milieu and largeur >= 5:
        gauche = (largeur - 1) // 2
        droite = largeur - 1 - gauche
        debut, taille = "", 0
        for ch in texte:
            w = largeur_visible(ch)
            if taille + w > gauche:
                break
            debut += ch
            taille += w
        fin, taille = "", 0
        for ch in reversed(texte):
            w = largeur_visible(ch)
            if taille + w > droite:
                break
            fin = ch + fin
            taille += w
        return debut + "…" + fin
    resultat, taille = "", 0
    for ch in texte:
        w = largeur_visible(ch)
        if taille + w > largeur - 1:
            break
        resultat += ch
        taille += w
    return resultat + "…"


def couper_mots(texte: str, largeur: int) -> list[str]:
    largeur = max(1, largeur)
    lignes: list[str] = []
    courante = ""
    for mot in texte.split(" "):
        while largeur_visible(mot) > largeur:
            if courante:
                lignes.append(courante)
                courante = ""
            morceau = ""
            for ch in mot:
                if largeur_visible(morceau + ch) > largeur:
                    break
                morceau += ch
            if not morceau:
                morceau = mot[0]
            coupe = max(morceau.rfind("/"), morceau.rfind("\\"))
            if coupe > 0 and coupe >= len(morceau) // 3:
                morceau = morceau[:coupe + 1]
            lignes.append(morceau)
            mot = mot[len(morceau):]
        if not courante:
            courante = mot
        elif largeur_visible(courante) + 1 + largeur_visible(mot) <= largeur:
            courante += " " + mot
        else:
            lignes.append(courante)
            courante = mot
    lignes.append(courante)
    return lignes


def largeur_terminale(forcee: int | None = None) -> int:
    if forcee:
        largeur = forcee
    else:
        try:
            largeur = shutil.get_terminal_size((80, 24)).columns
        except Exception:
            largeur = 80
    return max(LARGEUR_MIN, min(LARGEUR_MAX, largeur))


class Sortie:
    """Affichage console : largeur maîtrisée, couleurs, messages typés."""

    def __init__(self, couleurs: bool, largeur: int | None = None, flux=None) -> None:
        self.c = Couleurs(couleurs)
        self.largeur_forcee = largeur
        self.flux = flux or sys.stdout

    @property
    def largeur(self) -> int:
        return largeur_terminale(self.largeur_forcee)

    def ecrire(self, texte: str = "") -> None:
        self.flux.write(texte + "\n")

    def paragraphe(self, texte: str, couleur=None, retrait: int = 2) -> None:
        for ligne in couper_mots(texte, self.largeur - retrait):
            self.ecrire(" " * retrait + (couleur(ligne) if couleur else ligne))

    def etiquette_chemin(self, etiquette: str, chemin: str, couleur=None) -> None:
        """Affiche « étiquette : chemin » ; un chemin trop long passe à la ligne suivante."""
        couleur = couleur or self.c.bleu
        if 2 + len(etiquette) + 1 + largeur_visible(chemin) <= self.largeur:
            self.ecrire("  " + couleur(etiquette + " " + chemin))
            return
        self.ecrire("  " + couleur(etiquette))
        for ligne in couper_mots(chemin, self.largeur - 4):
            self.ecrire("    " + couleur(ligne))

    def info(self, texte: str) -> None:
        self._message("[INFO]", texte, self.c.bleu)

    def ok(self, texte: str) -> None:
        self._message("[OK]", texte, self.c.vert)

    def attention(self, texte: str) -> None:
        self._message("[ATTENTION]", texte, self.c.jaune)

    def erreur(self, texte: str) -> None:
        self._message("[ERREUR]", texte, self.c.rouge)

    def _message(self, etiquette: str, texte: str, couleur) -> None:
        prefixe = etiquette + " "
        lignes = couper_mots(texte, self.largeur - 2 - len(prefixe))
        self.ecrire("  " + couleur(prefixe) + lignes[0])
        for ligne in lignes[1:]:
            self.ecrire(" " * (2 + len(prefixe)) + ligne)

    def titre(self, texte: str) -> None:
        largeur = self.largeur
        texte = tronquer(texte, largeur - 6)
        reste = largeur - 5 - largeur_visible(texte) - 1
        self.ecrire()
        self.ecrire("  " + self.c.bleu("── " + texte + " " + "─" * max(0, reste)))

    def banniere(self, sous_titre: str) -> None:
        interieur = self.largeur - 4
        self.ecrire()
        self.ecrire("  " + self.c.bleu("┌" + "─" * interieur + "┐"))
        for texte, couleur in ((NOM_PROGRAMME + "  v" + VERSION, self.c.bleu), (sous_titre, None)):
            texte = tronquer(texte, interieur - 2)
            marge = interieur - largeur_visible(texte)
            gauche = marge // 2
            rendu = couleur(texte) if couleur else texte
            self.ecrire("  " + self.c.bleu("│") + " " * gauche + rendu + " " * (marge - gauche)
                        + self.c.bleu("│"))
        self.ecrire("  " + self.c.bleu("└" + "─" * interieur + "┘"))

    def tableau(self, entetes: list[str], lignes: list[list[tuple[str, object]]],
                alignements: str | None = None, flexibles: set[int] | None = None,
                retrait: int = 2) -> None:
        """Tableau encadré. Chaque cellule est un couple (texte, fonction couleur ou None).

        Les colonnes de « flexibles » (chemins) sont réduites en premier si la place manque,
        et leur contenu est alors coupé au milieu.
        """
        nb = len(entetes)
        alignements = alignements or "l" * nb
        flexibles = flexibles or set()
        largeurs = [largeur_visible(e) for e in entetes]
        for ligne in lignes:
            for i, (texte, _) in enumerate(ligne):
                largeurs[i] = max(largeurs[i], largeur_visible(texte))
        disponible = self.largeur - retrait - (3 * nb + 1)
        naturelles = list(largeurs)
        garde = 0
        while sum(largeurs) > disponible and garde < 10000:
            garde += 1
            # d'abord les colonnes de chemins, puis les autres colonnes dont le contenu
            # est plus large que l'en-tête, sans jamais couper un en-tête
            flex = [i for i in flexibles if largeurs[i] > 10]
            if flex:
                largeurs[max(flex, key=lambda i: largeurs[i])] -= 1
                continue
            autres = [i for i in range(nb) if largeurs[i] > largeur_visible(entetes[i])]
            if autres:
                largeurs[max(autres, key=lambda i: largeurs[i] - largeur_visible(entetes[i]))] -= 1
                continue
            flex = [i for i in flexibles if largeurs[i] > 4]
            if flex:
                largeurs[max(flex, key=lambda i: largeurs[i])] -= 1
                continue
            break

        def bord(gauche: str, milieu: str, droite: str) -> str:
            return " " * retrait + self.c.bleu(gauche + milieu.join("─" * (l + 2) for l in largeurs) + droite)

        def rendre(cellules, entete: bool = False) -> str:
            morceaux = []
            for i, (texte, couleur) in enumerate(cellules):
                coupe = tronquer(texte, largeurs[i], milieu=(i in flexibles))
                manque = largeurs[i] - largeur_visible(coupe)
                aff = (" " * manque + coupe) if alignements[i] == "r" else (coupe + " " * manque)
                if entete:
                    aff = self.c.bleu(aff)
                elif couleur:
                    aff = couleur(aff)
                morceaux.append(" " + aff + " ")
            sep = self.c.bleu("│")
            return " " * retrait + sep + sep.join(morceaux) + sep

        self.ecrire(bord("┌", "┬", "┐"))
        self.ecrire(rendre([(e, None) for e in entetes], entete=True))
        self.ecrire(bord("├", "┼", "┤"))
        for ligne in lignes:
            self.ecrire(rendre(list(ligne)))
        self.ecrire(bord("└", "┴", "┘"))


class Progression:
    """Barre de progression sur une ligne (désactivée hors terminal)."""

    def __init__(self, sortie: Sortie, libelle: str, total: int, actif: bool) -> None:
        self.sortie = sortie
        self.libelle = libelle
        self.total = max(0, total)
        self.fait = 0
        self.actif = actif and total > 0
        self.verrou = threading.Lock()
        self.dernier = 0.0
        if self.actif:
            self._dessiner(force=True)

    def avancer(self, n: int = 1) -> None:
        with self.verrou:
            self.fait += n
            if self.actif:
                self._dessiner(force=self.fait >= self.total)

    def _dessiner(self, force: bool = False) -> None:
        maintenant = time.monotonic()
        if not force and maintenant - self.dernier < 0.08:
            return
        self.dernier = maintenant
        largeur = self.sortie.largeur
        libelle = tronquer(self.libelle, max(8, largeur // 3))
        compteur = " " + str(self.fait) + "/" + str(self.total)
        place = largeur - 2 - largeur_visible(libelle) - len(compteur) - 9
        barre_l = max(6, min(30, place))
        ratio = self.fait / self.total if self.total else 1.0
        plein = int(round(barre_l * ratio))
        barre = "█" * plein + "░" * (barre_l - plein)
        pct = str(int(ratio * 100)).rjust(3) + " %"
        ligne = tronquer("  " + libelle + " [" + barre + "]" + compteur + " " + pct, largeur)
        couleur = self.sortie.c.vert if self.fait >= self.total else self.sortie.c.bleu
        self.sortie.flux.write("\r" + couleur(ligne) + "\x1b[K")
        self.sortie.flux.flush()

    def terminer(self) -> None:
        if self.actif:
            with self.verrou:
                self._dessiner(force=True)
            self.sortie.flux.write("\n")
            self.sortie.flux.flush()
            self.actif = False


# ---------------------------------------------------------------------------
# Utilitaires
# ---------------------------------------------------------------------------

def taille_lisible(octets: int) -> str:
    valeur = float(octets)
    for unite in ("o", "Ko", "Mo", "Go", "To"):
        if abs(valeur) < 1024 or unite == "To":
            if unite == "o":
                return str(int(valeur)) + " o"
            return ("%.1f" % valeur).replace(".", ",") + " " + unite
        valeur /= 1024
    return str(octets) + " o"


def duree_lisible(secondes: float) -> str:
    if secondes < 60:
        return ("%.2f" % secondes).replace(".", ",") + " s"
    minutes, reste = divmod(int(secondes), 60)
    return str(minutes) + " min " + str(reste).zfill(2) + " s"


def pluriel(n: int, singulier: str, pluriel_: str) -> str:
    return str(n) + " " + (singulier if abs(n) < 2 else pluriel_)


def lire_taille(texte: str) -> int:
    """Convertit « 500 », « 10Ko », « 2,5 Mo », « 1G » en octets."""
    m = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*([a-zA-Z]*)\s*", texte)
    if not m:
        raise argparse.ArgumentTypeError("taille invalide : " + texte)
    nombre = float(m.group(1).replace(",", "."))
    unite = m.group(2).lower()
    if unite.endswith("o"):
        unite = unite[:-1]
    if unite.endswith("i"):
        unite = unite[:-1]
    facteurs = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}
    if unite not in facteurs:
        raise argparse.ArgumentTypeError("unité de taille inconnue : " + texte)
    return int(nombre * facteurs[unite])


def normaliser_extensions(valeurs: list[str] | None) -> set[str]:
    resultat: set[str] = set()
    for valeur in valeurs or []:
        for ext in re.split(r"[,;\s]+", valeur):
            ext = ext.strip().lower()
            if not ext:
                continue
            if not ext.startswith("."):
                ext = "." + ext
            resultat.add(ext)
    return resultat


def chemin_cache_defaut() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "fichier_doublons" / "cache.sqlite3"


def dossier_journaux_defaut() -> Path:
    return Path(__file__).resolve().parent / "journaux"


def est_cache_windows(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & 0x2)


def chemin_affiche(f: "Fichier", resultat: "Resultat") -> str:
    """Chemin relatif au dossier parent de la racine, plus lisible dans les tableaux."""
    base = f.racine
    if resultat.mode == "comparer":
        base = os.path.dirname(f.racine.rstrip(os.sep)) or f.racine
    try:
        relatif = os.path.relpath(f.chemin, base)
    except ValueError:
        return f.chemin
    return relatif if not relatif.startswith("..") else f.chemin


def chemin_court(chemin: str, niveaux: int = 3) -> str:
    """Garde les derniers éléments d'un chemin : « …/_doublons/sous/fichier.txt »."""
    morceaux = Path(chemin).parts
    if len(morceaux) <= niveaux + 1:
        return chemin
    return "…" + os.sep + os.sep.join(morceaux[-niveaux:])


def relatif_racine(chemin: str, racines: list[str]) -> str:
    meilleur = chemin
    for racine in racines:
        base = racine
        if len(racines) > 1:
            base = os.path.dirname(racine.rstrip(os.sep)) or racine
        try:
            relatif = os.path.relpath(chemin, base)
        except ValueError:
            continue
        if not relatif.startswith("..") and len(relatif) < len(meilleur):
            meilleur = relatif
    return meilleur


def cle_tri_chemin(chemin: str) -> str:
    return os.path.normcase(chemin)


# ---------------------------------------------------------------------------
# Modèle
# ---------------------------------------------------------------------------

@dataclass
class Fichier:
    chemin: str            # chemin absolu
    racine: str            # racine analysée d'où il vient
    relatif: str           # chemin relatif à la racine
    taille: int
    mtime_ns: int
    cote: str = "A"        # « A » ou « B » en mode deux dossiers
    dev: int = 0
    ino: int = 0
    partiel: str | None = None
    complet: str | None = None
    erreur: str | None = None


@dataclass
class Groupe:
    numero: int
    fichiers: list[Fichier]
    original: Fichier
    doublons: list[Fichier] = field(default_factory=list)

    @property
    def taille(self) -> int:
        return self.original.taille

    @property
    def recuperable(self) -> int:
        vus = {(self.original.dev, self.original.ino)}
        total = 0
        for f in self.doublons:
            cle = (f.dev, f.ino)
            if f.ino and cle in vus:
                continue
            vus.add(cle)
            total += f.taille
        return total


@dataclass
class Resultat:
    mode: str
    racines: list[str]
    fichiers: list[Fichier]
    groupes: list[Groupe]
    ignores: dict[str, int]
    erreurs: list[str]
    stats_cache: dict[str, int]
    duree: float = 0.0
    seulement_a: list[Fichier] = field(default_factory=list)
    seulement_b: list[Fichier] = field(default_factory=list)
    communs: list[Groupe] = field(default_factory=list)

    @property
    def doublons(self) -> list[Fichier]:
        return [f for g in self.groupes for f in g.doublons]

    @property
    def recuperable(self) -> int:
        return sum(g.recuperable for g in self.groupes)


@dataclass
class Options:
    racines: list[Path]
    comparer: bool = False
    algo: str = "blake2b"
    strict: bool = False
    garder: str = "ancien"
    inclure_vides: bool = False
    extensions: set[str] = field(default_factory=set)
    exclure_extensions: set[str] = field(default_factory=set)
    taille_min: int | None = None
    taille_max: int | None = None
    dossiers_exclus: set[str] = field(default_factory=lambda: set(DOSSIERS_EXCLUS_DEFAUT))
    suivre_liens: bool = False
    caches: bool = False
    workers: int = 0
    recursif: bool = True


# ---------------------------------------------------------------------------
# Cache SQLite
# ---------------------------------------------------------------------------

SCHEMA_CACHE = (
    "CREATE TABLE IF NOT EXISTS empreintes ("
    " chemin TEXT NOT NULL, algo TEXT NOT NULL, taille INTEGER NOT NULL,"
    " mtime_ns INTEGER NOT NULL, partiel TEXT, complet TEXT,"
    " vu_le REAL, PRIMARY KEY (chemin, algo))")


class CacheEmpreintes:
    """Cache des empreintes : une entrée reste valable tant que taille et mtime_ns sont identiques."""

    def __init__(self, chemin: Path | None, algo: str, actif: bool = True) -> None:
        self.chemin = chemin
        self.algo = algo
        self.actif = actif and chemin is not None
        self.connexion: sqlite3.Connection | None = None
        self.entrees: dict[str, tuple[int, int, str | None, str | None]] = {}
        self.modifies: dict[str, tuple[int, int, str | None, str | None]] = {}
        self.verrou = threading.Lock()
        self.erreur: str | None = None
        if self.actif:
            self._ouvrir()

    def _ouvrir(self) -> None:
        try:
            assert self.chemin is not None
            self.chemin.parent.mkdir(parents=True, exist_ok=True)
            self.connexion = sqlite3.connect(str(self.chemin), check_same_thread=False)
            self.connexion.execute(SCHEMA_CACHE)
            self.connexion.commit()
            for chemin, taille, mtime_ns, partiel, complet in self.connexion.execute(
                    "SELECT chemin, taille, mtime_ns, partiel, complet FROM empreintes WHERE algo = ?",
                    (self.algo,)):
                self.entrees[chemin] = (taille, mtime_ns, partiel, complet)
        except (sqlite3.Error, OSError) as exc:
            self.erreur = "cache indisponible (" + str(exc) + ") : analyse sans cache"
            self.actif = False
            self.connexion = None

    def obtenir(self, f: Fichier) -> tuple[str | None, str | None]:
        if not self.actif:
            return None, None
        with self.verrou:
            entree = self.modifies.get(f.chemin) or self.entrees.get(f.chemin)
        if entree and entree[0] == f.taille and entree[1] == f.mtime_ns:
            return entree[2], entree[3]
        return None, None

    def enregistrer(self, f: Fichier) -> None:
        if not self.actif:
            return
        with self.verrou:
            ancien = self.entrees.get(f.chemin)
            nouveau = (f.taille, f.mtime_ns, f.partiel, f.complet)
            if ancien == nouveau:
                return
            self.modifies[f.chemin] = nouveau

    def valider(self) -> None:
        if not self.actif or self.connexion is None or not self.modifies:
            return
        maintenant = time.time()
        try:
            with self.verrou:
                self.connexion.executemany(
                    "INSERT OR REPLACE INTO empreintes (chemin, algo, taille, mtime_ns, partiel, complet, vu_le)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(c, self.algo, t, m, p, co, maintenant)
                     for c, (t, m, p, co) in self.modifies.items()])
                self.connexion.commit()
                self.entrees.update(self.modifies)
                self.modifies.clear()
        except sqlite3.Error as exc:
            self.erreur = "écriture du cache impossible (" + str(exc) + ")"

    def fermer(self) -> None:
        self.valider()
        if self.connexion is not None:
            try:
                self.connexion.close()
            except sqlite3.Error:
                pass
            self.connexion = None

    @staticmethod
    def nettoyer(chemin: Path) -> tuple[int, int]:
        """Supprime les entrées des fichiers disparus. Renvoie (supprimées, restantes)."""
        if not chemin.exists():
            return 0, 0
        connexion = sqlite3.connect(str(chemin))
        try:
            connexion.execute(SCHEMA_CACHE)
            lignes = connexion.execute("SELECT DISTINCT chemin FROM empreintes").fetchall()
            disparus = [(c,) for (c,) in lignes if not os.path.exists(c)]
            connexion.executemany("DELETE FROM empreintes WHERE chemin = ?", disparus)
            connexion.commit()
            restantes = connexion.execute("SELECT COUNT(DISTINCT chemin) FROM empreintes").fetchone()[0]
            connexion.execute("VACUUM")
            return len(disparus), restantes
        finally:
            connexion.close()

    @staticmethod
    def vider(chemin: Path) -> int:
        if not chemin.exists():
            return 0
        connexion = sqlite3.connect(str(chemin))
        try:
            try:
                n = connexion.execute("SELECT COUNT(*) FROM empreintes").fetchone()[0]
            except sqlite3.Error:
                n = 0
            connexion.execute("DROP TABLE IF EXISTS empreintes")
            connexion.commit()
            connexion.execute("VACUUM")
            return n
        finally:
            connexion.close()


# ---------------------------------------------------------------------------
# Empreintes
# ---------------------------------------------------------------------------

def nouveau_hacheur(algo: str):
    if algo == "sha256":
        return hashlib.sha256()
    return hashlib.blake2b(digest_size=32)


def empreinte_partielle(chemin: str, taille: int, algo: str) -> str:
    h = nouveau_hacheur(algo)
    h.update(str(taille).encode("ascii"))
    with open(chemin, "rb") as f:
        h.update(f.read(BLOC_PARTIEL))
        if taille > BLOC_PARTIEL:
            f.seek(max(BLOC_PARTIEL, taille - BLOC_PARTIEL))
            h.update(f.read(BLOC_PARTIEL))
    return h.hexdigest()


def empreinte_complete(chemin: str, algo: str) -> str:
    h = nouveau_hacheur(algo)
    with open(chemin, "rb") as f:
        while True:
            bloc = f.read(BLOC_LECTURE)
            if not bloc:
                break
            h.update(bloc)
    return h.hexdigest()


def identiques_octet_par_octet(a: str, b: str) -> bool:
    try:
        if os.path.samefile(a, b):
            return True
    except OSError:
        pass
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            ba = fa.read(BLOC_LECTURE)
            bb = fb.read(BLOC_LECTURE)
            if ba != bb:
                return False
            if not ba:
                return True


# ---------------------------------------------------------------------------
# Parcours
# ---------------------------------------------------------------------------

def _dossier_cache_windows(chemin: str) -> bool:
    if os.name != "nt":
        return False
    try:
        return est_cache_windows(os.lstat(chemin))
    except OSError:
        return False


def parcourir(racine: Path, options: Options, ignores: dict[str, int], erreurs: list[str],
              cote: str) -> list[Fichier]:
    fichiers: list[Fichier] = []
    racine_abs = os.path.abspath(str(racine))
    exclus = {d.lower() for d in options.dossiers_exclus}
    visites: set[tuple[int, int]] = set()
    try:
        st_racine = os.stat(racine_abs)
        visites.add((st_racine.st_dev, st_racine.st_ino))
    except OSError:
        pass

    def erreur_parcours(exc: OSError) -> None:
        erreurs.append(str(exc.filename) + " : " + str(exc.strerror or exc))

    for dossier, sous_dossiers, noms in os.walk(racine_abs, followlinks=options.suivre_liens,
                                                onerror=erreur_parcours):
        gardes = []
        for nom in sorted(sous_dossiers):
            chemin = os.path.join(dossier, nom)
            if nom.lower() in exclus:
                ignores["dossiers exclus"] += 1
                continue
            if not options.caches and (nom.startswith(".") or _dossier_cache_windows(chemin)):
                ignores["dossiers cachés"] += 1
                continue
            if not options.suivre_liens and os.path.islink(chemin):
                ignores["liens symboliques"] += 1
                continue
            if options.suivre_liens:
                try:
                    st = os.stat(chemin)
                    cle = (st.st_dev, st.st_ino)
                    if cle in visites:
                        continue
                    visites.add(cle)
                except OSError:
                    pass
            gardes.append(nom)
        sous_dossiers[:] = gardes if options.recursif else []

        for nom in sorted(noms):
            chemin = os.path.join(dossier, nom)
            try:
                st_lien = os.lstat(chemin)
            except OSError as exc:
                erreurs.append(chemin + " : " + str(exc.strerror or exc))
                continue
            if stat_mod.S_ISLNK(st_lien.st_mode):
                if not options.suivre_liens:
                    ignores["liens symboliques"] += 1
                    continue
                try:
                    st = os.stat(chemin)
                except OSError as exc:
                    erreurs.append(chemin + " : lien cassé (" + str(exc.strerror or exc) + ")")
                    continue
            else:
                st = st_lien
            if not stat_mod.S_ISREG(st.st_mode):
                ignores["fichiers spéciaux"] += 1
                continue
            if not options.caches and (nom.startswith(".") or est_cache_windows(st_lien)):
                ignores["fichiers cachés"] += 1
                continue
            ext = os.path.splitext(nom)[1].lower()
            if options.extensions and ext not in options.extensions:
                ignores["extensions non retenues"] += 1
                continue
            if ext in options.exclure_extensions:
                ignores["extensions exclues"] += 1
                continue
            if st.st_size == 0 and not options.inclure_vides:
                ignores["fichiers vides"] += 1
                continue
            if options.taille_min is not None and st.st_size < options.taille_min:
                ignores["sous la taille minimale"] += 1
                continue
            if options.taille_max is not None and st.st_size > options.taille_max:
                ignores["au-dessus de la taille maximale"] += 1
                continue
            fichiers.append(Fichier(
                chemin=chemin, racine=racine_abs, relatif=os.path.relpath(chemin, racine_abs),
                taille=st.st_size, mtime_ns=st.st_mtime_ns, cote=cote,
                dev=st.st_dev, ino=st.st_ino))
    return fichiers


# ---------------------------------------------------------------------------
# Analyse
# ---------------------------------------------------------------------------

def nombre_workers(demande: int) -> int:
    if demande and demande > 0:
        return demande
    return max(2, min(16, (os.cpu_count() or 2) * 2))


def choisir_original(fichiers: list[Fichier], garder: str, comparer: bool) -> Fichier:
    def cle(f: Fichier):
        chemin = cle_tri_chemin(f.chemin)
        if garder == "recent":
            return (-f.mtime_ns, chemin)
        if garder == "court":
            return (len(f.chemin), chemin)
        if garder == "premier-dossier" and comparer:
            return (0 if f.cote == "A" else 1, f.mtime_ns, chemin)
        return (f.mtime_ns, chemin)

    return min(fichiers, key=cle)


class Analyseur:
    def __init__(self, options: Options, cache: CacheEmpreintes, sortie: Sortie | None = None,
                 progression: bool = False) -> None:
        self.o = options
        self.cache = cache
        self.sortie = sortie
        self.progression = progression
        self.erreurs: list[str] = []
        self.ignores: dict[str, int] = defaultdict(int)
        self.stats = {"partiels calculés": 0, "complets calculés": 0, "empreintes réutilisées": 0}
        self.verrou = threading.Lock()

    def _parallele(self, elements: list, fonction, libelle: str) -> None:
        if not elements:
            return
        barre = None
        if self.sortie is not None:
            barre = Progression(self.sortie, libelle, len(elements), self.progression)
        workers = nombre_workers(self.o.workers)
        try:
            if workers == 1 or len(elements) == 1:
                for e in elements:
                    fonction(e)
                    if barre:
                        barre.avancer()
            else:
                def travail(e):
                    fonction(e)
                    if barre:
                        barre.avancer()
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    for _ in pool.map(travail, elements):
                        pass
        finally:
            if barre:
                barre.terminer()

    def _charger_cache(self, f: Fichier) -> bool:
        partiel, complet = self.cache.obtenir(f)
        if partiel or complet:
            f.partiel = partiel
            f.complet = complet
            return True
        return False

    def analyser(self) -> Resultat:
        debut = time.monotonic()
        fichiers: list[Fichier] = []
        erreurs_parcours: list[str] = []
        if self.o.comparer:
            a, b = self.o.racines
            fichiers += parcourir(a, self.o, self.ignores, erreurs_parcours, "A")
            fichiers += parcourir(b, self.o, self.ignores, erreurs_parcours, "B")
        else:
            fichiers += parcourir(self.o.racines[0], self.o, self.ignores, erreurs_parcours, "A")
        self.erreurs.extend(erreurs_parcours)

        # 1. taille exacte
        par_taille: dict[int, list[Fichier]] = defaultdict(list)
        for f in fichiers:
            par_taille[f.taille].append(f)
        candidats = [f for groupe in par_taille.values() if len(groupe) > 1 for f in groupe]

        # 2. empreinte partielle
        a_lire_partiel = []
        for f in candidats:
            if self._charger_cache(f) and f.partiel:
                self.stats["empreintes réutilisées"] += 1
            else:
                a_lire_partiel.append(f)

        def lire_partiel(f: Fichier) -> None:
            try:
                f.partiel = empreinte_partielle(f.chemin, f.taille, self.o.algo)
                with self.verrou:
                    self.stats["partiels calculés"] += 1
            except OSError as exc:
                f.erreur = str(exc.strerror or exc)

        self._parallele(a_lire_partiel, lire_partiel, "Empreintes partielles")

        par_partiel: dict[tuple[int, str], list[Fichier]] = defaultdict(list)
        for f in candidats:
            if f.erreur or f.partiel is None:
                continue
            par_partiel[(f.taille, f.partiel)].append(f)
        candidats2 = [f for groupe in par_partiel.values() if len(groupe) > 1 for f in groupe]

        # 3. empreinte complète
        a_lire_complet = [f for f in candidats2 if not f.complet]

        def lire_complet(f: Fichier) -> None:
            try:
                f.complet = empreinte_complete(f.chemin, self.o.algo)
                with self.verrou:
                    self.stats["complets calculés"] += 1
            except OSError as exc:
                f.erreur = str(exc.strerror or exc)

        self._parallele(a_lire_complet, lire_complet, "Empreintes complètes")

        for f in candidats:
            if f.erreur:
                self.erreurs.append(f.chemin + " : " + f.erreur)
            elif f.partiel:
                self.cache.enregistrer(f)
        self.cache.valider()

        par_complet: dict[tuple[int, str], list[Fichier]] = defaultdict(list)
        for f in candidats2:
            if f.erreur or not f.complet:
                continue
            par_complet[(f.taille, f.complet)].append(f)

        ensembles: list[list[Fichier]] = []
        for groupe in par_complet.values():
            if len(groupe) < 2:
                continue
            if self.o.strict:
                ensembles.extend(self._separer_strict(groupe))
            else:
                ensembles.append(groupe)

        resultat = Resultat(
            mode="comparer" if self.o.comparer else "dossier",
            racines=[os.path.abspath(str(r)) for r in self.o.racines],
            fichiers=fichiers, groupes=[], ignores={k: v for k, v in self.ignores.items() if v},
            erreurs=self.erreurs, stats_cache=dict(self.stats))

        if self.o.comparer:
            self._classer_comparaison(resultat, ensembles, par_taille)
        else:
            groupes = []
            for membres in ensembles:
                membres = sorted(membres, key=lambda f: cle_tri_chemin(f.chemin))
                original = choisir_original(membres, self.o.garder, False)
                groupes.append(Groupe(0, membres, original, [f for f in membres if f is not original]))
            groupes.sort(key=lambda g: (-g.recuperable, cle_tri_chemin(g.original.chemin)))
            for i, g in enumerate(groupes, 1):
                g.numero = i
            resultat.groupes = groupes
        resultat.stats_cache = dict(self.stats)
        resultat.duree = time.monotonic() - debut
        return resultat

    def _separer_strict(self, groupe: list[Fichier]) -> list[list[Fichier]]:
        classes: list[list[Fichier]] = []
        for f in sorted(groupe, key=lambda x: cle_tri_chemin(x.chemin)):
            place = False
            for classe in classes:
                try:
                    if identiques_octet_par_octet(classe[0].chemin, f.chemin):
                        classe.append(f)
                        place = True
                        break
                except OSError as exc:
                    f.erreur = str(exc.strerror or exc)
                    self.erreurs.append(f.chemin + " : " + f.erreur)
                    place = True
                    break
            if not place:
                classes.append([f])
        return [c for c in classes if len(c) > 1]

    def _classer_comparaison(self, resultat: Resultat, ensembles: list[list[Fichier]],
                             par_taille: dict[int, list[Fichier]]) -> None:
        groupes: list[Groupe] = []
        for membres in ensembles:
            membres = sorted(membres, key=lambda f: cle_tri_chemin(f.chemin))
            cotes = {f.cote for f in membres}
            if cotes == {"A", "B"}:
                original = choisir_original(membres, self.o.garder, True)
                doublons = [f for f in membres if f is not original and f.cote == "B"]
                g = Groupe(0, membres, original, doublons)
                groupes.append(g)
                resultat.communs.append(g)
            else:
                # doublons internes à un seul dossier : signalés, mais rien n'est déplacé
                original = choisir_original(membres, self.o.garder, False)
                groupes.append(Groupe(0, membres, original, []))
        communs_ids = {id(g) for g in resultat.communs}
        groupes.sort(key=lambda g: (0 if id(g) in communs_ids else 1, -g.taille,
                                    cle_tri_chemin(g.original.chemin)))
        for i, g in enumerate(groupes, 1):
            g.numero = i
        resultat.groupes = groupes

        # Pour savoir si un contenu existe de l'autre côté, il suffit de connaître l'empreinte
        # complète des fichiers dont la taille existe des deux côtés.
        tailles_a = {f.taille for f in resultat.fichiers if f.cote == "A"}
        tailles_b = {f.taille for f in resultat.fichiers if f.cote == "B"}
        communes = tailles_a & tailles_b
        a_calculer = []
        for f in resultat.fichiers:
            if f.taille not in communes or f.complet or f.erreur:
                continue
            if self._charger_cache(f) and f.complet:
                continue
            a_calculer.append(f)

        def lire(f: Fichier) -> None:
            try:
                f.complet = empreinte_complete(f.chemin, self.o.algo)
                with self.verrou:
                    self.stats["complets calculés"] += 1
            except OSError as exc:
                f.erreur = str(exc.strerror or exc)

        self._parallele(a_calculer, lire, "Empreintes de comparaison")
        for f in a_calculer:
            if f.complet:
                self.cache.enregistrer(f)
        self.cache.valider()

        contenus_a: set[tuple[int, str]] = set()
        contenus_b: set[tuple[int, str]] = set()
        for f in resultat.fichiers:
            if f.taille not in communes:
                continue
            if not f.complet:
                if f.erreur:
                    self.erreurs.append(f.chemin + " : " + f.erreur)
                continue
            (contenus_a if f.cote == "A" else contenus_b).add((f.taille, f.complet))

        # En mode strict, une empreinte identique ne suffit pas : on vérifie octet par octet.
        membres_par_contenu: dict[tuple[int, str], list[Fichier]] = defaultdict(list)
        if self.o.strict:
            for f in resultat.fichiers:
                if f.complet and f.taille in communes:
                    membres_par_contenu[(f.taille, f.complet)].append(f)

        def existe_ailleurs(f: Fichier, autres: set[tuple[int, str]]) -> bool:
            cle = (f.taille, f.complet or "")
            if not f.complet or cle not in autres:
                return False
            if not self.o.strict:
                return True
            for autre in membres_par_contenu[cle]:
                if autre.cote != f.cote:
                    try:
                        if identiques_octet_par_octet(f.chemin, autre.chemin):
                            return True
                    except OSError:
                        continue
            return False

        for f in resultat.fichiers:
            if f.taille in communes and not f.complet:
                continue
            if f.cote == "A" and not existe_ailleurs(f, contenus_b):
                resultat.seulement_a.append(f)
            elif f.cote == "B" and not existe_ailleurs(f, contenus_a):
                resultat.seulement_b.append(f)
        resultat.seulement_a.sort(key=lambda f: cle_tri_chemin(f.chemin))
        resultat.seulement_b.sort(key=lambda f: cle_tri_chemin(f.chemin))


# ---------------------------------------------------------------------------
# Actions : déplacement, suppression, liens physiques, annulation
# ---------------------------------------------------------------------------

@dataclass
class Operation:
    type: str
    source: str
    destination: str | None
    taille: int
    original: str | None = None
    etat: str = "prévu"
    detail: str = ""


def destination_libre(destination: str, reserves: set[str]) -> str:
    """Renvoie un chemin libre : ajoute « (2) », « (3) »… si besoin, sans jamais écraser."""
    def occupe(c: str) -> bool:
        return os.path.lexists(c) or os.path.normcase(c) in reserves

    if not occupe(destination):
        return destination
    dossier, nom = os.path.split(destination)
    base, ext = os.path.splitext(nom)
    n = 2
    while True:
        candidat = os.path.join(dossier, base + " (" + str(n) + ")" + ext)
        if not occupe(candidat):
            return candidat
        n += 1


def planifier_deplacement(resultat: Resultat) -> list[Operation]:
    operations: list[Operation] = []
    reserves: set[str] = set()
    for g in resultat.groupes:
        for f in g.doublons:
            cible = os.path.join(f.racine, NOM_DOSSIER_DOUBLONS, f.relatif)
            cible = destination_libre(cible, reserves)
            reserves.add(os.path.normcase(cible))
            operations.append(Operation("deplacer", f.chemin, cible, f.taille, g.original.chemin))
    return operations


def executer_deplacements(operations: list[Operation], simulation: bool) -> None:
    for op in operations:
        if simulation:
            op.etat = "simulé"
            continue
        try:
            assert op.destination is not None
            if not os.path.lexists(op.source):
                raise OSError("fichier introuvable")
            os.makedirs(os.path.dirname(op.destination), exist_ok=True)
            if os.path.lexists(op.destination):
                op.destination = destination_libre(op.destination, set())
            shutil.move(op.source, op.destination)
            op.etat = "fait"
        except (OSError, shutil.Error) as exc:
            op.etat = "erreur"
            op.detail = str(exc)


def planifier_suppression(resultat: Resultat) -> list[Operation]:
    return [Operation("supprimer", f.chemin, None, f.taille, g.original.chemin)
            for g in resultat.groupes for f in g.doublons]


def executer_suppressions(operations: list[Operation], simulation: bool) -> None:
    for op in operations:
        if simulation:
            op.etat = "simulé"
            continue
        try:
            os.remove(op.source)
            op.etat = "fait"
        except OSError as exc:
            op.etat = "erreur"
            op.detail = str(exc)


def meme_volume(a: str, b: str) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def executer_liens(resultat: Resultat, simulation: bool) -> list[Operation]:
    """Remplace chaque doublon par un lien physique vers l'original (même volume seulement)."""
    operations: list[Operation] = []
    for g in resultat.groupes:
        for f in g.doublons:
            op = Operation("lien", f.chemin, None, f.taille, g.original.chemin)
            operations.append(op)
            try:
                if f.ino and (f.dev, f.ino) == (g.original.dev, g.original.ino):
                    op.etat = "ignoré"
                    op.detail = "déjà un lien physique vers l'original"
                    continue
                if not meme_volume(f.chemin, g.original.chemin):
                    op.etat = "ignoré"
                    op.detail = "autre volume que l'original"
                    continue
                if simulation:
                    op.etat = "simulé"
                    continue
                sauvegarde = destination_libre(f.chemin + ".avant-lien", set())
                os.rename(f.chemin, sauvegarde)
                try:
                    os.link(g.original.chemin, f.chemin)
                except OSError:
                    os.rename(sauvegarde, f.chemin)
                    raise
                os.remove(sauvegarde)
                op.etat = "fait"
            except OSError as exc:
                op.etat = "erreur"
                op.detail = str(exc)
    return operations


def ecrire_journal(operations: list[Operation], action: str, resultat: Resultat | None,
                   dossier: Path) -> Path | None:
    faites = [op for op in operations if op.etat == "fait"]
    if not faites:
        return None
    dossier.mkdir(parents=True, exist_ok=True)
    horodatage = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    chemin = dossier / ("journal_" + action + "_" + horodatage + ".json")
    n = 2
    while chemin.exists():
        chemin = dossier / ("journal_" + action + "_" + horodatage + "_" + str(n) + ".json")
        n += 1
    donnees = {
        "programme": "fichier_doublons",
        "version": VERSION,
        "date": dt.datetime.now().isoformat(timespec="seconds"),
        "action": action,
        "racines": resultat.racines if resultat else [],
        "operations": [
            {"type": op.type, "source": op.source, "destination": op.destination,
             "taille": op.taille, "original": op.original}
            for op in faites
        ],
    }
    chemin.write_text(json.dumps(donnees, ensure_ascii=False, indent=2), encoding="utf-8")
    return chemin


def _retirer_dossiers_vides(depart: str) -> None:
    dossier = depart
    while NOM_DOSSIER_DOUBLONS in Path(dossier).parts:
        try:
            os.rmdir(dossier)
        except OSError:
            return
        if os.path.basename(dossier) == NOM_DOSSIER_DOUBLONS:
            return
        dossier = os.path.dirname(dossier)


def annuler_journal(chemin: Path) -> tuple[list[Operation], list[str]]:
    """Remet en place les fichiers décrits par un journal. Renvoie (opérations, erreurs)."""
    try:
        donnees = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], ["journal illisible : " + str(exc)]
    if not isinstance(donnees, dict) or donnees.get("programme") != "fichier_doublons":
        return [], ["ce fichier n'est pas un journal de fichier_doublons"]
    operations: list[Operation] = []
    for entree in reversed(donnees.get("operations", [])):
        type_op = entree.get("type")
        source = entree.get("source") or ""
        destination = entree.get("destination")
        op = Operation(type_op or "?", source, destination, int(entree.get("taille") or 0),
                       entree.get("original"))
        operations.append(op)
        try:
            if type_op == "deplacer":
                if not destination or not os.path.lexists(destination):
                    op.etat = "erreur"
                    op.detail = "fichier déplacé introuvable"
                    continue
                if os.path.lexists(source):
                    op.etat = "erreur"
                    op.detail = "un fichier occupe déjà l'emplacement d'origine"
                    continue
                os.makedirs(os.path.dirname(source) or ".", exist_ok=True)
                shutil.move(destination, source)
                op.etat = "fait"
                _retirer_dossiers_vides(os.path.dirname(destination))
            elif type_op == "lien":
                original = entree.get("original")
                if not original or not os.path.exists(original):
                    op.etat = "erreur"
                    op.detail = "original introuvable"
                    continue
                if not os.path.lexists(source):
                    op.etat = "erreur"
                    op.detail = "lien introuvable"
                    continue
                temporaire = destination_libre(source + ".restauration", set())
                shutil.copy2(original, temporaire)
                os.replace(temporaire, source)
                op.etat = "fait"
            elif type_op == "supprimer":
                op.etat = "erreur"
                op.detail = "suppression définitive : restauration impossible"
            else:
                op.etat = "erreur"
                op.detail = "type d'opération inconnu"
        except (OSError, shutil.Error) as exc:
            op.etat = "erreur"
            op.detail = str(exc)
    try:
        donnees["annule_le"] = dt.datetime.now().isoformat(timespec="seconds")
        chemin.write_text(json.dumps(donnees, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return operations, []


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------

def _fichier_json(f: Fichier) -> dict:
    return {"chemin": f.chemin, "relatif": f.relatif, "cote": f.cote, "taille": f.taille,
            "modifie_ns": f.mtime_ns}


def _role(g: Groupe, membre: Fichier) -> str:
    if membre is g.original:
        return "original"
    if membre in g.doublons:
        return "doublon"
    return "copie interne"


def donnees_rapport(resultat: Resultat, operations: list[Operation] | None = None) -> dict:
    return {
        "programme": "fichier_doublons",
        "version": VERSION,
        "date": dt.datetime.now().isoformat(timespec="seconds"),
        "mode": resultat.mode,
        "racines": resultat.racines,
        "statistiques": {
            "fichiers_analyses": len(resultat.fichiers),
            "groupes": len(resultat.groupes),
            "doublons": len(resultat.doublons),
            "espace_recuperable": resultat.recuperable,
            "duree_secondes": round(resultat.duree, 3),
            "ignores": resultat.ignores,
            "cache": resultat.stats_cache,
        },
        "groupes": [
            {"numero": g.numero, "taille": g.taille, "original": _fichier_json(g.original),
             "doublons": [_fichier_json(f) for f in g.doublons],
             "membres": [dict(_fichier_json(f), role=_role(g, f)) for f in g.fichiers],
             "espace_recuperable": g.recuperable}
            for g in resultat.groupes
        ],
        "comparaison": ({
            "dans_b_et_deja_dans_a": [[_fichier_json(f) for f in g.fichiers] for g in resultat.communs],
            "seulement_dans_a": [_fichier_json(f) for f in resultat.seulement_a],
            "seulement_dans_b": [_fichier_json(f) for f in resultat.seulement_b],
        } if resultat.mode == "comparer" else None),
        "operations": [
            {"type": op.type, "source": op.source, "destination": op.destination,
             "etat": op.etat, "detail": op.detail}
            for op in (operations or [])
        ],
        "erreurs": resultat.erreurs,
    }


def exporter(resultat: Resultat, chemin: Path, operations: list[Operation] | None = None) -> None:
    ext = chemin.suffix.lower()
    chemin.parent.mkdir(parents=True, exist_ok=True)
    rapport = donnees_rapport(resultat, operations)
    if ext == ".json":
        chemin.write_text(json.dumps(rapport, ensure_ascii=False, indent=2), encoding="utf-8")
    elif ext == ".csv":
        with open(chemin, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["groupe", "role", "cote", "chemin", "taille_octets", "original"])
            for g in resultat.groupes:
                for membre in g.fichiers:
                    w.writerow([g.numero, _role(g, membre), membre.cote, membre.chemin,
                                membre.taille, g.original.chemin])
            if resultat.mode == "comparer":
                for f in resultat.seulement_a:
                    w.writerow(["", "seulement dans A", "A", f.chemin, f.taille, ""])
                for f in resultat.seulement_b:
                    w.writerow(["", "seulement dans B", "B", f.chemin, f.taille, ""])
    elif ext in (".md", ".markdown"):
        q = chr(96)
        lignes = ["# Rapport des fichiers en double", "",
                  "- Date : " + rapport["date"],
                  "- Mode : " + ("comparaison de deux dossiers" if resultat.mode == "comparer" else "un dossier"),
                  "- Racines : " + ", ".join(q + r + q for r in resultat.racines),
                  "- Fichiers analysés : " + str(len(resultat.fichiers)),
                  "- Groupes : " + str(len(resultat.groupes)),
                  "- Doublons : " + str(len(resultat.doublons)),
                  "- Espace récupérable : " + taille_lisible(resultat.recuperable), ""]
        for g in resultat.groupes:
            lignes += ["## Groupe " + str(g.numero) + " (" + taille_lisible(g.taille) + ")", "",
                       "| Rôle | Côté | Fichier |", "|---|---|---|"]
            for membre in g.fichiers:
                role = _role(g, membre)
                if role == "original":
                    role = "original conservé"
                lignes.append("| " + role + " | " + membre.cote + " | " + q + membre.chemin + q + " |")
            lignes.append("")
        if resultat.mode == "comparer":
            for titre, liste in (("Seulement dans A", resultat.seulement_a),
                                 ("Seulement dans B", resultat.seulement_b)):
                lignes += ["## " + titre + " (" + str(len(liste)) + ")", ""]
                lignes += ["- " + q + f.chemin + q + " (" + taille_lisible(f.taille) + ")" for f in liste]
                lignes.append("")
        chemin.write_text("\n".join(lignes), encoding="utf-8")
    else:
        raise ValueError("format d'export inconnu : " + chemin.name + " (utilise .json, .csv ou .md)")


# ---------------------------------------------------------------------------
# Affichage des résultats
# ---------------------------------------------------------------------------

def afficher_resultat(sortie: Sortie, resultat: Resultat) -> None:
    c = sortie.c
    if resultat.mode == "comparer":
        afficher_comparaison(sortie, resultat)
    else:
        sortie.titre("Groupes de doublons")
        if not resultat.groupes:
            sortie.ok("Aucun doublon trouvé.")
        for g in resultat.groupes:
            sortie.ecrire()
            entete = ("  Groupe " + str(g.numero) + "  ·  " + pluriel(len(g.fichiers), "fichier", "fichiers")
                      + "  ·  " + taille_lisible(g.taille) + " chacun"
                      + "  ·  récupérable : " + taille_lisible(g.recuperable))
            for morceau in couper_mots(entete.strip(), sortie.largeur - 2):
                sortie.ecrire("  " + c.bleu(morceau))
            lignes = []
            for f in g.fichiers:
                if f is g.original:
                    lignes.append([("original", c.vert), (chemin_affiche(f, resultat), c.vert),
                                   (taille_lisible(f.taille), None)])
                else:
                    lignes.append([("doublon", c.orange), (chemin_affiche(f, resultat), c.orange),
                                   (taille_lisible(f.taille), None)])
            sortie.tableau(["Rôle", "Fichier", "Taille"], lignes, "llr", flexibles={1})
    afficher_resume(sortie, resultat)


def afficher_comparaison(sortie: Sortie, resultat: Resultat) -> None:
    c = sortie.c
    sortie.titre("Dans B et déjà dans A")
    if not resultat.communs:
        sortie.paragraphe("Aucun fichier de B n'existe déjà dans A.", c.vert)
    for g in resultat.communs:
        sortie.ecrire()
        sortie.ecrire(c.bleu(tronquer("  Groupe " + str(g.numero) + "  ·  " + taille_lisible(g.taille),
                                      sortie.largeur)))
        lignes = []
        for f in g.fichiers:
            if f is g.original:
                role, couleur = "conservé", c.vert
            elif f in g.doublons:
                role, couleur = "doublon en B", c.orange
            else:
                role, couleur = "copie en A", c.vert
            lignes.append([(role, couleur), (f.cote, c.bleu), (chemin_affiche(f, resultat), couleur),
                           (taille_lisible(f.taille), None)])
        sortie.tableau(["Rôle", "Côté", "Fichier", "Taille"], lignes, "lllr", flexibles={2})

    internes = [g for g in resultat.groupes if g not in resultat.communs]
    if internes:
        sortie.titre("Doublons internes à un seul dossier")
        lignes = []
        for g in internes:
            for f in g.fichiers:
                role = "original" if f is g.original else "copie"
                lignes.append([(str(g.numero), c.bleu), (f.cote, c.bleu), (role, c.jaune),
                               (chemin_affiche(f, resultat), c.jaune)])
        sortie.tableau(["Groupe", "Côté", "Rôle", "Fichier"], lignes, "rlll", flexibles={3})

    for titre, liste, cote in (("Seulement dans A", resultat.seulement_a, "A"),
                               ("Seulement dans B", resultat.seulement_b, "B")):
        sortie.titre(titre + " (" + str(len(liste)) + ")")
        if not liste:
            sortie.paragraphe("Aucun fichier.", c.bleu)
            continue
        lignes = [[(f.relatif, c.vert), (taille_lisible(f.taille), None)] for f in liste[:200]]
        sortie.tableau(["Fichier (relatif au dossier " + cote + ")", "Taille"], lignes, "lr", flexibles={0})
        if len(liste) > 200:
            sortie.info(str(len(liste) - 200) + " autres fichiers non affichés (voir l'export).")


def afficher_resume(sortie: Sortie, resultat: Resultat) -> None:
    c = sortie.c
    sortie.titre("Résumé")
    lignes: list[list[tuple[str, object]]] = [
        [("Fichiers analysés", c.bleu), (str(len(resultat.fichiers)), c.bleu)],
        [("Groupes de doublons", c.bleu), (str(len(resultat.groupes)), c.bleu)],
    ]
    nb = len(resultat.doublons)
    lignes.append([("Doublons trouvés", c.orange if nb else c.vert), (str(nb), c.orange if nb else c.vert)])
    rec = resultat.recuperable
    lignes.append([("Espace récupérable", c.orange if rec else c.vert),
                   (taille_lisible(rec), c.orange if rec else c.vert)])
    if resultat.mode == "comparer":
        lignes.append([("Dans B et déjà dans A", c.orange if resultat.communs else c.vert),
                       (pluriel(len(resultat.communs), "groupe", "groupes"), None)])
        lignes.append([("Seulement dans A", c.vert),
                       (pluriel(len(resultat.seulement_a), "fichier", "fichiers"), None)])
        lignes.append([("Seulement dans B", c.vert),
                       (pluriel(len(resultat.seulement_b), "fichier", "fichiers"), None)])
    for cle, n in sorted(resultat.ignores.items()):
        lignes.append([("Ignorés : " + cle, c.jaune), (str(n), c.jaune)])
    stats = resultat.stats_cache
    lignes.append([("Empreintes réutilisées du cache", c.bleu),
                   (str(stats.get("empreintes réutilisées", 0)), c.bleu)])
    lignes.append([("Empreintes partielles calculées", c.bleu),
                   (str(stats.get("partiels calculés", 0)), c.bleu)])
    lignes.append([("Empreintes complètes calculées", c.bleu),
                   (str(stats.get("complets calculés", 0)), c.bleu)])
    if resultat.erreurs:
        lignes.append([("Erreurs de lecture", c.rouge), (str(len(resultat.erreurs)), c.rouge)])
    lignes.append([("Durée", c.bleu), (duree_lisible(resultat.duree), c.bleu)])
    sortie.tableau(["Indicateur", "Valeur"], lignes, "lr", flexibles={1})
    for e in resultat.erreurs[:10]:
        sortie.erreur(e)
    if len(resultat.erreurs) > 10:
        sortie.erreur(str(len(resultat.erreurs) - 10) + " autres erreurs de lecture.")


def afficher_operations(sortie: Sortie, operations: list[Operation], simulation: bool, action: str,
                        racines: list[str] | None = None) -> None:
    c = sortie.c
    titres = {"deplacer": "Déplacement vers _doublons", "supprimer": "Suppression",
              "lien": "Remplacement par des liens physiques"}
    sortie.titre(titres.get(action, "Actions") + (" (simulation)" if simulation else ""))
    if not operations:
        sortie.ok("Aucune action à effectuer.")
        return
    lignes = []
    for op in operations:
        if op.etat == "erreur":
            couleur = c.rouge
        elif op.etat == "ignoré":
            couleur = c.jaune
        elif op.type == "supprimer":
            couleur = c.jaune if simulation else c.rouge
        elif simulation:
            couleur = c.jaune
        else:
            couleur = c.vert
        cible = op.destination or ""
        if op.type == "lien":
            cible = "lien vers " + (op.original or "")
        if op.type == "supprimer":
            cible = "supprimé" if op.etat == "fait" else "à supprimer"
        etat = op.etat + (" : " + op.detail if op.detail else "")
        source_aff = relatif_racine(op.source, racines or [])
        cible_aff = cible
        if op.destination and op.type == "deplacer":
            cible_aff = relatif_racine(op.destination, racines or [])
        elif op.type == "lien" and op.original:
            cible_aff = "lien vers " + relatif_racine(op.original, racines or [])
        lignes.append([(etat, couleur), (source_aff, couleur), (cible_aff, couleur)])
    sortie.tableau(["État", "Fichier", "Destination"], lignes, "lll", flexibles={1, 2})
    faits = sum(1 for op in operations if op.etat == "fait")
    erreurs = sum(1 for op in operations if op.etat == "erreur")
    if simulation:
        sortie.attention(pluriel(len(operations), "action prévue", "actions prévues")
                         + " en simulation, aucun fichier modifié."
                         + " Ajoute --deplacer, --supprimer ou --hardlink pour agir.")
    else:
        sortie.ok(pluriel(faits, "action effectuée", "actions effectuées") + ".")
    if erreurs:
        sortie.erreur(pluriel(erreurs, "action en erreur", "actions en erreur") + ".")


# ---------------------------------------------------------------------------
# Ligne de commande
# ---------------------------------------------------------------------------

def construire_parseur() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fichier_doublons.py",
        description="Retrouve les fichiers en double d'après leur contenu (tous types de fichiers).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exemples :\n"
            "  python fichier_doublons.py \"D:\\Documents\"\n"
            "  python fichier_doublons.py \"D:\\Documents\" --deplacer\n"
            "  python fichier_doublons.py --comparer \"D:\\Photos\" \"E:\\Sauvegarde\"\n"
            "  python fichier_doublons.py \"D:\\Documents\" --export rapport.md --strict\n"
            "  python fichier_doublons.py --annuler journaux\\journal_deplacer_20261231-120000.json\n"
            "  python fichier_doublons.py --nettoyer-cache\n"))
    p.add_argument("dossier", nargs="?", help="dossier à analyser (sous-dossiers inclus)")
    p.add_argument("--comparer", nargs=2, metavar=("A", "B"),
                   help="compare deux dossiers : ce qui est dans B et déjà dans A, seulement dans A, seulement dans B")
    p.add_argument("--algo", choices=("blake2b", "sha256"), default="blake2b",
                   help="algorithme d'empreinte (défaut : blake2b)")
    p.add_argument("--strict", action="store_true",
                   help="compare octet par octet avant de déclarer un doublon")
    p.add_argument("--garder", choices=("ancien", "recent", "court", "premier-dossier"), default="ancien",
                   help="original conservé : ancien (défaut), recent, court (chemin le plus court),"
                        " premier-dossier (dossier A en mode --comparer)")
    p.add_argument("--inclure-vides", action="store_true", help="inclut les fichiers vides")
    p.add_argument("--extensions", nargs="+", metavar="EXT", help="ne garder que ces extensions (.jpg,png)")
    p.add_argument("--exclure-extensions", nargs="+", metavar="EXT", help="ignorer ces extensions")
    p.add_argument("--taille-min", type=lire_taille, metavar="TAILLE", help="taille minimale (ex. 10Ko)")
    p.add_argument("--taille-max", type=lire_taille, metavar="TAILLE", help="taille maximale (ex. 2Go)")
    p.add_argument("--exclure-dossier", nargs="+", metavar="NOM", default=[],
                   help="dossiers à ignorer en plus de _doublons, .git, node_modules")
    p.add_argument("--suivre-liens", action="store_true", help="suit les liens symboliques")
    p.add_argument("--caches", action="store_true", help="inclut les fichiers et dossiers cachés")
    p.add_argument("--non-recursif", action="store_true", help="n'analyse pas les sous-dossiers")
    p.add_argument("--workers", type=int, default=0, metavar="N",
                   help="nombre de lectures en parallèle (défaut : automatique)")

    actions = p.add_argument_group("actions (sans action, tout est simulé)")
    actions.add_argument("--dry-run", action="store_true",
                         help="simulation : n'effectue aucune modification (défaut)")
    actions.add_argument("--deplacer", action="store_true",
                         help="déplace les doublons dans _doublons en gardant l'arborescence, sans écraser")
    actions.add_argument("--supprimer", action="store_true",
                         help="supprime définitivement les doublons (confirmation demandée)")
    actions.add_argument("--oui", action="store_true", help="confirme la suppression sans question")
    actions.add_argument("--hardlink", action="store_true",
                         help="remplace les doublons par des liens physiques vers l'original (même volume)")
    actions.add_argument("--annuler", metavar="JOURNAL", help="annule les déplacements d'un journal .json")
    actions.add_argument("--dossier-journaux", metavar="DOSSIER", help="où écrire les journaux d'actions")

    cache = p.add_argument_group("cache")
    cache.add_argument("--cache", metavar="FICHIER", help="fichier de cache SQLite")
    cache.add_argument("--no-cache", action="store_true", help="n'utilise pas le cache")
    cache.add_argument("--nettoyer-cache", action="store_true",
                       help="retire du cache les fichiers disparus, puis continue si un dossier est donné")
    cache.add_argument("--vider-cache", action="store_true", help="efface toutes les empreintes du cache")

    affichage = p.add_argument_group("affichage et export")
    affichage.add_argument("--export", nargs="+", metavar="FICHIER", default=[],
                           help="rapport .json, .csv ou .md")
    affichage.add_argument("--no-color", action="store_true", help="désactive les couleurs")
    affichage.add_argument("--largeur", type=int, metavar="N", help="largeur d'affichage forcée")
    affichage.add_argument("--sans-progression", action="store_true", help="masque la barre de progression")
    affichage.add_argument("--version", action="version", version="fichier_doublons " + VERSION)
    return p


def flux_console(flux) -> bool:
    """Vrai si le flux est une console. Sous Windows, isatty() est aussi vrai pour NUL."""
    try:
        if flux is None or not flux.isatty():
            return False
    except Exception:
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes
        import msvcrt

        mode = ctypes.c_uint32()
        handle = msvcrt.get_osfhandle(flux.fileno())
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))  # type: ignore[attr-defined]
    except Exception:
        return False


def couleurs_actives(no_color: bool) -> bool:
    if no_color or os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return flux_console(sys.stdout)


def demander(question: str) -> str:
    try:
        return input(question).strip()
    except EOFError:
        return ""


def valider_racines(sortie: Sortie, racines: list[str]) -> list[Path] | None:
    resultat = []
    for r in racines:
        chemin = Path(r.strip('"')).expanduser()
        if not chemin.exists():
            sortie.erreur("dossier introuvable : " + r)
            return None
        if not chemin.is_dir():
            sortie.erreur("ce n'est pas un dossier : " + r)
            return None
        resultat.append(chemin)
    return resultat


def confirmer_suppression(sortie: Sortie, operations: list[Operation], oui: bool) -> bool:
    total = sum(op.taille for op in operations)
    sortie.attention(pluriel(len(operations), "fichier sera supprimé", "fichiers seront supprimés")
                     + " définitivement (" + taille_lisible(total) + ").")
    if oui:
        return True
    if not sys.stdin.isatty():
        sortie.erreur("Suppression annulée : ajoute --oui pour confirmer hors mode interactif.")
        return False
    reponse = demander("  Tape SUPPRIMER pour confirmer, autre chose pour annuler : ")
    if reponse == "SUPPRIMER":
        return True
    sortie.info("Suppression annulée, aucun fichier modifié.")
    return False


def executer(args: argparse.Namespace, sortie: Sortie) -> int:
    chemin_cache = Path(args.cache).expanduser() if args.cache else chemin_cache_defaut()

    if args.vider_cache:
        n = CacheEmpreintes.vider(chemin_cache)
        sortie.ok("Cache vidé : " + pluriel(n, "entrée effacée", "entrées effacées") + ".")
    if args.nettoyer_cache:
        n, restantes = CacheEmpreintes.nettoyer(chemin_cache)
        sortie.ok("Cache nettoyé : "
                  + pluriel(n, "entrée de fichier disparu retirée", "entrées de fichiers disparus retirées")
                  + ", " + pluriel(restantes, "fichier encore en cache", "fichiers encore en cache") + ".")

    if args.annuler:
        journal = Path(args.annuler.strip('"')).expanduser()
        if not journal.is_file():
            sortie.erreur("journal introuvable : " + str(journal))
            return CODE_ERREUR
        sortie.titre("Annulation")
        operations, erreurs = annuler_journal(journal)
        for e in erreurs:
            sortie.erreur(e)
        if erreurs:
            return CODE_ERREUR
        lignes = []
        for op in operations:
            couleur = sortie.c.vert if op.etat == "fait" else sortie.c.rouge
            detail = op.etat + (" : " + op.detail if op.detail else "")
            depuis = op.destination if op.type == "deplacer" else (op.original or "")
            lignes.append([(detail, couleur), (chemin_court(depuis or ""), couleur),
                           (chemin_court(op.source), couleur)])
        if lignes:
            sortie.tableau(["État", "Depuis", "Remis à"], lignes, "lll", flexibles={1, 2})
        faits = sum(1 for op in operations if op.etat == "fait")
        echecs = len(operations) - faits
        sortie.ok(pluriel(faits, "fichier remis", "fichiers remis") + " en place.")
        if echecs:
            sortie.erreur(pluriel(echecs, "fichier non restauré", "fichiers non restaurés") + ".")
            return CODE_ERREUR
        return CODE_OK

    if args.comparer:
        racines_txt = list(args.comparer)
        comparer = True
    elif args.dossier:
        racines_txt = [args.dossier]
        comparer = False
    else:
        if args.nettoyer_cache or args.vider_cache:
            return CODE_OK
        sortie.erreur("indique un dossier à analyser, ou --comparer A B.")
        return CODE_USAGE

    racines = valider_racines(sortie, racines_txt)
    if racines is None:
        return CODE_ERREUR

    actions = [a for a, actif in (("--deplacer", args.deplacer), ("--supprimer", args.supprimer),
                                  ("--hardlink", args.hardlink)) if actif]
    if len(actions) > 1:
        sortie.erreur("choisis une seule action parmi " + ", ".join(actions) + ".")
        return CODE_USAGE

    options = Options(
        racines=racines, comparer=comparer, algo=args.algo, strict=args.strict, garder=args.garder,
        inclure_vides=args.inclure_vides, extensions=normaliser_extensions(args.extensions),
        exclure_extensions=normaliser_extensions(args.exclure_extensions),
        taille_min=args.taille_min, taille_max=args.taille_max,
        dossiers_exclus=set(DOSSIERS_EXCLUS_DEFAUT) | {d.strip("/\\") for d in args.exclure_dossier},
        suivre_liens=args.suivre_liens, caches=args.caches, recursif=not args.non_recursif,
        workers=max(0, args.workers))

    sortie.titre("Analyse")
    if comparer:
        sortie.etiquette_chemin("Dossier A :", os.path.abspath(str(racines[0])))
        sortie.etiquette_chemin("Dossier B :", os.path.abspath(str(racines[1])))
    else:
        sortie.etiquette_chemin("Dossier :", os.path.abspath(str(racines[0])))
    reglages = ["empreinte " + args.algo, "original conservé : " + args.garder]
    if args.strict:
        reglages.append("comparaison octet par octet")
    sortie.paragraphe("Réglages : " + ", ".join(reglages), sortie.c.bleu)

    cache = CacheEmpreintes(chemin_cache, args.algo, actif=not args.no_cache)
    if args.no_cache:
        sortie.paragraphe("Cache désactivé (--no-cache).", sortie.c.jaune)
    elif cache.erreur:
        sortie.attention(cache.erreur)
    else:
        sortie.etiquette_chemin("Cache :", str(chemin_cache))
    progression = not args.sans_progression and sys.stdout.isatty()
    try:
        analyseur = Analyseur(options, cache, sortie, progression)
        resultat = analyseur.analyser()
    finally:
        cache.fermer()

    afficher_resultat(sortie, resultat)

    simulation = args.dry_run or not actions
    operations: list[Operation] = []
    action = ""
    dossier_journaux = (Path(args.dossier_journaux).expanduser() if args.dossier_journaux
                        else dossier_journaux_defaut())
    if args.deplacer or not actions:
        action = "deplacer"
        operations = planifier_deplacement(resultat)
        if operations or args.deplacer:
            executer_deplacements(operations, simulation)
            afficher_operations(sortie, operations, simulation, action, resultat.racines)
    elif args.supprimer:
        action = "supprimer"
        operations = planifier_suppression(resultat)
        if not simulation and operations:
            if not confirmer_suppression(sortie, operations, args.oui):
                simulation = True
        if operations:
            executer_suppressions(operations, simulation)
            afficher_operations(sortie, operations, simulation, action, resultat.racines)
        else:
            sortie.ok("Aucun doublon à supprimer.")
    elif args.hardlink:
        action = "lien"
        operations = executer_liens(resultat, simulation)
        if operations:
            afficher_operations(sortie, operations, simulation, action, resultat.racines)
        else:
            sortie.ok("Aucun doublon à remplacer.")

    if not simulation and operations:
        journal = ecrire_journal(operations, action, resultat, dossier_journaux)
        if journal:
            if action == "supprimer":
                sortie.etiquette_chemin("[INFO] Journal écrit :", str(journal) + " (suppression non annulable)")
            else:
                sortie.etiquette_chemin("[INFO] Journal écrit :", str(journal))
                sortie.etiquette_chemin("[INFO] Pour revenir en arrière :", '--annuler "' + str(journal) + '"')

    for export in args.export:
        chemin = Path(export).expanduser()
        try:
            exporter(resultat, chemin, operations)
            sortie.ok("Rapport exporté : " + str(chemin))
        except (OSError, ValueError) as exc:
            sortie.erreur("export impossible (" + export + ") : " + str(exc))
            return CODE_ERREUR

    if any(op.etat == "erreur" for op in operations):
        return CODE_ERREUR
    return CODE_OK


# ---------------------------------------------------------------------------
# Menu interactif
# ---------------------------------------------------------------------------

def menu(sortie: Sortie) -> int:
    while True:
        sortie.banniere("Doublons reconnus sur le contenu, jamais sur le nom")
        options = [
            ("1", "Analyser un dossier (simulation)", sortie.c.bleu),
            ("2", "Comparer deux dossiers", sortie.c.bleu),
            ("3", "Déplacer les doublons vers _doublons", sortie.c.orange),
            ("4", "Annuler un déplacement (journal)", sortie.c.jaune),
            ("5", "Nettoyer le cache des empreintes", sortie.c.jaune),
            ("6", "Aide : options de la ligne de commande", sortie.c.bleu),
            ("0", "Quitter", sortie.c.vert),
        ]
        sortie.ecrire()
        for numero, texte, couleur in options:
            sortie.ecrire("    " + couleur(numero) + "  " + texte)
        sortie.ecrire()
        choix = demander("  Ton choix : ")
        if choix in ("0", "q", "Q"):
            sortie.ok("À bientôt.")
            return CODE_OK
        try:
            if choix == "1":
                dossier = demander("  Dossier à analyser : ").strip('"')
                if dossier:
                    lancer_menu(sortie, [dossier])
            elif choix == "2":
                a = demander("  Dossier A (référence) : ").strip('"')
                b = demander("  Dossier B (à comparer) : ").strip('"')
                if a and b:
                    garder = demander("  Garder en priorité les fichiers de A ? (O/n) : ").lower()
                    extra = ["--garder", "premier-dossier"] if garder in ("", "o", "oui") else []
                    lancer_menu(sortie, ["--comparer", a, b] + extra)
            elif choix == "3":
                dossier = demander("  Dossier à analyser : ").strip('"')
                if not dossier:
                    continue
                lancer_menu(sortie, [dossier])
                reponse = demander("  Déplacer les doublons vers _doublons ? (o/N) : ").lower()
                if reponse in ("o", "oui"):
                    lancer_menu(sortie, [dossier, "--deplacer"])
                else:
                    sortie.info("Rien n'a été déplacé.")
            elif choix == "4":
                journal = demander("  Chemin du journal .json : ").strip('"')
                if journal:
                    lancer_menu(sortie, ["--annuler", journal])
            elif choix == "5":
                lancer_menu(sortie, ["--nettoyer-cache"])
            elif choix == "6":
                construire_parseur().print_help()
            else:
                sortie.attention("Choix inconnu.")
        except KeyboardInterrupt:
            sortie.ecrire()
            sortie.attention("Opération interrompue.")
        demander("\n  Appuie sur Entrée pour revenir au menu… ")


def lancer_menu(sortie: Sortie, argv: list[str]) -> int:
    args = construire_parseur().parse_args(argv)
    args.largeur = sortie.largeur_forcee
    args.no_color = not sortie.c.actif
    sous_sortie = Sortie(sortie.c.actif, sortie.largeur_forcee, sortie.flux)
    return executer(args, sous_sortie)


def configurer_console() -> None:
    for flux in (sys.stdout, sys.stderr):
        try:
            flux.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    configurer_console()
    activer_ansi_windows()
    parseur = construire_parseur()
    args = parseur.parse_args(argv)
    sortie = Sortie(couleurs_actives(args.no_color), args.largeur)
    try:
        if not argv:
            if flux_console(sys.stdin):
                return menu(sortie)
            sortie.banniere("Doublons reconnus sur le contenu, jamais sur le nom")
            parseur.print_help()
            return CODE_USAGE
        return executer(args, sortie)
    except KeyboardInterrupt:
        sortie.ecrire()
        sortie.attention("Interrompu. Les empreintes déjà calculées restent dans le cache.")
        return CODE_INTERRUPTION


if __name__ == "__main__":
    sys.exit(main())
