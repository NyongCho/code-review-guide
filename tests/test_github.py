import copy
import io
import json
import tempfile
import unittest
import zipfile
from unittest.mock import patch as mock_patch
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from runtime.review_guide.github import (GitHub, begin_checks, input_digest, run_key, verify_current, verify_entry,
                                        resolve_approval, publish_result, verify_archive)
from runtime.review_guide.contracts import ValidationError, digest
from runtime.review_guide.lifecycle import advance, initial_state
from runtime.review_guide.pipeline import event
from tests.fixtures import output, sample_config, sample_run


def pr():
    return {'number': 1, 'state': 'open', 'title': 'Count every item', 'body': 'Keep duplicates',
            'user': {'login': 'owner', 'type': 'User'},
            'base': {'sha': 'a'*40, 'ref': 'main', 'repo': {'full_name': 'example/project', 'private': True}},
            'head': {'sha': 'b'*40, 'ref': 'feature', 'repo': {'full_name': 'example/project'}}}


class Fake:
    def __init__(self):
        self.pr = pr()
        self.comments, self.checks = [], []
        self.approval_runs = []
        self.requests = []
        self.approval = {'id': 17, 'event': 'workflow_dispatch', 'path': '.github/workflows/review-approve.yml',
                         'head_sha': 'a'*40, 'head_branch': 'main', 'conclusion': 'success',
                         'actor': {'login': 'owner', 'type': 'User'},
                         'triggering_actor': {'login': 'owner', 'type': 'User'}}
        self.job = {'name': 'approve-' + digest({'head_sha': 'b'*40}), 'conclusion': 'success'}
    def __call__(self, method, path, data=None):
        self.requests.append((method, path, data))
        if '/pulls/1' in path: return copy.deepcopy(self.pr)
        if '/branches/main/protection' in path:return {'required_status_checks':{'strict':True,'checks':[{'context':'review-guide/'+name,'app_id':4242} for name in ('ci','human')]},'enforce_admins':{'enabled':True}}
        if '/commits/' in path and 'check-runs' not in path:return {'sha':self.pr['head']['sha'],'commit':{'message':'Count every item; preserve duplicates'}}
        if '/actions/workflows/' in path: return {'workflow_runs': self.approval_runs}
        if '/permission' in path: return {'permission': 'admin'}
        if path.endswith('/runs/17'): return self.approval
        if '/runs/17/jobs?' in path: return {'jobs': [self.job], 'total_count': 1}
        if '/issues/1/comments' in path:
            if method == 'GET': return self.comments
            obj = {'id': len(self.comments)+1, 'user': {'type': 'Bot', 'login': 'github-actions[bot]'}, **data}; self.comments.append(obj); return obj
        if '/issues/comments/' in path: self.comments[0].update(data); return self.comments[0]
        if path.endswith('/check-runs') or '/check-runs?' in path:
            if method == 'GET':
                url = urlsplit(path)
                head = url.path.split('/')[-2]
                query = parse_qs(url.query)
                runs = [c for c in self.checks if c['head_sha'] == head]
                if query.get('filter') != ['all']:
                    runs = list({(c['app']['id'], c['name']): c for c in runs}.values())
                size = int(query.get('per_page', [30])[0])
                start = (int(query.get('page', [1])[0]) - 1) * size
                return {'check_runs': runs[::-1][start:start + size], 'total_count': len(runs)}
            obj = {'id': len(self.checks)+1, 'app': {'id':4242,'slug': 'review-publisher'}, **data}; self.checks.append(obj); return obj
        if '/check-runs/' in path:
            obj = next(c for c in self.checks if c['id'] == int(path.rsplit('/',1)[1])); obj.update(data); return obj
        raise AssertionError((method, path, data))


class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.api = GitHub('unused', self.fake)
        self.publisher = GitHub('dedicated-app',self.fake)
        self.run = sample_run() | {'input_digest': input_digest(self.fake.pr)}

    def test_key_includes_base_and_intent(self):
        self.assertNotEqual(run_key(self.run), run_key(self.run | {'base_sha': '0'*40}))
        self.assertNotEqual(run_key(self.run), run_key(self.run | {'input_digest': '0'*64}))

    def test_entry_requires_private_same_repo_author_and_trusted_ref(self):
        cfg = sample_config() | {'allowed_actors': ['owner']}
        verify_entry(self.fake.pr, cfg, 'refs/heads/main')
        self.fake.pr['base']['repo']['private'] = False
        with self.assertRaises(ValidationError): verify_entry(self.fake.pr, cfg, 'refs/heads/main')
        self.fake.pr = pr()
        with self.assertRaises(ValidationError): verify_entry(self.fake.pr, cfg, 'refs/heads/feature')
        self.fake.pr['head']['repo']['full_name'] = 'fork/project'
        with self.assertRaises(ValidationError): verify_entry(self.fake.pr, cfg, 'refs/heads/main')

    def test_public_api_requires_same_repo_and_allowed_human(self):
        cfg = sample_config() | {'mode':'api', 'api_budget':{'approved_usd':5,'max_calls':3}, 'allowed_actors':['owner']}
        current=pr();current['base']['repo']['private']=False
        verify_entry(current,cfg,'refs/heads/main')
        current['user']['login']='stranger'
        with self.assertRaises(ValidationError):verify_entry(current,cfg,'refs/heads/main')
        current['user']['login']='owner';current['head']['repo']['full_name']='fork/project'
        with self.assertRaises(ValidationError):verify_entry(current,cfg,'refs/heads/main')

    def test_mutable_pr_description_is_not_merge_authority(self):
        original=pr();edited=copy.deepcopy(original);edited['body']='Different mutable description'
        self.assertEqual(input_digest(original),input_digest(edited))
        edited['head']['sha']='f'*40
        self.assertNotEqual(input_digest(original),input_digest(edited))

    def test_stale_head_base_and_intent(self):
        for field, value, reason in [('head', '0'*40, 'stale_head'), ('base', '0'*40, 'stale_input')]:
            current = pr(); current[field]['sha'] = value
            self.assertEqual(verify_current(self.run, current)['reason'], reason)
        current = pr(); current['base']['repo']['full_name'] = 'other/project'
        self.assertEqual(verify_current(self.run, current)['reason'], 'stale_input')

    def test_publication_is_idempotent_and_does_not_hide_incomplete(self):
        state = initial_state(self.run, sample_config())
        state.update(terminal=True, status='incomplete', ci_status='passed', tested_head=state['head_sha'])
        for _ in range(2): publish_result(state, sample_config(), self.api, self.publisher)
        self.assertEqual(len(self.fake.comments), 1)
        self.assertEqual(len(self.fake.checks), 3)
        by_name = {c['name']: c for c in self.fake.checks}
        self.assertEqual(by_name['review-guide/ci']['head_sha'], state['head_sha'])
        self.assertEqual(by_name['review-guide/ci']['conclusion'], 'success')
        self.assertEqual(by_name['review-guide/human']['conclusion'], 'failure')
        self.assertEqual(self.fake.checks[0]['conclusion'], 'neutral')
        self.assertIn('incomplete', self.fake.comments[0]['body'])
        self.fake.pr['head']['sha'] = '0'*40
        self.assertEqual(publish_result(state, sample_config(), self.api, self.publisher)['reason'], 'stale_head')

    def test_finish_recovers_original_ids_across_roles_attempts_and_pages(self):
        cfg = sample_config()
        state = initial_state(self.run | {'execution_id': '42-1'}, cfg)
        begin_checks(state, cfg, self.publisher)
        original = {c['name']: c['id'] for c in self.fake.checks}
        for execution in ('42-2', '43-1'):
            begin_checks(state | {'execution_id': execution}, cfg, self.publisher)
        # Older checks with the exact external ID fall behind newer checks on this SHA.
        target = self.fake.checks[0]
        self.fake.checks.append(target | {'id': 10, 'app': {'id': 8765}})
        self.fake.checks.append(target | {'id': 11, 'name': 'other/ai'})
        for i in range(100):
            self.fake.checks.append(target | {'id': 12 + i, 'external_id': f'other-{i}'})
        others = copy.deepcopy(self.fake.checks[3:])
        final = state | {'role': 'verify', 'round': 2, 'terminal': True, 'status': 'verified',
                         'tested_head': state['head_sha'], 'ci_status': 'passed', 'risk': 'low'}

        for _ in range(2):
            publish_result(final, cfg, self.api, self.publisher)
        self.assertEqual(self.fake.checks[3:], others)
        self.assertEqual({c['name']: (c['id'], c['status'], c['conclusion']) for c in self.fake.checks[:3]},
                         {name: (check_id, 'completed', 'neutral' if name == 'review-guide/ai' else 'success')
                          for name, check_id in original.items()})

        self.fake.pr['base']['sha'] = 'c' * 40
        result = publish_result(final, cfg, self.api, self.publisher)
        self.assertEqual(result['reason'], 'stale_input')
        self.assertTrue(all(c['conclusion'] == 'cancelled' for c in self.fake.checks[:3]))
        self.assertEqual(self.fake.checks[3:], others)

    def test_external_head_change_cancels_only_the_superseded_checks(self):
        cfg = sample_config()
        state = initial_state(self.run | {'execution_id': '42-1'}, cfg)
        begin_checks(state, cfg, self.publisher)
        self.fake.pr['head']['sha'] = 'c' * 40
        newer = state | {'execution_id': '43-1', 'head_sha': self.fake.pr['head']['sha'],
                         'input_digest': input_digest(self.fake.pr)}
        begin_checks(newer, cfg, self.publisher)
        newer_checks = copy.deepcopy(self.fake.checks[3:])
        result = publish_result(state | {'role': 'security'}, cfg, self.api, self.publisher)
        self.assertEqual(result['reason'], 'stale_head')
        self.assertEqual([(c['status'], c.get('conclusion')) for c in self.fake.checks[:3]],
                         [('completed', 'cancelled')] * 3)
        self.assertEqual(self.fake.checks[3:], newer_checks)

    def test_high_risk_from_final_verifier_requires_scoped_human_approval(self):
        cfg = sample_config()
        state = initial_state(self.run | {'changed_paths': ['src/total.py']}, cfg)
        state = advance(state, event(state, 'tests_result', passed=True), cfg)
        for role, risk in [('bugs', 'low'), ('security', 'low'), ('verify', 'high')]:
            review = event(state, 'model_result', role=role, result=output() | {'risk': risk})
            state = advance(state, review, cfg)
        self.assertEqual(state['status'], 'verified')

        result = publish_result(state, cfg, self.api, self.publisher)
        self.assertEqual(result['checks']['human'], 'failure')

        binding = {key: state[key] for key in ('repository', 'base_sha', 'head_sha', 'input_digest', 'policy_sha')}
        self.fake.job['name'] = 'approve-' + digest(binding | {'kind': 'human-review'})
        self.fake.approval_runs.append(self.fake.approval)
        result = publish_result(state, cfg, self.api, self.publisher)
        self.assertEqual(result['checks']['human'], 'success')

    def test_worker_cannot_forge_approval(self):
        expected = {'head_sha': 'b'*40}
        ref = {'repository': 'example/project', 'run_id': 17, 'policy_sha': 'a'*40, 'trusted_branch': 'main'}
        approval = resolve_approval(ref, expected, self.api)
        self.assertEqual(approval.actor, 'owner')
        self.fake.approval['event'] = 'pull_request'
        with self.assertRaises(ValidationError): resolve_approval(ref, expected, self.api)
        self.fake.approval['event'] = 'workflow_dispatch'
        self.fake.job['name'] = 'approve-' + digest({'head_sha': '0'*40})
        with self.assertRaises(ValidationError): resolve_approval(ref, expected, self.api)

    def test_artifact_identity_digest_and_paths(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive: archive.writestr('result.json', '{}')
        payload = stream.getvalue()
        import hashlib
        expected = {'run_id': 19, 'head_sha': 'a'*40, 'name': 'worker-19-1-bugs'}
        meta = {'workflow_run': {'id': 19, 'head_sha': 'a'*40}, 'name': expected['name'],
                'digest': 'sha256:' + hashlib.sha256(payload).hexdigest(), 'expired': False}
        with tempfile.TemporaryDirectory() as tmp:
            verify_archive(payload, meta, expected, Path(tmp)/'ok')
            self.assertEqual((Path(tmp)/'ok/result.json').read_text(), '{}')
            with self.assertRaises(ValidationError):
                verify_archive(payload, meta, expected | {'run_id': 20}, Path(tmp)/'bad')
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w') as archive: archive.writestr('../escape', 'x')
            payload = stream.getvalue(); meta['digest'] = 'sha256:' + hashlib.sha256(payload).hexdigest()
            with self.assertRaises(ValidationError): verify_archive(payload, meta, expected, Path(tmp)/'bad')

    def test_wrong_publisher_cannot_satisfy_checks_and_gate_requires_exact_app(self):
        from runtime.review_guide.github import begin_checks, verify_merge_gate
        cfg=sample_config()
        class Wrong:
            def collection(self,*a):return []
            def call(self,*a):return {'id':1,'app':{'id':15368,'slug':'github-actions'}}
        with self.assertRaises(ValidationError):begin_checks(self.run,cfg,Wrong())
        class Gate:
            def __init__(self,app):self.app=app
            def call(self,*a):return {'required_status_checks':{'strict':True,'checks':[
                {'context':'review-guide/ci','app_id':self.app},{'context':'review-guide/human','app_id':self.app}]},'enforce_admins':{'enabled':True}}
        with self.assertRaises(ValidationError):verify_merge_gate(cfg,Gate(15368))
        verify_merge_gate(cfg,Gate(4242))

    def test_new_entry_marks_prior_success_pending_and_stale_base_cancels_it(self):
        from runtime.review_guide.github import begin_checks
        state=initial_state(self.run,sample_config())
        state.update(terminal=True,status='verified',ci_status='passed',tested_head=state['head_sha'],risk='low')
        publish_result(state,sample_config(),self.api,self.publisher)
        begin_checks(state,sample_config(),self.publisher)
        self.assertTrue(all(c['status']=='in_progress' for c in self.fake.checks))
        writes = [data for method, path, data in self.fake.requests
                  if method in {'POST', 'PATCH'} and '/check-runs' in path and data['status'] == 'in_progress']
        self.assertTrue(writes)
        self.assertTrue(all('conclusion' not in data for data in writes),
                        'GitHub rejects null conclusion in a pending check request')
        publish_result(state,sample_config(),self.api,self.publisher)
        self.fake.pr['base']['sha']='c'*40
        result=publish_result(state,sample_config(),self.api,self.publisher)
        self.assertEqual(result['reason'],'stale_input')
        self.assertTrue(all(c['conclusion']=='cancelled' for c in self.fake.checks))


class PatchTests(unittest.TestCase):
    def test_patch_retry_recovers_lost_push_response_without_second_commit(self):
        from runtime.review_guide.github import publish_patch
        from tests.git_fixture import init_repo, commit_files, git
        from tests.fixtures import file_proposal
        from runtime.review_guide.contracts import validate_config
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)/'repo'; init_repo(repo)
            head = commit_files(repo, {'src/total.py': 'return sum(set(items))\n'})
            fixed = commit_files(repo, {'src/total.py': 'return sum(items)\n'})
            expected_tree = git(repo, 'rev-parse', fixed + '^{tree}')
            # Actions fetches the PR SHA into FETCH_HEAD in a shallow policy checkout.
            runner = Path(tmp)/'trusted'
            git(Path(tmp), 'clone', '--depth=1', repo.as_uri(), str(runner))
            git(runner, 'checkout', '--detach')
            git(runner, 'fetch', '--depth=1', 'origin', head)
            repo = runner
            current = pr(); current['base']['sha'] = current['head']['sha'] = head
            run = sample_run() | {'base_sha': head, 'head_sha': head, 'input_digest': input_digest(current),
                                  'intent': {'head_commit_message':'Count every item; preserve duplicates'}, 'fix_paths': ['src/total.py'], 'created_at': '2026-11-16T00:00:00Z'}
            cfg = validate_config(sample_config() | {'auto_fix': True})
            commits, patches, delayed_reads = [], [], []
            def transport(method, path, data=None):
                if '/pulls/1' in path:
                    return delayed_reads.pop() if delayed_reads else copy.deepcopy(current)
                if '/git/commits/' in path:
                    return commits[0] if commits and path.endswith(commits[0]['sha']) else {'tree': {'sha': head}}
                if path.endswith('/git/blobs'):
                    import base64, hashlib
                    raw = base64.b64decode(data['content'])
                    return {'sha': hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()}
                if path.endswith('/git/trees'): return {'sha': expected_tree}
                if path.endswith('/git/commits'):
                    commits.append(data | {'sha': 'f'*40}); return commits[0]
                if '/git/refs/heads/' in path:
                    delayed_reads.append(copy.deepcopy(current))
                    patches.append(data); current['head']['sha'] = data['sha']
                    raise OSError('response lost')
                raise AssertionError((method, path))
            api = GitHub('unused', transport)
            with mock_patch('time.sleep'):
                first = publish_patch(run, file_proposal()["edits"], cfg, repo, api)
            second = publish_patch(run, file_proposal()["edits"], cfg, repo, api)
            self.assertEqual(first['status'], 'verified')
            self.assertEqual(second, first)
            self.assertEqual(len(commits), 1)
            self.assertIn('Count every item; preserve duplicates',commits[0]['message'])
            self.assertEqual(len(patches), 1)
            self.assertFalse(patches[0]['force'])
            commits[0]['tree'] = '0'*40
            forged = publish_patch(run, file_proposal()["edits"], cfg, repo, api)
            self.assertEqual(forged['reason'], 'stale_head')

    def test_read_after_push_waits_only_for_the_original_head(self):
        from runtime.review_guide.github import observe_published_head
        original = pr()
        published_sha = 'f' * 40
        published = copy.deepcopy(original)
        published['head']['sha'] = published_sha
        run = sample_run() | {'input_digest': input_digest(original)}
        moved = copy.deepcopy(published)
        moved['head']['sha'] = 'c' * 40
        rebased = copy.deepcopy(published)
        rebased['base']['sha'] = 'd' * 40
        cases = [
            ([original, original, published], 'verified', 2),
            ([moved], 'incomplete', 0),
            ([rebased], 'incomplete', 0),
            ([original | {'state': 'closed'}], 'incomplete', 0),
            ([original] * 4, 'incomplete', 3),
        ]
        for responses, status, waits in cases:
            with self.subTest(responses=len(responses), status=status):
                reads = iter(responses)
                def read_only(method, path, data=None):
                    self.assertEqual((method, path), ('GET', '/repos/example/project/pulls/1'))
                    return next(reads)
                with mock_patch('time.sleep') as sleep:
                    result = observe_published_head(run, published_sha, GitHub('', read_only))
                self.assertEqual(result['status'], status)
                self.assertEqual(sleep.call_count, waits)
                if status == 'verified':
                    self.assertEqual(result['input_digest'], input_digest(published))

    def test_published_head_read_must_complete_before_deadline(self):
        from datetime import datetime, timedelta
        from runtime.review_guide.github import observe_published_head
        original = pr()
        run = sample_run() | {'input_digest': input_digest(original)}
        deadline = datetime.fromisoformat(run['deadline_at'].replace('Z', '+00:00'))
        published = copy.deepcopy(original)
        published['head']['sha'] = 'f' * 40
        with mock_patch('runtime.review_guide.github.datetime', wraps=datetime) as clock:
            clock.now.return_value = deadline - timedelta(seconds=1)
            def slow_read(method, path, data):
                clock.now.return_value = deadline
                return published
            result = observe_published_head(run, published['head']['sha'], GitHub('', slow_read))
        self.assertEqual(result, {'status': 'incomplete', 'reason': 'deadline expired'})

    def test_expired_run_cannot_push(self):
        from runtime.review_guide.github import publish_patch
        fake = Fake()
        state = sample_run() | {'deadline_at': '2000-01-01T00:00:00Z'}
        result = publish_patch(state, '', sample_config(), Path('/unused'), GitHub('unused', fake))
        self.assertEqual(result['status'], 'incomplete')
        self.assertEqual(fake.requests, [])
