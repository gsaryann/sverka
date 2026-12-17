"""Тесты модуля резюме сверки и паспорта пары документов (Задание 17, src/report_summary.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import report_summary as rs
from parsers import Item


def _sample_rows_and_items():
    vor = [
        Item("VOR", 1, "1", "", "Монтаж кабеля ВВГнг 3х2.5", "100 м", 2.0, sheet="Лист1", source="vor.xlsx"),
        Item("VOR", 2, "2", "", "Установка щита ЩРН-12", "шт", 5.0, sheet="Лист1", source="ocr", ocr_confidence=0.72, ocr_low_conf=True),
        Item("VOR", 3, "3", "", "Окраска стен водоэмульсионная", "м2", 100.0, sheet="Лист1", source="vor.xlsx"),
    ]
    lsr = [
        Item("LSR", 1, "1", "ГЭСНм08-02-147", "Прокладка кабеля", "100 м", 1.5, sheet="02-21-21", unit_price=10000.0, total_price=15000.0),
        Item("LSR", 2, "2", "ГЭСНм08-03-574", "Установка щитка", "компл", 5.0, sheet="02-21-21", unit_price=2000.0, total_price=10000.0),
    ]
    rows = [
        {
            "ВОР №": "1", "ВОР строка": 1, "ВОР: наименование": vor[0].name,
            "ЛСР №": "1", "ЛСР: наименование": lsr[0].name, "ЛСР шифр": lsr[0].code,
            "Результат алгоритма": "Расхождение объёма", "Верхний статус": "Расхождение",
            "Финансовый риск (руб.)": 5000.0, "Решение ИИ-арбитра": "Не привлекался",
            "Причина решения и расхождения": "Объём ВОР 2 против ЛСР 1.5",
        },
        {
            "ВОР №": "2", "ВОР строка": 2, "ВОР: наименование": vor[1].name,
            "ЛСР №": "2", "ЛСР: наименование": lsr[1].name, "ЛСР шифр": lsr[1].code,
            "Результат алгоритма": "Расхождение единиц", "Верхний статус": "Расхождение",
            "Финансовый риск (руб.)": 1200.5, "Решение ИИ-арбитра": "Подобрано ИИ",
            "Причина решения и расхождения": "Единицы шт и компл несовместимы",
        },
        {
            "ВОР №": "3", "ВОР строка": 3, "ВОР: наименование": vor[2].name,
            "ЛСР №": "", "ЛСР: наименование": "", "ЛСР шифр": "",
            "Результат алгоритма": "Нет в рассматриваемой смете", "Верхний статус": "Отсутствует в документе",
            "Финансовый риск (руб.)": 0.0, "Решение ИИ-арбитра": "Не привлекался",
            "Причина решения и расхождения": "Позиция отсутствует в смете",
        },
    ]
    return rows, vor, lsr


class TestRegistryAndTemplate:
    def test_registry_facts_match_rows_and_multisheet_lsr_warning(self):
        rows, vor, lsr = _sample_rows_and_items()
        reg = rs.build_claims_registry(
            rows, vor, lsr,
            vor_filename="ВОР.xlsx",
            lsr_filename="ЛСР_14листов.xlsx",
            mode="hybrid",
            parse_warnings=[{"reason": "низкая уверенность OCR"}],
            llm_stats={"blocked_by_guard": 1},
            lsr_sheet_count=14,
        )

        p = reg["passport"]
        assert p["vor_count"] == 3
        assert p["lsr_count"] == 2
        assert p["total_risk_rub"] == pytest.approx(6200.5)
        assert p["lsr_rates_sum_rub"] == pytest.approx(25000.0)
        assert "без накладных" in p["lsr_rates_sum_label"].lower()
        assert p["lsr_sheet"] == "02-21-21"
        assert p["lsr_sheet_count"] == 14
        assert "автоматически" in p["lsr_sheet_warning"].lower()
        assert p["ocr_used"] is True
        assert p["ocr_low_conf_count"] == 1
        assert p["matched_by_ai"] == 1
        assert p["blocked_by_guard"] == 1
        assert len(p["top_risk_items"]) == 2
        assert p["top_risk_items"][0]["risk_rub"] == pytest.approx(5000.0)

        group_ids = [g["id"] for g in reg["groups"]]
        assert "unit_mismatch" in group_ids
        assert "qty_mismatch" in group_ids
        assert "missing_in_lsr" in group_ids
        assert "ocr_low_conf" in group_ids
        # Все номера строк групп существуют в таблице
        valid = set(reg["valid_row_nums"])
        for g in reg["groups"]:
            assert set(g["row_nums"]).issubset(valid)

    def test_empty_discrepancies_does_not_invent_problems(self):
        vor = [Item("VOR", 1, "1", "", "Монтаж датчика", "шт", 5.0)]
        lsr = [Item("LSR", 1, "1", "ГЭСН10-06", "Монтаж датчика", "шт", 5.0, unit_price=100.0, total_price=500.0)]
        rows = [{
            "ВОР №": "1", "ВОР строка": 1, "ВОР: наименование": "Монтаж датчика",
            "ЛСР №": "1", "ЛСР: наименование": "Монтаж датчика", "ЛСР шифр": "ГЭСН10-06",
            "Результат алгоритма": "Совпало", "Верхний статус": "Совпало",
            "Финансовый риск (руб.)": 0.0, "Решение ИИ-арбитра": "Не привлекался",
            "Причина решения и расхождения": "Точное совпадение",
        }]
        reg = rs.build_claims_registry(rows, vor, lsr, mode="algo")
        tpl = rs.render_template_summary(reg)

        assert reg["groups"] == []
        assert reg["passport"]["total_risk_rub"] == 0.0
        assert "не обнаружено" in tpl["overview"].lower()
        assert tpl["source"] == "template"

    def test_template_is_deterministic_and_algo_mode_never_calls_llm(self):
        rows, vor, lsr = _sample_rows_and_items()
        reg = rs.build_claims_registry(rows, vor, lsr, mode="algo")

        class _ForbidClient:
            provider = "yandex"
            model = "alice"
            def ask(self, *a, **kw):
                raise AssertionError("В режиме algo модель не должна вызываться")

        s1 = rs.generate_summary(reg, mode="algo", client=_ForbidClient())
        s2 = rs.generate_summary(reg, mode="algo", client=_ForbidClient())
        assert s1["overview"] == s2["overview"]
        assert s1["source"] == "template"

    def test_large_pair_534_rows_top3_risk_matches_direct_calculation(self):
        vor = [Item("VOR", i, str(i), "", f"Работа {i}", "м2", float(i)) for i in range(1, 535)]
        lsr = [Item("LSR", i, str(i), f"ГЭСН-{i}", f"Работа {i}", "м2", float(i), unit_price=10.0, total_price=10.0 * i) for i in range(1, 535)]
        rows = [
            {
                "ВОР №": str(i), "ВОР строка": i, "ВОР: наименование": f"Работа {i}",
                "ЛСР №": str(i), "ЛСР: наименование": f"Работа {i}", "ЛСР шифр": f"ГЭСН-{i}",
                "Результат алгоритма": "Расхождение объёма" if i in (10, 250, 500, 534) else "Совпало",
                "Верхний статус": "Расхождение" if i in (10, 250, 500, 534) else "Совпало",
                "Финансовый риск (руб.)": float(i * 100) if i in (10, 250, 500, 534) else 0.0,
                "Решение ИИ-арбитра": "Не привлекался",
                "Причина решения и расхождения": "",
            }
            for i in range(1, 535)
        ]
        reg = rs.build_claims_registry(rows, vor, lsr, mode="algo")
        top3 = [x["risk_rub"] for x in reg["passport"]["top_risk_items"]]
        assert top3 == [53400.0, 50000.0, 25000.0]


class TestAiVerificationAndSecurity:
    def test_rejects_invented_number_and_falls_back_to_template(self, tmp_path):
        rows, vor, lsr = _sample_rows_and_items()
        reg = rs.build_claims_registry(rows, vor, lsr, mode="hybrid")

        class _HallucinatingClient:
            provider = "fake"
            model = "fake-1"
            total_input_tokens = 100
            total_output_tokens = 50
            def ask(self, sys_p, usr_p):
                # Выдумывает число 99 999 ₽, которого нет в реестре
                return json.dumps({
                    "overview": "Обнаружен риск 99 999 ₽ по 3 позициям.",
                    "top_notes": [],
                    "topic": "Электромонтажные работы",
                }, ensure_ascii=False)

        res = rs.generate_summary(
            reg, mode="hybrid", client=_HallucinatingClient(),
            cache_path=str(tmp_path / "sum_cache.json"),
        )
        assert res["source"] == "template"
        assert res["violations"] >= 1

    def test_rejects_nonexistent_row_number_and_accepts_valid_formatted_numbers(self, tmp_path):
        rows, vor, lsr = _sample_rows_and_items()
        reg = rs.build_claims_registry(rows, vor, lsr, mode="hybrid")

        # Несуществующая строка №999 отклоняется
        ok_bad, errs_bad = rs.verify_ai_summary(
            {"overview": "Проверить строку №999.", "top_notes": [], "topic": "Монтаж"},
            reg,
        )
        assert ok_bad is False
        assert errs_bad

        # Корректные числа в разных форматах («6 200,50» и «5 000») принимаются
        ok_good, errs_good = rs.verify_ai_summary(
            {
                "overview": "Проверено 3 позиции ВОР, суммарный риск составляет 6 200,50 ₽. Основной вклад даёт строка №1 (5 000 ₽).",
                "top_notes": [{"row_num": 1, "text": "Строка №1: расхождение объёма, риск 5 000 ₽."}],
                "topic": "Электромонтажные и отделочные работы",
            },
            reg,
        )
        assert ok_good is True, f"Ожидался проход проверки, ошибки: {errs_good}"

    def test_excel_summary_sheet_sanitizes_formulas_and_script_tags(self):
        from openpyxl import load_workbook
        from web.web_app import generate_discrepancy_act_excel

        rows, vor, lsr = _sample_rows_and_items()
        reg = rs.build_claims_registry(rows, vor, lsr, mode="algo")
        summary = rs.render_template_summary(reg)
        # Подсовываем потенциально опасный текст в overview
        summary["overview"] = "=HYPERLINK(\"http://evil\") <script>alert(1)</script>"

        buf = generate_discrepancy_act_excel(rows, title="Тест", summary_bundle={"passport": reg["passport"], "groups": reg["groups"], "summary": summary})
        wb = load_workbook(buf)
        assert "Акт разногласий" in wb.sheetnames
        assert "Резюме сверки" in wb.sheetnames
        ws = wb["Резюме сверки"]
        all_vals = [str(cell.value or "") for row in ws.iter_rows() for cell in row if cell.value is not None]
        # Ни одна ячейка не должна начинаться с '=' (должна быть экранирована апострофом)
        assert not any(v.startswith("=") for v in all_vals)
        assert any("HYPERLINK" in v for v in all_vals)
