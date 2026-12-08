#!/usr/bin/env bash
# -----------------------------------------------------------------------------
# macports-to-brew.sh — 0.1.2 — 08/12/2026
# But : préparer une migration progressive MacPorts -> Homebrew, avec exceptions.
# Actions : inventorier les ports actifs, comparer les versions, proposer des
# équivalents, isoler les dépréciations et préparer le retrait des ports remplacés.
# plan / dry-run : rapports uniquement ; aucun paquet installé ou désinstallé.
# install FORMULE... / install --approved : installation Brew normale avec liens.
# remove-prepare prépare une sélection manuelle sans approbation.
# remove-check contrôle les retraits sans changer de paquet.
# remove : retire uniquement approved-removals.txt après revalidation et journalise
# chaque tentative. --deactivate conserve les versions inactives dans MacPorts.
# Avec --approved : sélection automatique selon le PATH Brew,
# sans édition du fichier manuel. Aucun -f, retrait récursif ni changement du shell.
#
# Shell : utilise le Bash choisi par le PATH (y compris GNU Bash 5.3), minimum
# 3.2. Conserve l'environnement hérité ; ne source pas .bashrc ni bashrc.d.
# L'audit relève les chemins effectifs et les références statiques à MacPorts.
# Aucun besoin de sed BSD : GNU sed / gsed est accepté, sans être une dépendance.
# Moteur : macports_to_brew.py, Python >= 3.9, bibliothèque standard uniquement.
# Les deux fichiers doivent rester dans le même répertoire.
# -----------------------------------------------------------------------------
set -euo pipefail
umask 077

# Charger uniquement les définitions de couleur demandées, pas toute la bashrc.
# Les chaînes littérales \e de colors.sh sont décodées par le moteur Python.
colors_file="${COLORS_FILE:-${BASHRC_DIR:-$HOME/.bashrc.d}/inc/colors.sh}"
if [[ -r "$colors_file" ]]; then
    # shellcheck source=/dev/null
    source "$colors_file"
fi
export MTB_COLOR_OK="${Green:-\e[0;32m}" MTB_COLOR_PB="${Red:-\e[0;31m}"
export MTB_COLOR_WARN="${Orange:-\e[38;5;208m}" MTB_COLOR_INFO="${Cyan:-\e[0;36m}"
export MTB_COLOR_TITLE="${BCyan:-\e[1;36m}" MTB_COLOR_RESET="${Reset:-\e[0m}"

# Afficher un usage compact, coloré sur terminal, sans Python ni gestionnaire.
usage() {
    local line color reset output_dir
    output_dir=${WORKDIR:-'~/.macports-to-brew'}
    while IFS= read -r line; do
        color='' reset=''
        if [[ -z "${NO_COLOR+x}" && "${MTB_COLOR:-auto}" != never ]] &&
           { [[ "${MTB_COLOR:-auto}" == always ]] || { [[ -t 1 && "${TERM:-dumb}" != dumb ]]; }; }; then
            color=$MTB_COLOR_INFO
            case "$line" in
                Usage:*|Séquence*|Rapports*|Version*) color=$MTB_COLOR_TITLE ;;
                *remove*|*clean*|*Conserver*) color=$MTB_COLOR_WARN ;;
                *install*) color=$MTB_COLOR_OK ;;
            esac
            reset=$MTB_COLOR_RESET
        fi
        printf '%b%s%b\n' "$color" "$line" "$reset"
    done <<EOF
Usage: macports-to-brew.sh ACTION [OPTIONS] [NOMS...]
Version 0.1.2 — 08/12/2026

Séquence standard :
  dry-run                              Préparer les rapports, aucun paquet modifié.
  install --approved --then-check      Installer, actualiser le plan puis simuler.
  remove-check --approved --deactivate  Refaire la simulation sans modifier de paquet.
  remove --approved --deactivate        Désactiver les ports et vérifier le résultat.
  dry-run                              Actualiser le bilan après le lot.

Autres actions :
  plan                                 Alias de dry-run.
  install FORMULE...                   Installer directement avec Brew et ses liens.
  install --approved FORMULE...        Limiter l'installation aux candidats nommés.
  remove[-check] --approved [PORT...]   Sans --deactivate : désinstallation complète.
  --approved [PORT...]                 Raccourci de remove --approved (retrait réel).
  remove-check --approved --details    Expliquer chaque port conservé (ajouter --deactivate).
  remove-prepare                       Préparer une sélection manuelle commentée.
  remove[-check] [--deactivate]         Lire $output_dir/approved-removals.txt.
  install                              Mode manuel : $output_dir/approved.txt.
  clean                                Archiver puis purger les fichiers de travail.
  --help / --version                   Afficher cette aide / la version.

--approved : aucun fichier à décommenter. Les dépendants bloquent le retrait.
Toutes les commandes publiques du port doivent pointer vers la formule Brew.
--deactivate garde la version dans MacPorts ; retour : sudo port activate PORT.
Conserver ImageMagick dans MacPorts : exception intégrée, même après clean.
Python : chaque version et ses modules sont comparés séparément.
Fuzzy : dix suggestions maximum par port ; une suggestion reste à vérifier.
NO_MATCH et les dépendances nécessaires restent dans MacPorts.
Un échec de retrait arrête le lot ; les installations suivantes restent traitées.
Installation : code 0 = succès, 2 = lot partiel, 1 = erreur fatale, 130 = interruption.
Avec &&, un code non nul arrête la chaîne ; --then-check gère le lot partiel.
Brew : HOMEBREW_NO_ASK=1 ; entrée fermée ; INSTALL_TIMEOUT=1800 secondes par formule.
Lancer sans sudo global. Le PATH hérité sert aux contrôles (hors alias du shell).

Rapports et traces :
  $output_dir/report.txt ; $output_dir/plan.tsv
  $output_dir/remove-plan.tsv ; $output_dir/keep-ports.tsv
  $output_dir/versions.tsv ; $output_dir/exceptions.tsv
  $output_dir/deprecated.tsv ; $output_dir/shell-audit.txt
  $output_dir/python-runtimes.tsv ; $output_dir/python-dependencies.tsv
  $output_dir/fuzzy.tsv ; $output_dir/candidates.txt
  $output_dir/removals.jsonl ; $output_dir/removal-logs/
  $output_dir/installations.jsonl ; $output_dir/last-install-report.tsv
  $output_dir/installation-logs/ ; $output_dir/last-error.log
  $output_dir/auto-removal-review.txt ; $output_dir/auto-removal-review.tsv
clean archive dans $output_dir/maintenance-logs/ avant purge, exceptions comprises.
Les journaux, erreurs et preuves avant/après restent conservés.

Variables : BREW, PORT, PYTHON, WORKDIR, BASHRC_DIR, PREVIEW_LIMIT (défaut 4).
Couleurs : ~/.bashrc.d/inc/colors.sh, ou COLORS_FILE ; MTB_COLOR=auto|always|never.
NO_COLOR désactive les couleurs. Vert OK, rouge PB, orange WARN, cyan INFO.
EOF
}

[[ $# -gt 0 ]] || set -- plan
if [[ "$1" == --approved ]]; then set -- remove "$@"; fi
case "${1:-plan}" in
    --help|-h) [[ $# -eq 1 ]] || exit 2; usage; exit 0 ;;
    --version) [[ $# -eq 1 ]] || exit 2; printf '0.1.2\n'; exit 0 ;;
    plan|dry-run|install|remove-prepare|remove-check|remove|clean) ;;
    *) usage >&2; exit 2 ;;
esac

# Résoudre le moteur à côté du script, y compris si l'entrée est un lien symbolique.
script_path=${BASH_SOURCE[0]}
while [[ -L "$script_path" ]]; do
    script_dir=$(cd -P -- "$(dirname -- "$script_path")" && pwd)
    script_path=$(readlink "$script_path")
    [[ "$script_path" == /* ]] || script_path="$script_dir/$script_path"
done
script_dir=$(cd -P -- "$(dirname -- "$script_path")" && pwd)
python_bin=${PYTHON:-$(type -P python3 || true)}
[[ -n "$python_bin" && -x "$python_bin" && ! -d "$python_bin" ]] || {
    printf 'Erreur : Python >= 3.9 requis ; définir PYTHON avec son chemin.\n' >&2
    exit 1
}
export MTB_BASH_VERSION="$BASH_VERSION" MTB_BASH_PATH="$BASH"
export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 HOMEBREW_NO_INSTALL_UPGRADE=1
exec "$python_bin" -I "$script_dir/macports_to_brew.py" "$@"
