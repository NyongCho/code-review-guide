import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.review_guide.lifecycle import advance, initial_state, required_checks
from runtime.review_guide.pipeline import inspect_state, run_tests
from runtime.review_guide.github import GitHub, input_digest
from runtime.review_guide.workspace import prepare_workspace
from tests.fixtures import file_proposal, finding, output, sample_config, sample_run
from tests.git_fixture import init_repo, commit_files
from tests.test_github import Fake


# Original input commits c382a35 and bfe2959 from sample PR #22.
SOURCE_ONLY = """Verify signed order totals with a mixed charge and credit

The order total includes all signed line amounts. A charge of 100 and a credit of -25 must total 75. Include a new regression test that fails on the original implementation and passes on the correction."""
NAMED_TEST = """Handle signed credits and add a mixed-order regression test

This change has two acceptance criteria:
1. src/total.py must count every signed line item. For total_cents([100, -25]), the expected result is 75.
2. A new unittest module tests/test_signed_credit.py must exercise that exact mixed order and assert that the result is 75. The existing tests cover empty, positive and repeated charges; none exercises a credit.

The source change and the new test module belong together. A source-only change leaves the second criterion unsatisfied."""
TEST_PATH = 'tests/test_signed_credit.py'
REGRESSION = '''import unittest
from src.total import total_cents

class SignedCreditTests(unittest.TestCase):
    def test_mixed_order_includes_credit(self):
        self.assertEqual(total_cents([100, -25]), 75)
'''
FIXED = 'def total_cents(items):\n    return sum(items)\n'
BROKEN = 'def total_cents(items):\n    return sum(amount for amount in items if amount > 0)\n'


class RequiredRegressionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = sample_config() | {'auto_fix': True, 'entry_isolation': {'status': 'verified'},
                                      'isolation': {'status': 'verified'},
                                      'test_commands': [['python3', '-m', 'unittest', 'discover', '-s', 'tests']]}

    def project(self, existing=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'repo'
        init_repo(self.repo)
        self.base = commit_files(self.repo, {'src/total.py': FIXED, 'tests/__init__.py': '',
            'tests/test_total.py': '''import unittest
from src.total import total_cents
class TotalTests(unittest.TestCase):
    def test_empty(self): self.assertEqual(total_cents([]), 0)
    def test_positive(self): self.assertEqual(total_cents([100, 200]), 300)
    def test_repeated(self): self.assertEqual(total_cents([100, 100]), 200)
'''} | (existing or {}))
        self.original = commit_files(self.repo, {'src/total.py': BROKEN})
        self.fake = Fake()
        self.fake.pr['base']['sha'] = self.base
        self.fake.pr['head']['sha'] = self.original
        self.api = GitHub('fixture', self.fake)

    def ci(self, head, *, assert_single_pass=False):
        workspace = self.root / head
        prepare_workspace(self.repo, self.base, head, workspace, [])
        # Only the test fixture crosses the Docker boundary locally.
        execute = subprocess.run
        invocations = []
        def local_container(argv, **kwargs):
            if argv[:2] == ['docker', 'run']:
                from runtime.review_guide.workflows import PYTHON_IMAGE
                command = argv[argv.index(PYTHON_IMAGE) + 1:]
                invocations.append(command)
                self.assertEqual(command[0], 'python3')
                return execute([sys.executable, '-B', *command[1:]], cwd=workspace/'source',
                               stdout=kwargs['stdout'], stderr=kwargs['stderr'], timeout=kwargs['timeout'])
            self.assertIn(argv[:2], (['docker', 'pull'], ['docker', 'rm']))
            return subprocess.CompletedProcess(argv, 0)
        with patch('runtime.review_guide.pipeline.subprocess.run', side_effect=local_container):
            result = run_tests(self.state, self.cfg, workspace/'source')
        if assert_single_pass:
            self.assertEqual(len(invocations), len(self.cfg['test_commands']))
        self.assertEqual(result['status'], 'passed')
        self.state = inspect_state(self.state, self.cfg, result, self.api)

    def start(self, message, **fields):
        self.state = initial_state(sample_run() | {'intent': {'head_commit_message': message}} | fields, self.cfg)

    def event(self, kind, **fields):
        self.state = advance(self.state, {'id': str(len(self.state['event_digests'])), 'kind': kind,
                             'head_sha': self.state['head_sha'], 'at': '2026-11-16T00:00:00Z', **fields}, self.cfg)

    def review(self, findings=(), dispositions=()):
        self.event('model_result', role='bugs', result=output(list(findings)))
        self.event('model_result', role='security', result=output())
        self.event('model_result', role='verify', result=output(list(findings)) | {'dispositions': list(dispositions)})

    def repair(self, new_head, edits):
        bug = finding()
        self.review([bug], [{'id': bug['id'], 'decision': 'confirmed', 'reason': 'credit is omitted'}])
        self.event('model_result', role='fix', result=file_proposal() | {'edits': edits})
        self.event('patch_result', result={'status': 'verified', 'head_sha': new_head,
                                         'input_digest': input_digest(self.fake.pr)})

    def test_source_only_repair_preserves_pathless_request_at_fresh_review(self):
        self.project()
        self.start(SOURCE_ONLY, head_sha=self.original, base_sha=self.base, input_digest=input_digest(self.fake.pr))
        self.ci(self.original)
        repaired = commit_files(self.repo, {'src/total.py': FIXED})
        self.fake.pr['head']['sha'] = repaired
        self.repair(repaired, file_proposal(content=FIXED)['edits'])
        self.ci(repaired)
        self.review(dispositions=[{'id': finding()['id'], 'decision': 'resolved', 'reason': 'credit now counted'}])
        self.assertEqual(self.state['status'], 'needs_human')
        self.assertIn('no new test file', self.state['reason'])
        self.assertEqual(required_checks(self.state, self.cfg)['ci'], 'success')

    def test_named_new_test_is_red_on_original_pr_and_green_after_repair(self):
        self.project()
        self.start(NAMED_TEST, head_sha=self.original, base_sha=self.base, input_digest=input_digest(self.fake.pr))
        self.ci(self.original)
        (self.repo / TEST_PATH).write_text(REGRESSION)
        red = subprocess.run([sys.executable, '-B', '-m', 'unittest', TEST_PATH], cwd=self.repo,
                             capture_output=True, text=True)
        self.assertNotEqual(red.returncode, 0)
        self.assertIn('100 != 75', red.stderr)
        repaired = commit_files(self.repo, {'src/total.py': FIXED})
        self.fake.pr['head']['sha'] = repaired
        self.repair(repaired, file_proposal(content=FIXED)['edits'] +
                    file_proposal(TEST_PATH, REGRESSION, 'create')['edits'])
        self.ci(repaired)
        self.review(dispositions=[{'id': finding()['id'], 'decision': 'resolved', 'reason': 'credit now counted'}])
        self.assertEqual(self.state['status'], 'verified')
        self.assertEqual((self.state['reviewed_head'], self.state['tested_head']), (repaired, repaired))

    def test_green_suite_cannot_substitute_for_named_new_test(self):
        for case in ('missing', 'edited existing', 'skipped', 'unrelated command', 'empty module'):
            with self.subTest(case=case):
                self.project({TEST_PATH: '# existing\n'} if case == 'edited existing' else {})
                test = {'skipped': '@unittest.skip("later")\nclass', 'edited existing': 'class'}
                files = {'src/total.py': FIXED}
                if case != 'missing':
                    files[TEST_PATH] = ('# no tests\n' if case == 'empty module' else
                                        REGRESSION.replace('class', test.get(case, 'class')))
                self.cfg['test_commands'] = ([['python3', '-V']] if case == 'unrelated command' else
                                             [['python3', '-m', 'unittest', 'discover', '-s', 'tests']])
                head = commit_files(self.repo, files)
                self.fake.pr['head']['sha'] = head
                self.start(NAMED_TEST, head_sha=head, base_sha=self.base, input_digest=input_digest(self.fake.pr))
                self.ci(head)
                self.review()
                self.assertEqual(self.state['status'], 'needs_human')
                self.assertIn(TEST_PATH, self.state['reason'])

    def test_named_requirement_rejects_unbound_success_at_late_ci(self):
        self.start(NAMED_TEST)
        self.review()
        self.event('tests_result', passed=True)
        self.assertEqual(self.state['status'], 'needs_human')
        self.assertIn(TEST_PATH, self.state['reason'])
        checks = required_checks(self.state, self.cfg)
        self.assertEqual((checks['ci'], checks['ai']), ('success', 'neutral'))

    def test_ordinary_direct_requests_need_named_or_manual_evidence(self):
        for message, expected in (
                ('Please add a regression test for signed credits.', 'regression test'),
                ('Add a new regression test for negative amounts.', 'regression test'),
                ('Fix signed credits and add a regression test for the mixed order.', 'regression test'),
                ('Add a regression test in tests/test_signed_credit.py.', TEST_PATH),
                ('Required-Regression-Test: tests/test_signed_credit.py', TEST_PATH)):
            with self.subTest(message=message):
                self.start(message)
                self.event('tests_result', passed=True)
                self.review()
                self.assertEqual(self.state['status'], 'needs_human')
                self.assertIn(expected, self.state['reason'])

    def test_current_head_witness_does_not_establish_explicit_pre_fix_failure(self):
        for tail, status in ((' that fails on the original implementation and passes on the correction.', 'needs_human'),
                             ('. It must fail before the fix and pass afterwards.', 'needs_human'),
                             ('. The test must not fail on the original.', 'verified')):
            with self.subTest(tail=tail):
                self.start('Add a new regression test in ' + TEST_PATH + tail)
                self.event('tests_result', passed=True, regression_test={'path': TEST_PATH, 'passed': True,
                           'head_sha': self.state['head_sha']})
                self.review()
                self.assertEqual(self.state['status'], status)
                if status == 'needs_human':
                    self.assertIn('pre-fix', self.state['reason'])

    def test_one_witness_cannot_resolve_a_second_independent_request_or_another_head(self):
        for message, prior_head, status in (
                ('Add a new regression test in ' + TEST_PATH + '. Add a new regression test for empty invoices.',
                 False, 'needs_human'),
                ('Add a regression test for signed credits.\nRequired-Regression-Test: ' + TEST_PATH,
                 False, 'verified'),
                ('Required-Regression-Test: ' + TEST_PATH, True, 'needs_human')):
            with self.subTest(message=message, prior_head=prior_head):
                self.start(message)
                self.event('tests_result', passed=True, regression_test={'path': TEST_PATH, 'passed': True,
                           'head_sha': '0' * 40 if prior_head else self.state['head_sha']})
                self.review()
                self.assertEqual(self.state['status'], status)

    def test_source_only_published_commit_receiving_ci_after_review(self):
        self.project()
        repaired = commit_files(self.repo, {'src/total.py': FIXED})
        self.fake.pr['head']['sha'] = repaired
        self.start('review-guide patch ' + '0' * 64 + '\n\nOriginal change intent:\n' + SOURCE_ONLY,
                   head_sha=repaired, base_sha=self.base, input_digest=input_digest(self.fake.pr))
        self.review()
        self.assertEqual(self.state['phase'], 'tests')
        self.ci(repaired)
        self.assertEqual(self.state['status'], 'needs_human')
        self.assertIn('no new test file', self.state['reason'])
        self.assertEqual(required_checks(self.state, self.cfg)['ci'], 'success')

    def test_pathless_request_with_a_new_candidate_records_what_needs_confirmation(self):
        self.project()
        repaired = commit_files(self.repo, {'src/total.py': FIXED, TEST_PATH: REGRESSION})
        self.fake.pr['head']['sha'] = repaired
        self.start(SOURCE_ONLY, head_sha=repaired, base_sha=self.base, input_digest=input_digest(self.fake.pr))
        self.ci(repaired)
        self.review()
        self.assertEqual(self.state['status'], 'needs_human')
        self.assertIn('identify', self.state['reason'])
        self.assertIn('pre-fix', self.state['reason'])

    def test_ci_near_deadline_retains_green_without_a_second_discovery(self):
        from datetime import datetime, timedelta, timezone
        self.project()
        head = commit_files(self.repo, {'src/total.py': FIXED, TEST_PATH: '# empty test module\n'})
        self.fake.pr['head']['sha'] = head
        self.start(NAMED_TEST, head_sha=head, base_sha=self.base, input_digest=input_digest(self.fake.pr),
                   deadline_at=(datetime.now(timezone.utc) + timedelta(seconds=20)).isoformat())
        self.ci(head, assert_single_pass=True)
        self.review()
        self.assertEqual(self.state['status'], 'needs_human')
        self.assertEqual(required_checks(self.state, self.cfg)['ci'], 'success')

    def test_existing_test_references_and_negated_requests_keep_normal_review(self):
        for message in ('Do not add a new regression test.', 'No need to add a regression test.',
                        'We added a regression test for signed credits.', 'Run the existing regression tests.',
                        'Add a regression test only if necessary.',
                        'Include regression test results in the changelog.', 'Add regression test documentation.',
                        'The existing tests/test_signed_credit.py covers this change.'):
            with self.subTest(message=message):
                self.start(message)
                self.event('tests_result', passed=True)
                self.review()
                self.assertEqual(self.state['status'], 'verified')
