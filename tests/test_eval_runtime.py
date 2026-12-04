from tests.fixtures import FAKE_CODEX_HEADER
import json
import os
import tempfile
import unittest
from contextlib import chdir
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from runtime.review_guide.cases import inventory
from runtime.review_guide.eval_runtime import ci_eval_main, prepare_trial, trial_request, trial_record, run_trial, describe_tools
from runtime.review_guide.evaluate import build_eval_manifest
from runtime.review_guide.workflows import render_workflows
from tests import test_codex, test_evaluate
from tests.fixtures import sample_config, output
from runtime.review_guide.contracts import ValidationError, digest, validate_config


class EvalDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        workspace, cfg, _ = test_codex.CodexTests().runtime_fixture(self.root)
        profile = Path(cfg['isolation']['codex_home']) / 'config.toml'
        profile.write_bytes(profile.read_text().encode())  # Match the fixture's LF policy digest.
        self.cfg = validate_config(cfg | {
            'allowed_actors': ['operator'], 'entry_isolation': {'status': 'verified'},
            'tools_digest': describe_tools(profile), 'rules_digest': digest('rules'),
            'run_timeout_s': 300,
        })
        evals = self.root / '.review/evals'
        self.case = evals / 'cases/sample'
        self.case.mkdir(parents=True)
        (workspace / 'context.json').write_text('{}')
        workspace.rename(self.case / 'input')
        files = inventory(self.case / 'input')
        case = test_evaluate.case('sample', False, [])
        case.update(input_files=files, input_digest=digest(files))
        case['decision']['input_digest'] = case['input_digest']
        (self.case / 'case.json').write_text(json.dumps(case))
        self.manifest = build_eval_manifest([case], [self.cfg, self.cfg | {'model': 'candidate'}], {'version': 1})
        (evals / 'manifest.json').write_text(json.dumps(self.manifest))
        inputs = {'manifest': 'manifest.json', 'case_id': 'sample', 'configuration': digest(self.cfg), 'trial': '1'}
        Path('event.json').write_text(json.dumps({'inputs': inputs}))
        self.api = Mock()

    def enter_attempt(self, attempt, created, started):
        self.api.call.return_value = {'actor': {'type': 'User', 'login': 'operator'},
                                      'created_at': created, 'run_started_at': started}
        env = {'GITHUB_RUN_ID': '42', 'GITHUB_RUN_ATTEMPT': str(attempt), 'GITHUB_REF': self.cfg['trusted_ref'],
               'GITHUB_EVENT_PATH': 'event.json', 'GITHUB_OUTPUT': 'outputs'}
        with patch.dict(os.environ, env):
            ci_eval_main('eval-entry', self.root, self.cfg, self.api)
        return json.loads(Path('out/trial.json').read_text())

    def test_first_attempt_uses_its_start_time(self):
        bundle = self.enter_attempt(1, '2026-01-01T10:59:58Z', '2026-01-01T11:00:00Z')
        self.assertEqual(bundle['run']['deadline_at'], '2026-01-01T11:05:00+00:00')
        self.api.call.assert_called_once_with('GET', '/repos/example/project/actions/runs/42/attempts/1')

    def test_rerun_roles_consume_the_same_attempt_budget(self):
        bundle = self.enter_attempt(2, '2025-12-01T11:00:00Z', '2026-01-01T11:00:00Z')
        with patch('runtime.review_guide.codex.datetime', wraps=datetime) as clock:
            for role, minute, remaining in [('bugs', 1, 240), ('security', 2, 180), ('verify', 4, 60)]:
                clock.now.return_value = datetime(2026, 1, 1, 11, minute, tzinfo=timezone.utc)
                request = trial_request(bundle, role, Path('out/workspace'))
                self.assertEqual(request['timeout_s'], remaining)
                bundle['stages'][role] = output()
        self.api.call.assert_called_once_with('GET', '/repos/example/project/actions/runs/42/attempts/2')

    def test_expired_attempt_stops_before_the_first_model_call(self):
        bundle = self.enter_attempt(3, '2025-12-01T11:00:00Z', '2026-01-01T11:00:00Z')
        with patch('runtime.review_guide.codex.datetime', wraps=datetime) as clock, \
                patch('runtime.review_guide.eval_runtime.run_codex') as model:
            clock.now.return_value = datetime(2026, 1, 1, 11, 5, tzinfo=timezone.utc)
            with self.assertRaisesRegex(ValidationError, 'deadline expired'):
                run_trial(bundle, Path('out/workspace'), Path('codex'))
            model.assert_not_called()

    def test_missing_attempt_start_cannot_reset_the_budget(self):
        with self.assertRaises(ValidationError):
            self.enter_attempt(2, '2025-12-01T11:00:00Z', None)

    def test_local_trial_starts_its_own_budget(self):
        with patch('runtime.review_guide.eval_runtime.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 1, 1, 13, tzinfo=timezone.utc)
            bundle = prepare_trial(self.manifest, self.case, digest(self.cfg), 1, Path('workspace'))
        self.assertEqual(bundle['run']['deadline_at'], '2026-01-01T13:05:00+00:00')

class EvalRuntimeTests(unittest.TestCase):
    def test_same_workers_use_fresh_roles_and_no_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); workspace,cfg,run=test_codex.CodexTests().runtime_fixture(root)
            run.update(repository='evaluation/input', pr=1, kind='evaluation')
            cfg['tools_digest']=describe_tools(Path(cfg['isolation']['codex_home'])/'config.toml')
            bundle={'run':run,'config':cfg,'trial':{'case_id':'sample'},'stages':{},'requests':{}}
            executable=root/'codex'
            executable.write_text(FAKE_CODEX_HEADER + 'print('+repr(test_codex.events())+')\n'); executable.chmod(0o755)
            result=run_trial(bundle,workspace,executable)
            self.assertEqual(result['status'],'complete')
            self.assertEqual(set(result['stages']),{'bugs','security','verify'})
            self.assertEqual(len(result['requests']),3)
            self.assertNotIn('source',result)

    def test_failed_stage_prevents_later_calls_and_api_has_no_subscription_fallback(self):
        bundle={'run':{},'config':sample_config('api'),'stages':{'bugs':output()|{'status':'failed'}},'requests':{}}
        with self.assertRaises(ValidationError): trial_request(bundle,'security',Path('/unused'))
        with self.assertRaises(ValidationError): run_trial(bundle,Path('/unused'),Path('/unused'))
        self.assertEqual(trial_record(bundle|{'trial':{}})['status'],'incomplete')

    def test_evaluation_workflow_has_both_modes_and_no_publisher_permissions(self):
        files=render_workflows(sample_config())
        workflow=json.loads(files['.github/workflows/review-evaluate.yml'])
        self.assertEqual(set(workflow['jobs']),{'entry','self_hosted','api'})
        for job in workflow['jobs'].values():
            self.assertNotIn('write',job.get('permissions',{}).values())
        actions=[s for s in workflow['jobs']['api']['steps'] if s.get('uses','').startswith('openai/codex-action@')]
        self.assertEqual(len(actions),3)
