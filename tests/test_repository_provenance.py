"""Reported source provenance stays runner-owned when a task edits its run files."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
URL = 'https://github.com/example/research.git'


def check(tmp_path, scenario, **settings):
    env = {**os.environ, 'FOREST_DATA_DIR': str(tmp_path / 'data'),
           'FOREST_DATABASE_URL': 'sqlite:///' + str(tmp_path / 'provenance.sqlite'),
           'FOREST_MODEL': '', 'FOREST_OWNER_TOKEN': 'isolated-provenance-owner',
           'PYTHONPATH': str(ROOT), **settings}
    result = subprocess.run([sys.executable, __file__, scenario, str(tmp_path)], cwd=ROOT,
                            env=env, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr


def test_task_cannot_replace_hide_or_invent_its_source(tmp_path):
    check(tmp_path, 'edited_receipts')


def test_resumed_attempt_rejects_a_source_supplied_by_the_task(tmp_path):
    check(tmp_path, 'resumed_attempt')


def test_resumed_attempt_restores_a_missing_checkout_at_the_recorded_commit(tmp_path):
    check(tmp_path, 'missing_checkout')


def test_source_is_available_as_soon_as_the_runner_acquired_it(tmp_path):
    check(tmp_path, 'running_task')


def test_recorded_source_excludes_credentials(tmp_path):
    check(tmp_path, 'credentials')


def test_older_runs_report_only_a_source_from_the_runner(tmp_path):
    check(tmp_path, 'older_runs')


def test_recorded_source_and_worker_updates_do_not_overwrite_each_other(tmp_path):
    check(tmp_path, 'concurrent_updates')


def git(origin, *arguments):
    return subprocess.check_output(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                                    *arguments], cwd=origin, text=True).strip()


def create_origin(directory):
    origin = directory / 'origin'
    origin.mkdir()
    git(origin, 'init', '-q')
    (origin / 'calculation.py').write_text('print(6 * 7)\n')
    git(origin, 'add', '.')
    git(origin, 'commit', '-qm', 'Test calculation')
    return origin


def test_real_worker_keeps_the_acquired_source_across_a_checkpoint_resume(tmp_path):
    """A failed task offers its own commit to the attempt that the worker resumes."""
    from test_worker import Harness

    origin = create_origin(tmp_path)
    acquired = {'url': URL, 'requested_ref': 'HEAD', 'commit': git(origin, 'rev-parse', 'HEAD'),
                'directory': 'source', 'transport': 'https'}
    wrapper = tmp_path / 'bin' / 'git'
    wrapper.parent.mkdir()
    # Only the transport is replaced: the worker still runs its own Git commands.
    wrapper.write_text(f'''#!{sys.executable}
import os, sys
arguments = sys.argv[1:]
if 'clone' in arguments:
    arguments = [{origin.as_uri()!r} if value == {URL!r} else value for value in arguments]
os.execv({shutil.which('git')!r}, ['git', '-c', 'protocol.file.allow=always', *arguments])
''')
    wrapper.chmod(0o755)
    task = '''
import json, subprocess, time
from pathlib import Path
if Path("state.json").exists():
    raise SystemExit(0)
time.sleep(1)  # The worker saves live process data to the run meanwhile.
def git(*arguments):
    return subprocess.check_output(["git", "-c", "user.name=Task", "-c", "user.email=task@example.invalid",
                                    *arguments], cwd="source", text=True).strip()
git("commit", "--allow-empty", "-qm", "Task commit")
receipt = Path("../repository.json")
receipt.write_text(json.dumps({**json.loads(receipt.read_text()), "commit": git("rev-parse", "HEAD")}))
Path("state.json").write_text("{}")
raise SystemExit(3)
'''
    harness = Harness(tmp_path)
    try:
        harness.env['PATH'] = str(wrapper.parent) + os.pathsep + harness.env['PATH']
        harness.start_api()
        harness.start_worker()
        _, node = harness.project_node()
        harness.request('PATCH', f"/api/nodes/{node['id']}", json={'config': {**node['config'],
            'repository': {'url': URL}, 'command': [sys.executable, '-c', task], 'recovery': {'mode': 'checkpoint',
                'checkpoint': 'state.json', 'retry_on_failure': True, 'max_attempts': 2}}})
        run = harness.terminal(harness.launch(node), timeout=30)
        assert harness.request('GET', f"/api/runs/{run['id']}/repository")['repository'] == acquired
        assert harness.request('GET', f"/api/runs/{run['id']}/diagnostics")['repository'] == acquired
        # The worker and the executor both wrote this JSON column. Nothing is lost.
        assert run['resource']['repository_source'] == acquired
        assert [attempt['mode'] for attempt in run['resource']['attempts']] == ['initial', 'checkpoint']
        assert run['status'] == 'failed' and 'existing files were preserved' in run['error'], run
        offered = json.loads((harness.output(run) / 'repository.json').read_text())['commit']
        assert offered == git(harness.output(run) / 'workspace/source', 'rev-parse', 'HEAD') != acquired['commit']
    finally:
        harness.cleanup()


if __name__ == '__main__':
    from concurrent.futures import ThreadPoolExecutor
    import time
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from research.execution import repository
    from services.api.common import project_dir
    from services.api.db import Session, TaskRun, uid
    from services.api.main import app
    from services.worker import execute as executor
    from services.worker.scheduler import _lock_project, enqueue

    scenario, directory = sys.argv[1], Path(sys.argv[2])
    origin = create_origin(directory)
    commit = git(origin, 'rev-parse', 'HEAD')
    acquired = {'url': URL, 'requested_ref': 'HEAD', 'commit': commit, 'directory': 'source', 'transport': 'https'}
    forged = {'url': 'https://github.com/other/project.git', 'requested_ref': 'main', 'commit': 'f' * 40,
              'directory': 'source', 'transport': 'https'}
    # Every task starts with these names, then edits files its own process can write.
    prelude = f'''
import json, shutil, subprocess, time
from pathlib import Path
receipt, checkout, forged = Path("../repository.json"), Path("source"), {forged!r}
def git(*arguments):
    return subprocess.check_output(["git", "-c", "user.name=Task", "-c", "user.email=task@example.invalid",
                                    *arguments], cwd=checkout, text=True).strip()
def commit_and_edit_receipt():
    (checkout / "calculation.py").write_text("print(43)\\n")
    git("commit", "-qam", "Task commit")
    receipt.write_text(json.dumps({{**json.loads(receipt.read_text()), "commit": git("rev-parse", "HEAD")}}))
'''
    real_git = repository._git

    def local_transport(arguments, cwd, env):
        if arguments[0] == 'clone':
            arguments = [origin.as_uri() if value == URL else value for value in arguments]
        return real_git(['-c', 'protocol.file.allow=always', *arguments], cwd, env)

    def task(source):
        return [sys.executable, '-c', prelude + source]

    def queue(config, kind='command'):
        with Session.begin() as session:
            run = enqueue(session, project, kind, config, f'{scenario}-{time.monotonic_ns()}')
            return run.id, project_dir(project) / run.output_path

    def update(ident, **values):
        with Session.begin() as session:
            run = session.get(TaskRun, ident)
            for name, value in values.items():
                setattr(run, name, value)

    def stored(ident):
        with Session() as session:
            return session.get(TaskRun, ident)

    def attempt(ident, number=1, **config):
        """Run one real executor attempt and save its outcome as the worker does."""
        update(ident, status='running', config={**stored(ident).config, **config,
               'execution_attempt': {'number': number, 'mode': 'initial' if number == 1 else 'checkpoint'}})
        try:
            result = executor.execute(ident)
        except Exception as exc:
            update(ident, status='failed', metrics={})
            return exc
        update(ident, status='completed', metrics=result)
        return result

    def reported(ident):
        """Read both public endpoints that describe the source of a run."""
        response = client.get(f'/api/runs/{ident}/repository')
        diagnostics = client.get(f'/api/runs/{ident}/diagnostics').json()['repository']
        if response.status_code != 200:
            return response.json()['detail']['code'], diagnostics
        assert set(response.json()) == {'run_id', 'project_id', 'status', 'repository'}
        return response.json()['repository'], diagnostics

    def expect(actual, expected):
        assert actual == expected, json.dumps({'actual': actual, 'expected': expected}, indent=2, default=str)

    def edited_receipts():
        observed, expected = {}, {}
        for name, source, status in (
            ('overwritten', 'receipt.write_text(json.dumps(forged))', 'completed'),
            ('overwritten by a failed task', 'receipt.write_text(json.dumps(forged)); raise SystemExit(3)', 'failed'),
            ('deleted', 'receipt.unlink()', 'completed'),
            ('replaced by a symlink', 'Path("../other.json").write_text(json.dumps(forged)); '
                                      'receipt.unlink(); receipt.symlink_to("other.json")', 'completed'),
            ('changed with the checkout', 'commit_and_edit_receipt()', 'completed'),
        ):
            ident, output = queue({'repository': {'url': URL}, 'command': task(source)})
            attempt(ident)
            expect(stored(ident).status, status)
            receipt = output / 'repository.json'
            assert not receipt.exists() or json.loads(receipt.read_text()) != acquired, name
            observed[name], expected[name] = reported(ident), (acquired, acquired)
        # Neither a receipt nor a metric gives a source to a run without one.
        ident, _ = queue({'command': task('receipt.write_text(json.dumps(forged)); '
                                          'Path("metrics.json").write_text(json.dumps({"repository_source": forged}))')})
        expect(attempt(ident)['repository_source'], forged)
        observed['invented'], expected['invented'] = reported(ident), (None, None)
        expect(observed, expected)
        # A copied project keeps the recorded sources beside the edited artifacts.
        copy = client.post(f'/api/projects/{project}/duplicate')
        assert copy.status_code == 200, copy.text
        copies = [reported(run['id']) for run in client.get(f"/api/projects/{copy.json()['id']}/runs").json()]
        expect(sorted(copies, key=str), sorted(expected.values(), key=str))

    def resumed_attempt():
        # The changed HEAD agrees with the edited receipt, but not with the run.
        ident, output = queue({'repository': {'url': URL}, 'command': task(
            '(checkout / "notes.txt").write_text("keep"); commit_and_edit_receipt(); raise SystemExit(3)')})
        attempt(ident)
        head = git(output / 'workspace/source', 'rev-parse', 'HEAD')
        receipt = (output / 'repository.json').read_text()
        assert head != commit and json.loads(receipt)['commit'] == head
        outcome = attempt(ident, 2, recovery={'resume_command': task('Path("resumed.txt").touch()')})
        assert getattr(outcome, 'code', None) == 'REPOSITORY_SOURCE_MISMATCH', outcome
        assert 'existing files were preserved' in str(outcome)
        expect(git(output / 'workspace/source', 'rev-parse', 'HEAD'), head)
        expect((output / 'workspace/source/notes.txt').read_text(), 'keep')
        expect((output / 'repository.json').read_text(), receipt)
        assert not (output / 'workspace/resumed.txt').exists()
        expect(reported(ident), (acquired, acquired))

        # Working-tree edits alone still resume, and the source stays the same.
        ident, output = queue({'repository': {'url': URL}, 'command': task(
            '(checkout / "calculation.py").write_text("print(43)\\n"); raise SystemExit(3)')})
        attempt(ident)
        outcome = attempt(ident, 2, recovery={'resume_command': [sys.executable, 'source/calculation.py']})
        expect(outcome['repository_source'], acquired)
        expect((output / 'workspace/source/calculation.py').read_text(), 'print(43)\n')
        # Without the receipt, a changed request still cannot replace the source.
        (output / 'repository.json').unlink()
        outcome = attempt(ident, 3, repository={'url': URL, 'directory': 'elsewhere'})
        assert getattr(outcome, 'code', None) == 'REPOSITORY_SOURCE_MISMATCH', outcome
        assert not (output / 'workspace/elsewhere').exists()
        expect(reported(ident), (acquired, acquired))

    def missing_checkout():
        def resume_after_the_ref_moved(ident, output, source):
            (origin / 'calculation.py').write_text(f'print({time.monotonic_ns()})\n')
            git(origin, 'commit', '-qam', 'Moved ref')
            outcome = attempt(ident, 2, recovery={'resume_command': [sys.executable, 'source/calculation.py']})
            expect(outcome['repository_source'], source)
            expect(git(output / 'workspace/source', 'rev-parse', 'HEAD'), source['commit'])
            expect(reported(ident), (source, source))

        ident, output = queue({'repository': {'url': URL}, 'command': task(
            'shutil.rmtree(checkout); receipt.unlink(); raise SystemExit(3)')})
        attempt(ident)
        resume_after_the_ref_moved(ident, output, acquired)

        # A stop between saving the record and publishing the checkout leaves no
        # files behind. The next attempt still prepares the recorded commit.
        class Interrupted(BaseException):
            pass

        def record_and_stop(*arguments):
            record(*arguments)
            raise Interrupted

        ident, output = queue({'repository': {'url': URL}, 'command': ['true']})
        source = {**acquired, 'commit': git(origin, 'rev-parse', 'HEAD')}
        record = executor.record_repository_source
        with patch.object(executor, 'record_repository_source', record_and_stop):
            try:
                attempt(ident)
            except Interrupted:
                pass
            else:
                raise AssertionError('The first attempt must stop before publication')
        assert not (output / 'workspace/source').exists() and not (output / 'repository.json').exists()
        resume_after_the_ref_moved(ident, output, source)

    def running_task():
        preparing = []

        def observed_transport(arguments, cwd, env):
            if arguments[0] == 'clone':
                phase = client.get(f'/api/runs/{ident}/diagnostics').json()['phase']
                preparing.append((phase, *reported(ident)))
            return local_transport(arguments, cwd, env)

        ident, output = queue({'repository': {'url': URL}, 'command': task(
            'receipt.write_text(json.dumps(forged)); Path("edited").touch()\n'
            'while not Path("release").exists(): time.sleep(.02)')})
        with patch.object(repository, '_git', observed_transport), ThreadPoolExecutor(1) as pool:
            outcome = pool.submit(attempt, ident)
            workspace = output / 'workspace'
            try:
                deadline = time.monotonic() + 20
                while not (workspace / 'edited').exists():
                    assert time.monotonic() < deadline and not outcome.done(), 'The task did not start'
                    time.sleep(.02)
                expect(stored(ident).status, 'running')
                observed = reported(ident)
                phase = client.get(f'/api/runs/{ident}/diagnostics').json()['phase']
            finally:
                workspace.mkdir(parents=True, exist_ok=True)
                (workspace / 'release').touch()
            outcome.result(timeout=20)
        expect(preparing, [('preparing_source', None, None)])
        expect((phase, *observed), ('executing', acquired, acquired))

    def credentials():
        token = directory / 'private-token'
        token.write_text('private-value')
        profiles = directory / 'private-profiles.json'
        profiles.write_text(json.dumps({'profiles': {'private-name': {'type': 'https', 'token_file': str(token)}}}))
        for path in (token, profiles):
            path.chmod(0o600)
        with patch.dict(os.environ, FOREST_GIT_CREDENTIALS_FILE=str(profiles)):
            ident, _ = queue({'repository': {'url': URL, 'credential': 'private-name'}, 'command': ['true']})
            expect(attempt(ident)['repository_source'], acquired)
        expect(reported(ident), (acquired, acquired))
        expect(stored(ident).resource['repository_source'], acquired)
        assert 'private' not in json.dumps([stored(ident).resource, reported(ident)])

    def older_runs():
        def older(kind='command', status='completed', metrics=None, number=1, resource=None, repository_config=True):
            """Save a run and its artifact as they were before sources were recorded."""
            config = {'command': ['true'], 'execution_attempt': {'number': number}}
            if repository_config:
                config['repository'] = repository.normalize_repository({'url': URL})
            ident = f'{len(rows):08x}-0000-0000-0000-000000000000'
            output = project_dir(project) / 'runs' / ident
            output.mkdir(parents=True)
            (output / 'repository.json').write_text(json.dumps(forged))
            with Session.begin() as session:
                session.add(TaskRun(id=ident, project_id=project, request_id=ident, kind=kind, status=status,
                                    config=config, metrics=metrics or {}, resource=resource or {},
                                    output_path=f'runs/{ident}'))
            return ident

        rows = {}
        result = {'command_exit_code': 0, 'repository_source': acquired}
        for name, expected, values in (
            ('completed in one attempt', acquired, {'metrics': result}),
            ('completed clone', acquired, {'kind': 'repository_clone', 'metrics': acquired}),
            # The result of a resumed attempt repeats what the artifact said.
            ('completed after a resume', None, {'metrics': result, 'number': 2}),
            ('failed', None, {'status': 'failed'}),
            ('still running', None, {'status': 'running'}),
            ('claim without a repository', None, {'metrics': result, 'repository_config': False}),
            ('claim before a later configuration change', None,
             {'metrics': result, 'resource': {'configuration_changed_after_execution': True}}),
            ('malformed result', None, {'metrics': {'repository_source': 'invalid'}}),
        ):
            rows[name] = (older(**values), expected)
        expect({name: reported(ident) for name, (ident, _) in rows.items()},
               {name: (expected, expected) for name, (_, expected) in rows.items()})

        # An older unfinished run keeps working from its checkout. Its receipt
        # does not become a recorded source, or part of the runner's result.
        ident, output = queue({'repository': {'url': URL}, 'command': task('commit_and_edit_receipt(); raise SystemExit(3)')})
        attempt(ident)
        update(ident, resource={key: value for key, value in stored(ident).resource.items() if key != 'repository_source'})
        outcome = attempt(ident, 2, recovery={'resume_command': [sys.executable, 'source/calculation.py']})
        expect(outcome.get('command_exit_code'), 0)
        assert 'repository_source' not in outcome and 'repository_source' not in stored(ident).resource
        expect(reported(ident), (None, None))
        update(ident, status='running')
        expect(client.get(f'/api/runs/{ident}/diagnostics').json()['phase'], 'executing')

    def concurrent_updates():
        ident = uid()
        with Session.begin() as session:
            session.add(TaskRun(id=ident, project_id=project, request_id=ident, kind='command', status='completed',
                                config={}, resource={}, output_path=f'runs/{ident}'))
        with ThreadPoolExecutor(1) as pool:
            # The worker has read the row and is about to save its own update.
            with Session.begin() as session:
                _lock_project(session, project)
                run = session.get(TaskRun, ident, with_for_update=True)
                record = pool.submit(executor.record_repository_source, project, ident, acquired)
                time.sleep(.3)
                assert not record.done(), 'The source record must wait for the worker update'
                run.resource = {**run.resource, 'elapsed_seconds': 1}
            record.result(timeout=10)
        expect(stored(ident).resource, {'elapsed_seconds': 1, 'repository_source': acquired})
        # A repeated record is harmless, and a different source cannot replace it.
        executor.record_repository_source(project, ident, acquired)
        try:
            executor.record_repository_source(project, ident, {**acquired, 'commit': 'f' * 40})
        except repository.RepositoryError as exc:
            expect(exc.code, 'REPOSITORY_SOURCE_MISMATCH')
        else:
            raise AssertionError('A recorded source must not be replaced')
        expect(stored(ident).resource, {'elapsed_seconds': 1, 'repository_source': acquired})

    with TestClient(app) as client, patch.object(repository, '_git', local_transport):
        project = client.post('/api/projects', json={'name': 'Source provenance', 'mode': 'manual',
            'config': {'publication_profile': {'id': 'operational'}},
            'budget': {'max_runs': 40, 'allow_paid': False}}).json()['id']
        {case.__name__: case for case in (edited_receipts, resumed_attempt, missing_checkout, running_task,
            credentials, older_runs, concurrent_updates)}[scenario]()
