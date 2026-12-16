"""Тесты для скрипта замера режимов tools/measure_modes.py."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from tools import measure_modes as mm


class TestEvaluatePredictions:
    def test_counts_correct_wrong_no_pair_and_review_on_synthetic_data(self):
        truth = {"1": "10", "2": "20", "3": "30", "4": "40"}
        results = [
            {"vor": "1", "lsr": "10", "cls": "Совпало", "text_sim": 0.9, "is_ambiguous": False},
            {"vor": "2", "lsr": "99", "cls": "Расхождение объёма", "text_sim": 0.35, "is_ambiguous": True},
            {"vor": "3", "lsr": None, "cls": "Нет в рассматриваемой смете", "text_sim": 0.0, "is_ambiguous": False},
            {"vor": "4", "lsr": "40", "cls": "Кандидат — требуется проверка", "text_sim": 0.6, "is_ambiguous": True},
            {"vor": None, "lsr": "50", "cls": "Нет в ВОР", "text_sim": 0.0, "is_ambiguous": False},
        ]

        metrics = mm.evaluate_predictions(results, truth=truth, has_truth=True)

        assert metrics["total_vor"] == 4
        assert metrics["truth_count"] == 4
        assert metrics["correct"] == 2
        assert metrics["wrong"] == 1
        assert metrics["no_pair"] == 1
        # review = is_disputed: pos 2 (ambiguous & sim<0.4), pos 3 (Нет в смете), pos 4 (ambiguous) -> 3
        assert metrics["review"] == 3

    def test_without_truth_sets_correct_and_wrong_to_none(self):
        results = [
            {"vor": "1", "lsr": "10", "cls": "Совпало", "text_sim": 0.9, "is_ambiguous": False},
            {"vor": "2", "lsr": None, "cls": "Нет в рассматриваемой смете", "text_sim": 0.0, "is_ambiguous": False},
        ]

        metrics = mm.evaluate_predictions(results, truth={}, has_truth=False)

        assert metrics["total_vor"] == 2
        assert metrics["truth_count"] == 0
        assert metrics["correct"] is None
        assert metrics["wrong"] is None
        assert metrics["no_pair"] == 1
        assert metrics["review"] == 1


class TestDiffAgainstAlgo:
    def test_classifies_fixed_broken_unchanged_and_disputed_accuracy(self):
        truth = {"1": "10", "2": "20", "3": "30", "4": "40", "5": "50", "6": "60"}
        algo_results = [
            {"vor": "1", "lsr": None, "vor_name": "Поз 1"},
            {"vor": "2", "lsr": "99", "vor_name": "Поз 2"},
            {"vor": "3", "lsr": "30", "vor_name": "Поз 3"},
            {"vor": "4", "lsr": "40", "vor_name": "Поз 4"},
            {"vor": "5", "lsr": "50", "vor_name": "Поз 5"},
            {"vor": "6", "lsr": None, "vor_name": "Поз 6"},
        ]
        llm_results = [
            {"vor": "1", "lsr": "10", "vor_name": "Поз 1", "ai_decision": "Подобрано ИИ"},
            {"vor": "2", "lsr": "20", "vor_name": "Поз 2", "ai_decision": "Переназначено ИИ"},
            {"vor": "3", "lsr": "98", "vor_name": "Поз 3", "ai_decision": "Переназначено ИИ"},
            {"vor": "4", "lsr": None, "vor_name": "Поз 4", "ai_decision": "Отклонено ИИ"},
            {"vor": "5", "lsr": "50", "vor_name": "Поз 5"},
            {"vor": "6", "lsr": None, "vor_name": "Поз 6", "ai_decision": "Отсечено Smart Pruning (<0.20)"},
        ]

        diff = mm.diff_against_algo(algo_results, llm_results, truth)

        assert diff["fixed_count"] == 2
        assert {x["vor"] for x in diff["fixed_items"]} == {"1", "2"}
        assert diff["broken_count"] == 2
        assert {x["vor"] for x in diff["broken_items"]} == {"3", "4"}
        assert diff["unchanged_count"] == 2
        # Позиции 1..4 реально отправлялись модели (позиция 6 отсечена Smart Pruning, 5 не спорная)
        assert diff["disputed_sent_to_llm"] == 4
        assert diff["disputed_resolved_correctly"] == 2


class TestUnavailableModes:
    def test_cloud_mode_without_key_is_marked_not_measured_and_does_not_crash(self):
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("YANDEX_API_KEY", "YANDEX_CLOUD_API_KEY", "YANDEX_FOLDER_ID", "YANDEX_CLOUD_FOLDER")
        }
        with mock.patch.dict(os.environ, clean_env, clear=True):
            status = mm.check_mode_availability("hybrid", env_path=None)

        assert status["available"] is False
        assert status["status"] == "not_measured"
        assert status["reason"]

    def test_local_mode_when_ollama_unreachable_is_marked_not_measured(self):
        status = mm.check_mode_availability(
            "hybrid_local",
            local_base_url="http://127.0.0.1:1/v1",
            local_model="qwen2.5:7b-instruct",
            timeout=0.5,
        )

        assert status["available"] is False
        assert status["status"] == "not_measured"
        assert status["reason"]


class TestStatsHelpers:
    def test_percentile_and_summary_and_per_100_projection(self):
        assert mm.percentile([], 95) == 0.0
        assert mm.percentile([1.0, 2.0, 3.0, 4.0, 5.0], 50) == pytest.approx(3.0)
        assert mm.percentile([1.0, 2.0, 3.0, 4.0, 5.0], 95) == pytest.approx(4.8)

        summary = mm.summarize_series([10.0, 20.0, 15.0])
        assert summary == {"median": 15.0, "min": 10.0, "max": 20.0}

        proj = mm.project_per_100(total_vor=50, total_s=12.5, cost_rub=1.5)
        assert proj["time_per_100_s"] == pytest.approx(25.0)
        assert proj["cost_per_100_rub"] == pytest.approx(3.0)
