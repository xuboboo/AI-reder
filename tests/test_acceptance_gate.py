"""The delivery gate must refuse incomplete, stale or weakened evidence."""
import json
from types import SimpleNamespace

import pytest

from scripts import check_acceptance as gate


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / 'app').mkdir()
    (tmp_path / 'app/main.py').write_text('original', encoding='utf-8')
    monkeypatch.setattr(gate.shutil, 'which', lambda name: '/node')
    return tmp_path


def runner(monkeypatch, *, failure=None, junit='<testcase name="test_ok"/>', mutation=None):
    calls = []

    def run(command, *, cwd, env, stdout, **kwargs):
        calls.append((command, env))
        step = len(calls)
        if step == 3:
            stdout.write(b'tests/test_fake.py::test_ok\n\n1 test collected\n')
        if step == 4:
            if junit is not None:
                path = next(arg.split('=', 1)[1] for arg in command if arg.startswith('--junitxml='))
                gate.Path(path).write_text(f'<testsuites><testsuite>{junit}</testsuite></testsuites>', encoding='utf-8')
            if mutation:
                mutation(cwd)
        return SimpleNamespace(returncode=1 if failure == step else 0)

    monkeypatch.setattr(gate.subprocess, 'run', run)
    return calls


def summary(destination):
    return json.loads((destination / 'summary.json').read_text(encoding='utf-8'))


def test_gate_requires_fresh_complete_results_and_removes_selection_options(project, monkeypatch):
    monkeypatch.setenv('PYTEST_ADDOPTS', '-k nonexistent')
    calls = runner(monkeypatch)
    code, destination = gate.run_gate(project, 'node')
    assert code == 0 and summary(destination)['status'] == 'passed'
    assert summary(destination)['full_suite']['tests'] == 1
    assert len(calls) == 4 and all('PYTEST_ADDOPTS' not in env for _, env in calls)
    assert all('tests' in command and 'addopts=' in command for command, _ in calls[2:])
    assert all(command[command.index('-W') + 1] == 'error' for command, _ in calls[2:])
    # A new run cannot inherit a former successful JUnit report.
    runner(monkeypatch, junit=None)
    second_code, second = gate.run_gate(project, 'node')
    assert second != destination and second_code == 1
    assert summary(second)['status'] == 'failed'


@pytest.mark.parametrize('step', [1, 2, 3, 4])
def test_any_failed_command_stops_the_gate(project, monkeypatch, step):
    calls = runner(monkeypatch, failure=step)
    code, destination = gate.run_gate(project, 'node')
    assert code == 1 and len(calls) == step
    assert summary(destination)['status'] == 'failed'


@pytest.mark.parametrize('junit', [
    '<testcase><skipped/></testcase>', '<testcase><failure/></testcase>',
    '<testcase><error/></testcase>', '', '<testcase/><testcase/>', '<broken',
])
def test_incomplete_results_cannot_pass_despite_zero_process_exit(project, monkeypatch, junit):
    runner(monkeypatch, junit=junit)
    code, destination = gate.run_gate(project, 'node')
    assert code == 1 and summary(destination)['status'] == 'failed'


@pytest.mark.parametrize('change', ['edit', 'add', 'delete'])
def test_source_changes_during_tests_invalidate_the_run(project, monkeypatch, change):
    def mutate(root):
        if change == 'edit':
            (root / 'app/main.py').write_text('changed', encoding='utf-8')
        elif change == 'add':
            (root / 'app/new.py').write_text('new', encoding='utf-8')
        else:
            (root / 'app/main.py').unlink()
    runner(monkeypatch, mutation=mutate)
    code, destination = gate.run_gate(project, 'node')
    assert code == 1 and summary(destination)['changed_files']


def test_missing_node_is_a_failure_not_a_skipped_frontend_check(project, monkeypatch):
    monkeypatch.setattr(gate.shutil, 'which', lambda name: None)
    calls = runner(monkeypatch)
    code, destination = gate.run_gate(project, 'node')
    assert code == 1 and summary(destination)['status'] == 'failed' and not calls


def test_snapshot_excludes_evidence_caches_and_local_credentials(project):
    expected = gate.source_snapshot(project)
    for name in ['outputs/old.json', 'app/__pycache__/main.pyc', 'app/.env.backup', '.env']:
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('excluded', encoding='utf-8')
    assert gate.source_snapshot(project) == expected
