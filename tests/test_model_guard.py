"""Тесты защитных правил ИИ-арбитра (Задание 15, src/llm_resolver.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict

import pytest

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import llm_resolver
from parsers import Item


class _FakeClient:
    """Фиктивный клиент LLM без сетевых вызовов с детерминированными ответами по подстроке промпта."""

    def __init__(self, responses_by_substr: Dict[str, dict]):
        self.provider = "fake"
        self.model = "fake-guard-test"
        self.responses_by_substr = responses_by_substr
        self.total_input_tokens = 0
        self.total_output_tokens = 0

    def ask(self, system: str, user: str) -> str:
        for substr, payload in self.responses_by_substr.items():
            if substr in user:
                return json.dumps(payload, ensure_ascii=False)
        return json.dumps({"action": "CONFIRM", "candidate": 1, "confidence": 0.9, "reason": "ok"})


def _make_row(v: Item, l: Item | None, cls: str = "Совпало", is_ambig: bool = True, text_sim: float = 0.40):
    return {
        "vor": v.num,
        "lsr": l.num if l else None,
        "cls": cls if l else "Нет в рассматриваемой смете",
        "score": 0.7 if l else 0.0,
        "text_sim": text_sim if l else 0.0,
        "explanation": "алгоритм",
        "vor_item": v,
        "lsr_item": l,
        "vor_row": v.row,
        "lsr_row": l.row if l else None,
        "is_ambiguous": is_ambig,
        "ambiguity_type": "competition" if l else "unmatched",
        "conflict_reason": "тестовая коллизия",
        "competing_candidates": [],
    }


class TestModelGuardRule1WorkToMaterial:
    def test_blocks_work_to_material_reassign_and_allows_equipment(self, tmp_path, monkeypatch):
        monkeypatch.setattr(llm_resolver, "ENABLE_GUARD_WORK_TO_MATERIAL", True)
        monkeypatch.setattr(llm_resolver, "ENABLE_GUARD_NO_OVERRIDE_ALGO", False)

        v_work = Item("VOR", 1, "13", "", "Покрытие кровли фанерой в два слоя ФК", "м2", 10.0)
        v_mat = Item("VOR", 2, "14", "", "Фанера березовая марка ФК 12 мм", "м2", 10.0)

        l_work = Item("LSR", 1, "19", "ГЭСН12-01-001-01", "Устройство оснований кровли из фанеры", "100 м2", 0.1, code="ГЭСН12-01-001-01")
        l_mat1 = Item("LSR", 2, "9", "ФСБЦ-11.2.05.01-0012", "Фанера березовая ФК шлифованная 12 мм", "м2", 10.0, code="ФСБЦ-11.2.05.01-0012")
        l_work2 = Item("LSR", 3, "20", "ГЭСН12-01-002-01", "Облицовка листами фанеры", "100 м2", 0.1, code="ГЭСН12-01-002-01")
        l_mat2 = Item("LSR", 4, "10", "ФСБЦ-11.2.05.01-0015", "Фанера березовая ФК 12 мм лист", "м2", 10.0, code="ФСБЦ-11.2.05.01-0015")

        vor = [v_work, v_mat]
        lsr = [l_work, l_mat1, l_work2, l_mat2]
        algo_res = [
            _make_row(v_work, l_work),
            _make_row(v_mat, l_work2),
        ]

        # Модель пытается переназначить обе позиции на кандидата №2 (материал ФСБЦ)
        cli = _FakeClient({
            "Покрытие кровли фанерой": {"action": "REASSIGN", "candidate": 2, "confidence": 0.95, "reason": "фанера ФК совпадает"},
            "Фанера березовая марка ФК": {"action": "REASSIGN", "candidate": 2, "confidence": 0.95, "reason": "материал к материалу"},
        })

        out, stats = llm_resolver.resolve(
            algo_res, vor, lsr, cli,
            mode="arbitration",
            prune_threshold=0.0,
            cache_path=str(tmp_path / "cache.json"),
            verbose=False,
        )
        by_vor = {r["vor"]: r for r in out if r.get("vor")}

        # Работа НЕ должна превратиться в материал
        assert by_vor["13"]["lsr"] == "19"
        assert "защит" in by_vor["13"].get("ai_decision", "").lower()
        assert "фанера ФК" in by_vor["13"].get("explanation", "")
        # Материал (без глагола работы) переназначается свободно
        assert by_vor["14"]["lsr"] in ("9", "10")
        assert stats["blocked_by_guard"] == 1

    def test_real_case_pogruzka_prs_and_earthwork_verbs_blocked(self, tmp_path, monkeypatch):
        """Реальный случай из Задания 14б (ТП 10): «Погрузка ПРС экскаватором» -> материал «Земля растительная»."""
        monkeypatch.setattr(llm_resolver, "ENABLE_GUARD_WORK_TO_MATERIAL", True)
        monkeypatch.setattr(llm_resolver, "ENABLE_GUARD_NO_OVERRIDE_ALGO", False)

        # Проверяем распознавание земляных и подготовительных глаголов работы
        for verb_phrase in (
            "Погрузка почвенно-растительного слоя экскаватором",
            "Планировка верха земляного полотна",
            "Срезка почвенно-растительного слоя бульдозером",
            "Уплотнение насыпи прицепными катками",
            "Разработка грунта в отвал",
            "Засыпка траншей вручную",
            "Перевозка грузов автомобилями",
            "Вывоз строительного мусора",
        ):
            assert llm_resolver.is_guard_work_item(verb_phrase) is True

        v_prs = Item("VOR", 10, "10", "", "Погрузка почвенно-растительного слоя экскаватором", "м3", 230.0)
        l_mat = Item("LSR", 4, "4", "ФСБЦ-16.2.01.02-0002", "Земля растительная механизированной заготовки", "м3", 258.0, code="ФСБЦ-16.2.01.02-0002")

        algo_res = [_make_row(v_prs, None, is_ambig=True)]
        cli = _FakeClient({
            "Погрузка почвенно-растительного": {"action": "REASSIGN", "candidate": 1, "confidence": 0.9, "reason": "растительный грунт"},
        })

        out, stats = llm_resolver.resolve(
            algo_res, [v_prs], [l_mat], cli,
            mode="arbitration",
            prune_threshold=0.0,
            cache_path=str(tmp_path / "cache.json"),
            verbose=False,
        )
        by_vor = {r["vor"]: r for r in out if r.get("vor")}
        assert by_vor["10"]["lsr"] is None
        assert "защит" in by_vor["10"].get("ai_decision", "").lower()
        assert stats["blocked_by_guard"] == 1


class TestModelGuardRule2NoOverrideAlgo:
    def test_blocks_reassign_and_reject_on_algo_pair_allows_confirm_and_unpaired(self, tmp_path, monkeypatch):
        monkeypatch.setattr(llm_resolver, "ENABLE_GUARD_WORK_TO_MATERIAL", False)
        monkeypatch.setattr(llm_resolver, "ENABLE_GUARD_NO_OVERRIDE_ALGO", True)

        v1 = Item("VOR", 1, "1", "", "Монтаж каркаса козырька", "т", 0.5)
        v2 = Item("VOR", 2, "2", "", "Устройство диффузионной мембраны", "м2", 20.0)
        v3 = Item("VOR", 3, "3", "", "Окраска металлических конструкций", "м2", 15.0)
        v4 = Item("VOR", 4, "4", "", "Монтаж радиорасширителя", "шт", 2.0)

        l1 = Item("LSR", 1, "5", "ГЭСН09-01-001", "Монтаж металлоконструкций козырька", "т", 0.5, code="ГЭСН09-01-001")
        l2 = Item("LSR", 2, "14", "ГЭСН12-01-010", "Устройство пароизоляции пленкой", "100 м2", 0.2, code="ГЭСН12-01-010")
        l3 = Item("LSR", 3, "20", "ГЭСН13-03-002", "Окраска металлоконструкций эмалью", "100 м2", 0.15, code="ГЭСН13-03-002")
        l4 = Item("LSR", 4, "39", "ГЭСН09-03-012", "Монтаж каркаса ограждения", "т", 0.5, code="ГЭСН09-03-012")
        l5 = Item("LSR", 5, "3", "ГЭСНм10-06-030", "Прибор или аппарат радиоканальный", "шт", 2.0, code="ГЭСНм10-06-030")

        vor = [v1, v2, v3, v4]
        lsr = [l1, l2, l3, l4, l5]
        algo_res = [
            _make_row(v1, l1),
            _make_row(v2, l2),
            _make_row(v3, l3),
            _make_row(v4, None),
        ]

        cli = _FakeClient({
            "Монтаж каркаса козырька": {"action": "REASSIGN", "candidate": 2, "confidence": 0.9, "reason": "другой каркас"},
            "Устройство диффузионной мембраны": {"action": "REJECT", "candidate": None, "confidence": 0.9, "reason": "не та мембрана"},
            "Окраска металлических": {"action": "CONFIRM", "candidate": 1, "confidence": 0.95, "reason": "верная окраска"},
            "Монтаж радиорасширителя": {"action": "REASSIGN", "candidate": 1, "confidence": 0.9, "reason": "подходящий прибор"},
        })

        out, stats = llm_resolver.resolve(
            algo_res, vor, lsr, cli,
            mode="arbitration",
            prune_threshold=0.0,
            cache_path=str(tmp_path / "cache.json"),
            verbose=False,
        )
        by_vor = {r["vor"]: r for r in out if r.get("vor")}

        # REASSIGN на существующей паре -> заблокирован, пара алгоритма сохранена, статус «На проверку»
        assert by_vor["1"]["lsr"] == "5"
        assert by_vor["1"]["cls"] == "Кандидат — требуется проверка"
        assert "другой каркас" in by_vor["1"]["explanation"]
        # REJECT на существующей паре -> заблокирован, пара алгоритма сохранена
        assert by_vor["2"]["lsr"] == "14"
        assert by_vor["2"]["cls"] == "Кандидат — требуется проверка"
        assert "не та мембрана" in by_vor["2"]["explanation"]
        # CONFIRM -> применён
        assert by_vor["3"]["lsr"] == "20"
        assert stats["confirmed"] == 1
        # Позиция без пары -> ответ модели применён
        assert by_vor["4"]["lsr"] is not None
        assert stats["accepted"] == 1
        assert stats["blocked_by_guard"] == 2


class TestModelGuardDisabledRegression:
    def test_s0_guards_off_preserves_original_behavior(self, tmp_path, monkeypatch):
        monkeypatch.setattr(llm_resolver, "ENABLE_GUARD_WORK_TO_MATERIAL", False)
        monkeypatch.setattr(llm_resolver, "ENABLE_GUARD_NO_OVERRIDE_ALGO", False)

        v1 = Item("VOR", 1, "10", "", "Устройство диффузионной мембраны", "м2", 20.0)
        l1 = Item("LSR", 1, "14", "ГЭСН12-01-010", "Устройство пароизоляции", "100 м2", 0.2, code="ГЭСН12-01-010")
        algo_res = [_make_row(v1, l1)]
        cli = _FakeClient({
            "Устройство диффузионной мембраны": {"action": "REJECT", "candidate": None, "confidence": 0.9, "reason": "отклонить"},
        })

        out, stats = llm_resolver.resolve(
            algo_res, [v1], [l1], cli,
            mode="arbitration",
            cache_path=str(tmp_path / "cache.json"),
            verbose=False,
        )
        by_vor = {r["vor"]: r for r in out if r.get("vor")}
        assert by_vor["10"]["lsr"] is None
        assert stats["rejected"] == 1
        assert stats["blocked_by_guard"] == 0
