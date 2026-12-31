#!/usr/bin/env bash
# Installation de FICHIERS DOUBLONS (Linux / macOS) : vérifie Python 3.10+, crée .venv, installe pytest (tests).
# Le programme n'utilise que la bibliothèque standard.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo
echo "  ==== Installation de FICHIERS DOUBLONS ===="
echo

PY=""
for candidat in python3 python; do
    if command -v "$candidat" >/dev/null 2>&1 &&
       "$candidat" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
        PY="$candidat"
        break
    fi
done
if [ -z "$PY" ]; then
    echo "  [ERREUR] Python 3.10 ou plus récent est introuvable." >&2
    echo "           Debian/Ubuntu : sudo apt install python3 python3-venv" >&2
    echo "           Fedora        : sudo dnf install python3" >&2
    echo "           macOS         : brew install python" >&2
    exit 1
fi
echo "  [OK] Python $("$PY" -c 'import sys; print(sys.version.split()[0])')  -  commande : $PY"

if [ -e .venv ] && ! { [ -x .venv/bin/python ] && .venv/bin/python -c 'import sys' >/dev/null 2>&1; }; then
    echo "  [INFO] .venv est abîmé : il est recréé."
    rm -rf .venv
fi
if [ ! -x .venv/bin/python ]; then
    echo "  [...] Création de l'environnement .venv"
    if ! "$PY" -m venv .venv; then
        rm -rf .venv
        echo "  [ERREUR] Impossible de créer .venv. Debian/Ubuntu : sudo apt install python3-venv" >&2
        exit 1
    fi
fi
echo "  [OK] Environnement .venv prêt"

echo "  [...] Installation de pytest (tests)"
.venv/bin/python -m pip install --quiet --disable-pip-version-check --upgrade pip >/dev/null 2>&1 || true
.venv/bin/python -m pip install --quiet --disable-pip-version-check -r requirements-dev.txt >/dev/null 2>&1 || true
if .venv/bin/python -c 'import pytest' >/dev/null 2>&1; then
    echo "  [OK] pytest installé (pour lancer les tests : .venv/bin/python -m pytest -v)"
else
    echo "  [ATTENTION] pytest n'a pas été installé (pas d'Internet ?). Le script fonctionne quand même."
fi

echo
echo "  Installation terminée. Lance : ./run.sh   (ou ./run.sh "/chemin/du/dossier")"
echo
