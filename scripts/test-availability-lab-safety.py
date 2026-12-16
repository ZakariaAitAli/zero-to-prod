#!/usr/bin/env python3
"""Ensure a recovery rehearsal never defaults to volume destruction, and that the experiment harness
refuses to report success unless every safety and acceptance check passed, including under python -O.

The harness tests run the real tools/availability-lab-experiments main() against a mocked lab (no Docker,
network or destructive step): its control flow, not only its helpers, is exercised.
"""
import contextlib
import copy
import importlib.machinery
import importlib.util
import io
import json
import re
import runpy
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

TOOL = Path(__file__).resolve().parents[1] / 'tools/availability-lab-experiments'

module = runpy.run_path(str(TOOL))
parse_args = module['parse_args']
validate = module['validate_primary_storage']
PROJECT = module['PROJECT']


class SafetyTests(unittest.TestCase):
    def test_default_preserves_primary(self):
        self.assertFalse(parse_args(['new-report']).destroy_primary_volume)

    def test_destruction_requires_explicit_option(self):
        self.assertTrue(parse_args(['new-report', '--destroy-primary-volume']).destroy_primary_volume)

    def test_primary_storage_fencing_and_ownership(self):
        original = {'State': {'Running': False}, 'Config': {'Labels': {'com.docker.compose.project': PROJECT}},
                    'Mounts': [{'Type': 'volume', 'Destination': '/var/lib/postgresql', 'Name': PROJECT + '_postgres_data'}]}
        volume = {'Name': PROJECT + '_postgres_data', 'Labels': {'com.docker.compose.project': PROJECT}}
        self.assertEqual(validate(original, volume), volume['Name'])
        cases = []
        running = copy.deepcopy(original); running['State']['Running'] = True
        cases.append((running, volume))
        foreign = copy.deepcopy(original); foreign['Config']['Labels']['com.docker.compose.project'] = 'another-project'
        cases.append((foreign, volume))
        bind = copy.deepcopy(original); bind['Mounts'][0]['Type'] = 'bind'
        cases.append((bind, volume))
        ambiguous = copy.deepcopy(original); ambiguous['Mounts'] *= 2
        cases.append((ambiguous, volume))
        cases.append((original, {**volume, 'Name': 'unrelated-data'}))
        cases.append((original, {**volume, 'Labels': {}}))
        for container, storage in cases:
            with self.subTest(container=container, storage=storage):
                with self.assertRaises(RuntimeError):
                    validate(container, storage)


def load_tool():
    loader = importlib.machinery.SourceFileLoader('availability_lab_experiments', str(TOOL))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    tool = importlib.util.module_from_spec(spec)
    loader.exec_module(tool)
    return tool


class FakeClock:
    """Deterministic time: sleeping advances it, so timeouts and RTO limits are exercised without waiting."""
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeLab:
    """In-memory stand-in for the availability lab. Every attribute below is a switch for one failure."""
    def __init__(self, tool, root):
        self.tool = tool
        self.project = tool.PROJECT
        self.state = Path(root) / 'state'
        self.output = Path(root) / 'report'
        self.state.mkdir()
        (self.state / '.ha-lab-owned').write_text(self.project + '\n')
        (self.state / 'proxies.conf').write_text('upstream { server postgres:5432 resolve; }\n')
        self.clock = FakeClock()
        self.system_id = '7000000000000000001'
        self.running = {}
        self.promoted = False
        self.replay_paused = False
        self.calls = []        # (kind, detail) for every docker/compose/sql interaction
        self.advance = []      # (substring, seconds): moves the fake clock when a matching call happens
        self.answers = {}      # (service, substring) -> forced SQL answer
        self.backups = '3'
        self.quorum_members = ['rabbit@rabbitmq', 'rabbit@rabbit2', 'rabbit@rabbit3']
        self.recover_mounts = [{'Type': 'volume', 'Name': self.project + '_recover_data', 'Destination': '/var/lib/postgresql'}]
        self.primary_mounts = [{'Type': 'volume', 'Name': self.project + '_postgres_data', 'Destination': '/var/lib/postgresql'}]
        self.unstoppable = set()
        self.cleanup_error = None   # raised by the mandatory final `compose ... stop`
        self.volume_labels = {'com.docker.compose.project': self.project}
        self.foreign = set()
        self.job = 0

    def tick(self, text):
        for needle, seconds in self.advance:
            if needle in text:
                self.clock.now += seconds

    def sql(self, service, query):
        self.calls.append(('sql', service + ': ' + query))
        self.tick(service + ' ' + query)
        for (svc, needle), answer in self.answers.items():
            if svc == service and needle in query:
                return answer
        if 'pg_control_system' in query:
            return self.system_id
        if 'pg_promote' in query:
            self.promoted = True
            return 't'
        if 'pg_wal_replay_pause' in query:
            self.replay_paused = True
        if 'pg_wal_replay_resume' in query:
            self.replay_paused = False
        if 'pg_is_in_recovery' in query:
            return 'f' if service == 'pg-recover' or self.promoted else 't'
        if 'outbox_messages' in query and 'IS NOT NULL' in query:
            return str(len(re.search(r'IN \(([^)]*)\)', query).group(1).split(',')))
        if 'published_at IS NULL' in query:
            return 't'
        if 'committed_at FROM' in query:
            return '2026-12-12 12:00:00+00'
        if 'pg_walfile_name' in query:
            return '000000010000000000000007'
        if service == 'pg-standby' and "name='async_gap'" in query:
            return '0' if self.replay_paused else '1'
        if service == 'pg-standby' and "name='after_target'" in query:
            return '1'
        if service == 'pg-recover':
            if "name='before_target'" in query:
                return '1'
            if 'after_target' in query or 'processing_jobs WHERE id=' in query:
                return '0'
        return ''

    def compose(self, *args):
        self.calls.append(('compose', ' '.join(args)))
        if args and args[-1] == 'stop' and self.cleanup_error is not None:
            raise self.cleanup_error
        self.tick(' '.join(args))
        if args[:3] == ('exec', '-T', 'backup'):
            return self.backups
        if 'printf ready' in args[-1]:
            return 'ready'
        if 'test -s' in args[-1]:
            return 'archived'
        return ''

    def inspect(self, name):
        service = name[len(self.project) + 1:-2]
        mounts = self.primary_mounts if service == 'postgres' else self.recover_mounts if service == 'pg-recover' else []
        project = 'another-project' if service in self.foreign else self.project
        return {'State': {'Running': self.running.get(name, True), 'Health': {'Status': 'healthy'}},
                'Config': {'Labels': {'com.docker.compose.project': project}}, 'Mounts': mounts}

    def request(self, path, method='GET', body=None):
        if path == '/items' and method == 'POST':
            return 201, {'id': 1}
        if path.endswith('/process'):
            self.job += 1
            return 202, {'id': self.job}
        if path.startswith('/processing-jobs/'):
            return 200, {'state': 'succeeded'}
        return 200, [] if path == '/items' else {}

    def check_output(self, command, **kwargs):
        self.calls.append(('check_output', ' '.join(command)))
        if command[:2] == ['git', 'rev-parse']:
            return 'f' * 40 + '\n'
        if command[:3] == ['docker', 'volume', 'inspect']:
            return json.dumps([{'Name': command[3], 'Labels': self.volume_labels}])
        raise AssertionError('unexpected command ' + ' '.join(command))

    def run(self, command, **kwargs):
        self.calls.append(('run', ' '.join(command)))
        if command[:2] in (['docker', 'kill'], ['docker', 'stop']):
            name = command[-1]
            if name not in self.unstoppable:
                self.running[name] = False
        return types.SimpleNamespace(returncode=0)

    def queries(self, needle):
        return [detail for kind, detail in self.calls if needle in detail]


class Outcome:
    def __init__(self, error, summary, results, lab):
        self.error, self.summary, self.results, self.lab = error, summary, results, lab

    @property
    def succeeded(self):
        return self.error is None and bool(self.summary) and self.summary.get('all_assertions_passed') is True


def run_harness(setup=None, destroy=False):
    """Run the real main() against a FakeLab; never raises: the outcome says what happened."""
    with tempfile.TemporaryDirectory() as root:
        tool = load_tool()
        lab = FakeLab(tool, root)
        if setup:
            setup(lab)
        patches = [mock.patch.object(tool, 'STATE', lab.state), mock.patch.object(tool, 'compose', lab.compose),
                   mock.patch.object(tool, 'sql', lab.sql), mock.patch.object(tool, 'inspect', lab.inspect),
                   mock.patch.object(tool, 'request', lab.request), mock.patch.object(tool, 'time', lab.clock),
                   mock.patch.object(tool, 'rabbit', lambda path: [{'running': True}] * 3),
                   mock.patch.object(tool, 'quorum', lambda: {'members': lab.quorum_members, 'leader': lab.quorum_members[0]}),
                   mock.patch.object(tool, 'subprocess', types.SimpleNamespace(
                       check_output=lab.check_output, run=lab.run, CalledProcessError=subprocess.CalledProcessError,
                       DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE)),
                   mock.patch.object(sys, 'argv', ['availability-lab-experiments', str(lab.output)] + (['--destroy-primary-volume'] if destroy else []))]
        error = None
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            try:
                tool.main()
            except BaseException as caught:  # the harness must report any refusal, including SystemExit
                error = caught
        summary = results = None
        if (lab.output / 'summary.json').exists():
            summary = json.loads((lab.output / 'summary.json').read_text())
        if (lab.output / 'results.json').exists():
            results = [check['name'] for check in json.loads((lab.output / 'results.json').read_text())]
        return Outcome(error, summary, results, lab)


class HarnessControlFlowTests(unittest.TestCase):
    def refused(self, outcome, *, before_docker=False):
        self.assertIsNotNone(outcome.error, 'the harness completed although a check should have failed')
        self.assertFalse(outcome.succeeded)
        if outcome.summary is not None:
            self.assertIs(outcome.summary.get('all_assertions_passed'), False)
        for final in ('preserved-primary-pitr', 'destructive-primary-volume-pitr'):
            self.assertNotIn(final, outcome.results or [])
        if before_docker:
            self.assertEqual(outcome.lab.calls, [], 'a docker, compose or SQL call ran before the check')

    def test_all_checks_pass_and_report_every_experiment(self):
        outcome = run_harness()
        self.assertIsNone(outcome.error)
        self.assertTrue(outcome.succeeded)
        self.assertEqual(len(outcome.results), 7)
        self.assertEqual(outcome.results[-1], 'preserved-primary-pitr')
        self.assertTrue(outcome.lab.promoted, 'promotion must run: a side effect may never live inside a stripped check')
        self.assertFalse(outcome.lab.queries('volume rm'))

    def test_invalid_lab_ownership_refuses_before_touching_docker(self):
        for content in ('another-project\n', '', 'zero-to-prod-availability-lab-other\n'):
            with self.subTest(content=content):
                self.refused(run_harness(lambda lab: (lab.state / '.ha-lab-owned').write_text(content)), before_docker=True)

    def test_missing_ownership_marker_refuses_before_touching_docker(self):
        self.refused(run_harness(lambda lab: (lab.state / '.ha-lab-owned').unlink()), before_docker=True)

    def test_active_failover_marker_refuses_before_touching_docker(self):
        self.refused(run_harness(lambda lab: (lab.state / '.ha-failover-active').write_text('promoted\n')), before_docker=True)

    def test_database_identity_mismatch_between_primary_and_standby(self):
        self.refused(run_harness(lambda lab: lab.answers.update({('pg-standby', 'pg_control_system'): 'other-identity'})))

    def test_standby_not_in_recovery_at_start(self):
        self.refused(run_harness(lambda lab: lab.answers.update({('pg-standby', 'SELECT pg_is_in_recovery()'): 'f'})))

    def test_quorum_and_backup_prerequisites(self):
        for label, setup in [('two quorum members', lambda lab: setattr(lab, 'quorum_members', lab.quorum_members[:2])),
                             ('one backup generation', lambda lab: setattr(lab, 'backups', '1')),
                             ('retention exceeded', lambda lab: setattr(lab, 'backups', '4'))]:
            with self.subTest(label):
                self.refused(run_harness(setup))

    def test_primary_still_running_after_stop_is_not_promoted_over(self):
        outcome = run_harness(lambda lab: lab.unstoppable.add(lab.project + '-postgres-1'))
        self.refused(outcome)
        self.assertFalse(outcome.lab.promoted, 'the standby was promoted although the old primary was not fenced')

    def test_failed_promotion_is_a_failure(self):
        self.refused(run_harness(lambda lab: lab.answers.update({('pg-standby', 'pg_promote'): 'f'})))

    def test_restore_verification_failures(self):
        cases = {
            'before-target marker missing after restore': {('pg-recover', "name='before_target'"): '0'},
            'later marker survived the restore': {('pg-recover', "name IN ('after_target','async_gap')"): '1'},
            'post-failover job survived the restore': {('pg-recover', 'processing_jobs WHERE id='): '1'},
            'restored system identifier differs': {('pg-recover', 'pg_control_system'): 'restored-from-somewhere-else'},
            'restored cluster stays in recovery': {('pg-recover', 'SELECT pg_is_in_recovery()'): 't'},
        }
        for label, answers in cases.items():
            with self.subTest(label):
                self.refused(run_harness(lambda lab, answers=answers: lab.answers.update(answers)))

    def test_rto_thresholds(self):
        cases = {'quorum leader loss over 60 s': ('start worker', 61), 'promotion over 120 s': ('pg_promote', 121),
                 'restore over 600 s': ('up -d --no-deps --wait pg-recover', 601)}
        for label, advance in cases.items():
            with self.subTest(label):
                self.refused(run_harness(lambda lab, advance=advance: lab.advance.append(advance)))

    def test_restore_mounting_a_backup_or_primary_volume_is_refused(self):
        for name in ('_backups', '_wal_archive', '_standby_data', '_postgres_data'):
            with self.subTest(name):
                self.refused(run_harness(lambda lab, name=name: setattr(lab, 'recover_mounts', [
                    {'Type': 'volume', 'Name': lab.project + name, 'Destination': '/x'}])))

    def test_storage_safety_blocks_destruction(self):
        cases = {'primary still running': lambda lab: lab.running.update({lab.project + '-postgres-1': True}) or lab.unstoppable.add(lab.project + '-postgres-1'),
                 'foreign primary volume': lambda lab: setattr(lab, 'volume_labels', {}),
                 'ambiguous primary mounts': lambda lab: setattr(lab, 'primary_mounts', lab.primary_mounts * 2),
                 'unexpected volume name': lambda lab: setattr(lab, 'primary_mounts', [{'Type': 'volume', 'Name': 'unrelated', 'Destination': '/var/lib/postgresql'}])}
        for label, setup in cases.items():
            with self.subTest(label):
                outcome = run_harness(setup, destroy=True)
                self.refused(outcome)
                self.assertFalse(outcome.lab.queries('volume rm'), 'a volume was removed after a failed safety check')
                self.assertFalse(outcome.lab.queries('rm -f postgres'))

    def test_destruction_removes_exactly_the_verified_volume_and_only_when_requested(self):
        outcome = run_harness(destroy=True)
        self.assertTrue(outcome.succeeded)
        self.assertEqual(outcome.lab.queries('volume rm'), ['docker volume rm ' + outcome.lab.project + '_postgres_data'])
        self.assertEqual(outcome.results[-1], 'destructive-primary-volume-pitr')
        self.assertFalse(run_harness().lab.queries('volume rm'))

    # ---- iteration 2: success evidence is finalized only after mandatory cleanup succeeds ----
    def cleanup_calls(self, outcome):
        return [q for k, q in outcome.lab.calls if k == 'compose' and q.endswith('--profile tools stop')]

    def test_cleanup_runs_once_and_success_is_written_only_after_it(self):
        outcome = run_harness()
        self.assertTrue(outcome.succeeded)
        self.assertEqual(len(self.cleanup_calls(outcome)), 1)
        self.assertIn('stopped', outcome.summary['cleanup'])

    def test_cleanup_failure_after_successful_experiments_is_a_failed_run(self):
        outcome = run_harness(lambda lab: setattr(lab, 'cleanup_error', RuntimeError('compose stop failed')))
        self.assertEqual(len(outcome.results), 7, 'every experiment itself passed')
        self.assertIsNotNone(outcome.error, 'the process must exit nonzero (an exception escapes main)')
        self.assertIn('cleanup failed', str(outcome.error))
        self.assertFalse(outcome.succeeded)
        self.assertIs(outcome.summary['all_assertions_passed'], False)
        self.assertIn('compose stop failed', outcome.summary['cleanup_failed_with'])
        self.assertTrue(outcome.summary['cleanup'].startswith('FAILED'))
        self.assertNotIn('stopped', outcome.summary['cleanup'].split(';')[0].replace('FAILED', ''))
        self.assertNotIn('all lab containers stopped', json.dumps(outcome.summary))

    def test_combined_experiment_and_cleanup_failure_preserves_the_original_failure(self):
        def setup(lab):
            lab.unstoppable.add(lab.project + '-postgres-1')
            lab.cleanup_error = RuntimeError('compose stop failed')
        outcome = run_harness(setup)
        self.assertIsNotNone(outcome.error)
        self.assertNotIn('cleanup failed after successful', str(outcome.error))
        self.assertIsInstance(outcome.error, outcome.lab.tool.AcceptanceFailure)
        notes = getattr(outcome.error, '__notes__', [])
        self.assertTrue(any('compose stop failed' in note for note in notes), notes)
        self.assertIs(outcome.summary['all_assertions_passed'], False)
        self.assertIn('failed_with', outcome.summary)
        self.assertIn('primary', outcome.summary['failed_with'].lower() + outcome.summary['failed_with'])
        self.assertIn('compose stop failed', outcome.summary['cleanup_failed_with'])
        self.assertTrue(outcome.summary['cleanup'].startswith('FAILED'))

    def test_experiment_failure_with_successful_cleanup_reports_cleanup_done(self):
        outcome = run_harness(lambda lab: lab.unstoppable.add(lab.project + '-postgres-1'))
        self.assertIs(outcome.summary['all_assertions_passed'], False)
        self.assertEqual(outcome.summary['cleanup'], 'stopped')
        self.assertEqual(len(self.cleanup_calls(outcome)), 1)

    def test_refusal_before_touching_the_lab_does_not_claim_or_attempt_cleanup(self):
        outcome = run_harness(lambda lab: (lab.state / '.ha-lab-owned').write_text('another-project\n'))
        self.assertEqual(outcome.lab.calls, [])
        self.assertIs(outcome.summary['all_assertions_passed'], False)
        self.assertIn('not attempted', outcome.summary['cleanup'])

    def test_a_non_success_summary_exists_before_any_experiment_runs(self):
        seen = []
        def setup(lab):
            original = lab.compose
            def spy(*args):
                if not seen:
                    seen.append(json.loads((lab.output / 'summary.json').read_text()))
                return original(*args)
            lab.compose = spy
        outcome = run_harness(setup)
        self.assertTrue(outcome.succeeded)
        self.assertEqual(len(seen), 1)
        self.assertIs(seen[0]['all_assertions_passed'], False)   # a crashed or killed run leaves this, never success

    def test_no_success_document_exists_while_cleanup_is_running(self):
        seen = []
        def setup(lab):
            original = lab.compose
            def spy(*args):
                if args and args[-1] == 'stop':
                    seen.append(json.loads((lab.output / 'summary.json').read_text()))
                return original(*args)
            lab.compose = spy
        outcome = run_harness(setup)
        self.assertTrue(outcome.succeeded)
        self.assertEqual(len(seen), 1)
        self.assertIs(seen[0]['all_assertions_passed'], False, 'success was finalized before the mandatory cleanup finished')

    def test_interrupt_during_experiments_never_leaves_success_and_still_cleans_up(self):
        def setup(lab):
            original = lab.sql
            lab.sql = lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()) if len(lab.calls) > 5 else original(*a, **k)
        outcome = run_harness(setup)
        self.assertIsInstance(outcome.error, KeyboardInterrupt)
        self.assertIs(outcome.summary['all_assertions_passed'], False)
        self.assertEqual(outcome.summary['cleanup'], 'stopped')

    def test_tool_contains_no_assert_statements(self):
        import ast
        tree = ast.parse(TOOL.read_text())
        self.assertEqual([node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)], [])

    def test_suite_passes_under_optimized_python(self):
        if sys.flags.optimize:
            self.skipTest('already running optimized')
        for flag in ('-O', '-OO'):
            with self.subTest(flag):
                result = subprocess.run([sys.executable, flag, str(Path(__file__).resolve())], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr[-2000:])


if __name__ == '__main__':
    unittest.main()
