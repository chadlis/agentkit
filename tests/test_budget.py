"""The budget, `budget.json` of the working directory (`docs/design.md`, section 5): every limit is checked before spending, and a run that would exceed one exits 8 with a `refused` ledger record and starts nothing. Offline; no model call."""

import json
import re
from pathlib import Path

import pytest

from agentkit import budget, evaluator
from agentkit.adapters import agent, live
from agentkit.adapters.scripted import ScriptedAdapter
from agentkit.cli import main
from agentkit.harness import run
from agentkit.ledger import counts, read_records
from test_held_out import count_adapter_calls, evaluator_job

ROOT = Path(__file__).resolve().parents[1]


def write_budget(**limits) -> None:
    """The versioned `budget.json` in the working directory, with `limits` replacing its keys."""
    budget = json.loads((ROOT / "budget.json").read_text(encoding="utf-8")) | limits
    Path("budget.json").write_text(json.dumps(budget), encoding="utf-8")


def dev_run(workload_dir: Path) -> int:
    return main(["run", "--workload-dir", str(workload_dir), "--set", "dev", "--adapter", "scripted", "--fixture", "concise"])


def test_a_dev_budget_of_2_runs_twice_then_refuses_the_third_with_exit_8_and_the_ledger_counts_2_completed_and_1_refused(workload_dir, monkeypatch):
    write_budget(dev_runs=2)
    calls = count_adapter_calls(monkeypatch)
    # The second run spends the last dev run and fires budget-reached@1 (exit 3); a person's words resume its stop.
    assert [dev_run(workload_dir) for _ in range(2)] == [0, 3]
    words = Path("words.txt")
    words.write_text("Example words written for this test, not a person's: resume.\n", encoding="utf-8")
    assert main(["decide", "--mark", "human", "--words-file", str(words), "--question", "Resume?", "--option", "resume", "--stop", "STOP-r-0002"]) == 0
    assert dev_run(workload_dir) == 8
    assert len(calls) == 2 * 30
    assert counts(read_records())["dev"] == {"completed": 2, "failed": 0, "refused": 1, "running": 0}
    refused = read_records()[-1]
    assert (refused["status"], refused["reason"], refused["pairs"]) == ("refused", "dev_runs", [])


def test_a_second_held_out_reading_of_the_same_configuration_is_refused_with_a_refused_record(workload_dir, monkeypatch):
    write_budget(held_out_readings=1)
    evaluator_job(monkeypatch)
    fixture = workload_dir / "fixtures" / "answers-concise.jsonl"
    with evaluator.entry_point():
        run(workload_dir, "public_check", ScriptedAdapter(fixture))
        calls = count_adapter_calls(monkeypatch)
        try:
            run(workload_dir, "public_check", ScriptedAdapter(fixture))
        except Exception as error:
            refusal = type(error).__name__
        else:
            refusal = None
    assert (refusal, len(calls)) == ("BudgetRefused", 0)
    assert [(record["status"], record.get("reason")) for record in read_records()] == [("completed", None), ("refused", "held_out_readings")]


def test_a_run_without_a_budget_file_is_invalid_input_and_records_nothing(workload_dir):
    Path("budget.json").unlink()
    assert dev_run(workload_dir) == 2
    assert read_records() == []


def test_a_legacy_budget_can_still_run_dev_and_conduct(workload_dir):
    path = Path("budget.json")
    limits = json.loads(path.read_text(encoding="utf-8"))
    del limits["held_out_total_readings"]
    path.write_text(json.dumps(limits), encoding="utf-8")
    assert dev_run(workload_dir) == 0
    assert main([
        "conduct", "--workload-dir", str(workload_dir), "--set", "dev", "--configurations", "concise,verbose",
    ]) == 0
    assert counts(read_records())["dev"]["completed"] == 3


MODEL = "claude-haiku-5-5"
CHINOOK_DEV_CASES = 30
WORKFLOWS = ROOT / ".github" / "workflows"


def test_the_versioned_budget_allows_one_bounded_live_run_of_its_one_priced_model():
    limits = budget.load(ROOT / "budget.json")
    reason = json.loads((ROOT / "budget.json").read_text(encoding="utf-8"))["reason"]
    # The owner's words and their date, as the source of the ceiling.
    assert "« 7 20 dollars mnt et après »" in reason and "2026-11-29" in reason
    assert limits.live == budget.Ceiling(calls=200, tokens=30_000_000, usd=20)
    assert set(limits.prices) == {MODEL}
    entry = limits.prices[MODEL]
    assert entry == {
        "input_usd_per_mtok": 0.5,
        "output_usd_per_mtok": 2.5,
        "cache_write_usd_per_mtok": 0.625,
        "cache_read_usd_per_mtok": 0.05,
        "as_of": "2026-11-29",
        "source": entry["source"],
    }
    assert entry["source"].startswith("https://platform.claude.com/docs/en/about-claude/pricing")


def test_the_live_ceiling_bounds_match_one_dev_run_of_the_tool_using_agent():
    limits = budget.load(ROOT / "budget.json")
    episode = agent.Limits()
    # Every model turn of every dev Episode, with room for retries.
    assert limits.live.calls >= CHINOOK_DEV_CASES * episode.model_turns
    # The token ceiling counted at the model's price spends less than the usd ceiling, even all of it at the output price of an Episode's budget.
    price = limits.price(MODEL)
    output = CHINOOK_DEV_CASES * episode.output_token_budget
    worst = ((limits.live.tokens - output) * live.CACHE_PRICE_FACTOR * price.input_usd_per_mtok + output * price.output_usd_per_mtok) / 1e6
    assert worst <= limits.live.usd


def test_a_cache_price_the_meter_would_under_count_is_refused():
    assert budget.CACHE_PRICE_FACTOR == live.CACHE_PRICE_FACTOR
    good = json.loads((ROOT / "budget.json").read_text(encoding="utf-8"))
    entry = good["prices"][MODEL]
    for change in (
        {"cache_write_usd_per_mtok": entry["input_usd_per_mtok"] * 2},
        {"cache_read_usd_per_mtok": 0},
        {"cache_write_usd_per_mtok": "0.625"},
        {"discount": 0.1},
    ):
        bad = good | {"prices": {MODEL: entry | change}}
        with pytest.raises(budget.BudgetError):
            budget.parse(json.dumps(bad).encode(), "budget.json")
    without_cache = {key: value for key, value in entry.items() if not key.startswith("cache_")}
    assert budget.parse(json.dumps(good | {"prices": {MODEL: without_cache}}).encode(), "budget.json").price(MODEL).input_usd_per_mtok == 0.5


def test_a_live_run_of_a_model_the_versioned_budget_does_not_price_is_refused_before_any_call(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(live.AnthropicClient, "send", lambda self, *args, **kwargs: called.append(args))
    monkeypatch.setenv("AGENTKIT_ANTHROPIC_API_KEY", "not-a-real-key")
    workload = tmp_path / "w"
    workload.mkdir()
    (workload / "workload.json").write_text(json.dumps({"cases": {"dev": "dev.jsonl"}}), encoding="utf-8")
    (workload / "dev.jsonl").write_text(json.dumps({"case_id": "C1", "question": "Q?", "group": "g", "family": "f"}) + "\n", encoding="utf-8")
    code = main(["run", "--workload-dir", str(workload), "--set", "dev", "--adapter", "live", "--live", "--model", "claude-unpriced-model"])
    assert (code, called, read_records()) == (2, [], [])


def test_no_workflow_runs_a_live_adapter_or_holds_a_key():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        assert re.findall(r"--live\b|live-tools|--adapter live|secrets\.|API_KEY", text) == [], path.name


def test_the_first_live_run_document_names_the_versioned_model_dev_only_and_the_key_for_one_command():
    text = (ROOT / "docs" / "first-live-run.md").read_text(encoding="utf-8")
    assert f"--model {MODEL}" in text and "--set dev" in text and "--adapter live-tools" in text
    assert 'AGENTKIT_ANTHROPIC_API_KEY="$HYPOTRAIL_ANTHROPIC_API_KEY" uv run --locked --no-sync agentkit run --live' in text
    assert "--set public_check" not in text and "export AGENTKIT_ANTHROPIC_API_KEY" not in text
