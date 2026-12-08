#!/usr/bin/env python3
"""Moteur de macports-to-brew.sh, version 0.1.2 du 08/12/2026.

Planifier une migration sans confondre présence, équivalence et remplacement
effectif. Les lectures utilisent les CLI locales ; aucune modification de taps,
de configuration shell. Le mode remove retire uniquement les ports approuvés,
après revalidation et avec journal persistant. Python >= 3.9, sans module tiers.
Les métadonnées inconnues bloquent l'automatisation, mais pas le diagnostic.
"""

import csv
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import uuid
from datetime import datetime

VERSION = "0.1.2"
SCHEMA = 2
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@+._/-]*$")
MAP = {
    "gsed": "gnu-sed", "gnutar": "gnu-tar", "gmake": "make",
    "gwhich": "gnu-which", "gnupg2": "gnupg", "pkgconfig": "pkgconf",
    "bash-completion": "bash-completion@2", "python312": "python@3.12",
    "python313": "python@3.13", "python314": "python@3.14",
    "openssl3": "openssl@3", "libgcc": "gcc", "p7zip": "sevenzip",
    "openssl": "openssl@3", "tcl8": "tcl-tk@8", "gtk3": "gtk",
}
OUTPUT_FILES = (
    "report.txt plan.tsv plan.ready candidates.txt approved.txt exceptions.tsv deprecated.tsv "
    "duplicates.tsv unmatched.tsv keep-ports.tsv versions.tsv shell-audit.txt warnings.log "
    "Brewfile.before ports-full.txt ports-active.txt ports-requested.txt brew-available.txt "
    "brew-installed.txt brew-metadata.json port-info.txt port-dependents.txt fuzzy.tsv "
    "remove-plan.tsv remove-candidates.txt removal-review.txt approved-removals.txt "
    "auto-approved-removals.txt auto-removal-review.tsv last-removal-review.txt removals.jsonl "
    "install-warnings.log installations.jsonl last-install-report.tsv last-error.log maintenance.jsonl "
    "python-runtimes.tsv python-dependencies.tsv python-inventory.json auto-removal-review.txt"
).split()
FIELDS = ["PORT", "FORMULA", "STATUS", "PORT_VERSION", "BREW_INSTALLED",
          "BREW_STABLE", "VERSION_CHECK", "MATCH", "REQUESTED", "ACTION",
          "BLOCKERS", "DEPENDENTS", "KEPT_DEPENDENTS", "LIFECYCLE", "REASON"]
LABELS = {
    "KEEP_PORT_EXPLICIT": "Conserver : exception explicite",
    "KEEP_PORT_REVIEW_LIFECYCLE": "Conserver en attendant un remplacement maintenu",
    "KEEP_PORT_NO_EQUIVALENT_VALIDATED": "Conserver : chercher et valider un remplacement",
    "UNINSTALL_PORT_AFTER_CHECKS": "Préparer la désinstallation du port après vérifications",
    "REVIEW_THEN_INSTALL": "Installer la formule Brew",
    "DEACTIVATE_PORT_AFTER_CHECKS": "Préparer la désactivation du port avec --deactivate",
    "KEEP_PORT_RESOLVE_BLOCKERS": "Conserver : résoudre les points bloquants",
    "KEEP_PORT_REQUIRED_DEPENDENCY": "Conserver : nécessaire à des ports qui restent",
    "BREW_METADATA_UNKNOWN": "métadonnées Brew inconnues",
    "PORT_METADATA_UNKNOWN": "métadonnées MacPorts inconnues",
    "DEPENDENTS_UNKNOWN": "dépendants non vérifiés",
    "PORT_VARIANTS_REVIEW": "variantes MacPorts à vérifier",
    "KEG_ONLY_OR_UNLINKED": "Brew non lié ou keg-only",
    "INSTALLED_DEPENDENTS": "d'autres ports en dépendent",
    "REQUIRED_BY_RETAINED_PORT": "dépendance à conserver",
    "UNKNOWN": "version inconnue", "MANUAL_COMPARE": "versions à comparer manuellement",
    "SAME_UPSTREAM": "même version amont", "BREW_NEWER": "Brew plus récent",
    "BREW_OLDER": "Brew plus ancien",
}


def clean(value):
    """Neutraliser les contrôles de terminal et les séparateurs dans les rapports."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(value))


def output_paths(text, work=None):
    """Qualifier les fichiers affichés pour un accès direct depuis le terminal."""
    work = Path(work or os.environ.get("WORKDIR", str(Path.home() / ".macports-to-brew"))).expanduser().absolute()
    names = "|".join(re.escape(n) for n in OUTPUT_FILES)
    text = re.sub(r"(?<![\w/.-])(" + names + r")(?![\w-]|\.[\w])", lambda m: str(work / m.group()), str(text))
    text = re.sub(r"(?<![\w/.-])(removal-logs|maintenance-logs|installation-logs)(?=/|\b)", lambda m: str(work / m.group()), text)
    text = re.sub(r"(?<![\w/.-])\*\.log", str(work / "*.log"), text)
    return text.replace(str(Path.home()) + "/", "~/")


def mapped_formula(name):
    """Garder chaque version majeure/mineure Python dans sa formule versionnée."""
    match = re.fullmatch(r"python([23])(\d{1,2})", name)
    return f"python@{match[1]}.{int(match[2])}" if match else MAP.get(name, name)


def normalized_package(name):
    """Retirer les enveloppes Python/Perl/Qt pour chercher le nom du paquet réel."""
    module = re.fullmatch(r"py([23])(\d{1,2})-(.+)", name, re.I)
    runtime = f"python@{module[1]}.{int(module[2])}" if module else ""
    value = module[3] if module else name
    value = re.sub(r"^p\d+(?:\.\d+)*-", "", value, flags=re.I)
    value = re.sub(r"^qt\d+(?:\.\d+)*-", "", value, flags=re.I)
    return value, runtime


def terminal_color(level, stream):
    """Utiliser la palette Bash uniquement sur terminal, sauf choix explicite.

    NO_COLOR prime sur MTB_COLOR=always. N'accepter que des séquences SGR de
    couleur/style, jamais des commandes de terminal arbitraires dans la palette.
    """
    mode = os.environ.get("MTB_COLOR", "auto")
    if "NO_COLOR" in os.environ or mode == "never":
        return ""
    if mode != "always" and (not stream.isatty() or os.environ.get("TERM") == "dumb"):
        return ""
    defaults = {"OK": "\x1b[0;32m", "PB": "\x1b[0;31m", "WARN": "\x1b[38;5;208m",
                "INFO": "\x1b[0;36m", "TITLE": "\x1b[1;36m", "RESET": "\x1b[0m"}
    value = os.environ.get("MTB_COLOR_" + level, defaults[level])
    for escaped in (r"\e", r"\033", r"\x1b", r"\u001b"):
        value = value.replace(escaped, "\x1b")
    return value if re.fullmatch(r"(?:\x1b\[[0-9;]*m)+", value) else defaults[level]


def terminal_text(text, level="INFO", stream=None):
    """Colorer uniquement l'affichage ; les données et rapports restent en texte brut."""
    stream = sys.stdout if stream is None else stream
    color = terminal_color(level, stream)
    return color + text + terminal_color("RESET", stream) if color else text


def notice(message, level="INFO", stream=None):
    """Afficher un statut stable et lisible, même lorsque les couleurs sont désactivées."""
    stream = sys.stdout if stream is None else stream
    lines = output_paths(message).splitlines() or [""]
    prefix = terminal_text(f"[{level:^4}]", level, stream)
    print(prefix + " " + clean(lines[0]), file=stream, flush=True)
    for line in lines[1:]:
        print("       " + clean(line), file=stream, flush=True)


def section(title):
    """Séparer les grandes étapes du processus sans effacer l'historique du terminal."""
    print("\n" + terminal_text("─" * 64, "TITLE"), flush=True)
    print(terminal_text(clean(title), "TITLE"), flush=True)


def display_report(report):
    """Mettre en évidence les rubriques du rapport sans changer le fichier enregistré."""
    for line in output_paths(report).splitlines():
        if line.startswith(("À CONSERVER", "EXCEPTIONS", "DÉPRÉCIÉS", "PORTS BLOQUÉS")):
            print(terminal_text(line, "WARN"))
        elif line.startswith(("MIGRATION", "RETRAITS", "CANDIDATS", "DÉJÀ CHEZ BREW")):
            print(terminal_text(line, "TITLE"))
        elif line.lstrip().startswith(("Conserver", "Traiter séparément", "À vérifier")):
            print(terminal_text(line, "WARN"))
        elif line.lstrip().startswith("Installer :"):
            print(terminal_text(line, "OK"))
        elif line.lstrip().startswith(("Simuler", "Préparer", "Versions :")):
            print(terminal_text(line, "INFO"))
        else:
            print(line)


def write_tsv(path, fields, rows):
    """Écrire des rapports TSV avec en-tête, stables et lisibles par tableur."""
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: clean(output_paths(row.get(key, ""))) for key in fields})


def read_tsv(path):
    """Lire les lignes d'un rapport ou d'un fichier d'exceptions avec en-tête."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def executable(variable, name, fallbacks=()):
    """Résoudre un binaire via surcharge ou PATH, sans alias ni fonction shell."""
    override = os.environ.get(variable)
    choices = [override] if override else [shutil.which(name), *fallbacks]
    for candidate in choices:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return os.path.abspath(candidate)
    raise RuntimeError(f"Exécutable {name} introuvable ; définir {variable} avec son chemin.")


class Commands:
    """Exécuter des arguments sans shell ; conserver les avertissements séparément."""

    def __init__(self, directory):
        """Associer les journaux au répertoire temporaire de cette exécution."""
        self.directory = directory
        self.warnings = []

    def run(self, args, optional=False, timeout=180):
        """Capturer stdout/stderr ; une lecture optionnelle échouée reste inconnue."""
        env = dict(os.environ, LC_ALL="C", HOMEBREW_NO_AUTO_UPDATE="1",
                   HOMEBREW_NO_INSTALL_CLEANUP="1", HOMEBREW_NO_INSTALL_UPGRADE="1")
        try:
            result = subprocess.run(args, text=True, encoding="utf-8", errors="replace",
                                    capture_output=True, env=env, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            message = f"{shlex.join(args)} : {exc}"
            self.warnings.append(message)
            if optional:
                return None
            raise RuntimeError(message) from exc
        if result.stderr.strip():
            self.warnings.append(f"$ {shlex.join(args)}\n{result.stderr.strip()}")
        if result.returncode:
            message = f"Commande échouée ({result.returncode}) : {shlex.join(args)}"
            self.warnings.append(message)
            if optional:
                return None
            raise RuntimeError(message)
        return result.stdout

    def save(self):
        """Enregistrer les messages uniques sans polluer le tableau de synthèse."""
        (self.directory / "warnings.log").write_text(
            ("\n\n".join(dict.fromkeys(self.warnings)) or "Aucun avertissement de commande.") + "\n", encoding="utf-8")


def brew_metadata(commands, brew, names):
    """Lire les versions et cycles de vie par lots ; isoler les formules en erreur."""
    result = {}
    names = sorted(set(names))
    for offset in range(0, len(names), 60):
        batch = names[offset:offset + 60]
        raw = commands.run([brew, "info", "--json=v2", "--formula", *batch], optional=True)
        try:
            items = json.loads(raw)["formulae"] if raw else []
            if not isinstance(items, list):
                raise ValueError("formulae n'est pas une liste")
        except (ValueError, KeyError, TypeError) as exc:
            commands.warnings.append(f"Métadonnées Brew illisibles : {exc}")
            items = []
        for item in items:
            if not isinstance(item, dict):
                continue
            full = item.get("full_name") or item.get("name")
            if full:
                result[full] = item
            # Ne jamais confondre une formule tierce avec homebrew/core.
            if item.get("tap") in (None, "homebrew/core"):
                for alias in [item.get("name"), *item.get("aliases", []), *item.get("oldnames", [])]:
                    if alias:
                        result[alias] = item
        missing = [name for name in batch if name not in result]
        if len(batch) > 1 and missing:
            for name in missing:
                result.update(brew_metadata(commands, brew, [name]))
    return result


def parse_ports(raw):
    """Extraire la version réellement active, sa révision et ses variantes."""
    ports = {}
    for line in raw.splitlines():
        match = re.match(r"^\s*(\S+)\s+@(\S+)\s+\(active\)", line)
        if match:
            name, version = match.groups()
            ports[name] = version
    return ports


def parse_port_info(raw):
    """Lire les champs nommés du PortIndex sans perdre les valeurs vides."""
    result = {}
    current = None
    for line in (raw or "").splitlines():
        key, separator, value = line.partition(": ")
        if line == "--":
            current = None
        elif separator and key == "name":
            current = value.strip()
            result[current] = {}
        elif separator and current:
            result[current][key] = value.strip()
    return result


def parse_dependents(raw):
    """Lire toutes les arêtes de `port -v dependents`, y compris les ports inactifs.

    Sans -v, MacPorts déduplique globalement les dépendants et masque des arêtes
    lors d'une requête sur plusieurs ports. Accepter aussi la forme sans version
    pour les anciennes sorties, sans jamais interpréter une absence comme zéro.
    """
    graph, known = {}, set()
    for line in (raw or "").splitlines():
        match = re.fullmatch(r"(\S+)(?: @\S+)? depends on (\S+)(?: \(by port:\))?", line.strip())
        empty = re.fullmatch(r"(\S+) has no dependents\.", line.strip())
        if match:
            dependent, dependency = match.groups()
            graph.setdefault(dependency, set()).add(dependent)
            known.add(dependency)
        elif empty:
            known.add(empty.group(1))
    return graph, known


def compare_versions(port_version, brew_version):
    """Comparer les versions amont numériques, sans inventer un ordre pour les suffixes.

    Les révisions de packaging MacPorts (_N), Brew (_N) et variantes MacPorts
    ne sont pas des versions amont. L'égalité ne garantit pas la compatibilité ABI.
    """
    left = re.split(r"_\d+(?:[+-]|$)", port_version, maxsplit=1)[0]
    right = re.sub(r"_\d+$", "", brew_version or "")
    if not left or not right:
        return "UNKNOWN"
    if left == right:
        return "SAME_UPSTREAM"
    if not re.fullmatch(r"\d+(?:\.\d+)*", left) or not re.fullmatch(r"\d+(?:\.\d+)*", right):
        return "MANUAL_COMPARE"
    a, b = [int(x) for x in left.split(".")], [int(x) for x in right.split(".")]
    size = max(len(a), len(b))
    a += [0] * (size - len(a))
    b += [0] * (size - len(b))
    return "SAME_UPSTREAM" if a == b else "BREW_NEWER" if b > a else "BREW_OLDER"


def lifecycle(info, port_info):
    """Isoler les dépréciations Brew et les remplacements/ports obsolete de l'index."""
    labels, reasons = [], []
    for flag in ("disabled", "deprecated"):
        if info and info.get(flag):
            labels.append("BREW_" + flag.upper())
            reason_key = "disable_reason" if flag == "disabled" else "deprecation_reason"
            date_key = "disable_date" if flag == "disabled" else "deprecation_date"
            reasons.append(f"{flag}: {info.get(reason_key) or '?'} ({info.get(date_key) or 'date inconnue'})")
    if port_info.get("replaced_by"):
        labels.append("PORT_REPLACED")
        reasons.append("MacPorts replaced_by=" + port_info["replaced_by"])
    if "obsolete" in re.split(r"[,\s]+", port_info.get("categories", "")):
        labels.append("PORT_OBSOLETE")
    return ";".join(labels), "; ".join(reasons)


def exceptions(work, ports, available):
    """Charger les exceptions explicites ; refuser les fautes et doublons silencieux."""
    path = work / "exceptions.tsv"
    result = {}
    # Cette conservation explicite demandée reste effective après clean.
    if "ImageMagick" in ports:
        existing = read_tsv(path) if path.exists() else []
        if any(set(row) != {"PORT", "ACTION", "TARGET", "REASON"} for row in existing):
            raise RuntimeError(f"En-tête invalide dans {path}")
        existing = [row for row in existing if row["PORT"] != "ImageMagick"]
        existing.append({"PORT": "ImageMagick", "ACTION": "keep", "TARGET": "-",
                         "REASON": "Conservation explicite dans MacPorts demandée par l’utilisateur"})
        write_tsv(path, ["PORT", "ACTION", "TARGET", "REASON"], existing)
    if not path.exists():
        return result
    with path.open(encoding="utf-8-sig", newline="") as handle:
        header = next(csv.reader(handle, delimiter="\t"), [])
    if header != ["PORT", "ACTION", "TARGET", "REASON"]:
        raise RuntimeError("exceptions.tsv : en-tête attendu PORT, ACTION, TARGET, REASON (TAB).")
    for row in read_tsv(path):
        if set(row) != {"PORT", "ACTION", "TARGET", "REASON"} or any(v is None for v in row.values()):
            raise RuntimeError("exceptions.tsv : en-tête attendu PORT, ACTION, TARGET, REASON (TAB).")
        name, action, target = row["PORT"], row["ACTION"], row["TARGET"]
        if name == "ImageMagick" and name not in ports and action == "keep":
            continue
        if name not in ports or name in result or not row["REASON"].strip():
            raise RuntimeError(f"Exception invalide, dupliquée ou port inactif : {name}")
        if action not in ("keep", "map") or (action == "map" and target not in available):
            raise RuntimeError(f"Exception invalide : {name} / {action} / {target}")
        result[name] = row
    return result


def shell_audit(commands, port, brew):
    """Auditer l'environnement hérité et les fichiers sans les sourcer ni les modifier.

    Les alias et le cache de commandes du shell parent ne sont pas observables
    ici. Les références statiques sont des points de revue, pas une preuve d'usage.
    """
    lines = ["AUDIT SHELL — lecture seule", "",
             f"Bash exécutant le script : {os.environ.get('MTB_BASH_VERSION', '?')}",
             f"Binaire Bash : {os.environ.get('MTB_BASH_PATH', '?')}",
             f"Python du moteur : {sys.executable}", f"Brew : {brew}", f"Port : {port}",
             "", "Commandes résolues dans le PATH hérité (hors alias/cache du parent) :"]
    active_ports = []
    for name in ("bash", "sed", "gsed", "awk", "grep", "python3", "pkg-config"):
        path = shutil.which(name)
        resolved = str(Path(path).resolve()) if path else "absent"
        lines.append(f"  {name:12} {path or 'absent'} -> {resolved}")
        if resolved.startswith("/opt/local/"):
            active_ports.append(name)
        if path and name in ("bash", "sed", "gsed"):
            if resolved == "/usr/bin/sed":
                lines.append("    sed BSD de macOS (sans option --version)")
                continue
            version = commands.run([path, "--version"], optional=True, timeout=10)
            if version:
                lines.append("    " + clean(version.splitlines()[0]))
    lines += ["", "Variables de recherche/compilation héritées :"]
    for name in ("PATH", "SHELL", "BASH_ENV", "PKG_CONFIG_PATH", "PYTHONPATH", "CPATH",
                 "LIBRARY_PATH", "DYLD_LIBRARY_PATH", "LDFLAGS", "CPPFLAGS", "CC", "CXX"):
        value = os.environ.get(name)
        if value:
            lines.append(f"  {name}={clean(value)}")
    directory = Path(os.environ.get("BASHRC_DIR", str(Path.home() / ".bashrc.d"))).expanduser()
    files = [Path.home() / name for name in (".bashrc", ".bash_profile", ".profile")]
    if directory.is_dir():
        files += sorted(p for p in directory.rglob("*") if p.is_file()
                        and ".git" not in p.parts and p.suffix in (".bashrc", ".sh"))
    references = []
    for file in files:
        if not file.is_file():
            continue
        try:
            for number, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if "/opt/local" in line:
                    # Les positions suffisent ; ne pas recopier une ligne contenant un secret.
                    references.append(f"{file}:{number} (référence MacPorts)")
        except (OSError, UnicodeError) as exc:
            commands.warnings.append(f"Audit shell incomplet pour {file}: {exc}")
    lines += ["", "Références statiques à revoir :", *["  " + x for x in references]]
    lines += ["", "Ne pas retirer /opt/local du PATH tant que des ports sont conservés.",
              "Revoir les complétions, Python, pkg-config et flags de compilation séparément.",
              "Après bascule vérifiée : ouvrir un nouveau shell ou utiliser hash -r.",
              "Cet audit ne prouve pas l'absence de références dans d'autres scripts/services."]
    (commands.directory / "shell-audit.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return references, active_ports


def fuzzy_suggestions(ports, catalog):
    """Classer au plus dix voisins après normalisation, sans fusionner les runtimes."""
    def key(value):
        """Neutraliser tirets, points et séparateurs de version pour le classement."""
        return re.sub(r"[^a-z0-9]", "", value.lower())

    normalized = [(name, key(name), key(re.sub(r"(?:@?\d+(?:\.\d+)*)$", "", name)))
                  for name in sorted(catalog)]
    cache, result = {}, []
    for port in ports:
        query_name, runtime = normalized_package(port)
        interpreter = re.fullmatch(r"python([23])(\d{1,2})", port)
        expected = mapped_formula(port)
        cache_key = (query_name, expected if interpreter else "")
        if cache_key not in cache:
            query = key(query_name)
            matcher = difflib.SequenceMatcher(autojunk=False)
            matcher.set_seq2(query)
            scores = []
            for name, value, base in normalized:
                if interpreter and name != expected:
                    continue
                if name == expected and expected != port:
                    scores.append((1.0, name, "PREDICTABLE_NAME"))
                    continue
                score = 0.0
                for candidate in {value, base}:
                    if not candidate:
                        continue
                    matcher.set_seq1(candidate)
                    contains = min(len(query), len(candidate)) >= 4 and (query in candidate or candidate in query)
                    if not contains and (matcher.real_quick_ratio() < .65 or matcher.quick_ratio() < .65):
                        continue
                    score = max(score, matcher.ratio(), .75 if contains else 0)
                if score >= .65:
                    scores.append((score, name, "NORMALIZED_NAME"))
            cache[cache_key] = sorted(scores, key=lambda x: (-x[0], x[1]))[:10]
        for score, name, reason in cache[cache_key]:
            result.append({"PORT": port, "SUGGESTION": name, "SIMILARITY_PERCENT": round(score * 100),
                           "STATUS": "REVIEW_REQUIRED_METADATA_UNCHECKED", "NORMALIZED_QUERY": query_name,
                           "PYTHON_RUNTIME": runtime or (expected if interpreter else ""), "MATCH_REASON": reason})
    return result



def build_rows(ports, requested, available, installed, metadata, port_info, graph, known, overrides):
    """Construire un plan conservateur : versions, exceptions et dépendances bloquantes."""
    rows = []
    for name, version in sorted(ports.items()):
        exception = overrides.get(name, {})
        if name == "ImageMagick":
            exception = {"ACTION": "keep", "REASON": "Conservation explicite dans MacPorts"}
        formula = exception.get("TARGET") if exception.get("ACTION") == "map" else mapped_formula(name)
        info = metadata.get(formula)
        pinfo = port_info.get(name, {})
        life, reason = lifecycle(info, pinfo)
        iv = [item.get("version", "") for item in (info or {}).get("installed", [])]
        stable = (info or {}).get("versions", {}).get("stable") or ""
        linked = (info or {}).get("linked_keg")
        # Plusieurs kegs sans lien actif ne permettent pas d'identifier la version utilisée.
        effective = linked or (iv[0] if len(iv) == 1 else "")
        status = "ALREADY_INSTALLED" if formula in installed or iv else "CANDIDATE" if formula in available else "NO_MATCH"
        check = compare_versions(version, effective if status == "ALREADY_INSTALLED" else stable)
        blockers = []
        if not info or "deprecated" not in info or "disabled" not in info:
            blockers.append("BREW_METADATA_UNKNOWN")
        if not pinfo:
            blockers.append("PORT_METADATA_UNKNOWN")
        if check not in ("SAME_UPSTREAM", "BREW_NEWER"):
            blockers.append(check)
        if name not in known:
            blockers.append("DEPENDENTS_UNKNOWN")
        if re.search(r"_\d+[+-]", version):
            blockers.append("PORT_VARIANTS_REVIEW")
        if status == "ALREADY_INSTALLED" and not linked:
            blockers.append("KEG_ONLY_OR_UNLINKED")
        if exception.get("ACTION") == "keep":
            status, action = "KEEP_EXCEPTION", "KEEP_PORT_EXPLICIT"
        elif life:
            status, action = "DEPRECATED", "KEEP_PORT_REVIEW_LIFECYCLE"
        elif status == "NO_MATCH":
            action = "KEEP_PORT_NO_EQUIVALENT_VALIDATED"
            if re.match(r"py\d+-", name):
                reason = "Module Python : étudier un venv/pip pour cette version de Python, puis tester les usages."
            elif re.match(r"p5[.-]", name):
                reason = "Module Perl : étudier CPAN dans un environnement séparé."
            elif name.endswith("_select"):
                reason = "Sélecteur MacPorts : revoir le choix du runtime et le PATH ; pas un logiciel autonome."
            else:
                reason = "Aucun nom/mapping validé dans le catalogue consulté ; examiner fuzzy.tsv ou ajouter une exception."
        elif status == "ALREADY_INSTALLED":
            action = "DEACTIVATE_PORT_AFTER_CHECKS"
            if graph.get(name):
                blockers.append("INSTALLED_DEPENDENTS")
        else:
            action = "REVIEW_THEN_INSTALL" if not blockers else "KEEP_PORT_RESOLVE_BLOCKERS"
        rows.append(dict(zip(FIELDS, [name, formula, status, version, ",".join(iv), stable, check,
                    "EXCEPTION" if exception else "MAP" if mapped_formula(name) != name else "NAME",
                    "yes" if name in requested else "no", action, ";".join(blockers),
                    ",".join(sorted(graph.get(name, set()))), "", life,
                    "; ".join(filter(None, [reason, exception.get("REASON", "")]))])))
    # Fermeture transitive : une bibliothèque reste nécessaire à un port conservé.
    # Les dépendants inactifs, absents du plan actif, restent aussi des bloqueurs.
    retained = {row["PORT"] for row in rows if row["STATUS"] in ("NO_MATCH", "DEPRECATED", "KEEP_EXCEPTION")
                or row["ACTION"] == "KEEP_PORT_RESOLVE_BLOCKERS"}
    retained.update({dep for deps in graph.values() for dep in deps if dep not in ports})
    while True:
        more = {name for name, deps in graph.items() if deps & retained} - retained
        if not more:
            break
        retained.update(more)
    for row in rows:
        kept = graph.get(row["PORT"], set()) & retained
        row["KEPT_DEPENDENTS"] = ",".join(sorted(kept))
        if kept and row["STATUS"] in ("ALREADY_INSTALLED", "CANDIDATE"):
            row["ACTION"] = "KEEP_PORT_REQUIRED_DEPENDENCY"
            row["BLOCKERS"] = ";".join(filter(None, [row["BLOCKERS"], "REQUIRED_BY_RETAINED_PORT"]))
    return rows


def eligible(row):
    """Autoriser l'installation parallèle ; les dépendants ne bloquent que le retrait.

    La version, les variantes et les métadonnées doivent en revanche être revues
    avant de proposer une installation. Une présence Brew ne remplace jamais les
    bibliothèques liées à /opt/local par les ports conservés.
    """
    removal_only = {"DEPENDENTS_UNKNOWN", "REQUIRED_BY_RETAINED_PORT"}
    blockers = set(filter(None, row["BLOCKERS"].split(";"))) - removal_only
    return row["STATUS"] == "CANDIDATE" and not blockers


def python_diagnostics(commands, brew, ports, installed, metadata, graph):
    """Comparer les dépendances et distributions dans chaque Python Brew exact.

    L'inventaire utilise importlib.metadata avec -I : ni pip externe ni autre
    Python du PATH. Une absence de métadonnées n'est jamais présentée comme une
    absence certaine de module ; les noms MacPorts peuvent différer de PyPI.
    """
    module_rows, runtime_rows, inventories = [], [], {}
    runtimes = {name for name in ports if re.fullmatch(r"python[23]\d{1,2}", name)}
    for name in ports:
        match = re.fullmatch(r"py([23]\d{1,2})-.+", name)
        if match:
            runtimes.add("python" + match[1])
    probe = ("import sys,json,importlib.metadata as m; "
             "print(json.dumps({'version':list(sys.version_info[:2]), "
             "'packages':{d.metadata['Name']:d.version for d in m.distributions() if d.metadata['Name']}}))")
    for runtime in sorted(runtimes):
        formula = mapped_formula(runtime)
        expected = [int(x) for x in formula.split("@", 1)[1].split(".")]
        info = metadata.get(formula, {})
        distributions, state = {}, "RUNTIME_NOT_INSTALLED"
        if info.get("installed"):
            state = "INVENTORY_UNKNOWN"
            prefix = commands.run([brew, "--prefix", formula], optional=True)
            if prefix and Path(prefix.strip()).is_absolute():
                binary = Path(prefix.strip()) / "bin" / ("python" + ".".join(map(str, expected)))
                if binary.is_file() and os.access(binary, os.X_OK):
                    raw = commands.run([str(binary), "-I", "-c", probe], optional=True)
                    try:
                        payload = json.loads(raw or "null")
                        if payload["version"] != expected or not isinstance(payload["packages"], dict):
                            raise ValueError("version Python ou inventaire inattendu")
                        distributions = {re.sub(r"[-_.]+", "-", n).lower(): v for n, v in payload["packages"].items()}
                        state = "CHECKED"
                        inventories[runtime] = dict(payload, executable=str(binary), formula=formula)
                    except (ValueError, KeyError, TypeError) as exc:
                        commands.warnings.append(f"Inventaire {formula} non vérifié : {exc}")
        module_prefix = "py" + runtime.removeprefix("python") + "-"
        missing = 0
        for name, version in sorted(ports.items()):
            if not name.startswith(module_prefix):
                continue
            module = name[len(module_prefix):]
            distribution = re.sub(r"[-_.]+", "-", module).lower()
            found = distributions.get(distribution, "")
            status = "PRESENT" if found else "MISSING_OR_RENAMED" if state == "CHECKED" else state
            missing += status == "MISSING_OR_RENAMED"
            module_rows.append({"PYTHON_PORT": runtime, "BREW_RUNTIME": formula, "PORT_PACKAGE": name,
                                "MODULE": module, "PORT_VERSION": version, "BREW_VERSION": found,
                                "STATUS": status, "VERSION_CHECK": compare_versions(version, found),
                                "REQUIRED_BY": ",".join(sorted(graph.get(name, set())))})
        brew_deps = info.get("dependencies", [])
        missing_deps = [n for n in brew_deps if n not in installed]
        runtime_rows.append({"PYTHON_PORT": runtime, "BREW_RUNTIME": formula,
                             "PORT_VERSION": ports.get(runtime, ""),
                             "BREW_INSTALLED": ",".join(i.get("version", "") for i in info.get("installed", [])),
                             "PORT_DEPENDENCIES": ",".join(sorted(n for n, dependents in graph.items() if runtime in dependents)),
                             "BREW_DEPENDENCIES": ",".join(brew_deps),
                             "BREW_MISSING_DEPENDENCIES": ",".join(missing_deps),
                             "MODULES_NOT_FOUND": missing, "INVENTORY_STATUS": state})
        notice(f"{runtime} -> {formula} : {state}, {missing} module(s) non retrouvé(s) par nom, "
               f"{len(missing_deps)} dépendance(s) Brew manquante(s).",
               "WARN" if missing or missing_deps or state != "CHECKED" else "OK")
    write_tsv(commands.directory / "python-runtimes.tsv",
              ["PYTHON_PORT", "BREW_RUNTIME", "PORT_VERSION", "BREW_INSTALLED", "PORT_DEPENDENCIES",
               "BREW_DEPENDENCIES", "BREW_MISSING_DEPENDENCIES", "MODULES_NOT_FOUND", "INVENTORY_STATUS"], runtime_rows)
    write_tsv(commands.directory / "python-dependencies.tsv",
              ["PYTHON_PORT", "BREW_RUNTIME", "PORT_PACKAGE", "MODULE", "PORT_VERSION", "BREW_VERSION",
               "STATUS", "VERSION_CHECK", "REQUIRED_BY"], module_rows)
    (commands.directory / "python-inventory.json").write_text(json.dumps(inventories, ensure_ascii=False, indent=2) + "\n")


def removal_eligible(row):
    """Proposer uniquement des retraits sans blocage connu, encore soumis à revue humaine."""
    return (row["STATUS"] == "ALREADY_INSTALLED"
            and row["ACTION"] in ("UNINSTALL_PORT_AFTER_CHECKS", "DEACTIVATE_PORT_AFTER_CHECKS")
            and not row["BLOCKERS"] and not row["DEPENDENTS"]
            and not row["KEPT_DEPENDENTS"] and not row["LIFECYCLE"])


def render_report(rows, suggestions, references, active_tools, warnings, work, limit=None):
    """Présenter les décisions par priorité ; limiter l'aperçu, jamais le rapport complet."""
    groups = [("NO_MATCH", "À CONSERVER — aucun équivalent validé"),
              ("KEEP_EXCEPTION", "EXCEPTIONS — conservation explicite"),
              ("DEPRECATED", "DÉPRÉCIÉS / DÉSACTIVÉS / REMPLACÉS — traitement séparé"),
              ("CANDIDATE", "CANDIDATS — installer avec Brew"),
              ("ALREADY_INSTALLED", "DÉJÀ CHEZ BREW — préparer la désactivation du port")]
    lines = [f"MIGRATION MACPORTS → HOMEBREW  |  {VERSION} · 08/12/2026",
             f"{len(rows)} ports actifs · plan uniquement, aucun retrait automatique",
             "Versions : Port installé / Brew installé / Brew disponible.", ""]
    for status, title in groups:
        items = sorted((r for r in rows if r["STATUS"] == status), key=lambda r: (r["REQUESTED"] != "yes", r["PORT"]))
        lines.append(f"{title} : {len(items)}")
        instructions = {
            "CANDIDATE": "Installer : ./macports-to-brew.sh install --approved",
            "ALREADY_INSTALLED": "Simuler la désactivation : ./macports-to-brew.sh remove-check --approved --deactivate",
            "KEEP_EXCEPTION": "Conserver explicitement dans MacPorts ; voir exceptions.tsv.",
            "NO_MATCH": "Conserver dans MacPorts ; examiner les dix voisins au maximum dans fuzzy.tsv.",
            "DEPRECATED": "Traiter séparément ; consulter deprecated.tsv.",
        }
        lines.append("  " + instructions[status])
        shown = items if limit is None else items[:limit]
        for row in shown:
            lines.append(f"  {row['PORT']} → {row['FORMULA'] if status != 'NO_MATCH' else '?'}"
                         f"  [{row['PORT_VERSION']} / {row['BREW_INSTALLED'] or '—'} / {row['BREW_STABLE'] or '—'}]")
            lines.append(f"    {LABELS.get(row['ACTION'], row['ACTION'])}.")
            if status not in ("NO_MATCH", "KEEP_EXCEPTION"):
                lines.append(f"    Versions : {LABELS.get(row['VERSION_CHECK'], row['VERSION_CHECK'])}.")
                if row["BLOCKERS"]:
                    lines.append("    À vérifier : " + "; ".join(LABELS.get(b, b) for b in row["BLOCKERS"].split(";")) + ".")
            if limit is None and (row["REASON"] or row["DEPENDENTS"]):
                lines.append(f"    {row['REASON']} Dépendants : {row['DEPENDENTS'] or 'aucun'}")
        if len(shown) < len(items):
            lines.append(f"  … {len(items) - len(shown)} autres dans report.txt / plan.tsv")
        lines.append("")
    lines += [f"Shell : {len(references)} références MacPorts dans les fichiers ; outils actifs MacPorts : {', '.join(active_tools) or 'aucun détecté' }.",
              f"Fuzzy : {len(suggestions)} suggestions à vérifier (noms seulement, jamais installées automatiquement).",
              f"Diagnostics : {len(set(warnings))} messages dans warnings.log.",
              "NO_MATCH ne prouve pas l'absence de solution : catalogue/taps limités, noms différents, pip/casks possibles.",
              "Un retrait exige : versions/variantes validées, aucun dépendant restant, liens/PATH/services et usages vérifiés.",
              "Les versions amont comparées ne garantissent pas la compatibilité des bibliothèques.",
              "Brew peut être installé en parallèle ; une dépendance MacPorts conservée reste nécessaire.",
              f"Retraits à examiner : {sum(removal_eligible(r) for r in rows)} dans remove-candidates.txt (aucune approbation automatique).",
              "", f"Rapport complet : {work / 'report.txt'}", f"Détails : {work / 'plan.tsv'}",
              "Retraits : remove-plan.tsv · Conservation : keep-ports.tsv · Versions : versions.tsv",
              "Exceptions : exceptions.tsv · Dépréciations : deprecated.tsv · Shell : shell-audit.txt",
              "Python : python-runtimes.tsv · Dépendances par version : python-dependencies.tsv"]
    return output_paths("\n".join(clean(line) for line in lines) + "\n", work)


def plan(commands, brew, port, work, preview):
    """Collecter les données, générer les décisions et publier seulement un plan complet."""
    stage = commands.directory
    notice("[1/5] Inventaires MacPorts et catalogue Homebrew…")
    raw = commands.run([port, "installed"])
    (stage / "ports-full.txt").write_text(raw, encoding="utf-8")
    ports = parse_ports(raw)
    active = {line.split()[0] for line in commands.run([port, "-q", "echo", "active"]).splitlines() if line.strip()}
    if set(ports) != active:
        raise RuntimeError("Inventaire actif incohérent : format inattendu ou paquets modifiés pendant la lecture.")
    requested = {line.split()[0] for line in commands.run([port, "-q", "echo", "requested", "and", "active"]).splitlines() if line.strip()}
    available = set(commands.run([brew, "formulae"]).splitlines())
    installed = set(commands.run([brew, "list", "--formula"]).splitlines())
    available = {name for name in available if NAME.fullmatch(name)}
    if not available:
        raise RuntimeError("Catalogue Homebrew vide.")
    overrides = exceptions(work, ports, available | installed)
    targets = {overrides.get(name, {}).get("TARGET") if overrides.get(name, {}).get("ACTION") == "map" else mapped_formula(name) for name in ports}
    targets.update(mapped_formula("python" + match[1]) for name in ports
                   if (match := re.fullmatch(r"py([23]\d{1,2})-.+", name)))
    notice("[2/5] Versions Brew, dépréciations et index MacPorts…")
    metadata = brew_metadata(commands, brew, targets & (available | installed))
    info_raw = commands.run([port, "info", "--index", "--name", "--version", "--replaced_by", "--categories", "active"], optional=True) if ports else ""
    port_info = parse_port_info(info_raw)
    (stage / "port-info.txt").write_text(info_raw or "", encoding="utf-8")
    (stage / "brew-metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    notice("[3/5] Dépendants enregistrés et contraintes du shell…")
    deps_raw = commands.run([port, "-v", "dependents", "active"], optional=True) if ports else ""
    graph, known = parse_dependents(deps_raw)
    (stage / "port-dependents.txt").write_text(deps_raw or "", encoding="utf-8")
    references, active_tools = shell_audit(commands, port, brew)
    rows = build_rows(ports, requested, available, installed, metadata, port_info, graph, known, overrides)
    python_diagnostics(commands, brew, ports, installed, metadata, graph)
    notice("[4/5] Suggestions fuzzy pour les ports sans équivalent…")
    suggestions = fuzzy_suggestions([r["PORT"] for r in rows if r["STATUS"] == "NO_MATCH"], available)
    notice("[5/5] Rapports et sauvegarde de l'inventaire des formules Brew…")
    # Un bundle dump complet interroge aussi mas, VSCode, etc. et peut bloquer.
    # Ce snapshot se limite explicitement au périmètre de migration : les formules.
    (stage / "Brewfile.before").write_text(
        "# Inventaire des formules uniquement (sans casks/taps/services ni verrouillage des versions).\n"
        + "".join("brew " + json.dumps(name) + "\n" for name in sorted(installed)), encoding="utf-8")
    write_tsv(stage / "plan.tsv", FIELDS, rows)
    selections = {
        "duplicates.tsv": [r for r in rows if r["STATUS"] == "ALREADY_INSTALLED"],
        "unmatched.tsv": [r for r in rows if r["STATUS"] == "NO_MATCH"],
        "deprecated.tsv": [r for r in rows if r["LIFECYCLE"]],
        "keep-ports.tsv": [r for r in rows if r["ACTION"].startswith("KEEP_PORT")],
        "versions.tsv": [r for r in rows if r["STATUS"] in ("CANDIDATE", "ALREADY_INSTALLED", "DEPRECATED")],
    }
    for filename, selection in selections.items():
        write_tsv(stage / filename, FIELDS, selection)
    removal = []
    for row in rows:
        if row["STATUS"] == "ALREADY_INSTALLED":
            removal.append(dict(row, INTENT="DEACTIVATE_PORT_AFTER_CHECKS",
                                COMMAND_REVIEW_ONLY=shlex.join(["sudo", port, "deactivate", row["PORT"], "@" + row["PORT_VERSION"]]),
                                CHECKS="versions;variants;dependents;PATH;linkage;services;usage",
                                SCRIPT_COMMAND=f"./macports-to-brew.sh remove --approved --deactivate {row['PORT']}"))
    write_tsv(stage / "remove-plan.tsv", FIELDS + ["INTENT", "COMMAND_REVIEW_ONLY", "CHECKS", "SCRIPT_COMMAND"], removal)
    (stage / "remove-candidates.txt").write_text(
        "".join(r["PORT"] + "\n" for r in rows if removal_eligible(r)), encoding="utf-8")
    write_tsv(stage / "fuzzy.tsv", ["PORT", "SUGGESTION", "SIMILARITY_PERCENT", "STATUS", "NORMALIZED_QUERY", "PYTHON_RUNTIME", "MATCH_REASON"], suggestions)
    candidates = sorted({r["FORMULA"] for r in rows if eligible(r)
                         and all(eligible(other) for other in rows
                                 if other["FORMULA"] == r["FORMULA"] and other["STATUS"] == "CANDIDATE")})
    for filename, values in (("candidates.txt", candidates), ("ports-active.txt", sorted(ports)),
                             ("ports-requested.txt", sorted(requested)), ("brew-available.txt", sorted(available)),
                             ("brew-installed.txt", sorted(installed))):
        (stage / filename).write_text("".join(v + "\n" for v in values), encoding="utf-8")
    commands.save()
    (stage / "report.txt").write_text(render_report(rows, suggestions, references, active_tools, commands.warnings, work), encoding="utf-8")
    marker = {"schema": SCHEMA, "version": VERSION, "generated": datetime.now().astimezone().isoformat(),
              "exceptions_sha256": file_digest(work / "exceptions.tsv"),
              "sha256": {name: hashlib.sha256((stage / name).read_bytes()).hexdigest()
                         for name in ("plan.tsv", "candidates.txt")}}
    # Publier un ensemble neuf après collecte réussie. Les anciennes sélections
    # ne doivent jamais survivre à la génération d'un nouveau plan.
    purge_workdir(work, reason="plan-refresh", exclude={stage.name, "exceptions.tsv"},
                  replacing={source.name for source in stage.iterdir()})
    for source in stage.iterdir():
        os.replace(source, work / source.name)
    (stage / "plan.ready").write_text(json.dumps(marker) + "\n", encoding="utf-8")
    os.replace(stage / "plan.ready", work / "plan.ready")
    print()
    display_report(render_report(rows, suggestions, references, active_tools, commands.warnings, work, preview))
    notice(f"{len(candidates)} candidats : lancer ./macports-to-brew.sh install --approved pour les installer. Aucun paquet modifié.", "OK")
    notice("Anciennes sélections invalidées. Pour le mode manuel : remove-prepare. Pour le mode automatique : remove-check --approved.")


def install(commands, brew, work):
    """Revalider tout le lot approuvé avant d'installer ; ne jamais désinstaller de port."""
    try:
        marker = json.loads((work / "plan.ready").read_text())
        if marker["schema"] != SCHEMA:
            raise ValueError("ancien format")
        for name in ("plan.tsv", "candidates.txt"):
            if hashlib.sha256((work / name).read_bytes()).hexdigest() != marker["sha256"][name]:
                raise ValueError("plan modifié")
        rows = read_tsv(work / "plan.tsv")
        candidates = set((work / "candidates.txt").read_text().splitlines())
        approved = {line.strip() for line in (work / "approved.txt").read_text().splitlines()
                    if line.strip() and not line.lstrip().startswith("#")}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("Plan/approved.txt absent, ancien ou modifié ; relancer dry-run puis revoir approved.txt.") from exc
    if not approved:
        raise RuntimeError("Aucune formule approuvée.")
    for name in approved:
        matching = [r for r in rows if r["FORMULA"] == name and r["STATUS"] == "CANDIDATE"]
        if not NAME.fullmatch(name) or name not in candidates or not matching or any(not eligible(r) for r in matching):
            raise RuntimeError(f"Formule non éligible dans le plan : {name}")
    current = brew_metadata(commands, brew, approved)
    # Prévalidation de tout le lot : une dépréciation ou un changement de version
    # après le plan impose un nouveau diagnostic, avant la première installation.
    for name in sorted(approved):
        info = current.get(name)
        if not info or info.get("deprecated") is not False or info.get("disabled") is not False:
            raise RuntimeError(f"Formule dépréciée/désactivée ou métadonnées inconnues : {name}")
        stable = info.get("versions", {}).get("stable")
        if any(r["BREW_STABLE"] != stable for r in rows if r["FORMULA"] == name and r["STATUS"] == "CANDIDATE"):
            raise RuntimeError(f"Version Brew modifiée pour {name} ; régénérer le plan.")
    return install_direct(commands, brew, work, approved, skip_link=True)


def file_digest(path):
    """Identifier un fichier de revue ; son absence constitue aussi un état explicite."""
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


class InstallBatchError(RuntimeError):
    """Signaler un lot terminé avec échecs (code 2), distinct d'une erreur fatale."""


def install_environment():
    """Désactiver les prompts Brew sans changer les préférences du shell parent.

    HOMEBREW_NO_ASK correspond à --no-ask/-y dans les versions récentes.
    Les anciennes versions ignorent cette variable et n'avaient pas ce prompt.
    NO_ENV_HINTS ne masque que les conseils, pas les questions.
    """
    env = dict(os.environ, HOMEBREW_NO_ASK="1", HOMEBREW_NO_ENV_HINTS="1",
               HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_INSTALL_CLEANUP="1",
               HOMEBREW_NO_INSTALL_UPGRADE="1", LC_ALL="C")
    env.pop("HOMEBREW_ASK", None)
    return env


def install_preflight(info, installed):
    """Détecter les contraintes OS et conflits déclarés, sans forcer ni délier."""
    for requirement in info.get("requirements", []):
        if requirement.get("contexts") and not {"build", "run"}.intersection(requirement["contexts"]):
            continue
        if requirement.get("specs") and "stable" not in requirement["specs"]:
            continue
        name = requirement.get("name")
        if (name == "linux" and sys.platform != "linux") or (name == "macos" and sys.platform != "darwin"):
            return "OS_INCOMPATIBLE", f"{name} requis par cette formule ; système courant : {sys.platform}. Conserver le port MacPorts."
    conflicts = info.get("conflicts_with", [])
    reasons = info.get("conflicts_with_reasons", [])
    found = [n + (": " + reasons[i] if i < len(reasons) and reasons[i] else "")
             for i, n in enumerate(conflicts) if n in installed]
    if found:
        return "FORMULA_CONFLICT", "Conflit avec formule(s) installée(s) : " + "; ".join(found) + ". Aucun unlink/force automatique."
    return "", ""


def installation_failure(code, output):
    """Résumer la cause réelle tout en conservant la sortie complète dans le log."""
    plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    lines = [line.strip() for line in plain.splitlines() if line.strip()]
    if code == 124:
        return "TIMEOUT", "Délai INSTALL_TIMEOUT dépassé ; processus d'installation arrêté."
    if "Linux is required" in plain or "macOS is required" in plain:
        kind = "OS_INCOMPATIBLE"
    elif "conflicting formulae" in plain or "brew unlink" in plain:
        kind = "FORMULA_CONFLICT"
    elif "[y/n]" in plain or "confirmation" in plain.lower():
        kind = "INTERACTIVE_PROMPT"
    else:
        kind = "BREW_FAILED"
    useful = [line for line in lines if re.search(r"error|requires|required|conflict|because|unlink|denied|failed|not found|\[y/n\]", line, re.I)]
    return kind, clean(" | ".join((useful or lines[-5:])[:8])) or f"Brew a échoué (code {code}), sans diagnostic."


def run_install(args, log_path, timeout):
    """Afficher et enregistrer Brew, fermer stdin et borner les blocages inattendus."""
    env = install_environment()
    with log_path.open("w", encoding="utf-8") as log:
        log.write("$ " + shlex.join(args) + "\n")
        log.flush()
        try:
            process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                       env=env, start_new_session=True)
        except OSError as exc:
            log.write(str(exc) + "\n")
            return 126
        expired = threading.Event()
        def stop_after_timeout():
            """Arrêter le groupe enfant pour débloquer aussi une dépendance silencieuse."""
            if process.poll() is None:
                expired.set()
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        timer = threading.Timer(timeout, stop_after_timeout)
        timer.daemon = True
        timer.start()
        try:
            for line in process.stdout:
                print(line, end="", flush=True)
                log.write(re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line))
                log.flush()
            code = process.wait()
        except BaseException:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise
        finally:
            timer.cancel()
            timer.join()
            process.stdout.close()
        return 124 if expired.is_set() else code


def install_direct(commands, brew, work, requested=(), from_candidates=False, skip_link=False):
    """Installer une sélection explicite ou les candidats sans fichier d'approbation.

    Brew gère l'installation et les liens comme pour brew install. Une erreur sur
    une formule n'empêche pas de traiter les suivantes ; le bilan conserve chaque
    résultat. Les formules déjà installées ne sont pas réinstallées.
    """
    if from_candidates:
        rows = removal_plan(work)
        candidates = set((work / "candidates.txt").read_text().splitlines())
        selected = set(requested) if requested else candidates
        if not selected <= candidates:
            raise RuntimeError("Hors candidats du plan : " + ", ".join(sorted(selected - candidates)))
        for name in selected:
            matching = [r for r in rows.values() if r["FORMULA"] == name and r["STATUS"] == "CANDIDATE"]
            if not matching or any(not eligible(r) for r in matching):
                raise RuntimeError(f"Candidat incohérent dans le plan : {name}")
    else:
        selected = set(requested)
    if not selected:
        write_tsv(work / "last-install-report.tsv", ["FORMULA", "STATUS", "DETAIL", "RETURN_CODE", "REASON_CODE", "LOG"], [])
        notice("Aucun candidat à installer.", "INFO")
        return
    section(f"INSTALLATION BREW — {len(selected)} formule(s)")
    current = brew_metadata(commands, brew, selected)
    installed = set(commands.run([brew, "list", "--formula"]).splitlines())
    timeout = int(os.environ.get("INSTALL_TIMEOUT", "1800"))
    if timeout <= 0:
        raise RuntimeError("INSTALL_TIMEOUT doit être un nombre positif de secondes.")
    session = work / "installation-logs" / (datetime.now().astimezone().strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8])
    session.mkdir(parents=True)
    results = []
    for number, name in enumerate(sorted(selected), 1):
        info = current.get(name, {})
        versions = [item.get("version", "?") for item in info.get("installed", [])]
        args = [brew, "install", "--formula", *(["--skip-link"] if skip_link else []), name]
        log_path = session / f"{number:03d}-{name.replace('/', '_')}.log"
        reason_code, preflight = install_preflight(info, installed)
        executed = False
        if versions:
            state, message, code = "ALREADY_INSTALLED", "Déjà installé : " + ", ".join(versions), 0
        elif preflight:
            state, message, code = "FAILED", preflight, 1
        elif from_candidates and (info.get("deprecated") is not False or info.get("disabled") is not False):
            state, message, code = "FAILED", "Métadonnées inconnues ou formule désormais dépréciée/désactivée", 1
        else:
            notice(f"Installation : {name}")
            executed = True
            code = run_install(args, log_path, timeout)
            state = "INSTALLED" if code == 0 else "FAILED"
            if code:
                reason_code, message = installation_failure(code, log_path.read_text())
            else:
                reason_code, message = "", "Installation Brew terminée"
                installed.update((commands.run([brew, "list", "--formula"], optional=True) or "").splitlines())
        if not executed:
            log_path.write_text(message + "\n", encoding="utf-8")
        if code:
            commands.warnings.append(f"{name} [{reason_code or 'METADATA_UNAVAILABLE'}] : {message}\nSortie : {log_path}\n" + log_path.read_text())
            # Conserver la cause immédiatement, même avant la fin d'un long lot.
            (work / "last-error.log").write_text(output_paths("\n\n".join(commands.warnings), work) + "\n", encoding="utf-8")
        row = {"FORMULA": name, "STATUS": state, "DETAIL": message, "RETURN_CODE": code,
               "REASON_CODE": (reason_code or "METADATA_UNAVAILABLE") if code else "", "LOG": str(log_path)}
        results.append(row)
        with (work / "installations.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(row, time=datetime.now().astimezone().isoformat(),
                                         command=args if executed else None), ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        notice(f"{name} : {message}", "PB" if code else "OK")
        write_tsv(work / "last-install-report.tsv", ["FORMULA", "STATUS", "DETAIL", "RETURN_CODE", "REASON_CODE", "LOG"], results)
    section("BILAN INSTALLATION")
    failed = [r["FORMULA"] for r in results if r["STATUS"] == "FAILED"]
    notice(f"{sum(r['STATUS'] == 'INSTALLED' for r in results)} installé(s), "
           f"{sum(r['STATUS'] == 'ALREADY_INSTALLED' for r in results)} déjà présent(s), "
           f"{len(failed)} échec(s).", "WARN" if failed else "OK")
    notice(f"Rapport : {work / 'last-install-report.tsv'}")
    notice("Pour actualiser le plan puis simuler, même après un échec partiel : install --approved --then-check.")
    if failed:
        raise InstallBatchError("Installations en échec : " + ", ".join(failed) +
                                ". Lot terminé ; code 2 (&& arrête la chaîne). --then-check poursuit vers le plan et la simulation.")


def is_trace(name):
    """Reconnaître les preuves avant/après, journaux et erreurs à conserver."""
    lower = name.lower()
    return (any(word in lower for word in ("before", "after", "avant", "apres", "après", "log", "error", "erreur"))
            or lower.endswith(".jsonl") or lower in {"last-removal-review.txt", "last-install-report.tsv"})


def purge_workdir(work, reason="clean", exclude=(), replacing=()):
    """Archiver avant purge, puis retirer les données opérationnelles périmées.

    Les journaux et preuves restent en place. Les versions de ces preuves qui
    seront remplacées par un nouveau plan sont également archivées. Aucune
    suppression n'a lieu avant la fin des copies ; les liens ne sont pas suivis.
    Le verrou de l'appelant protège l'opération entière.
    """
    resolved = work.resolve()
    if resolved in {Path.home().resolve(), Path("/"), Path.cwd().resolve()}:
        raise RuntimeError(f"Purge refusée : {work} n'est pas un dossier de travail dédié.")
    markers = ("plan.ready", "plan.tsv", "removals.jsonl", "maintenance.jsonl")
    if (reason == "clean" and resolved != (Path.home() / ".macports-to-brew").resolve()
            and not any((work / name).is_file() for name in markers)):
        raise RuntimeError(f"Purge refusée : aucun marqueur de portage-brew dans {work}.")
    excluded = set(exclude) | {".lock"}
    entries = [p for p in work.iterdir() if p.name not in excluded]
    targets = [p for p in entries if not is_trace(p.name)]
    overwritten = [p for p in entries if is_trace(p.name) and p.name in replacing]
    run = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
    archive = work / "maintenance-logs" / run
    before = archive / "before"
    before.mkdir(parents=True)
    manifest = {"time": datetime.now().astimezone().isoformat(), "reason": reason,
                "purged": [p.name for p in targets], "replaced_traces": [p.name for p in overwritten],
                "preserved": [p.name for p in entries if is_trace(p.name)]}
    for path in targets + overwritten:
        if path.is_dir() and not path.is_symlink():
            shutil.copytree(path, before / path.name, symlinks=True)
        else:
            shutil.copy2(path, before / path.name, follow_symlinks=False)
    (archive / "before.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # Invalider le plan avant de supprimer l'un de ses composants.
    targets.sort(key=lambda p: (p.name != "plan.ready", p.name))
    for path in targets:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    (archive / "after.json").write_text(json.dumps({"remaining": sorted(p.name for p in work.iterdir())}, indent=2) + "\n")
    with (work / "maintenance.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(manifest, archive=str(archive)), ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    notice(f"{len(targets)} éléments de travail purgés ; traces conservées. Archive : {archive}", "INFO")
    return archive


class RemovalJournal:
    """Conserver chaque session et ajouter des événements durables, sans écrasement."""

    def __init__(self, work, mode):
        """Créer un dossier unique pour les captures et un journal commun JSON Lines."""
        self.run_id = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
        self.directory = work / "removal-logs" / self.run_id
        self.directory.mkdir(parents=True)
        self.path = work / "removals.jsonl"
        self.mode = mode

    def event(self, status, **fields):
        """Synchroniser l'événement sur disque avant de poursuivre une opération."""
        record = dict(time=datetime.now().astimezone().isoformat(), run=self.run_id,
                      mode=self.mode, status=status, **fields)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def snapshot(self, name, text):
        """Conserver la sortie exacte d'une lecture avant/après, sans réutiliser son nom."""
        with (self.directory / name).open("x", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())


def removal_plan(work):
    """Valider le plan et ses empreintes indépendamment d'une sélection utilisateur."""
    try:
        marker = json.loads((work / "plan.ready").read_text())
        if marker["schema"] != SCHEMA:
            raise ValueError("ancien format")
        if marker.get("exceptions_sha256") != file_digest(work / "exceptions.tsv"):
            raise ValueError("exceptions modifiées")
        for name in ("plan.tsv", "candidates.txt"):
            if file_digest(work / name) != marker["sha256"][name]:
                raise ValueError("plan modifié")
        return {r["PORT"]: r for r in read_tsv(work / "plan.tsv")}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"Plan absent, incomplet ou modifié dans {work} : {exc}. "
                           "Lancer ./macports-to-brew.sh dry-run, puis remove-prepare. Aucun nettoyage nécessaire.") from exc


def prepare_removals(work):
    """Afficher les candidats et créer un modèle commenté, sans approuver ni retirer."""
    rows = removal_plan(work)
    duplicates = sorted((r for r in rows.values() if r["STATUS"] == "ALREADY_INSTALLED"), key=lambda r: r["PORT"])
    candidates = [r for r in duplicates if removal_eligible(r)]
    blocked = [r for r in duplicates if not removal_eligible(r)]
    selection = work / "approved-removals.txt"
    lines = ["RETRAITS MACPORTS — REVUE MANUELLE", f"Dossier : {work}", "",
             f"{len(candidates)} candidats sans blocage enregistré ; {len(blocked)} ports à conserver pour le moment.",
             "Une candidature ne prouve pas que vos scripts et services utilisent Brew.", "",
             "CANDIDATS À TESTER (Port installé / Brew installé)"]
    for row in candidates:
        lines.append(f"  {row['PORT']} -> {row['FORMULA']}  [{row['PORT_VERSION']} / {row['BREW_INSTALLED']}]")
    if not candidates:
        lines.append("  Aucun candidat. Conserver les ports ; examiner les blocages ci-dessous.")
    preview = list(lines)
    lines += ["", "PORTS BLOQUÉS"]
    for row in blocked:
        reasons = "; ".join(LABELS.get(b, b) for b in row["BLOCKERS"].split(";") if b)
        lines.append(f"  {row['PORT']} : {reasons or LABELS.get(row['ACTION'], row['ACTION'])}")
        if row["DEPENDENTS"]:
            lines.append("    Requis par : " + row["DEPENDENTS"])
    (work / "removal-review.txt").write_text(output_paths("\n".join(lines) + "\n", work), encoding="utf-8")
    template = ("# Sélection manuelle des ports à retirer. Aucun port approuvé par défaut.\n"
                "# Tester le remplacement Brew et revoir PATH, scripts et services.\n"
                "# Retirer '# ' devant les seuls noms validés, un nom par ligne.\n"
                "# Puis lancer ./macports-to-brew.sh remove-check.\n"
                "# Voir removal-review.txt pour les versions et blocages.\n\n"
                + "".join("# " + r["PORT"] + "\n" for r in candidates))
    if not selection.exists():
        with selection.open("x", encoding="utf-8") as handle:
            handle.write(template)
        state = "Modèle créé : tous les noms sont commentés."
    elif not selection.read_text().strip():
        selection.write_text(template, encoding="utf-8")
        state = "Fichier vide remplacé par un modèle commenté."
    else:
        state = "Sélection existante conservée sans modification."
    display_report("\n".join(preview))
    notice(f"Détail des blocages : {work / 'removal-review.txt'}\n{state}")
    notice(f"Éditer : nano {shlex.quote(str(selection))}")
    notice("Après revue : ./macports-to-brew.sh remove-check\nAucun port retiré. Aucun nettoyage nécessaire.")


def report_absent_ports(commands, brew, names, rows, journal, review):
    """Signaler une absence réelle comme une opération inutile, sans prétendre retirer."""
    formulas = {name: rows.get(name, {}).get("FORMULA", mapped_formula(name)) for name in names}
    metadata = brew_metadata(commands, brew, formulas.values()) if names else {}
    for name in sorted(names):
        formula = formulas[name]
        versions = [item.get("version", "?") for item in metadata.get(formula, {}).get("installed", [])]
        state = "Brew installé (" + ", ".join(versions) + ")" if versions else "présence Brew non confirmée"
        message = f"{name} : déjà absent de MacPorts ; {state} ; rien à retirer."
        notice(message, "OK" if versions else "WARN")
        review.append(message)
        journal.event("ALREADY_ABSENT", port=name, formula=formula, brew_installed=versions)


def removal_selection(work, commands, brew, installed_names, journal, review, inactive=()):
    """Distinguer un plan invalide d'une sélection absente, vide ou non autorisée."""
    rows = removal_plan(work)
    path = work / "approved-removals.txt"
    if not path.exists():
        raise RuntimeError(f"Sélection absente : {path}. Lancer ./macports-to-brew.sh remove-prepare, "
                           "puis décommenter les seuls ports testés. Aucun port retiré.")
    try:
        approved = sorted({line.strip() for line in (work / "approved-removals.txt").read_text().splitlines()
                           if line.strip() and not line.lstrip().startswith("#")})
        if not approved:
            raise RuntimeError(f"Aucun port sélectionné dans {path} (fichier vide ou uniquement commenté). "
                               "Lancer remove-prepare si nécessaire, puis décommenter les seuls noms validés. "
                               "Le plan peut rester tel quel ; aucun port retiré.")
        if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]*", name) for name in approved):
            raise ValueError("nom de port invalide")
        absent = set(approved) - installed_names
        report_absent_ports(commands, brew, absent, rows, journal, review)
        approved = [name for name in approved if name not in absent and name not in inactive]
        for name in approved:
            if name not in rows:
                raise ValueError(f"{name} est encore installé mais absent du plan actif ; relancer dry-run")
            if not removal_eligible(rows[name]):
                raise ValueError(f"retrait bloqué dans le plan : {name} ({rows[name]['BLOCKERS'] or rows[name]['ACTION']})")
        return [rows[name] for name in approved]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"Retrait refusé : {exc}. Consulter removal-review.txt et corriger approved-removals.txt.") from exc


def check_removals(commands, brew, port, rows, journal, label):
    """Relire versions, liens et dépendants ; aucun retrait si une donnée a changé."""
    raw = commands.run([port, "installed"])
    journal.snapshot(label + "-ports-before.txt", raw)
    active = parse_ports(raw)
    names = [row["PORT"] for row in rows]
    deps = commands.run([port, "-v", "dependents", *names])
    journal.snapshot(label + "-dependents.txt", deps)
    graph, known = parse_dependents(deps)
    metadata = brew_metadata(commands, brew, [row["FORMULA"] for row in rows])
    journal.snapshot(label + "-brew.json", json.dumps(metadata, ensure_ascii=False, indent=2))
    for row in rows:
        name, formula = row["PORT"], row["FORMULA"]
        if active.get(name) != row["PORT_VERSION"]:
            raise RuntimeError(f"{name} : version active modifiée ou port absent ; régénérer le plan.")
        if name not in known or graph.get(name):
            raise RuntimeError(f"{name} : dépendants présents ou inconnus ({', '.join(sorted(graph.get(name, []))) or '?'}).")
        info = metadata.get(formula, {})
        versions = [item.get("version") for item in info.get("installed", [])]
        linked = info.get("linked_keg")
        if (info.get("deprecated") is not False or info.get("disabled") is not False
                or not linked or linked not in versions
                or sorted(versions) != sorted(row["BREW_INSTALLED"].split(","))
                or compare_versions(row["PORT_VERSION"], linked) not in ("SAME_UPSTREAM", "BREW_NEWER")):
            raise RuntimeError(f"{name} : remplacement Brew absent, non lié, modifié ou déprécié ; régénérer le plan.")
        journal.event("CHECKED", port=name, formula=formula, port_version=row["PORT_VERSION"],
                      brew_version=linked, phase=label)


def verify_brew_paths(names, formula_root):
    """Prouver que chaque commande du PATH se résout dans le keg Brew attendu.

    Résoudre les liens symboliques empêche de confondre un binaire système, un
    autre paquet ou un lien Brew pointant vers MacPorts avec le remplacement.
    Les alias et le cache du shell parent ne sont pas hérités par ce processus.
    """
    root = Path(formula_root).resolve(strict=True)
    evidence = []
    for name in sorted(names):
        path = shutil.which(name)
        if not path:
            raise RuntimeError(f"{name} : absent du PATH")
        resolved = Path(path).resolve(strict=True)
        if not resolved.is_file() or root not in resolved.parents:
            raise RuntimeError(f"{name} : PATH -> {path}, hors de la formule Brew attendue ({root})")
        evidence.append({"command": name, "path": path, "realpath": str(resolved)})
    if not evidence:
        raise RuntimeError("aucune commande publique identifiable ; revue manuelle nécessaire")
    return evidence


def port_path_evidence(commands, brew, port, row):
    """Contrôler tous les exécutables bin/sbin du port, pas seulement son nom."""
    contents = commands.run([port, "contents", row["PORT"]])
    paths = [Path(line.strip()) for line in contents.splitlines() if line.strip().startswith("/")]
    public = [path for path in paths if path.parent.name in ("bin", "sbin")]
    if any(not p.is_file() for p in public):
        raise RuntimeError("fichier bin/sbin absent du disque ; inventaire à revoir")
    names = {path.name for path in public if os.access(path, os.X_OK)}
    prefix = commands.run([brew, "--prefix", row["FORMULA"]]).strip()
    if not prefix or not Path(prefix).is_absolute():
        raise RuntimeError("préfixe Brew invalide")
    root = str(Path(prefix).resolve(strict=True))
    return {"formula_root": root, "commands": verify_brew_paths(names, root)}


def removal_reasons(row, metadata):
    """Expliquer chaque blocage sans confondre présence Brew et remplacement complet."""
    reasons = []
    for code in filter(None, row["BLOCKERS"].split(";")):
        if code == "PORT_VARIANTS_REVIEW":
            reason = f"Variantes MacPorts dans {row['PORT_VERSION']} : fonctionnalités équivalentes côté Brew non vérifiées."
        elif code == "KEG_ONLY_OR_UNLINKED":
            info = metadata.get(row["FORMULA"], {})
            kind = "Formule Brew keg-only (isolée volontairement du préfixe global)" if info.get("keg_only") else "Formule Brew sans keg lié confirmé"
            reason = kind + ". Sa présence ne prouve pas le remplacement dans le PATH ni celui des bibliothèques /opt/local."
        elif code == "INSTALLED_DEPENDENTS":
            reason = "Dépendants MacPorts installés : " + (row["DEPENDENTS"] or "inconnus") + ". Désactivation bloquée tant qu'ils en dépendent."
        elif code == "REQUIRED_BY_RETAINED_PORT":
            reason = "Nécessaire aux ports conservés : " + (row["KEPT_DEPENDENTS"] or "inconnus") + ". Brew ne remplace pas leurs liens vers /opt/local."
        else:
            reason = LABELS.get(code, code) + "."
        reasons.append(f"{code} : {reason}")
    return reasons or [LABELS.get(row["ACTION"], row["ACTION"])]


def automatic_removals(commands, brew, port, work, journal, requested=(), installed_names=None, review=None, inactive=(), details=False):
    """Approuver selon le PATH uniquement les ports déjà éligibles dans le plan."""
    plan_rows = removal_plan(work)
    absent = set(requested) - installed_names if requested else {n for n, r in plan_rows.items() if r["STATUS"] == "ALREADY_INSTALLED" and n not in installed_names}
    report_absent_ports(commands, brew, absent, plan_rows, journal, review)
    if any(name not in plan_rows and name not in absent for name in requested):
        raise RuntimeError("Port demandé absent du plan : " + ", ".join(n for n in requested if n not in plan_rows))
    try:
        metadata = json.loads((work / "brew-metadata.json").read_text())
    except (OSError, ValueError):
        metadata = {}
    selected, proofs, report = [], {}, []
    for name, row in sorted(plan_rows.items()):
        if name in absent or name in inactive:
            continue
        if requested and name not in requested:
            continue
        if not requested and row["STATUS"] != "ALREADY_INSTALLED":
            continue
        try:
            if not removal_eligible(row):
                raise RuntimeError(" | ".join(removal_reasons(row, metadata)))
            proof = port_path_evidence(commands, brew, port, row)
        except (RuntimeError, OSError) as exc:
            reason = clean(exc)
            journal.event("AUTO_SKIPPED", port=name, reason=reason, blockers=row["BLOCKERS"])
            report.append({"PORT": name, "STATUS": "SKIPPED", "REASON": reason,
                           "REASON_CODES": row["BLOCKERS"] or "PATH_NOT_PROVEN", "FORMULA": row["FORMULA"],
                           "DEPENDENTS": row["DEPENDENTS"], "KEPT_DEPENDENTS": row["KEPT_DEPENDENTS"],
                           "PATH_CHECK": "NOT_CHECKED_BLOCKED_BY_PLAN" if not removal_eligible(row) else "FAILED"})
            if requested or details:
                notice(f"CONSERVÉ : {name} — {reason}", "WARN")
            continue
        proofs[name] = proof
        selected.append(row)
        journal.event("AUTO_APPROVED", port=name, formula=row["FORMULA"], evidence=proof)
        report.append({"PORT": name, "STATUS": "AUTO_APPROVED", "REASON": "Plan admissible et toutes les commandes publiques dans la formule Brew ; revalidation avant exécution.", "FORMULA": row["FORMULA"], "REASON_CODES": "", "PATH_CHECK": "PASSED"})
        notice(f"APPROUVÉ PAR LE PATH : {name} -> {row['FORMULA']}", "OK")
    write_tsv(work / "auto-removal-review.tsv",
              ["PORT", "STATUS", "REASON", "REASON_CODES", "FORMULA", "DEPENDENTS", "KEPT_DEPENDENTS", "PATH_CHECK"], report)
    readable = ["SÉLECTION AUTOMATIQUE : AUTO_APPROVED signifie admissible, jamais déjà désactivé.",
                "SKIPPED signifie conservé. Un blocage du plan empêche le test PATH.", ""]
    for item in report:
        readable.append(f"{item['PORT']} -> {item['FORMULA']} : {item['STATUS']}")
        readable.extend("  " + reason for reason in item["REASON"].split(" | "))
        readable.append("  Contrôle PATH : " + item["PATH_CHECK"])
    (work / "auto-removal-review.txt").write_text(output_paths("\n".join(readable) + "\n", work), encoding="utf-8")
    journal.snapshot("auto-removal-review.txt", (work / "auto-removal-review.txt").read_text())
    journal.snapshot("auto-removal-review.tsv", (work / "auto-removal-review.tsv").read_text())
    selection = "# Sélection automatique recalculée par --approved ; fichier manuel inchangé.\n" + "".join(r["PORT"] + "\n" for r in selected)
    (work / "auto-approved-removals.txt").write_text(selection, encoding="utf-8")
    journal.snapshot("auto-approved-removals.txt", selection)
    notice(f"{len(selected)} ports approuvés par le PATH.", "OK" if selected else "WARN")
    notice(f"{len(report) - len(selected)} ports conservés. Détail : {work / 'auto-removal-review.tsv'}", "WARN" if len(report) > len(selected) else "INFO")
    notice(f"Explications : {work / 'auto-removal-review.txt'}. Afficher tout : --details.")
    return selected, proofs


def remove_ports(commands, brew, port, work, execute=False, automatic=False, requested=(), deactivate=False, details=False):
    """Contrôler tout le lot, retirer les versions approuvées et journaliser le résultat.

    Jamais de -f ni de suppression récursive. L'approbation manuelle atteste la
    revue des usages ; --approved autorise explicitement le critère PATH à sa place.
    Le succès exige une relecture du registre après chaque commande. Un retrait
    partiel reste partiel ; aucune restauration automatique n'est prétendue.
    """
    action = "deactivate" if deactivate else "uninstall"
    journal = RemovalJournal(work, "remove" if execute else "remove-check")
    section("RETRAITS MACPORTS" if execute else "SIMULATION DES RETRAITS — aucun paquet modifié")
    notice(f"Journal : {journal.path}\nCaptures : {journal.directory}")
    attempted = False
    review = []
    try:
        journal.event("SESSION_STARTED", plan_sha256=file_digest(work / "plan.tsv"), automatic=automatic, action=action)
        inventory = commands.run([port, "installed"])
        journal.snapshot("selection-ports-before.txt", inventory)
        # Inclure les versions inactives : absence du plan actif ne signifie pas
        # absence du registre et ne doit pas permettre d'ignorer un vrai blocage.
        installed_names = set(re.findall(r"^\s*(\S+)\s+@\S+", inventory, re.MULTILINE))
        inactive = installed_names - set(parse_ports(inventory)) if deactivate else set()
        if inactive:
            if automatic:
                selected_names = set(requested) if requested else set(removal_plan(work))
            else:
                selection_path = work / "approved-removals.txt"
                selected_names = {n.strip() for n in selection_path.read_text().splitlines()
                                  if n.strip() and not n.lstrip().startswith("#")} if selection_path.exists() else set()
            for name in sorted(inactive & selected_names):
                message = f"{name} : déjà inactif dans MacPorts ; aucune désactivation nécessaire."
                notice(message, "OK")
                review.append(message)
                journal.event("ALREADY_INACTIVE", port=name)
        proofs = {}
        if automatic:
            section("SÉLECTION AUTOMATIQUE — validation du PATH Brew")
            rows, proofs = automatic_removals(commands, brew, port, work, journal, requested, installed_names, review, inactive, details)
        else:
            rows = removal_selection(work, commands, brew, installed_names, journal, review, inactive)
            journal.snapshot("approved-removals.txt", (work / "approved-removals.txt").read_text())
        journal.snapshot("plan.tsv", (work / "plan.tsv").read_text())
        if not rows:
            journal.event("NO_ELIGIBLE_REMOVALS")
            review.append("Aucun retrait restant dans cette sélection. Aucun retrait lancé.")
            notice(review[-1], "INFO")
            return
        section(f"PRÉCONTRÔLE — {len(rows)} port(s)")
        notice("Vérification des versions, liens Brew et dépendants MacPorts…")
        check_removals(commands, brew, port, rows, journal, "preflight")
        notice("Précontrôle terminé.", "OK")
        if not execute:
            section("COMMANDES SIMULÉES — non exécutées")
            for row in rows:
                notice(shlex.join(["sudo", port, action, row["PORT"], "@" + row["PORT_VERSION"]]))
            journal.event("CHECK_COMPLETE", count=len(rows))
            notice("Contrôles terminés. Simulation seulement : aucune désactivation/désinstallation exécutée.", "OK")
            notice("Pour appliquer après revue : ./macports-to-brew.sh remove --approved" + (" --deactivate" if deactivate else "") + (" " + " ".join(requested) if requested else ""))
            review.append("Simulation : " + ", ".join(r["PORT"] for r in rows) + ". Aucun port retiré.")
            return
        # Le script reste exécuté par l'utilisateur ; sudo concerne seulement port.
        # Authentifier sur le terminal, jamais dans le fichier de sortie de port.
        section("EXÉCUTION DES RETRAITS")
        notice("Authentification sudo pour MacPorts uniquement.")
        subprocess.run(["/usr/bin/sudo", "-v"], check=True)
        for number, row in enumerate(rows, 1):
            name, version = row["PORT"], row["PORT_VERSION"]
            # Une seconde lecture réduit la fenêtre entre prévalidation et retrait.
            # MacPorts conserve aussi sa propre vérification des dépendants.
            check_removals(commands, brew, port, [row], journal, f"{number:03d}")
            if automatic:
                proof = port_path_evidence(commands, brew, port, row)
                if proof != proofs[name]:
                    raise RuntimeError(f"{name} : résolution PATH modifiée depuis la sélection ; arrêt avant retrait.")
                journal.event("PATH_RECHECKED", port=name, evidence=proof)
            args = ["/usr/bin/sudo", "-n", port, action, name, "@" + version]
            output_path = journal.directory / f"{number:03d}-{name}.log"
            with output_path.open("x", encoding="utf-8") as output:
                journal.event("REMOVE_STARTED", port=name, formula=row["FORMULA"], port_version=version,
                              brew_version=row["BREW_INSTALLED"], command=args, output=str(output_path))
                attempted = True
                notice(f"[{number}/{len(rows)}] Retrait approuvé : {name} @{version}\nSortie : {output_path}")
                result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                        env=dict(os.environ, LC_ALL="C"), check=False)
                output.flush()
                os.fsync(output.fileno())
            journal.event("COMMAND_EXITED", port=name, returncode=result.returncode, output=str(output_path))
            after = commands.run([port, "installed"])
            journal.snapshot(f"{number:03d}-ports-after.txt", after)
            # Une simple désactivation ne compte pas comme une désinstallation.
            present = re.search(r"^\s*" + re.escape(name) + r"\s+@" + re.escape(version) + r"(?:\s|$)", after, re.MULTILINE)
            invalid_state = (not present or name in parse_ports(after)) if deactivate else bool(present)
            if result.returncode or invalid_state:
                journal.event("REMOVE_FAILED", port=name, returncode=result.returncode, target_still_installed=bool(present))
                raise RuntimeError(f"Retrait non confirmé pour {name}. Arrêt du lot ; consulter {output_path}.")
            journal.event("DEACTIVATED" if deactivate else "REMOVED", port=name, formula=row["FORMULA"], port_version=version,
                          returncode=0, verified_absent=not deactivate, verified_inactive=deactivate)
            review.append(f"{name} PORT " + ("désactivé (version conservée)" if deactivate else "désinstallé") + f" (@{version}).")
            if automatic:
                try:
                    final_paths = verify_brew_paths([e["command"] for e in proofs[name]["commands"]], proofs[name]["formula_root"])
                except (RuntimeError, OSError) as exc:
                    journal.event("POST_REMOVAL_PATH_FAILED", port=name, error=str(exc))
                    review.append(f"ÉCHEC du contrôle PATH après retrait de {name} : {exc}")
                    raise RuntimeError(f"{name} retiré, mais contrôle Brew après retrait échoué : {exc}") from exc
                journal.event("POST_REMOVAL_PATH_OK", port=name, formula=row["FORMULA"], evidence=final_paths)
                for evidence in final_paths:
                    review.append(f"  which {evidence['command']} -> {evidence['path']} : installé sur BREW — OK")
                for line in review[-(len(final_paths) + 1):]:
                    notice(line, "OK")
        journal.event("SESSION_COMPLETE", count=len(rows))
        notice("Retraits vérifiés. Relancer dry-run avant de sélectionner un autre lot.", "OK")
    except BaseException as exc:
        review.append("Session arrêtée : " + str(exc))
        commands.warnings.append("Erreur de retrait : " + str(exc))
        journal.event("INTERRUPTED_VERIFY_STATE" if isinstance(exc, KeyboardInterrupt) else "SESSION_FAILED" if attempted else "BLOCKED",
                      error=str(exc), removal_attempted=attempted)
        raise
    finally:
        summary = output_paths("REVIEW\n" + "\n".join(review or ["Aucune opération confirmée."]) + "\n", work)
        section("BILAN")
        for line in review or ["Aucune désinstallation confirmée."]:
            level = "PB" if line.startswith(("ÉCHEC", "Session arrêtée")) else "OK" if "désinstallé" in line or "BREW — OK" in line else "INFO"
            notice(line, level)
        notice(f"Bilan enregistré : {work / 'last-removal-review.txt'}")
        journal.snapshot("review.txt", summary)
        (work / "last-removal-review.txt").write_text(summary, encoding="utf-8")
        commands.save()
        shutil.copyfile(commands.directory / "warnings.log", journal.directory / "diagnostics.log")


def interrupted(signum, _frame):
    """Transformer INT/TERM en sortie contrôlée pour libérer notre verrou uniquement."""
    raise KeyboardInterrupt(f"signal {signum}")


def main():
    """Valider le contexte, sérialiser les exécutions et préserver les diagnostics d'échec."""
    if sys.version_info < (3, 9):
        raise RuntimeError("Python >= 3.9 requis.")
    args = sys.argv[1:]
    mode = args[0] if args else ""
    options = args[1:]
    automatic = "--approved" in options
    deactivate = "--deactivate" in options
    then_check = "--then-check" in options
    details = "--details" in options
    requested = [n for n in options if n not in ("--approved", "--deactivate", "--then-check", "--details")]
    valid_name = NAME.fullmatch if mode == "install" else lambda n: re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]*", n)
    if (any(not valid_name(n) for n in requested)
            or (then_check and mode != "install")
            or (details and mode not in ("remove", "remove-check"))
            or (automatic and mode not in ("install", "remove", "remove-check"))
            or (deactivate and mode not in ("remove", "remove-check"))
            or (requested and mode != "install" and not automatic)):
        raise RuntimeError("Usage : install [--approved] [formule ...] ou remove[-check] [--approved] [--deactivate] [port ...].")
    if mode not in ("plan", "dry-run", "install", "remove-prepare", "remove-check", "remove", "clean"):
        raise RuntimeError("Utiliser macports-to-brew.sh [plan|dry-run|install|remove-prepare|remove-check|remove|clean].")
    if mode == "remove" and os.geteuid() == 0:
        raise RuntimeError("Lancer le script sans sudo ; seul le retrait port utilise sudo.")
    if os.environ.get("MTB_COLOR", "auto") not in ("auto", "always", "never"):
        raise RuntimeError("MTB_COLOR doit valoir auto, always ou never.")
    preview = int(os.environ.get("PREVIEW_LIMIT", "4"))
    if not 0 <= preview <= 100:
        raise RuntimeError("PREVIEW_LIMIT doit être compris entre 0 et 100.")
    brew = executable("BREW", "brew", ("/opt/homebrew/bin/brew", "/usr/local/bin/brew")) if mode not in ("remove-prepare", "clean") else None
    port = executable("PORT", "port", ("/opt/local/bin/port",)) if mode not in ("install", "remove-prepare", "clean") or then_check else None
    work = Path(os.environ.get("WORKDIR", str(Path.home() / ".macports-to-brew"))).expanduser().absolute()
    os.umask(0o077)
    work.mkdir(parents=True, exist_ok=True)
    lock = work / ".lock"
    try:
        lock.mkdir()
    except FileExistsError as exc:
        raise RuntimeError(f"Exécution déjà verrouillée : {lock}. Vérifier le processus avant tout retrait manuel du verrou.") from exc
    try:
        (lock / "pid").write_text(str(os.getpid()) + "\n")
        signal.signal(signal.SIGTERM, interrupted)
        signal.signal(signal.SIGINT, interrupted)
        if mode == "clean":
            purge_workdir(work)
            notice("Purge terminée. Relancer dry-run pour reconstruire les rapports ; aucun paquet modifié.", "OK")
            return
        with tempfile.TemporaryDirectory(prefix=".run-", dir=work) as temporary:
            commands = Commands(Path(temporary))
            try:
                if mode == "remove-prepare":
                    prepare_removals(work)
                elif mode == "install":
                    partial = None
                    try:
                        if automatic or requested:
                            install_direct(commands, brew, work, requested, from_candidates=automatic)
                        else:
                            install(commands, brew, work)
                    except InstallBatchError as exc:
                        partial = exc
                    commands.save()
                    os.replace(commands.directory / "warnings.log", work / "install-warnings.log")
                    if then_check:
                        section("SUITE DU LOT — actualisation puis simulation uniquement")
                        if partial:
                            notice("Échecs enregistrés ; les installations réussies sont prises en compte dans le nouveau plan.", "WARN")
                        plan(commands, brew, port, work, preview)
                        remove_ports(commands, brew, port, work, automatic=True, deactivate=True)
                    if partial:
                        raise partial
                elif mode in ("remove-check", "remove"):
                    remove_ports(commands, brew, port, work, execute=mode == "remove", automatic=automatic, requested=requested, deactivate=deactivate, details=details)
                else:
                    section("PLAN DE MIGRATION MACPORTS → HOMEBREW")
                    notice(f"Dossier de travail : {work}")
                    plan(commands, brew, port, work, preview)
            except BaseException as exc:
                commands.warnings.append("Erreur : " + str(exc))
                commands.save()
                os.replace(commands.directory / "warnings.log", work / "last-error.log")
                notice(f"Diagnostics : {work / 'last-error.log'}", "PB", stream=sys.stderr)
                raise
    finally:
        (lock / "pid").unlink(missing_ok=True)
        lock.rmdir()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        notice("Interrompu. Pour une session de retrait, vérifier removals.jsonl et le registre MacPorts avant de reprendre.", "WARN", stream=sys.stderr)
        sys.exit(130)
    except InstallBatchError as error:
        notice(str(error), "WARN", stream=sys.stderr)
        sys.exit(2)
    except (RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as error:
        notice(f"Erreur : {clean(error)}", "PB", stream=sys.stderr)
        sys.exit(1)
