#!/usr/bin/env python3
"""Regression cases for missing evidence and operations SLO denominators."""
import json
import subprocess
import sys
import tempfile
import runpy
import unittest
from pathlib import Path

summarize = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'tools/operations-lab-report'))['summarize']


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.rows = [{'start': 100, 'status': 200, 'seconds': .01},
                     {'start': 101, 'status': 429, 'seconds': .02},
                     {'start': 102, 'status': 0, 'seconds': 3}]
        self.incidents = [{'service': 'api', 'fault_unix': 1, 'notification_unix': 2,
                           'script_ack_unix': 3, 'business_recovered_unix': 4,
                           'resolved_notification_unix': 5}]
        self.incidents = [{**self.incidents[0], 'service': name} for name in ('api', 'postgres', 'rabbitmq', 'worker')]
        self.samples = [{'unix': t, 'containers': [{'CPUPerc': '50%', 'MemUsage': '1GiB / 2GiB'}]} for t in (100, 110)]
        self.bounds = (100, 110)
        self.db = {'jobs': 4, 'succeeded': 2, 'fresh': 1, 'accepted': 2}

    def report(self):
        return summarize(self.rows, self.incidents, self.samples, self.db, self.bounds)

    def test_separates_availability_from_success(self):
        result = self.report()
        self.assertEqual(result['observed_request_availability'], 2/3)
        self.assertEqual(result['successful_response_ratio'], 1/3)
        self.assertFalse(result['run_slo_comparison']['request_availability']['meets_target_in_run'])

    def test_freshness_distinguishes_completions_and_unfinished_work(self):
        result = self.report()
        self.assertEqual(result['observed_completed_within_30s_ratio'], .5)
        self.assertEqual(result['accepted_work_completed_within_30s_ratio'], .25)

    def test_empty_requests_and_jobs_are_unknown(self):
        self.rows = []
        self.db = {'jobs': 0, 'succeeded': 0, 'fresh': 0, 'accepted': 0}
        result = self.report()
        self.assertIsNone(result['observed_request_availability'])
        self.assertIsNone(result['resource_estimates']['cpu_seconds_per_1000_succeeded'])
        self.assertFalse(result['evidence_complete'])

    def test_incomplete_incident_is_retained(self):
        del self.incidents[0]['business_recovered_unix']
        result = self.report()
        self.assertFalse(result['evidence_complete'])
        self.assertEqual(len(result['incomplete_incidents']), 1)

    def test_missing_drill_is_incomplete(self):
        self.incidents.pop()
        self.assertFalse(self.report()['evidence_complete'])

    def test_no_incidents_is_incomplete(self):
        self.incidents = []
        self.assertFalse(self.report()['evidence_complete'])

    def test_out_of_order_timing_is_not_reported_as_recovery(self):
        self.incidents[0]['notification_unix'] = 20
        self.assertEqual(len(self.report()['incidents']), 3)

    def test_missing_resource_samples_are_unknown(self):
        self.samples[0]['containers'] = []
        result = self.report()
        self.assertIsNone(result['resource_estimates']['cpu_core_seconds'])
        self.assertFalse(result['evidence_complete'])

    def test_resource_gaps_are_excluded(self):
        self.samples[1]['unix'] = 100
        self.assertIsNone(self.report()['resource_estimates']['mean_cpu_cores'])

    def test_sample_integral(self):
        result = self.report()['resource_estimates']
        self.assertEqual(result['cpu_core_seconds'], 5)
        self.assertEqual(result['mean_memory_gib'], 1)

    def test_rejects_inconsistent_job_counts(self):
        self.db['fresh'] = 5
        with self.assertRaises(ValueError):
            self.report()

    def test_rejects_nonfinite_resource_values(self):
        self.samples[0]['containers'][0]['CPUPerc'] = 'NaN%'
        with self.assertRaises(ValueError):
            self.report()

    def test_cli_cost_records_supplied_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, value in [('requests', self.rows), ('incidents', self.incidents),
                                ('resources', self.samples), ('database', self.db),
                                ('summary', {'collection_errors': [], 'traffic_start_unix': 100, 'traffic_stopped_unix': 110})]:
                (root / (name + '.json')).write_text(json.dumps(value))
            command = [sys.executable, str(Path(__file__).resolve().parents[1] / 'tools/operations-lab-report'), directory]
            result = subprocess.run(command + ['--cpu-core-hour-price', '1', '--gib-hour-price', '2'], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertAlmostEqual(report['modeled_usage_cost']['amount'], 25/3600)
            result = subprocess.run(command + ['--cpu-core-hour-price', '1'], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            result = subprocess.run(command + ['--cpu-core-hour-price', 'NaN', '--gib-hour-price', '1'], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)

    def test_cli_excludes_warmup_from_the_measured_window(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, value in [('requests', self.rows), ('incidents', self.incidents),
                                ('resources', self.samples), ('database', self.db),
                                ('summary', {'collection_errors': [], 'traffic_start_unix': 101, 'traffic_stopped_unix': 110})]:
                (root / (name + '.json')).write_text(json.dumps(value))
            result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'tools/operations-lab-report'), directory], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report['warmup_requests_excluded'], 1)
            self.assertEqual(report['request_count'], 2)
            self.assertEqual(report['observed_request_availability'], .5)

    def test_cli_fails_on_collection_errors_and_keeps_analysis(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, value in [('requests', self.rows), ('incidents', self.incidents),
                                ('resources', self.samples), ('database', self.db),
                                ('summary', {'collection_errors': ['sample command failed'], 'traffic_start_unix': 100, 'traffic_stopped_unix': 110})]:
                (root / (name + '.json')).write_text(json.dumps(value))
            result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'tools/operations-lab-report'), directory], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn('sample command failed', json.loads((root / 'analysis.json').read_text())['evidence_errors'])


class EvidenceContractTests(unittest.TestCase):
    """Incomplete or invalid required evidence is never reported as complete, and never as zero."""

    COUNTERS = ('jobs', 'succeeded', 'accepted', 'fresh')
    report = ReportTests.report

    def setUp(self):
        ReportTests.setUp(self)
        self.samples = self.series(range(0, 601, 10))
        self.bounds = (0, 600)

    @staticmethod
    def series(times, containers=True):
        return [{'unix': t, 'containers': [{'CPUPerc': '50%', 'MemUsage': '1GiB / 2GiB'}] if containers else []} for t in times]

    def write_and_run(self, summary=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, value in [('requests', self.rows), ('incidents', self.incidents), ('resources', self.samples),
                                ('database', self.db), ('summary', summary or {'collection_errors': [], 'traffic_start_unix': 0, 'traffic_stopped_unix': 600})]:
                (root / (name + '.json')).write_text(json.dumps(value))
            result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'tools/operations-lab-report'), directory],
                                    capture_output=True, text=True)
            analysis = root / 'analysis.json'
            return result, json.loads(analysis.read_text()) if analysis.exists() else None

    def assert_incomplete(self, *fragments):
        report = self.report()
        self.assertFalse(report['evidence_complete'])
        text = ' | '.join(report['evidence_errors'])
        for fragment in fragments:
            self.assertIn(fragment, text)
        return report

    def test_valid_complete_evidence(self):
        report = self.report()
        self.assertTrue(report['evidence_complete'])
        self.assertEqual(report['evidence_errors'], [])
        self.assertEqual(report['resource_estimates']['coverage_ratio'], 1)

    def test_slo_miss_is_not_incomplete_evidence(self):
        report = self.report()   # the fixture misses the availability target but the evidence is complete
        self.assertFalse(report['run_slo_comparison']['request_availability']['meets_target_in_run'])
        self.assertTrue(report['evidence_complete'])

    def test_empty_database_object(self):
        self.db = {}
        report = self.assert_incomplete('missing required counter', 'jobs', 'succeeded', 'accepted', 'fresh')
        self.assertIsNone(report['observed_completed_within_30s_ratio'])
        self.assertIsNone(report['accepted_work_completed_within_30s_ratio'])

    def test_each_counter_is_individually_required(self):
        for name in self.COUNTERS:
            with self.subTest(counter=name):
                self.db = {'jobs': 4, 'succeeded': 2, 'fresh': 1, 'accepted': 2}
                del self.db[name]
                self.assert_incomplete('missing required counter', name)

    def test_database_evidence_must_be_an_object(self):
        for value in (None, [], 'jobs', 4):
            with self.subTest(value=value):
                self.db = value
                self.assert_incomplete('not an object')

    def test_invalid_counter_types_and_values_are_rejected(self):
        for bad in ('4', 4.0, 4.5, None, True, False, [4], {'n': 4}, -1, float('nan'), float('inf')):
            for name in self.COUNTERS:
                with self.subTest(counter=name, value=bad):
                    self.db = {'jobs': 4, 'succeeded': 2, 'fresh': 1, 'accepted': 2}
                    self.db[name] = bad
                    self.assert_incomplete('non-negative integer', name)

    def test_logically_inconsistent_counters_are_rejected(self):
        for db in ({'jobs': 4, 'succeeded': 2, 'fresh': 3, 'accepted': 1},
                   {'jobs': 4, 'succeeded': 5, 'fresh': 1, 'accepted': 0},
                   {'jobs': 4, 'succeeded': 3, 'fresh': 1, 'accepted': 2}):
            with self.subTest(db=db):
                self.db = db
                with self.assertRaises(ValueError):
                    self.report()

    def test_partial_sampling_gap_below_the_coverage_floor(self):
        self.samples = self.series([t for t in range(0, 601, 10) if not 200 < t < 240])   # one 40 s hole in 600 s: 93.3 % covered
        report = self.assert_incomplete('coverage', '93.3%', '95%')
        self.assertAlmostEqual(report['resource_estimates']['coverage_ratio'], 560 / 600)

    def test_a_single_long_gap_fails_even_when_overall_coverage_is_high(self):
        self.bounds = (0, 3600)
        self.samples = self.series([t for t in range(0, 3601, 10) if not 1000 < t < 1150])   # 150 s hole in 3600 s: 95.8 %
        report = self.assert_incomplete('largest sampling gap', '150')
        self.assertGreater(report['resource_estimates']['coverage_ratio'], .95)

    def test_gaps_up_to_the_sampling_contract_are_tolerated(self):
        self.samples = self.series(list(range(0, 301, 10)) + [330] + list(range(340, 601, 10)))   # one 30 s interval
        self.assertTrue(self.report()['evidence_complete'])

    def test_samples_without_containers_are_gaps_not_zero_usage(self):
        self.samples = self.series(range(0, 601, 10))
        for sample in self.samples[20:30]:
            sample['containers'] = []
        report = self.assert_incomplete('coverage')
        self.assertLess(report['resource_estimates']['coverage_ratio'], .95)

    def test_out_of_order_samples_are_gaps(self):
        self.samples = self.series(range(0, 601, 10))
        self.samples[30]['unix'] = 5   # a backwards step and the forward jump after it are both unusable
        report = self.assert_incomplete('not strictly increasing')
        self.assertIsNone(report['resource_estimates']['coverage_ratio'])

    def test_entirely_missing_usable_intervals(self):
        for label, samples in [('none', []), ('single sample', self.series([0])), ('all empty', self.series(range(0, 61, 10), containers=False)),
                               ('all gaps', self.series([0, 100, 200]))]:
            with self.subTest(label):
                self.samples = samples
                report = self.assert_incomplete('resource sample')
                self.assertIsNone(report['resource_estimates']['cpu_core_seconds'])

    def test_cli_fails_and_explains_for_each_incomplete_case(self):
        cases = {'empty database': ({}, None), 'missing counter': ({'jobs': 4, 'succeeded': 2, 'fresh': 1}, None),
                 'negative counter': ({'jobs': 4, 'succeeded': 2, 'fresh': 1, 'accepted': -1}, None),
                 'sampling gap': (None, self.series([t for t in range(0, 601, 10) if not 200 < t < 240]))}
        for label, (db, samples) in cases.items():
            with self.subTest(label):
                self.setUp()
                self.db = self.db if db is None else db
                self.samples = self.samples if samples is None else samples
                result, analysis = self.write_and_run()
                self.assertEqual(result.returncode, 1)
                self.assertFalse(analysis['evidence_complete'])
                self.assertTrue(analysis['evidence_errors'])

    def test_cli_succeeds_only_for_complete_evidence(self):
        result, analysis = self.write_and_run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(analysis['evidence_complete'])

    def test_cli_inconsistent_counters_exit_nonzero_with_a_message(self):
        self.db = {'jobs': 4, 'succeeded': 2, 'fresh': 3, 'accepted': 1}
        result, analysis = self.write_and_run()
        self.assertEqual(result.returncode, 1)
        self.assertIn('inconsistent job counters', result.stderr)

    # ---- iteration 2: strict chronology and the owner-approved (D14) contract measured against the experiment boundaries ----
    def test_non_monotonic_timestamps_are_rejected_not_sorted(self):
        self.samples = self.series([0, 10, 5, 15]); self.bounds = (0, 15)
        report = self.assert_incomplete('not strictly increasing')
        self.assertIsNone(report['resource_estimates']['coverage_ratio'])
        self.assertIsNone(report['resource_estimates']['cpu_core_seconds'])

    def test_duplicate_timestamps_are_rejected(self):
        self.samples = self.series([0, 10, 10, 20]); self.bounds = (0, 20)
        report = self.assert_incomplete('not strictly increasing')
        self.assertIsNone(report['resource_estimates']['coverage_ratio'])

    def test_strictly_increasing_timestamps_are_accepted(self):
        self.samples = self.series([0, 10, 20, 30]); self.bounds = (0, 30)
        report = self.report()
        self.assertTrue(report['evidence_complete'], report['evidence_errors'])
        self.assertEqual(report['resource_estimates']['coverage_ratio'], 1)

    def test_invalid_chronology_exits_nonzero_through_the_cli(self):
        for label, times in [('backwards', [0, 10, 5, 15]), ('duplicate', [0, 10, 10, 20])]:
            with self.subTest(label):
                self.samples = self.series(times)
                result, analysis = self.write_and_run({'collection_errors': [], 'traffic_start_unix': 0, 'traffic_stopped_unix': times[-1]})
                self.assertEqual(result.returncode, 1)
                self.assertFalse(analysis['evidence_complete'])

    def test_missing_or_invalid_boundaries_never_fall_back_to_the_sampled_window(self):
        for label, bounds in [('none', None), ('start only', (0, None)), ('stop only', (None, 600)), ('reversed', (600, 0)), ('equal', (5, 5)),
                              ('string', ('0', '600')), ('bool', (False, True)), ('nan', (0, float('nan'))), ('infinite', (0, float('inf'))),
                              ('wrong length', (0,))]:
            with self.subTest(label):
                self.bounds = bounds
                report = self.assert_incomplete('experiment boundaries')
                self.assertIsNone(report['resource_estimates']['coverage_ratio'])

    def test_missing_boundaries_through_the_cli(self):
        for label, summary in [('absent', {'collection_errors': []}), ('start only', {'collection_errors': [], 'traffic_start_unix': 0}),
                               ('stop only', {'collection_errors': [], 'traffic_stopped_unix': 600}),
                               ('invalid', {'collection_errors': [], 'traffic_start_unix': 'x', 'traffic_stopped_unix': 600})]:
            with self.subTest(label):
                result, analysis = self.write_and_run(summary)
                self.assertEqual(result.returncode, 1)
                self.assertIn('experiment boundaries', ' '.join(analysis['evidence_errors']))

    def test_late_sampling_start_is_missing_coverage(self):
        self.samples = self.series(range(100, 601, 10))   # first sample 100 s after the start boundary
        report = self.assert_incomplete('largest sampling gap', '100')
        self.assertAlmostEqual(report['resource_estimates']['coverage_ratio'], 500 / 600)

    def test_early_sampling_termination_is_missing_coverage(self):
        self.samples = self.series(range(0, 501, 10))     # last sample 100 s before the stop boundary
        report = self.assert_incomplete('largest sampling gap', '100')
        self.assertAlmostEqual(report['resource_estimates']['coverage_ratio'], 500 / 600)

    def test_edge_gaps_within_thirty_seconds_are_tolerated(self):
        self.samples = self.series(range(30, 571, 10)); self.bounds = (0, 600)   # 30 s at each end: 540/600 = 90 %
        self.assert_incomplete('coverage 90.0%')
        self.samples = self.series(range(30, 601, 10))   # 30 s at the start only: 570/600 = 95 % exactly
        report = self.report()
        self.assertTrue(report['evidence_complete'], report['evidence_errors'])
        self.assertAlmostEqual(report['resource_estimates']['coverage_ratio'], .95)

    def test_edge_gap_over_thirty_seconds_fails_even_with_high_coverage(self):
        self.bounds = (0, 6000); self.samples = self.series(range(40, 6001, 10))   # 40 s lead gap, 99.3 % covered
        report = self.assert_incomplete('largest sampling gap', '40')
        self.assertGreater(report['resource_estimates']['coverage_ratio'], .95)

    def empty_containers(self, *indexes):
        self.samples = self.series(range(0, 601, 10))
        for i in indexes:
            self.samples[i]['containers'] = []

    def test_coverage_exactly_95_percent_passes(self):
        self.empty_containers(60, 30)   # the last sample kills 1 interval, a middle one 2: 3 of 60 = 570/600 exactly
        report = self.report()
        self.assertTrue(report['evidence_complete'], report['evidence_errors'])
        self.assertAlmostEqual(report['resource_estimates']['coverage_ratio'], .95)

    def test_coverage_below_95_percent_fails_without_any_long_gap(self):
        self.empty_containers(60, 30, 5)   # 5 of 60 intervals = 91.7 %
        report = self.assert_incomplete('coverage 91.7%')
        self.assertNotIn('largest sampling gap', ' '.join(report['evidence_errors']))

    def test_exactly_thirty_second_gap_passes_and_thirty_one_fails(self):
        self.bounds = (0, 1200); self.samples = self.series(list(range(0, 601, 10)) + list(range(630, 1201, 10)))
        self.assertTrue(self.report()['evidence_complete'])
        self.samples = self.series(list(range(0, 601, 10)) + list(range(631, 1201, 10)) + [1200]); self.samples = [x for i, x in enumerate(self.samples) if i == 0 or x['unix'] > self.samples[i - 1]['unix']]
        self.assert_incomplete('largest sampling gap', '31')

    def test_samples_outside_the_experiment_add_no_coverage(self):
        self.bounds = (100, 200); self.samples = self.series(range(0, 301, 10))
        report = self.report()
        self.assertTrue(report['evidence_complete'], report['evidence_errors'])
        self.assertAlmostEqual(report['resource_estimates']['coverage_ratio'], 1)
        self.assertAlmostEqual(report['resource_estimates']['sample_span_s'], 100)

    def test_complete_resource_evidence_with_failed_slo_targets_exits_zero(self):
        result, analysis = self.write_and_run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(analysis['evidence_complete'])
        self.assertFalse(analysis['run_slo_comparison']['request_availability']['meets_target_in_run'])
        self.assertEqual(analysis['resource_estimates']['coverage_ratio'], 1)


if __name__ == '__main__':
    unittest.main()
