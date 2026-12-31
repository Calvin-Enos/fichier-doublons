"""Tests de fichier_doublons.py."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fichier_doublons as fd  # noqa: E402

SCRIPT = Path(__file__).resolve().parent / "fichier_doublons.py"
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def ecrire(chemin: Path, donnees: bytes, mtime: float | None = None) -> Path:
    chemin.parent.mkdir(parents=True, exist_ok=True)
    chemin.write_bytes(donnees)
    if mtime is not None:
        os.utime(chemin, (mtime, mtime))
    return chemin


@pytest.fixture(autouse=True)
def cache_isole(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache_home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "cache_home"))
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)


def lancer(*args, couleur: bool = False) -> tuple[int, str]:
    flux = io.StringIO()
    argv = [str(a) for a in args] + ["--sans-progression"]
    if not couleur:
        argv.append("--no-color")
    with redirect_stdout(flux):
        code = fd.main(argv)
    return code, flux.getvalue()


def analyser(racine: Path, cache: Path | None = None, **kw) -> fd.Resultat:
    options = fd.Options(racines=[racine], **kw)
    c = fd.CacheEmpreintes(cache, options.algo, actif=cache is not None)
    try:
        return fd.Analyseur(options, c).analyser()
    finally:
        c.fermer()


def comparer(a: Path, b: Path, **kw) -> fd.Resultat:
    options = fd.Options(racines=[a, b], comparer=True, **kw)
    c = fd.CacheEmpreintes(None, options.algo, actif=False)
    return fd.Analyseur(options, c).analyser()


def noms(fichiers) -> set[str]:
    return {Path(f.chemin).name for f in fichiers}


@pytest.fixture
def arbre(tmp_path) -> Path:
    d = tmp_path / "docs"
    ecrire(d / "a.txt", b"contenu identique", 1000)
    ecrire(d / "sous" / "b renomme.txt", b"contenu identique", 2000)
    ecrire(d / "sous" / "profond" / "c.txt", b"contenu identique", 3000)
    ecrire(d / "unique.txt", b"je suis unique !", 1000)
    ecrire(d / "meme_taille_1.bin", b"AAAA1111", 1000)
    ecrire(d / "meme_taille_2.bin", b"BBBB2222", 1000)
    ecrire(d / "vide1.txt", b"")
    ecrire(d / "vide2.txt", b"")
    ecrire(d / ".git" / "objet", b"contenu identique", 500)
    ecrire(d / "node_modules" / "paquet.js", b"contenu identique", 500)
    ecrire(d / ".cache_cache", b"contenu identique", 500)
    return d


# ---------------------------------------------------------------------------
# Détection
# ---------------------------------------------------------------------------

def test_doublons_par_contenu_pas_par_nom(arbre):
    r = analyser(arbre)
    assert len(r.groupes) == 1
    g = r.groupes[0]
    assert noms(g.fichiers) == {"a.txt", "b renomme.txt", "c.txt"}
    assert Path(g.original.chemin).name == "a.txt"
    assert len(g.doublons) == 2
    assert r.recuperable == 2 * len(b"contenu identique")


def test_taille_differente_jamais_doublon(tmp_path):
    ecrire(tmp_path / "x", b"abc")
    ecrire(tmp_path / "y", b"abcd")
    assert analyser(tmp_path).groupes == []


def test_meme_taille_contenu_different(arbre):
    r = analyser(arbre)
    tous = {Path(f.chemin).name for g in r.groupes for f in g.fichiers}
    assert "meme_taille_1.bin" not in tous


def test_empreinte_partielle_distingue_la_fin(tmp_path):
    debut = os.urandom(200_000)
    ecrire(tmp_path / "f1", debut + b"FIN1" * 1000)
    ecrire(tmp_path / "f2", debut + b"FIN2" * 1000)
    t = (tmp_path / "f1").stat().st_size
    assert fd.empreinte_partielle(str(tmp_path / "f1"), t, "blake2b") != \
        fd.empreinte_partielle(str(tmp_path / "f2"), t, "blake2b")
    assert analyser(tmp_path).groupes == []


def test_empreinte_partielle_identique_mais_milieu_different(tmp_path):
    tete, queue = b"T" * 70_000, b"Q" * 70_000
    ecrire(tmp_path / "m1", tete + b"milieu-1" + queue)
    ecrire(tmp_path / "m2", tete + b"milieu-2" + queue)
    t = (tmp_path / "m1").stat().st_size
    assert fd.empreinte_partielle(str(tmp_path / "m1"), t, "blake2b") == \
        fd.empreinte_partielle(str(tmp_path / "m2"), t, "blake2b")
    assert analyser(tmp_path).groupes == []


def test_empreinte_complete_algorithmes(tmp_path):
    import hashlib
    p = ecrire(tmp_path / "gros.bin", os.urandom(3 * 1024 * 1024 + 17))
    assert fd.empreinte_complete(str(p), "sha256") == hashlib.sha256(p.read_bytes()).hexdigest()
    assert fd.empreinte_complete(str(p), "blake2b") == hashlib.blake2b(p.read_bytes(), digest_size=32).hexdigest()
    ecrire(tmp_path / "gros copie.bin", p.read_bytes())
    for algo in ("blake2b", "sha256"):
        assert len(analyser(tmp_path, algo=algo).groupes) == 1


def test_strict_separe_une_collision(tmp_path, monkeypatch):
    ecrire(tmp_path / "s1", b"12345")
    ecrire(tmp_path / "s2", b"12345")
    ecrire(tmp_path / "s3", b"54321")
    monkeypatch.setattr(fd, "empreinte_complete", lambda chemin, algo: "collision")
    monkeypatch.setattr(fd, "empreinte_partielle", lambda chemin, taille, algo: "collision")
    assert len(analyser(tmp_path).groupes[0].fichiers) == 3
    r = analyser(tmp_path, strict=True)
    assert len(r.groupes) == 1
    assert noms(r.groupes[0].fichiers) == {"s1", "s2"}


def test_comparaison_octet_par_octet(tmp_path):
    a = ecrire(tmp_path / "a", b"x" * 2_000_000)
    b = ecrire(tmp_path / "b", b"x" * 2_000_000)
    c = ecrire(tmp_path / "c", b"x" * 1_999_999 + b"y")
    assert fd.identiques_octet_par_octet(str(a), str(b))
    assert not fd.identiques_octet_par_octet(str(a), str(c))


def test_fichiers_vides(arbre):
    assert all(g.taille > 0 for g in analyser(arbre).groupes)
    r = analyser(arbre, inclure_vides=True)
    assert any(g.taille == 0 and len(g.fichiers) == 2 for g in r.groupes)
    assert r.ignores.get("fichiers vides") is None


# ---------------------------------------------------------------------------
# Filtres
# ---------------------------------------------------------------------------

def test_dossiers_exclus_par_defaut(arbre):
    r = analyser(arbre)
    chemins = [f.chemin for f in r.fichiers]
    assert not any(".git" in c or "node_modules" in c for c in chemins)
    assert r.ignores["dossiers exclus"] == 2


def test_exclusion_supplementaire(arbre):
    r = analyser(arbre, dossiers_exclus=set(fd.DOSSIERS_EXCLUS_DEFAUT) | {"sous"})
    assert r.groupes == []


def test_fichiers_caches(arbre):
    assert not any(Path(f.chemin).name.startswith(".") for f in analyser(arbre).fichiers)
    assert any(Path(f.chemin).name == ".cache_cache" for f in analyser(arbre, caches=True).fichiers)


def test_extensions(arbre):
    ecrire(arbre / "photo.jpg", b"contenu identique", 4000)
    r = analyser(arbre, extensions={".jpg"})
    assert noms(r.fichiers) == {"photo.jpg"}
    r = analyser(arbre, exclure_extensions={".txt"})
    assert all(not f.chemin.endswith(".txt") for f in r.fichiers)
    assert fd.normaliser_extensions(["JPG,png", ".Txt"]) == {".jpg", ".png", ".txt"}


def test_tailles_min_max(arbre):
    r = analyser(arbre, taille_min=len(b"contenu identique") + 1)
    assert r.fichiers == []
    r = analyser(arbre, taille_max=5)
    assert r.fichiers == []
    assert fd.lire_taille("10Ko") == 10240
    assert fd.lire_taille("2,5 Mo") == int(2.5 * 1024 * 1024)


def test_liens_symboliques(tmp_path):
    ecrire(tmp_path / "d" / "original.bin", b"donnees lien")
    try:
        os.symlink(tmp_path / "d" / "original.bin", tmp_path / "d" / "lien.bin")
    except (OSError, NotImplementedError):
        pytest.skip("liens symboliques indisponibles")
    r = analyser(tmp_path / "d")
    assert r.groupes == []
    assert r.ignores["liens symboliques"] == 1
    r = analyser(tmp_path / "d", suivre_liens=True)
    assert len(r.groupes) == 1


def test_non_recursif(arbre):
    r = analyser(arbre, recursif=False)
    assert all(Path(f.chemin).parent == arbre for f in r.fichiers)


# ---------------------------------------------------------------------------
# Choix de l'original
# ---------------------------------------------------------------------------

def test_garder_ancien_recent_court(tmp_path):
    ecrire(tmp_path / "ancien_nom_tres_long.txt", b"zzz", 1000)
    ecrire(tmp_path / "r.txt", b"zzz", 3000)
    ecrire(tmp_path / "milieu.txt", b"zzz", 2000)
    assert Path(analyser(tmp_path, garder="ancien").groupes[0].original.chemin).name == "ancien_nom_tres_long.txt"
    assert Path(analyser(tmp_path, garder="recent").groupes[0].original.chemin).name == "r.txt"
    assert Path(analyser(tmp_path, garder="court").groupes[0].original.chemin).name == "r.txt"


def test_departage_stable_par_chemin(tmp_path):
    ecrire(tmp_path / "b.txt", b"egal", 5000)
    ecrire(tmp_path / "a.txt", b"egal", 5000)
    for _ in range(3):
        assert Path(analyser(tmp_path).groupes[0].original.chemin).name == "a.txt"


def test_garder_premier_dossier(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    ecrire(a / "recent_dans_a.txt", b"commun", 9000)
    ecrire(b / "ancien_dans_b.txt", b"commun", 1000)
    r = comparer(a, b, garder="premier-dossier")
    assert Path(r.groupes[0].original.chemin).name == "recent_dans_a.txt"
    r = comparer(a, b, garder="ancien")
    assert Path(r.groupes[0].original.chemin).name == "ancien_dans_b.txt"


# ---------------------------------------------------------------------------
# Cache et idempotence
# ---------------------------------------------------------------------------

def test_cache_idempotent(arbre, tmp_path):
    cache = tmp_path / "cache.sqlite3"
    r1 = analyser(arbre, cache)
    assert r1.stats_cache["partiels calculés"] > 0
    r2 = analyser(arbre, cache)
    assert r2.stats_cache["partiels calculés"] == 0
    assert r2.stats_cache["complets calculés"] == 0
    assert r2.stats_cache["empreintes réutilisées"] == r1.stats_cache["partiels calculés"]
    assert [sorted(f.chemin for f in g.fichiers) for g in r1.groupes] == \
        [sorted(f.chemin for f in g.fichiers) for g in r2.groupes]
    connexion = sqlite3.connect(cache)
    chemins = [c for (c,) in connexion.execute("SELECT chemin FROM empreintes")]
    connexion.close()
    assert chemins and all(os.path.isabs(c) for c in chemins)


def test_cache_invalide_sur_modification(arbre, tmp_path):
    cache = tmp_path / "cache.sqlite3"
    analyser(arbre, cache)
    # b renomme devient différent, avec la même taille
    cible = arbre / "sous" / "b renomme.txt"
    ancien = cible.stat()
    cible.write_bytes(b"contenu different")
    os.utime(cible, ns=(ancien.st_atime_ns, ancien.st_mtime_ns + 1_000_000))
    r = analyser(arbre, cache)
    assert r.stats_cache["partiels calculés"] >= 1
    assert noms(r.groupes[0].fichiers) == {"a.txt", "c.txt"}


def test_no_cache_cli(arbre, tmp_path):
    cache = tmp_path / "c.sqlite3"
    lancer(arbre, "--cache", cache)
    assert cache.exists()
    autre = tmp_path / "autre.sqlite3"
    code, sortie = lancer(arbre, "--cache", autre, "--no-cache")
    assert code == 0 and not autre.exists()
    assert "Cache désactivé" in sortie


def test_nettoyer_cache(arbre, tmp_path):
    cache = tmp_path / "c.sqlite3"
    lancer(arbre, "--cache", cache)
    (arbre / "a.txt").unlink()
    code, sortie = lancer("--nettoyer-cache", "--cache", cache)
    assert code == 0
    connexion = sqlite3.connect(cache)
    restants = [c for (c,) in connexion.execute("SELECT chemin FROM empreintes")]
    connexion.close()
    assert not any(c.endswith("a.txt") for c in restants)
    assert "Cache nettoyé" in sortie


# ---------------------------------------------------------------------------
# Deux dossiers
# ---------------------------------------------------------------------------

def test_comparer_deux_dossiers(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    ecrire(a / "commun.txt", b"present partout")
    ecrire(a / "seul_a.txt", b"seulement a ici")
    ecrire(a / "interne.txt", b"doublon interne")
    ecrire(a / "interne2.txt", b"doublon interne")
    ecrire(b / "copie_commun.txt", b"present partout")
    ecrire(b / "seul_b.txt", b"seulement b ici")
    r = comparer(a, b, garder="premier-dossier")
    assert len(r.communs) == 1
    assert noms(r.communs[0].doublons) == {"copie_commun.txt"}
    assert noms(r.seulement_a) == {"seul_a.txt", "interne.txt", "interne2.txt"}
    assert noms(r.seulement_b) == {"seul_b.txt"}
    internes = [g for g in r.groupes if g not in r.communs]
    assert len(internes) == 1 and internes[0].doublons == []
    code, sortie = lancer("--comparer", a, b, "--garder", "premier-dossier")
    assert code == 0
    for texte in ("Dans B et déjà dans A", "Seulement dans A", "Seulement dans B"):
        assert texte in sortie


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def test_simulation_par_defaut(arbre):
    code, sortie = lancer(arbre)
    assert code == 0
    assert "simulation" in sortie
    assert (arbre / "a.txt").exists()
    assert not (arbre / "_doublons").exists()


def test_deplacement_arborescence_et_sans_ecrasement(arbre, tmp_path):
    journaux = tmp_path / "journaux"
    ecrire(arbre / "_doublons" / "sous" / "b renomme.txt", b"deja present")
    code, sortie = lancer(arbre, "--deplacer", "--dossier-journaux", journaux)
    assert code == 0
    assert (arbre / "a.txt").exists()
    assert not (arbre / "sous" / "b renomme.txt").exists()
    assert (arbre / "_doublons" / "sous" / "b renomme.txt").read_bytes() == b"deja present"
    assert (arbre / "_doublons" / "sous" / "b renomme (2).txt").read_bytes() == b"contenu identique"
    assert (arbre / "_doublons" / "sous" / "profond" / "c.txt").exists()
    liste = list(journaux.glob("journal_deplacer_*.json"))
    assert len(liste) == 1
    donnees = json.loads(liste[0].read_text(encoding="utf-8"))
    assert len(donnees["operations"]) == 2


def test_annulation(arbre, tmp_path):
    journaux = tmp_path / "journaux"
    lancer(arbre, "--deplacer", "--dossier-journaux", journaux)
    assert not (arbre / "sous" / "profond" / "c.txt").exists()
    journal = next(journaux.glob("journal_deplacer_*.json"))
    code, sortie = lancer("--annuler", journal)
    assert code == 0
    assert (arbre / "sous" / "b renomme.txt").read_bytes() == b"contenu identique"
    assert (arbre / "sous" / "profond" / "c.txt").exists()
    assert not (arbre / "_doublons").exists()


def test_annulation_refuse_ecrasement(arbre, tmp_path):
    journaux = tmp_path / "journaux"
    lancer(arbre, "--deplacer", "--dossier-journaux", journaux)
    ecrire(arbre / "sous" / "profond" / "c.txt", b"nouveau fichier")
    journal = next(journaux.glob("journal_deplacer_*.json"))
    code, sortie = lancer("--annuler", journal)
    assert code == 1
    assert (arbre / "sous" / "profond" / "c.txt").read_bytes() == b"nouveau fichier"
    assert (arbre / "_doublons" / "sous" / "profond" / "c.txt").exists()


def test_annulation_journal_invalide(tmp_path):
    faux = tmp_path / "faux.json"
    faux.write_text("{}", encoding="utf-8")
    code, sortie = lancer("--annuler", faux)
    assert code == 1
    code, _ = lancer("--annuler", tmp_path / "absent.json")
    assert code == 1


def test_suppression_avec_confirmation(arbre):
    code, sortie = lancer(arbre, "--supprimer")
    assert code == 0
    assert (arbre / "sous" / "profond" / "c.txt").exists()
    assert "simulation" in sortie
    code, sortie = lancer(arbre, "--supprimer", "--oui")
    assert code == 0
    assert (arbre / "a.txt").exists()
    assert not (arbre / "sous" / "profond" / "c.txt").exists()
    assert not (arbre / "sous" / "b renomme.txt").exists()


def test_dry_run_prioritaire(arbre, tmp_path):
    lancer(arbre, "--deplacer", "--dry-run", "--dossier-journaux", tmp_path / "j")
    assert (arbre / "sous" / "profond" / "c.txt").exists()


def test_hardlink(arbre, tmp_path):
    journaux = tmp_path / "journaux"
    code, sortie = lancer(arbre, "--hardlink", "--dossier-journaux", journaux)
    assert code == 0
    a = (arbre / "a.txt").stat()
    c = (arbre / "sous" / "profond" / "c.txt").stat()
    assert (a.st_dev, a.st_ino) == (c.st_dev, c.st_ino)
    assert (arbre / "sous" / "profond" / "c.txt").read_bytes() == b"contenu identique"
    journal = next(journaux.glob("journal_lien_*.json"))
    code, _ = lancer("--annuler", journal)
    assert code == 0
    c = (arbre / "sous" / "profond" / "c.txt").stat()
    assert (a.st_dev, a.st_ino) != (c.st_dev, c.st_ino)
    assert (arbre / "sous" / "profond" / "c.txt").read_bytes() == b"contenu identique"


def test_actions_exclusives(arbre):
    code, sortie = lancer(arbre, "--deplacer", "--supprimer")
    assert code == 2


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------

def test_exports(arbre, tmp_path):
    j, c, m = tmp_path / "r.json", tmp_path / "r.csv", tmp_path / "r.md"
    code, sortie = lancer(arbre, "--export", j, c, m)
    assert code == 0
    donnees = json.loads(j.read_text(encoding="utf-8"))
    assert donnees["statistiques"]["doublons"] == 2
    assert donnees["groupes"][0]["original"]["chemin"].endswith("a.txt")
    with open(c, encoding="utf-8-sig", newline="") as f:
        lignes = list(csv.DictReader(f, delimiter=";"))
    assert sum(1 for l in lignes if l["role"] == "doublon") == 2
    assert sum(1 for l in lignes if l["role"] == "original") == 1
    texte = m.read_text(encoding="utf-8")
    assert "original conservé" in texte and "b renomme.txt" in texte


def test_export_format_inconnu(arbre, tmp_path):
    code, sortie = lancer(arbre, "--export", tmp_path / "r.xml")
    assert code == 1
    assert "format d'export inconnu" in sortie


def test_export_comparaison(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    ecrire(a / "x.txt", b"xx")
    ecrire(b / "y.txt", b"yy")
    j = tmp_path / "c.json"
    lancer("--comparer", a, b, "--export", j)
    donnees = json.loads(j.read_text(encoding="utf-8"))
    assert len(donnees["comparaison"]["seulement_dans_a"]) == 1
    assert len(donnees["comparaison"]["seulement_dans_b"]) == 1


# ---------------------------------------------------------------------------
# Interface
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("largeur", [60, 80, 120])
def test_pas_de_debordement(arbre, tmp_path, largeur):
    a, b = tmp_path / "A", tmp_path / "B"
    long = "dossier avec un nom vraiment très long pour tester la largeur"
    ecrire(a / long / "fichier au nom particulièrement long également.txt", b"abc" * 100)
    ecrire(b / "autre" / "copie.txt", b"abc" * 100)
    sorties = [
        lancer(arbre, "--largeur", largeur)[1],
        lancer("--comparer", a, b, "--largeur", largeur)[1],
        lancer(arbre, "--deplacer", "--dossier-journaux", tmp_path / "j", "--largeur", largeur)[1],
    ]
    for sortie in sorties:
        for ligne in sortie.splitlines():
            assert fd.largeur_visible(ligne) <= largeur, ligne
    assert "…" not in "".join(l for l in sorties[0].splitlines() if "Rôle" in l)


def test_couleurs(arbre, monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    code, sortie = lancer(arbre, couleur=True)
    assert "\x1b[32m" in sortie      # vert : original
    assert "\x1b[38;5;208m" in sortie  # orange : doublon
    assert "\x1b[33m" in sortie      # jaune : simulation
    assert "\x1b[94m" in sortie      # bleu : titres


def test_no_color_et_variable(arbre, monkeypatch):
    _, sortie = lancer(arbre)
    assert "\x1b[" not in sortie
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("FORCE_COLOR", "1")
    flux = io.StringIO()
    with redirect_stdout(flux):
        fd.main([str(arbre), "--sans-progression"])
    assert "\x1b[" not in flux.getvalue()


def test_pas_de_pluriel_entre_parentheses_ni_emoji(arbre):
    _, sortie = lancer(arbre)
    assert "(s)" not in sortie
    source = SCRIPT.read_text(encoding="utf-8")
    assert "(s)" not in source
    assert not re.search(r"USER STORY|critères d'acceptation", source, re.I)
    assert "Calvin Enos" in source.split('"""', 2)[1]


def test_dossier_introuvable(tmp_path):
    code, sortie = lancer(tmp_path / "absent")
    assert code == 1
    assert "introuvable" in sortie


def test_sans_argument_hors_terminal():
    # Le script réécrit stdout/stderr en UTF-8 ; sous Windows, text=True
    # décode sinon avec cp1252 et casse la lecture du sous-processus.
    resultat = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True,
                              encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)
    assert resultat.returncode == 2
    assert "usage" in resultat.stdout.lower() or "usage" in resultat.stderr.lower()


def test_cli_sous_processus(arbre):
    resultat = subprocess.run([sys.executable, str(SCRIPT), str(arbre), "--no-color"],
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert resultat.returncode == 0
    assert "Doublons trouvés" in resultat.stdout
