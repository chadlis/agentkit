"""agentkit supports Python 3.12 and 3.13 (chadlis/agentkit, PR 1 of the owner's team specification). Each of `ci.yml` and `e2e.yml` runs on both, so every test here runs under each version in CI."""

import subprocess
import sys
import tomllib
from pathlib import Path

import yaml

from agentkit import conductor
from agentkit.cli import main
from agentkit.ledger import read_records
from test_held_out import evaluator_job

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SUPPORTED = ["3.12", "3.13"]


def test_the_package_and_its_lock_declare_python_3_12_and_3_13():
    manifest = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert manifest["project"]["requires-python"] == ">=3.12,<3.14"
    assert lock["requires-python"] == ">=3.12, <3.14"
    assert f"{sys.version_info.major}.{sys.version_info.minor}" in SUPPORTED


def test_agentkit_imports_and_prints_its_help_in_a_process_of_its_own():
    imported = subprocess.run([sys.executable, "-c", "import agentkit, sys; print(agentkit.__version__, sys.version_info[:2])"], capture_output=True, text=True)
    assert imported.returncode == 0, imported.stderr
    assert imported.stdout.split()[0] == "0.0.0"
    script = Path(sys.executable).with_name("agentkit")
    assert script.is_file(), f"the agentkit command is not installed next to {sys.executable}"
    helped = subprocess.run([str(script), "--help"], capture_output=True, text=True)
    assert helped.returncode == 0, helped.stderr
    assert helped.stdout.startswith("usage: agentkit")


def test_the_test_workflows_run_every_job_on_python_3_12_and_3_13():
    for name in ("ci.yml", "e2e.yml"):
        workflow = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
        for job_name, job in workflow["jobs"].items():
            strategy = job.get("strategy", {})
            assert strategy.get("matrix", {}).get("python") == SUPPORTED, (name, job_name)
            assert strategy.get("fail-fast") is False, (name, job_name)
            [setup] = [step for step in job["steps"] if step.get("uses", "").startswith("astral-sh/setup-uv@")]
            assert setup["with"]["python-version"] == "${{ matrix.python }}", (name, job_name)


def test_hypotrail_runs_under_the_kits_own_python_by_default(monkeypatch):
    monkeypatch.delenv(conductor.HYPOTRAIL_PYTHON, raising=False)
    assert conductor.hypotrail_command() == [sys.executable, "-m", "hypotrail"]
    monkeypatch.setenv(conductor.HYPOTRAIL_PYTHON, "")
    assert conductor.hypotrail_command() == [sys.executable, "-m", "hypotrail"]


def test_hypotrail_runs_under_another_python_when_one_is_named(monkeypatch, tmp_path):
    # The pinned Hypotrail needs Python 3.13: a kit on 3.12 runs it with a Python of its own.
    other = tmp_path / "hypotrail-python" / "bin" / "python"
    monkeypatch.setenv(conductor.HYPOTRAIL_PYTHON, str(other))
    assert conductor.hypotrail_command() == [str(other), "-m", "hypotrail"]


def test_the_e2e_workflow_gives_hypotrail_a_python_3_13_of_its_own_on_the_3_12_leg():
    text = (WORKFLOWS / "e2e.yml").read_text(encoding="utf-8")
    assert f"{conductor.HYPOTRAIL_PYTHON}=" in text
    assert "uv venv --python 3.13" in text


def test_the_evaluator_job_stays_on_python_3_13_with_hypotrail_in_its_own_environment():
    # The held-out job is unchanged by this PR: one Python, the one Hypotrail pins, and no other Python for Hypotrail.
    text = (WORKFLOWS / "evaluator.yml").read_text(encoding="utf-8")
    assert 'python-version: "3.13"' in text
    assert conductor.HYPOTRAIL_PYTHON not in text


def test_the_evaluator_refuses_another_python_for_hypotrail_before_anything_is_recorded(monkeypatch, tmp_path, capsys):
    # The held-out reading runs the Hypotrail installed beside the kit, as evaluator.yml installs it, and no other.
    evaluator_job(monkeypatch)
    monkeypatch.setenv(conductor.HYPOTRAIL_PYTHON, str(tmp_path / "hypotrail-python" / "bin" / "python"))
    out = tmp_path / "published"
    assert main(["evaluate", "--workload-dir", str(tmp_path / "workload"), "--candidate", "concise", "--out", str(out)]) == 2
    assert f"invalid input: {conductor.HYPOTRAIL_PYTHON} is set" in capsys.readouterr().err
    assert read_records() == []
    assert not out.exists()
