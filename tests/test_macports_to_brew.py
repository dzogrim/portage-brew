"""Régressions de migration : aucune opération réelle sur les gestionnaires."""

import csv
import contextlib
import io
from unittest.mock import patch
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("migration", ROOT / "macports_to_brew.py")
MIGRATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MIGRATION)

MOCK = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
state = json.loads(Path(os.environ['MOCK_STATE']).read_text())
with open(os.environ['MOCK_LOG'], 'a') as log:
    log.write(json.dumps([Path(sys.argv[0]).name, *args]) + '\n')
if Path(sys.argv[0]).name == 'port':
    if args == ['installed']:
        for name, version in state['ports'].items():
            print(f'  {name} @{version}' + (' (active)' if name not in state.get('inactive', []) else ''))
    elif args[0] == 'contents':
        print('\n'.join(state.get('contents', {}).get(args[1], [])))
    elif args[0] == 'deactivate':
        if not state.get('deactivate_no_effect'):
            state.setdefault('inactive', []).append(args[1])
            Path(os.environ['MOCK_STATE']).write_text(json.dumps(state))
    elif args[0] == 'uninstall':
        if state.get('fail_uninstall') or state.get('fail_uninstall_at') == args[1]:
            print('simulated uninstall failure', file=sys.stderr)
            sys.exit(5)
        if not state.get('uninstall_no_effect'):
            del state['ports'][args[1]]
            Path(os.environ['MOCK_STATE']).write_text(json.dumps(state))
        if state.get('remove_brew_command'):
            Path(state['remove_brew_command']).unlink()
        print('simulated removal output')
    elif args[:2] == ['-q', 'echo']:
        print('\n'.join(state['ports']))
    elif args[0] == 'info':
        for name in state['ports']:
            print(f'name: {name}\nversion: 1.0\nreplaced_by: {state.get("replaced", {}).get(name, "")}\ncategories: devel\n--')
    elif args[:2] == ['-v', 'dependents']:
        for name in state['ports']:
            deps = state.get('dependents', {}).get(name, [])
            if deps:
                for dep in deps:
                    print(f'{dep} @1.0_0 depends on {name} (by port:)')
            else:
                print(f'{name} has no dependents.')
    else:
        sys.exit(9)
else:
    if args[0] == '--prefix':
        print(state.get('prefixes', {}).get(args[1], ''))
    elif args == ['formulae']:
        if state.get('fail_catalog'):
            sys.exit(7)
        print('\n'.join(state['formulae']))
        print('Warning: Skipping example/tap because it is not trusted.', file=sys.stderr)
    elif args == ['list', '--formula']:
        print('\n'.join(name for name, info in state['formulae'].items() if info['installed']))
    elif args[:3] == ['info', '--json=v2', '--formula']:
        if state.get('fail_metadata'):
            sys.exit(8)
        print(json.dumps({'formulae': [state['formulae'][name] for name in args[3:]]}))
    elif args[:2] == ['bundle', 'dump']:
        Path(args[-1].split('=', 1)[1]).write_text('# inventory\n')
    elif args[0] == 'install':
        if state.get('verify_noninteractive'):
            assert os.environ.get('HOMEBREW_NO_ASK') == '1'
            assert os.environ.get('HOMEBREW_NO_ENV_HINTS') == '1'
            assert 'HOMEBREW_ASK' not in os.environ
            assert sys.stdin.read() == ''
        if args[-1] == state.get('hang_install_at'):
            import time
            time.sleep(60)
        if args[-1] == state.get('fail_install_at'):
            print(state.get('install_error', 'Error: simulated installation failure'), file=sys.stderr)
            sys.exit(6)
        info = state['formulae'][args[-1]]
        info['installed'] = [{'version': info['versions']['stable']}]
        info['linked_keg'] = info['versions']['stable']
        Path(os.environ['MOCK_STATE']).write_text(json.dumps(state))
    else:
        sys.exit(9)
'''


def formula(name, version="1.0", installed=False, **extra):
    """Créer des métadonnées Brew minimales et explicites pour chaque scénario."""
    return dict(name=name, full_name=name, tap="homebrew/core", versions={"stable": version},
                installed=[{"version": version}] if installed else [],
                linked_keg=version if installed else None, deprecated=False, disabled=False, **extra)


class MigrationTests(unittest.TestCase):
    """Vérifier le plan, ses exceptions et la prévalidation des opérations autorisées."""

    def setUp(self):
        """Isoler configuration, fichiers d'approbation et faux gestionnaires."""
        self.temporary = tempfile.TemporaryDirectory(prefix="migration-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.work = self.root / "work"
        self.work.mkdir()
        config = self.root / "bashrc.d"
        config.mkdir()
        (config / "01_path.bashrc").write_text(f'touch "{self.root / "SOURCED"}"\nexport PATH=/opt/local/bin:$PATH\n')
        self.state = {
            "ports": {"bash": "5.3.20_0", "gsed": "4.10_0", "fresh": "1.0_0", "libxyz": "1.0_0", "orphan": "1.0_0", "old": "1.0_0"},
            "formulae": {"bash": formula("bash", "5.3.20", True), "gnu-sed": formula("gnu-sed", "4.10", True),
                         "fresh": formula("fresh", "2.0"), "libxyz": formula("libxyz", "1.0", True),
                         "old": formula("old"), "orphan-new": formula("orphan-new")},
            "dependents": {"libxyz": ["orphan"], "bash": ["libxyz"]},
        }
        self.state['formulae']['old'].update(deprecated=True, deprecation_reason="unmaintained", deprecation_date="2026-01-01")
        for name in ("brew", "port"):
            path = self.root / name
            path.write_text(MOCK)
            path.chmod(0o755)
        self.env = dict(os.environ, WORKDIR=str(self.work), BREW=str(self.root / "brew"), PORT=str(self.root / "port"),
                        BASHRC_DIR=str(config), PREVIEW_LIMIT="1", MOCK_STATE=str(self.root / "state.json"),
                        MOCK_LOG=str(self.root / "calls.jsonl"), PYTHONDONTWRITEBYTECODE="1")

    def run_script(self, mode, success=True, shell="/bin/bash"):
        """Exécuter le vrai point d'entrée Bash contre les gestionnaires simulés."""
        (self.root / "state.json").write_text(json.dumps(self.state))
        result = subprocess.run([shell, str(ROOT / "macports-to-brew.sh"), *(mode if isinstance(mode, list) else [mode])], env=self.env,
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result

    def rows(self, name="plan.tsv"):
        """Lire les décisions publiées pour vérifier leur sens, pas leur format visuel."""
        with (self.work / name).open() as handle:
            return {r["PORT"]: r for r in csv.DictReader(handle, delimiter="\t")}

    def installs(self):
        """Lister les effets de bord demandés aux faux gestionnaires."""
        path = self.root / "calls.jsonl"
        return [r for r in map(json.loads, path.read_text().splitlines()) if r[1] in ("install", "uninstall", "trust")]

    def test_plan_versions_retention_and_shell(self):
        """Conserver la chaîne de dépendances et relever le shell sans le charger."""
        result = self.run_script("dry-run")
        rows = self.rows()
        self.assertEqual(rows['fresh']['VERSION_CHECK'], 'BREW_NEWER')
        self.assertEqual(rows['gsed']['VERSION_CHECK'], 'SAME_UPSTREAM')
        self.assertEqual(rows['orphan']['STATUS'], 'NO_MATCH')
        self.assertEqual(rows['libxyz']['ACTION'], 'KEEP_PORT_REQUIRED_DEPENDENCY')
        self.assertEqual(rows['bash']['KEPT_DEPENDENTS'], 'libxyz')
        self.assertEqual(rows['old']['STATUS'], 'DEPRECATED')
        self.assertIn('unmaintained', self.rows('deprecated.tsv')['old']['REASON'])
        self.assertIn('DEACTIVATE_PORT_AFTER_CHECKS', self.rows('remove-plan.tsv')['gsed']['INTENT'])
        self.assertEqual((self.work / 'candidates.txt').read_text(), 'fresh\n')
        self.assertIn('orphan', self.rows('fuzzy.tsv'))
        self.assertNotIn('Warning: Skipping', result.stdout)
        self.assertIn('not trusted', (self.work / 'warnings.log').read_text())
        self.assertIn('01_path.bashrc:2', (self.work / 'shell-audit.txt').read_text())
        self.assertFalse((self.root / 'SOURCED').exists())
        self.assertEqual(self.installs(), [])

    def test_full_approval_validation_before_install(self):
        """Une mauvaise dernière ligne interdit aussi la première installation."""
        self.run_script('plan')
        (self.work / 'approved.txt').write_text('fresh\nold\n')
        self.run_script('install', False)
        self.assertEqual(self.installs(), [])

    def test_crlf_dedup_and_missing_final_newline(self):
        """Accepter les fichiers d'approbation usuels sans installer deux fois."""
        self.run_script('plan')
        (self.work / 'approved.txt').write_bytes(b'# reviewed\r\nfresh\r\nfresh')
        self.run_script('install')
        self.assertEqual(self.installs(), [['brew', 'install', '--formula', '--skip-link', 'fresh']])

    def test_lifecycle_and_version_revalidated(self):
        """Bloquer une cible devenue désactivée ou mise à jour après approbation."""
        self.run_script('plan')
        (self.work / 'approved.txt').write_text('fresh\n')
        self.state['formulae']['fresh']['disabled'] = True
        self.run_script('install', False)
        self.state['formulae']['fresh']['disabled'] = False
        self.state['formulae']['fresh']['versions']['stable'] = '3.0'
        self.run_script('install', False)
        self.assertEqual(self.installs(), [])

    def test_failed_inventory_preserves_previous_plan(self):
        """Une lecture obligatoire échouée ne publie pas un plan partiel."""
        self.run_script('plan')
        before = (self.work / 'plan.tsv').read_bytes()
        self.state['fail_catalog'] = True
        self.run_script('dry-run', False)
        self.assertEqual((self.work / 'plan.tsv').read_bytes(), before)
        self.assertTrue((self.work / 'plan.ready').exists())
        self.assertFalse((self.work / '.lock').exists())

    def test_unknown_metadata_blocks_installation(self):
        """Une erreur optionnelle produit un diagnostic, jamais une cible présumée sûre."""
        self.state['fail_metadata'] = True
        self.run_script('plan')
        self.assertEqual((self.work / 'candidates.txt').read_text(), '')
        self.assertIn('BREW_METADATA_UNKNOWN', self.rows()['fresh']['BLOCKERS'])

    def test_keep_and_mapping_exceptions(self):
        """Respecter une conservation explicite et un équivalent validé manuellement."""
        (self.work / 'exceptions.tsv').write_text('PORT\tACTION\tTARGET\tREASON\n'
                                                'gsed\tkeep\t-\tlegacy script\n'
                                                'orphan\tmap\torphan-new\tverified replacement\n')
        self.run_script('plan')
        self.assertEqual(self.rows()['gsed']['STATUS'], 'KEEP_EXCEPTION')
        self.assertEqual(self.rows()['orphan']['MATCH'], 'EXCEPTION')
        self.assertIn('orphan-new', (self.work / 'candidates.txt').read_text())

    def test_invalid_exception_and_tampered_plan(self):
        """Refuser les exceptions mal formées et les anciens plans édités à la main."""
        (self.work / 'exceptions.tsv').write_text('WRONG\n')
        self.run_script('plan', False)
        (self.work / 'exceptions.tsv').unlink()
        self.run_script('plan')
        (self.work / 'approved.txt').write_text('fresh\n')
        (self.work / 'candidates.txt').write_text('fresh\nold\n')
        self.run_script('install', False)
        self.assertEqual(self.installs(), [])

    def test_lock_not_removed_by_other_run(self):
        """Ne jamais déverrouiller un autre processus."""
        (self.work / '.lock').mkdir()
        self.run_script('plan', False)
        self.assertTrue((self.work / '.lock').is_dir())

    def test_replaced_port_and_downgrade(self):
        """Isoler les remplacements MacPorts et les versions Brew inférieures."""
        self.state['replaced'] = {'gsed': 'new-sed'}
        self.state['ports']['fresh'] = '9.0_0'
        self.run_script('plan')
        self.assertEqual(self.rows()['gsed']['STATUS'], 'DEPRECATED')
        self.assertEqual(self.rows()['fresh']['VERSION_CHECK'], 'BREW_OLDER')
        self.assertEqual((self.work / 'candidates.txt').read_text(), '')

    def test_numeric_comparison_and_ambiguous_suffixes(self):
        """Comparer numériquement et demander une revue pour les suffixes non triviaux."""
        self.assertEqual(MIGRATION.compare_versions('4.10_0+universal', '4.9'), 'BREW_OLDER')
        self.assertEqual(MIGRATION.compare_versions('1.2_3', '1.2_8'), 'SAME_UPSTREAM')
        self.assertEqual(MIGRATION.compare_versions('1.0rc1_0', '1.0'), 'MANUAL_COMPARE')
        self.assertEqual(MIGRATION.compare_versions('1.0_0', ''), 'UNKNOWN')

    def test_verbose_dependents_preserve_all_edges(self):
        """Garder chaque arête quand un port dépend de plusieurs bibliothèques."""
        graph, known = MIGRATION.parse_dependents('app @1.0_0+x depends on liba (by port:)\n'
                                                'app @1.0_0+x depends on libb (by port:)\n'
                                                'leaf has no dependents.\n')
        self.assertEqual(graph, {'liba': {'app'}, 'libb': {'app'}})
        self.assertEqual(known, {'liba', 'libb', 'leaf'})


    def approve_removal(self, names='gsed'):
        """Préparer une revue explicite dans un plan simulé valide."""
        self.run_script('plan')
        (self.work / 'approved-removals.txt').write_text(names + '\n')

    def events(self):
        """Lire les événements persistants de toutes les sessions simulées."""
        return [json.loads(line) for line in (self.work / 'removals.jsonl').read_text().splitlines()]

    def execute_mock_removal(self, interrupt=False, automatic=False, requested=(), deactivate=False):
        """Remplacer uniquement sudo ; les CLI port/brew restent des faux exécutables."""
        real_run = subprocess.run

        def without_privileges(args, **kwargs):
            """Ne jamais lancer sudo dans les tests, même en cas d'échec simulé."""
            if args[:2] == ['/usr/bin/sudo', '-v']:
                return subprocess.CompletedProcess(args, 0)
            if args[:2] == ['/usr/bin/sudo', '-n']:
                if interrupt:
                    raise KeyboardInterrupt('simulated interruption')
                args = args[2:]
            return real_run(args, **kwargs)

        (self.root / 'state.json').write_text(json.dumps(self.state))
        stage = self.root / 'removal-stage'
        stage.mkdir(exist_ok=True)
        commands = MIGRATION.Commands(stage)
        with patch.dict(os.environ, self.env), patch.object(MIGRATION.subprocess, 'run', side_effect=without_privileges):
            with contextlib.redirect_stdout(io.StringIO()):
                MIGRATION.remove_ports(commands, str(self.root / 'brew'), str(self.root / 'port'), self.work, execute=True, automatic=automatic, requested=requested, deactivate=deactivate)

    def test_removal_check_never_removes_and_keeps_history(self):
        """Une simulation et un nouveau plan préservent les événements précédents."""
        self.approve_removal()
        self.assertIn('gsed', (self.work / 'remove-candidates.txt').read_text())
        self.assertNotIn('bash', (self.work / 'remove-candidates.txt').read_text())
        self.run_script('remove-check')
        before = (self.work / 'removals.jsonl').read_bytes()
        self.assertEqual(self.events()[-1]['status'], 'CHECK_COMPLETE')
        self.assertEqual(self.installs(), [])
        self.run_script('plan')
        self.assertEqual((self.work / 'removals.jsonl').read_bytes(), before)
        self.assertFalse((self.work / 'approved-removals.txt').exists())
        (self.work / 'approved-removals.txt').write_text('gsed\n')
        self.run_script('remove-check')
        self.assertTrue((self.work / 'removals.jsonl').read_bytes().startswith(before))

    def test_removal_blocked_by_retained_dependency(self):
        """Refuser les bibliothèques nécessaires même si elles figurent dans l'approbation."""
        self.approve_removal('gsed\nbash')
        self.run_script('remove-check', False)
        self.assertEqual(self.events()[-1]['status'], 'BLOCKED')
        self.assertEqual(self.installs(), [])

    def test_removal_rechecks_live_dependents_and_versions(self):
        """Une nouvelle dépendance ou version après le plan bloque le retrait."""
        self.approve_removal()
        self.state['dependents']['gsed'] = ['orphan']
        self.run_script('remove-check', False)
        self.state['dependents']['gsed'] = []
        self.state['ports']['gsed'] = '4.11_0'
        self.run_script('remove-check', False)
        self.assertEqual(self.installs(), [])

    def test_removal_rechecks_brew_and_exceptions(self):
        """Refuser un remplacement délié ou une exception changée après le plan."""
        self.approve_removal()
        self.state['formulae']['gnu-sed']['linked_keg'] = None
        self.run_script('remove-check', False)
        self.state['formulae']['gnu-sed']['linked_keg'] = '4.10'
        (self.work / 'exceptions.tsv').write_text('PORT\tACTION\tTARGET\tREASON\ngsed\tkeep\t-\tneeded\n')
        self.run_script('remove-check', False)
        self.assertEqual(self.installs(), [])

    def test_removal_success_logs_output_and_verifies_absence(self):
        """Un succès conserve la commande, les versions et la preuve de retrait."""
        self.approve_removal()
        self.execute_mock_removal()
        events = self.events()
        started = next(e for e in events if e['status'] == 'REMOVE_STARTED')
        self.assertEqual(started['command'][-3:], ['uninstall', 'gsed', '@4.10_0'])
        self.assertNotIn('-f', started['command'])
        self.assertIn('simulated removal output', Path(started['output']).read_text())
        removed = next(e for e in events if e['status'] == 'REMOVED')
        self.assertTrue(removed['verified_absent'])
        self.assertEqual(events[-1]['status'], 'SESSION_COMPLETE')
        self.assertNotIn('gsed', json.loads((self.root / 'state.json').read_text())['ports'])

    def test_removal_failure_stops_and_never_reports_success(self):
        """Un code de sortie non nul reste un échec avec sortie conservée."""
        self.approve_removal()
        self.state['fail_uninstall'] = True
        with self.assertRaises(RuntimeError):
            self.execute_mock_removal()
        events = self.events()
        self.assertNotIn('REMOVED', [e['status'] for e in events])
        self.assertEqual(next(e for e in events if e['status'] == 'COMMAND_EXITED')['returncode'], 5)
        self.assertEqual(events[-1]['status'], 'SESSION_FAILED')

    def test_removal_requires_registry_confirmation(self):
        """Un exit 0 ne suffit pas si le paquet reste dans le registre."""
        self.approve_removal()
        self.state['uninstall_no_effect'] = True
        with self.assertRaises(RuntimeError):
            self.execute_mock_removal()
        self.assertNotIn('REMOVED', [e['status'] for e in self.events()])
        self.assertTrue(next(e for e in self.events() if e['status'] == 'REMOVE_FAILED')['target_still_installed'])

    def test_removal_interruption_is_explicit(self):
        """Une interruption après lancement n'annonce jamais une absence d'effet."""
        self.approve_removal()
        with self.assertRaises(KeyboardInterrupt):
            self.execute_mock_removal(interrupt=True)
        self.assertEqual(self.events()[-1]['status'], 'INTERRUPTED_VERIFY_STATE')
        self.assertNotIn('REMOVED', [e['status'] for e in self.events()])


    def test_removal_validates_whole_batch_before_first_uninstall(self):
        """Un blocage sur le second port interdit le premier retrait aussi."""
        self.state['ports']['aaa'] = '1.0_0'
        self.state['formulae']['aaa'] = formula('aaa', installed=True)
        self.approve_removal('aaa\ngsed')
        self.state['dependents']['gsed'] = ['orphan']
        with self.assertRaises(RuntimeError):
            self.execute_mock_removal()
        self.assertEqual(self.installs(), [])
        self.assertNotIn('REMOVE_STARTED', [e['status'] for e in self.events()])

    def test_partial_removal_keeps_completed_results(self):
        """Un lot partiel conserve le succès initial et s'arrête au premier échec."""
        for name in ['aaa', 'zzz']:
            self.state['ports'][name] = '1.0_0'
            self.state['formulae'][name] = formula(name, installed=True)
        self.approve_removal('aaa\ngsed\nzzz')
        self.state['fail_uninstall_at'] = 'gsed'
        with self.assertRaises(RuntimeError):
            self.execute_mock_removal()
        removed = [e['port'] for e in self.events() if e['status'] == 'REMOVED']
        self.assertEqual(removed, ['aaa'])
        self.assertEqual([entry[2] for entry in self.installs()], ['aaa', 'gsed'])
        self.assertEqual(self.events()[-1]['status'], 'SESSION_FAILED')


    def test_prepare_creates_commented_selection_without_approval(self):
        """Préparer des noms lisibles sans les autoriser ni appeler un gestionnaire."""
        self.run_script('plan')
        before = (self.root / 'calls.jsonl').read_text()
        result = self.run_script('remove-prepare')
        selection = (self.work / 'approved-removals.txt').read_text()
        self.assertIn('# gsed\n', selection)
        self.assertTrue(all(not line.strip() or line.startswith('#') for line in selection.splitlines()))
        self.assertIn('gsed -> gnu-sed', result.stdout)
        self.assertIn('Requis par : orphan', (self.work / 'removal-review.txt').read_text())
        self.assertEqual((self.root / 'calls.jsonl').read_text(), before)
        self.run_script('remove-check', False)
        self.assertEqual(self.installs(), [])

    def test_prepare_fills_empty_file_and_preserves_existing_choices(self):
        """Un fichier vide reçoit un modèle ; les choix existants restent inchangés."""
        self.run_script('plan')
        selection = self.work / 'approved-removals.txt'
        selection.write_text('   \n')
        self.run_script('remove-prepare')
        self.assertIn('# gsed', selection.read_text())
        selection.write_text('# reviewed\ngsed\n')
        self.run_script('remove-prepare')
        self.assertEqual(selection.read_text(), '# reviewed\ngsed\n')

    def test_prepare_missing_plan_records_actionable_error(self):
        """Un dossier vidé demande de reconstruire le plan avec une erreur non vide."""
        result = self.run_script('remove-prepare', False)
        error = (self.work / 'last-error.log').read_text()
        self.assertIn('Plan absent', result.stderr)
        self.assertIn('dry-run', error)
        self.assertIn('Aucun nettoyage nécessaire', error)
        self.assertFalse((self.work / 'approved-removals.txt').exists())

    def test_empty_selection_records_error_in_both_logs(self):
        """La raison d'un arrêt avant toute commande figure aussi dans les diagnostics."""
        self.run_script('plan')
        (self.work / 'approved-removals.txt').write_text('# no selection\n')
        result = self.run_script('remove-check', False)
        self.assertIn('Aucun port sélectionné', result.stderr)
        self.assertIn('Le plan peut rester tel quel', result.stderr)
        self.assertIn('Aucun port sélectionné', (self.work / 'last-error.log').read_text())
        diagnostics = list((self.work / 'removal-logs').glob('*/diagnostics.log'))
        self.assertEqual(len(diagnostics), 1)
        self.assertIn('Aucun port sélectionné', diagnostics[0].read_text())
        self.assertEqual(self.installs(), [])

    def test_missing_selection_points_to_prepare(self):
        """Un fichier absent donne l'étape exacte au lieu d'imposer un nouveau plan."""
        self.run_script('plan')
        result = self.run_script('remove-check', False)
        self.assertIn('Sélection absente', result.stderr)
        self.assertIn('remove-prepare', (self.work / 'last-error.log').read_text())

    def test_prepare_explains_zero_candidates(self):
        """Une liste sans candidat reste un état expliqué, jamais une autorisation."""
        self.state['dependents']['gsed'] = ['orphan']
        self.run_script('plan')
        result = self.run_script('remove-prepare')
        self.assertIn('Aucun candidat', result.stdout)
        self.assertEqual((self.work / 'remove-candidates.txt').read_text(), '')
        self.assertTrue((self.work / 'approved-removals.txt').read_text().strip())


    def configure_path_replacement(self, extra_commands=()):
        """Créer de vrais fichiers/liens temporaires pour vérifier leur appartenance."""
        portbin = self.root / 'port-prefix' / 'bin'
        brewroot = self.root / 'brew-keg' / 'gnu-sed'
        pathbin = self.root / 'path-bin'
        for directory in [portbin, brewroot / 'bin', pathbin]:
            directory.mkdir(parents=True, exist_ok=True)
        contents = []
        for name in ['gsed', *extra_commands]:
            old = portbin / name
            old.write_text('#!/bin/sh\nexit 0\n')
            old.chmod(0o755)
            replacement = brewroot / 'bin' / name
            replacement.write_text('#!/bin/sh\nexit 0\n')
            replacement.chmod(0o755)
            (pathbin / name).symlink_to(replacement)
            contents.append(str(old))
        self.state['contents'] = {'gsed': contents}
        self.state['prefixes'] = {'gnu-sed': str(brewroot)}
        self.env['PATH'] = str(pathbin) + os.pathsep + os.environ['PATH']
        return brewroot, pathbin

    def test_auto_check_uses_path_without_uncommenting(self):
        """Ignorer le modèle manuel et vérifier toutes les commandes publiques."""
        self.configure_path_replacement(['gsed-test-helper'])
        self.run_script('plan')
        self.run_script('remove-prepare')
        manual = (self.work / 'approved-removals.txt').read_text()
        self.run_script(['remove-check', '--approved', 'gsed'])
        self.assertEqual((self.work / 'approved-removals.txt').read_text(), manual)
        self.assertIn('gsed\n', (self.work / 'auto-approved-removals.txt').read_text())
        self.assertIn('AUTO_APPROVED', [e['status'] for e in self.events()])
        self.assertEqual(self.installs(), [])

    def test_auto_rejects_wrong_formula_binary(self):
        """Un chemin existant hors de la formule attendue ne suffit pas."""
        _, pathbin = self.configure_path_replacement()
        other = self.root / 'other-binary'
        other.write_text('#!/bin/sh\nexit 0\n'); other.chmod(0o755)
        (pathbin / 'gsed').unlink(); (pathbin / 'gsed').symlink_to(other)
        self.run_script('plan')
        self.run_script(['remove-check', '--approved', 'gsed'])
        self.assertNotIn('AUTO_APPROVED', [e['status'] for e in self.events()])
        self.assertEqual(self.events()[-1]['status'], 'NO_ELIGIBLE_REMOVALS')

    def test_auto_rejects_missing_secondary_command(self):
        """Ne pas retirer un port si une de ses commandes disparaîtrait du PATH."""
        _, pathbin = self.configure_path_replacement(['gsed-test-helper'])
        (pathbin / 'gsed-test-helper').unlink()
        self.run_script('plan')
        self.run_script(['remove-check', '--approved', 'gsed'])
        self.assertNotIn('AUTO_APPROVED', [e['status'] for e in self.events()])

    def test_auto_retains_libraries_without_commands_and_dependents(self):
        """Le PATH ne remplace ni les bibliothèques ni les contrôles de dépendants."""
        self.run_script('plan')
        self.run_script(['remove-check', '--approved', 'gsed', 'bash'])
        self.assertNotIn('AUTO_APPROVED', [e['status'] for e in self.events()])
        self.assertEqual(self.installs(), [])

    def test_auto_removal_reviews_brew_after_uninstall(self):
        """Un succès confirme le registre et chaque commande après le retrait."""
        self.configure_path_replacement(['gsed-test-helper'])
        self.run_script('plan')
        self.execute_mock_removal(automatic=True, requested=['gsed'])
        statuses = [e['status'] for e in self.events()]
        self.assertIn('PATH_RECHECKED', statuses)
        self.assertIn('REMOVED', statuses)
        self.assertIn('POST_REMOVAL_PATH_OK', statuses)
        review = (self.work / 'last-removal-review.txt').read_text()
        self.assertIn('gsed PORT désinstallé', review)
        self.assertIn('which gsed ->', review)
        self.assertIn('BREW — OK', review)

    def test_auto_postcheck_failure_is_not_reported_as_success(self):
        """Signaler le retrait effectué si son contrôle final échoue."""
        brewroot, _ = self.configure_path_replacement()
        self.run_script('plan')
        self.state['remove_brew_command'] = str(brewroot / 'bin' / 'gsed')
        with self.assertRaises(RuntimeError):
            self.execute_mock_removal(automatic=True, requested=['gsed'])
        statuses = [e['status'] for e in self.events()]
        self.assertIn('REMOVED', statuses)
        self.assertIn('POST_REMOVAL_PATH_FAILED', statuses)
        self.assertNotIn('SESSION_COMPLETE', statuses)
        self.assertIn('ÉCHEC', (self.work / 'last-removal-review.txt').read_text())

    def test_approved_flag_rejected_for_install(self):
        """Ne pas étendre cette autorisation aux autres modes."""
        self.run_script(['install', '--approved'], False)


    def test_terminal_colors_auto_and_forced(self):
        """Colorer le terminal mais pas une capture, sauf demande explicite."""
        output = io.StringIO()
        with patch.dict(os.environ, {'MTB_COLOR': 'auto', 'TERM': 'xterm-256color'}, clear=True):
            MIGRATION.notice('Test réussi', 'OK', stream=output)
            self.assertNotIn('\x1b', output.getvalue())
            with patch.object(output, 'isatty', return_value=True):
                self.assertIn('\x1b[0;32m', MIGRATION.terminal_text('OK', 'OK', output))
        with patch.dict(os.environ, {'MTB_COLOR': 'always'}, clear=True):
            self.assertIn('\x1b', MIGRATION.terminal_text('PB', 'PB', output))

    def test_no_color_and_dumb_terminal(self):
        """Respecter NO_COLOR même en mode forcé, et TERM=dumb en mode automatique."""
        output = io.StringIO()
        for env in [{'MTB_COLOR': 'always', 'NO_COLOR': ''}, {'MTB_COLOR': 'never'},
                    {'MTB_COLOR': 'auto', 'TERM': 'dumb'}]:
            with patch.dict(os.environ, env, clear=True), patch.object(output, 'isatty', return_value=True):
                self.assertEqual(MIGRATION.terminal_text('plain', 'INFO', output), 'plain')

    def test_custom_shell_palette_and_plain_reports(self):
        """Charger colors.sh et décoder ses séquences littérales sans colorer les fichiers."""
        inc = Path(self.env['BASHRC_DIR']) / 'inc'
        inc.mkdir()
        (inc / 'colors.sh').write_text("export Green='\\e[38;5;123m'\nexport Orange='\\e[38;5;202m'\nexport Reset='\\e[0m'\n")
        self.env['MTB_COLOR'] = 'always'
        self.env.pop('NO_COLOR', None)
        result = self.run_script('plan')
        self.assertIn('\x1b[38;5;123m', result.stdout)
        self.assertIn('\x1b[38;5;202m', result.stdout)
        self.assertIn('[ OK ]', result.stdout)
        for name in ['report.txt', 'plan.tsv', 'warnings.log']:
            self.assertNotIn('\x1b', (self.work / name).read_text())

    def test_colored_errors_leave_plain_diagnostics(self):
        """Réserver le rouge au terminal et conserver l'erreur brute dans le journal."""
        self.env['MTB_COLOR'] = 'always'
        self.env.pop('NO_COLOR', None)
        self.run_script('plan')
        result = self.run_script('remove-check', False)
        self.assertIn('[ PB ]', result.stderr)
        self.assertIn('\x1b', result.stderr)
        self.assertNotIn('\x1b', (self.work / 'last-error.log').read_text())
        self.assertNotIn('\x1b', (self.work / 'last-removal-review.txt').read_text())

    def test_palette_rejects_non_style_escape_sequences(self):
        """Ignorer une valeur de palette qui contient autre chose que du style ANSI."""
        with patch.dict(os.environ, {'MTB_COLOR': 'always', 'MTB_COLOR_OK': '\x1b]0;title\a'}, clear=True):
            self.assertEqual(MIGRATION.terminal_color('OK', io.StringIO()), '\x1b[0;32m')


    def test_removed_port_in_stale_manual_selection_is_not_blocked(self):
        """Reproduire figlet : nouveau plan sans port, ancienne approbation toujours présente."""
        del self.state['ports']['gsed']
        self.run_script('plan')
        (self.work / 'approved-removals.txt').write_text('gsed\n')
        result = self.run_script('remove-check')
        self.assertIn('gsed : déjà absent de MacPorts', result.stdout)
        self.assertIn('Brew installé (4.10)', result.stdout)
        self.assertIn('ALREADY_ABSENT', [e['status'] for e in self.events()])
        self.assertEqual(self.installs(), [])

    def test_port_removed_after_plan_is_skipped(self):
        """Ne pas échouer si le registre change après le plan, dans le sens d'un retrait."""
        self.approve_removal()
        del self.state['ports']['gsed']
        self.run_script('remove-check')
        self.assertIn('ALREADY_ABSENT', [e['status'] for e in self.events()])
        self.assertEqual(self.installs(), [])

    def test_automatic_named_port_already_absent_is_noop(self):
        """Rendre une répétition de --approved sur un port retiré sans effet et explicite."""
        del self.state['ports']['gsed']
        self.run_script('plan')
        self.run_script(['remove-check', '--approved', 'gsed'])
        self.assertIn('ALREADY_ABSENT', [e['status'] for e in self.events()])
        self.assertEqual(self.installs(), [])

    def test_installed_port_missing_from_plan_is_still_blocked(self):
        """Ne pas assimiler un port nouvellement installé à un port déjà retiré."""
        self.run_script('plan')
        self.state['ports']['newport'] = '1.0_0'
        (self.work / 'approved-removals.txt').write_text('newport\n')
        result = self.run_script('remove-check', False)
        self.assertIn('encore installé mais absent du plan', result.stderr)
        self.assertEqual(self.installs(), [])

    def test_refresh_archives_and_invalidates_old_selections(self):
        """Un plan réussi invalide toutes les sélections et anciens résultats dérivés."""
        self.run_script('plan')
        names = ['approved-removals.txt', 'approved.txt', 'auto-approved-removals.txt',
                 'auto-removal-review.tsv', 'removal-review.txt', 'obsolete-cache.txt']
        for name in names:
            (self.work / name).write_text('old selection or cache\n')
        before = (self.work / 'Brewfile.before').read_bytes()
        self.run_script('plan')
        for name in names:
            self.assertFalse((self.work / name).exists(), name)
            snapshots = list((self.work / 'maintenance-logs').glob('*/before/' + name))
            self.assertEqual(len(snapshots), 1)
            self.assertEqual(snapshots[0].read_text(), 'old selection or cache\n')
        saved = list((self.work / 'maintenance-logs').glob('*/before/Brewfile.before'))
        self.assertEqual(saved[0].read_bytes(), before)
        self.assertTrue((self.work / 'plan.ready').exists())

    def test_clean_preserves_evidence_and_removes_work_files(self):
        """La purge laisse les preuves intactes et archive les entrées supprimées."""
        self.run_script('plan')
        protected = ['custom.before', 'custom.after', 'previous-error.txt', 'last-error.log', 'last-removal-review.txt', 'removals.jsonl']
        for name in protected:
            (self.work / name).write_text('proof: ' + name)
        logdir = self.work / 'removal-logs' / 'previous'
        logdir.mkdir(parents=True)
        (logdir / 'review.txt').write_text('old audit')
        (self.work / 'approved-removals.txt').write_text('gsed\n')
        (self.work / 'exceptions.tsv').write_text('user configuration')
        target = self.root / 'external.txt'
        target.write_text('external data')
        (self.work / 'external-link').symlink_to(target)
        self.run_script('clean')
        self.assertFalse((self.work / 'plan.ready').exists())
        self.assertFalse((self.work / 'approved-removals.txt').exists())
        self.assertFalse((self.work / 'exceptions.tsv').exists())
        self.assertFalse((self.work / 'external-link').exists())
        self.assertEqual(target.read_text(), 'external data')
        for name in protected:
            self.assertEqual((self.work / name).read_text(), 'proof: ' + name)
        self.assertEqual((logdir / 'review.txt').read_text(), 'old audit')
        self.assertTrue(list((self.work / 'maintenance-logs').glob('*/before/approved-removals.txt')))
        self.assertEqual(self.installs(), [])

    def test_clean_refuses_unrelated_directory(self):
        """Une surcharge WORKDIR sans marqueur ne permet pas une purge arbitraire."""
        (self.work / 'important.txt').write_text('keep')
        self.run_script('clean', False)
        self.assertEqual((self.work / 'important.txt').read_text(), 'keep')

    def test_deactivation_preserves_registry_and_checks_brew(self):
        """Désactiver, vérifier le registre et rendre une seconde demande sans effet."""
        self.configure_path_replacement()
        self.run_script('plan')
        result = self.run_script(['remove-check', '--deactivate', '--approved', 'gsed'])
        self.assertIn('deactivate gsed @4.10_0', result.stdout)
        self.execute_mock_removal(automatic=True, requested=['gsed'], deactivate=True)
        state = json.loads((self.root / 'state.json').read_text())
        self.assertEqual(state['ports']['gsed'], '4.10_0')
        self.assertIn('gsed', state['inactive'])
        self.assertIn('DEACTIVATED', [e['status'] for e in self.events()])
        self.assertIn('POST_REMOVAL_PATH_OK', [e['status'] for e in self.events()])
        self.assertNotIn('REMOVED', [e['status'] for e in self.events()])
        self.state = state
        self.run_script(['remove-check', '--approved', '--deactivate', 'gsed'])
        self.assertIn('ALREADY_INACTIVE', [e['status'] for e in self.events()])

    def test_deactivation_without_registry_change_fails(self):
        """Le code retour zéro ne suffit pas si le port demeure actif."""
        self.approve_removal()
        self.state['deactivate_no_effect'] = True
        with self.assertRaises(RuntimeError):
            self.execute_mock_removal(deactivate=True)
        self.assertNotIn('DEACTIVATED', [e['status'] for e in self.events()])

    def test_imagemagick_exception_survives_clean(self):
        """La conservation explicite reste intégrée après une purge des rapports."""
        self.state['ports']['ImageMagick'] = '7.0_0'
        self.state['formulae']['imagemagick'] = formula('imagemagick', '7.1', True)
        self.run_script('plan')
        self.assertEqual(self.rows()['ImageMagick']['STATUS'], 'KEEP_EXCEPTION')
        self.assertEqual(self.rows('exceptions.tsv')['ImageMagick']['ACTION'], 'keep')
        self.run_script('clean')
        self.run_script('plan')
        self.assertEqual(self.rows()['ImageMagick']['STATUS'], 'KEEP_EXCEPTION')

    def test_predictable_fuzzy_and_runtime_boundaries(self):
        """Normaliser les enveloppes sans mélanger les interpréteurs Python."""
        catalog = {'cffi', 'openssl@3', 'tcl-tk@8', 'gtk', 'python@3.13', 'python@3.14', 'xml-parser', 'qtbase'}
        for port, expected in [('py314-cffi', 'cffi'), ('p5.34-xml-parser', 'xml-parser'),
                               ('qt5-qtbase', 'qtbase'), ('openssl', 'openssl@3'), ('tcl8', 'tcl-tk@8'), ('gtk3', 'gtk')]:
            self.assertEqual(MIGRATION.fuzzy_suggestions([port], catalog)[0]['SUGGESTION'], expected)
        self.assertEqual(MIGRATION.mapped_formula('python39'), 'python@3.9')
        self.assertEqual(MIGRATION.mapped_formula('python310'), 'python@3.10')
        rows = MIGRATION.fuzzy_suggestions(['python314'], catalog)
        self.assertEqual([r['SUGGESTION'] for r in rows], ['python@3.14'])
        self.assertEqual(MIGRATION.fuzzy_suggestions(['python312'], catalog), [])
        self.assertEqual(len(MIGRATION.fuzzy_suggestions(['widget'], {f'widget@{i}' for i in range(20)})), 10)

    def test_python_modules_are_compared_per_interpreter(self):
        """Une distribution installée pour 3.13 ne satisfait jamais 3.14."""
        stage = self.root / 'python-stage'
        stage.mkdir()
        commands = MIGRATION.Commands(stage)
        metadata = {}
        for minor, packages in [(13, {'cffi': '2.0'}), (14, {})]:
            prefix = self.root / f'python{minor}'
            binary = prefix / 'bin' / f'python3.{minor}'
            binary.parent.mkdir(parents=True)
            payload = json.dumps({'version': [3, minor], 'packages': packages})
            binary.write_text("#!/bin/sh\nprintf '%s\\n' '" + payload + "'\n")
            binary.chmod(0o755)
            metadata[f'python@3.{minor}'] = formula(f'python@3.{minor}', f'3.{minor}.0', True)
        real_run = commands.run
        def probe(args, **kwargs):
            if args[:2] == ['brew', '--prefix']:
                return str(self.root / ('python' + args[2].split('.')[-1]))
            return real_run(args, **kwargs)
        with patch.object(commands, 'run', side_effect=probe), contextlib.redirect_stdout(io.StringIO()):
            MIGRATION.python_diagnostics(commands, 'brew', {'python313': '3.13.0_0', 'python314': '3.14.0_0',
                                         'py313-cffi': '2.0_0', 'py314-cffi': '2.0_0'}, set(metadata), metadata, {})
        rows = MIGRATION.read_tsv(stage / 'python-dependencies.tsv')
        self.assertEqual([(r['BREW_RUNTIME'], r['STATUS']) for r in rows],
                         [('python@3.13', 'PRESENT'), ('python@3.14', 'MISSING_OR_RENAMED')])

    def test_output_paths_and_compact_colored_help(self):
        """Qualifier les liens tronqués et limiter l'aide même avec les couleurs."""
        result = self.run_script('plan')
        self.assertIn(str(self.work / 'report.txt'), result.stdout)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(MIGRATION.output_paths('report.txt / plan.tsv'),
                             '~/.macports-to-brew/report.txt / ~/.macports-to-brew/plan.tsv')
            self.assertEqual(MIGRATION.output_paths('voir exceptions.tsv. Puis warnings.log.'),
                             'voir ~/.macports-to-brew/exceptions.tsv. Puis ~/.macports-to-brew/warnings.log.')
        self.env['MTB_COLOR'] = 'always'
        self.env.pop('NO_COLOR', None)
        result = self.run_script('--help')
        self.assertLessEqual(len(result.stdout.splitlines()), 58)
        self.assertIn('\x1b[', result.stdout)

    def test_direct_install_uses_normal_links_and_skips_installed(self):
        """Installer sans plan ni approbation manuelle, ignorer une formule présente."""
        self.run_script(['install', 'fresh', 'gnu-sed'])
        self.assertEqual(self.installs(), [['brew', 'install', '--formula', 'fresh']])
        rows = MIGRATION.read_tsv(self.work / 'last-install-report.tsv')
        self.assertEqual([r['STATUS'] for r in rows], ['INSTALLED', 'ALREADY_INSTALLED'])

    def test_automatic_install_and_partial_failure(self):
        """Continuer les installations après un échec et journaliser chaque résultat."""
        self.run_script('plan')
        self.run_script(['install', '--approved'])
        self.assertEqual(self.installs(), [['brew', 'install', '--formula', 'fresh']])
        self.state['fail_install_at'] = 'fresh'
        self.state['formulae']['z-last'] = formula('z-last')
        self.run_script(['install', 'fresh', 'z-last'], success=False)
        rows = MIGRATION.read_tsv(self.work / 'last-install-report.tsv')
        self.assertEqual([r['STATUS'] for r in rows], ['FAILED', 'INSTALLED'])
        self.assertTrue((self.work / 'installations.jsonl').read_text().strip())

    def test_install_noninteractive_and_error_cause_are_preserved(self):
        """Fermer stdin, désactiver ask et enregistrer stderr malgré la poursuite."""
        self.state['verify_noninteractive'] = True
        self.env['HOMEBREW_ASK'] = '1'
        self.state['fail_install_at'] = 'fresh'
        self.state['install_error'] = 'Error: fresh: Cannot install because conflicting formulae are installed.\n  other: because both install a binary'
        self.state['formulae']['z-last'] = formula('z-last')
        result = self.run_script(['install', 'fresh', 'z-last'], success=False)
        self.assertEqual(result.returncode, 2)
        rows = MIGRATION.read_tsv(self.work / 'last-install-report.tsv')
        self.assertEqual([r['STATUS'] for r in rows], ['FAILED', 'INSTALLED'])
        self.assertEqual(rows[0]['REASON_CODE'], 'FORMULA_CONFLICT')
        self.assertIn('both install a binary', rows[0]['DETAIL'])
        self.assertIn('both install a binary', (self.work / 'last-error.log').read_text())
        self.assertIn('both install a binary', Path(rows[0]['LOG']).read_text())

    def test_os_and_conflicts_are_detected_before_install(self):
        """Écarter les exigences impossibles et les conflits sans bloquer la suite."""
        foreign = 'linux' if MIGRATION.sys.platform != 'linux' else 'macos'
        self.state['formulae']['os-only'] = formula('os-only', requirements=[{'name': foreign, 'contexts': [], 'specs': ['stable']}])
        self.state['formulae']['conflicting'] = formula('conflicting', conflicts_with=['gnu-sed'], conflicts_with_reasons=['shared executable'])
        result = self.run_script(['install', 'os-only', 'conflicting', 'fresh'], success=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.installs(), [['brew', 'install', '--formula', 'fresh']])
        rows = {r['FORMULA']: r for r in MIGRATION.read_tsv(self.work / 'last-install-report.tsv')}
        self.assertEqual(rows['os-only']['REASON_CODE'], 'OS_INCOMPATIBLE')
        self.assertIn('gnu-sed: shared executable', rows['conflicting']['DETAIL'])
        self.assertIn('système courant', (self.work / 'last-error.log').read_text())

    def test_install_timeout_continues_next_formula(self):
        """Un processus bloqué est borné et ne supprime pas le résultat suivant."""
        self.state['hang_install_at'] = 'fresh'
        self.state['formulae']['z-last'] = formula('z-last')
        self.env['INSTALL_TIMEOUT'] = '1'
        self.run_script(['install', 'fresh', 'z-last'], success=False)
        rows = MIGRATION.read_tsv(self.work / 'last-install-report.tsv')
        self.assertEqual(rows[0]['RETURN_CODE'], '124')
        self.assertEqual(rows[0]['REASON_CODE'], 'TIMEOUT')
        self.assertEqual(rows[1]['STATUS'], 'INSTALLED')

    def test_then_check_refreshes_plan_after_partial_install(self):
        """Poursuivre après un échec partiel, intégrer les succès, simuler uniquement."""
        self.state['ports']['z-last'] = '1.0_0'
        self.state['formulae']['z-last'] = formula('z-last')
        self.run_script('plan')
        self.state['fail_install_at'] = 'fresh'
        result = self.run_script(['install', '--approved', '--then-check'], success=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn('SUITE DU LOT', result.stdout)
        self.assertIn('SIMULATION DES RETRAITS', result.stdout)
        self.assertEqual(self.rows()['z-last']['STATUS'], 'ALREADY_INSTALLED')
        self.assertTrue((self.work / 'auto-removal-review.txt').exists())
        self.assertIn('simulated installation failure', (self.work / 'last-error.log').read_text())
        calls = list(map(json.loads, (self.root / 'calls.jsonl').read_text().splitlines()))
        self.assertFalse(any(c[1] in ('uninstall', 'deactivate') for c in calls))

    def test_then_check_stops_on_fatal_selection_error(self):
        """Ne jamais poursuivre une sélection invalide ou un plan absent."""
        result = self.run_script(['install', '--approved', '--then-check'], success=False)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn('SUITE DU LOT', result.stdout)
        self.assertFalse((self.work / 'auto-removal-review.tsv').exists())

    def test_skipped_detail_names_dependents_and_path_not_checked(self):
        """Expliquer les quatre blocages curl plutôt que d'afficher leurs codes seuls."""
        self.state['ports']['curl'] = '8.0_0+ssl'
        self.state['formulae']['curl'] = formula('curl', '8.1', True, keg_only=True)
        self.state['formulae']['curl']['linked_keg'] = None
        self.state['dependents']['curl'] = ['orphan']
        self.run_script('plan')
        result = self.run_script(['remove-check', '--approved', '--deactivate', '--details', 'curl'])
        rows = self.rows('auto-removal-review.tsv')
        self.assertEqual(rows['curl']['PATH_CHECK'], 'NOT_CHECKED_BLOCKED_BY_PLAN')
        self.assertIn('keg-only', rows['curl']['REASON'])
        self.assertIn('8.0_0+ssl', rows['curl']['REASON'])
        self.assertIn('Dépendants MacPorts installés : orphan', result.stdout)
        self.assertIn('Nécessaire aux ports conservés : orphan', result.stdout)
        self.assertEqual(len(rows['curl']['REASON_CODES'].split(';')), 4)
        self.assertIn('AUTO_APPROVED signifie admissible', (self.work / 'auto-removal-review.txt').read_text())
        self.assertFalse(self.installs())

    def test_manual_install_failure_also_continues(self):
        """Le mode historique partage la journalisation et poursuit après un échec Brew."""
        self.state['ports']['z-last'] = '1.0_0'
        self.state['formulae']['z-last'] = formula('z-last')
        self.run_script('plan')
        (self.work / 'approved.txt').write_text('fresh\nz-last\n')
        self.state['fail_install_at'] = 'fresh'
        result = self.run_script('install', success=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.installs()[-1], ['brew', 'install', '--formula', '--skip-link', 'z-last'])
        self.assertIn('simulated installation failure', (self.work / 'last-error.log').read_text())


if __name__ == '__main__':
    unittest.main()
