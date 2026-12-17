"""T-060 runner --datasets-dir 参数测试（monkeypatch 接缝，零网络）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from eval.harness import runner as extraction_runner
from eval.harness import writing_runner
from eval.harness.loader import GoldenBundle, load_all


def _extraction_fake_report() -> dict:
    return {"samples": [], "run_dir": "tmp_output/fake", "aggregate": {}}


def test_extraction_runner_offline_threads_datasets_dir(monkeypatch, tmp_path):
    captured = {}

    def fake_run_all(datasets_dir=None):
        captured["dir"] = datasets_dir
        return []

    monkeypatch.setattr(extraction_runner, "run_all", fake_run_all)
    monkeypatch.setattr(extraction_runner, "build_report", lambda results: {"aggregate": {}})
    monkeypatch.setattr(extraction_runner, "format_metrics_section", lambda results, aggregate: "")

    code = extraction_runner.main(["--datasets-dir", str(tmp_path)])
    assert code == 0
    assert captured["dir"] == tmp_path


def test_extraction_runner_default_dir_unchanged(monkeypatch):
    captured = {}

    def fake_run_all(datasets_dir=None):
        captured["dir"] = datasets_dir
        return []

    monkeypatch.setattr(extraction_runner, "run_all", fake_run_all)
    monkeypatch.setattr(extraction_runner, "build_report", lambda results: {"aggregate": {}})
    monkeypatch.setattr(extraction_runner, "format_metrics_section", lambda results, aggregate: "")

    extraction_runner.main([])
    assert captured["dir"] is None


def test_extraction_runner_real_threads_datasets_dir(monkeypatch, tmp_path):
    captured = {}
    monkeypatch.setattr(extraction_runner.realmode, "ensure_real_configured", lambda: None)

    def fake_run_real(datasets_dir=None, **kwargs):
        captured["dir"] = datasets_dir
        return _extraction_fake_report()

    monkeypatch.setattr(extraction_runner, "run_real", fake_run_real)
    code = extraction_runner.main(["--real", "--datasets-dir", str(tmp_path)])
    assert code == 0
    assert captured["dir"] == tmp_path


def test_writing_runner_offline_threads_datasets_dir(monkeypatch, tmp_path):
    captured = {}

    def fake_run_all(datasets_dir=None):
        captured["dir"] = datasets_dir
        return []

    monkeypatch.setattr(writing_runner, "run_all", fake_run_all)
    monkeypatch.setattr(writing_runner, "format_summary", lambda results: "")
    monkeypatch.setattr(writing_runner, "build_writing_report", lambda results: {})

    code = writing_runner.main(["--datasets-dir", str(tmp_path)])
    assert code == 0
    assert captured["dir"] == tmp_path


def test_writing_runner_real_threads_datasets_dir(monkeypatch, tmp_path):
    captured = {}
    monkeypatch.setattr(writing_runner.realmode, "ensure_real_configured", lambda: None)

    def fake_run_real(datasets_dir=None, **kwargs):
        captured["dir"] = datasets_dir
        return {"samples": [], "run_dir": "tmp_output/fake", "retrieval_mode": "offline"}

    monkeypatch.setattr(writing_runner, "run_real", fake_run_real)
    code = writing_runner.main(["--real", "--datasets-dir", str(tmp_path)])
    assert code == 0
    assert captured["dir"] == tmp_path


def test_empty_datasets_dir_keeps_error_semantics(tmp_path):
    with pytest.raises(ValueError, match="未在"):
        load_all(tmp_path)


GOLDEN_ROOT = Path(__file__).resolve().parents[1] / "eval" / "datasets" / "golden"


def test_default_golden_discovers_three_single_docs_and_one_bundle():
    samples = load_all(GOLDEN_ROOT)

    assert [sample.name for sample in samples] == [
        "01_engineering",
        "02_goods",
        "03_service",
        "04_multidoc_engineering",
    ]
    bundle = samples[-1]
    assert isinstance(bundle, GoldenBundle)
    assert [doc.meta["doc_id"] for doc in bundle.documents] == [
        "golden04mdmain01",
        "golden04mdaddendum01",
        "golden04mdboq01",
        "golden04mddrawings01",
    ]
