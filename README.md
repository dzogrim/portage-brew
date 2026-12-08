# MacPorts vers Homebrew

Version 0.1.2, datée du 08/12/2026.

Prépare une migration progressive, installe les équivalents disponibles et conserve
les ports nécessaires. ImageMagick reste explicitement dans MacPorts.

## Séquence standard

Lancer depuis ce dossier, sans `sudo` global :

```bash
./macports-to-brew.sh dry-run
./macports-to-brew.sh install --approved --then-check
./macports-to-brew.sh remove --approved --deactivate
./macports-to-brew.sh dry-run
```

Aucun fichier à décommenter. `install --approved` installe les candidats admissibles
avec les liens Brew habituels. Les formules déjà installées sont ignorées.
Un échec d'installation est enregistré et les formules suivantes sont traitées.
`--then-check` régénère ensuite le plan et lance `remove-check --approved --deactivate`,
même si certaines installations ont échoué. Les nouveaux paquets Brew sont ainsi
pris en compte. Cette suite ne désactive aucun port.

Le code de sortie vaut `0` pour un lot réussi, `2` pour un lot terminé avec échecs,
`1` pour une erreur fatale et `130` pour une interruption. Avec `&&`, tout code non nul
arrête la chaîne. `--then-check` poursuit après le code partiel, tout en retournant
`2` à la fin pour signaler les installations ratées. Une erreur fatale ou une
interruption arrête la suite.

Les installations utilisent `HOMEBREW_NO_ASK=1`, équivalent de `--no-ask` / `-y`
sur [Homebrew récent](https://docs.brew.sh/Manpage#install-options-formulacask-).
`HOMEBREW_NO_ENV_HINTS=1` masque les conseils d'environnement, pas les questions.
L'entrée standard est fermée. `INSTALL_TIMEOUT` limite chaque installation à
1800 secondes par défaut, après quoi le lot passe à la formule suivante.

Les exigences OS et conflits déclarés sont contrôlés avant l'installation.
Par exemple, une formule exigeant Linux reste inutilisable sur macOS.
`jbigkit` peut entrer en conflit avec `netpbm`, et `parallel` avec `moreutils`.
Aucun `unlink` ou `--force` n'est exécuté pour contourner ces conflits.
Les erreurs découvertes par Brew sont également enregistrées, avec leur cause
et la sortie complète dans `~/.macports-to-brew/installation-logs/`.

Pour installer directement des formules connues, sans plan préalable :

```bash
./macports-to-brew.sh install whois pdfgrep multitail cowsay
```

`remove-check` simule. `remove --approved --deactivate` désactive uniquement les ports
admissibles dont toutes les commandes publiques se résolvent dans la formule Brew.
`AUTO_APPROVED` signifie admissible aux contrôles suivants, jamais déjà désactivé.
`SKIPPED` signifie conservé. Les dépendants MacPorts, versions incompatibles et métadonnées inconnues bloquent
l'opération. Chaque port est contrôlé à nouveau avant son traitement.

`--deactivate` conserve la version inactive dans MacPorts. Pour la réactiver :

```bash
sudo port activate NOM_DU_PORT
```

Sans `--deactivate`, `remove` désinstalle réellement la version sélectionnée.
Un échec arrête le lot. Le registre MacPorts et les chemins Brew sont contrôlés
après chaque opération automatique. Les scripts utilisant `/opt/local` directement
restent à examiner dans l'audit du shell.

Pour comprendre les ports conservés, afficher les détails :

```bash
./macports-to-brew.sh remove-check --approved --deactivate --details
./macports-to-brew.sh remove-check --approved --deactivate curl
```

Les explications sont aussi dans `~/.macports-to-brew/auto-removal-review.txt`.
Le TSV conserve les codes dans `REASON_CODES`, les noms des dépendants et l'état
du contrôle PATH. `NOT_CHECKED_BLOCKED_BY_PLAN` signifie que les blocages du plan
ont empêché de passer au contrôle des exécutables.

Pour `curl`, quatre blocages peuvent se cumuler :

| Code | Signification |
| --- | --- |
| `PORT_VARIANTS_REVIEW` | Les variantes MacPorts ne sont pas encore validées côté Brew. |
| `KEG_ONLY_OR_UNLINKED` | Brew n'a pas de keg lié confirmé ; `keg-only` isole volontairement la formule du préfixe global. |
| `INSTALLED_DEPENDENTS` | Des ports installés dépendent encore du port ; leurs noms sont affichés. |
| `REQUIRED_BY_RETAINED_PORT` | Certains de ces ports doivent rester dans MacPorts et nécessitent cette dépendance. |

Un exécutable Brew dans le PATH ne remplace pas les bibliothèques liées à
`/opt/local`. Modifier le PATH ne résout donc pas les quatre blocages.

## Lire les résultats

Tous les fichiers sont sous `~/.macports-to-brew/` par défaut.
`WORKDIR` permet de choisir un autre dossier dédié.

| Fichier | Contenu |
| --- | --- |
| `~/.macports-to-brew/report.txt` | Synthèse complète des décisions |
| `~/.macports-to-brew/plan.tsv` | Versions, correspondances et blocages |
| `~/.macports-to-brew/remove-plan.tsv` | Commandes de désactivation proposées, soumises aux contrôles |
| `~/.macports-to-brew/keep-ports.tsv` | Ports à conserver et dépendances nécessaires |
| `~/.macports-to-brew/fuzzy.tsv` | Dix suggestions maximum par port sans correspondance |
| `~/.macports-to-brew/python-runtimes.tsv` | Interpréteurs distincts et dépendances manquantes |
| `~/.macports-to-brew/python-dependencies.tsv` | Modules comparés dans chaque version Python Brew |
| `~/.macports-to-brew/deprecated.tsv` | Paquets dépréciés ou désactivés, traités séparément |
| `~/.macports-to-brew/shell-audit.txt` | PATH effectif et références statiques à MacPorts |
| `~/.macports-to-brew/last-removal-review.txt` | Bilan de la dernière session de retrait |
| `~/.macports-to-brew/removals.jsonl` | Historique des contrôles et opérations MacPorts |
| `~/.macports-to-brew/removal-logs/` | Captures avant/après et sorties des commandes |
| `~/.macports-to-brew/last-install-report.tsv` | Résultat, cause, code retour et chemin du log par formule |
| `~/.macports-to-brew/last-error.log` | Causes et sorties des dernières opérations en échec |
| `~/.macports-to-brew/auto-removal-review.txt` | Explication de chaque approbation ou conservation |
| `~/.macports-to-brew/installations.jsonl` | Historique des installations directes ou automatiques |

`NO_MATCH` signifie conserver le port en attendant une solution vérifiée.
Les motifs Python, Perl et Qt sont normalisés pour la recherche floue.
Une suggestion ne déclenche jamais une installation ou un retrait automatique.
Les correspondances connues incluent `openssl` → `openssl@3`, `tcl8` → `tcl-tk@8`
et `gtk3` → `gtk`.

`python314` correspond uniquement à `python@3.14`, `python313` à `python@3.13`, etc.
Les modules sont inventoriés dans chaque interpréteur Brew exact, sans utiliser
le `pip` du PATH. `MISSING_OR_RENAMED` indique un module non retrouvé par son nom.
`INVENTORY_UNKNOWN` indique un inventaire impossible, sans conclure à une absence.

## Exceptions et entretien

`~/.macports-to-brew/exceptions.tsv` accepte les colonnes `PORT`, `ACTION`, `TARGET`
et `REASON`, séparées par des tabulations. `keep` conserve le port ; `map` désigne
une équivalence vérifiée. La conservation d'ImageMagick est intégrée au programme.

Chaque nouveau plan archive les fichiers remplacés et invalide les anciennes
sélections. `clean` archive puis purge les données opérationnelles, exceptions
personnalisées comprises. Les preuves avant/après, journaux et erreurs restent
conservés. Les archives sont sous `~/.macports-to-brew/maintenance-logs/`.
Après `clean`, relancer `dry-run` ; ImageMagick reste protégé.

Le mode manuel reste disponible : `remove-prepare`, sélection dans
`~/.macports-to-brew/approved-removals.txt`, puis `remove-check` et `remove`.
L'installation manuelle sans argument utilise `~/.macports-to-brew/approved.txt`
et conserve son comportement historique avec `--skip-link`.

Bash 3.2 minimum et Python 3.9 minimum sont requis. GNU Bash 5.3 et GNU sed sont
compatibles ; le script ne dépend pas de sed. Il ne charge pas la bashrc complète.
Si présent, `~/.bashrc.d/inc/colors.sh` fournit la palette : vert OK, rouge PB,
orange WARN, cyan INFO. `COLORS_FILE` choisit un autre fichier.
`MTB_COLOR=always` force les couleurs ; `NO_COLOR=1` les désactive.
Les journaux restent sans codes ANSI. `--help` affiche les autres variables.
