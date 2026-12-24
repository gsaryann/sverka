"""Тесты модуля резюме сверки и паспорта пары документов (Задание 17, src/report_summary.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "src", ROOT / "web", ROOT):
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
            "financial_risk": 5000.0, "Решение ИИ-арбитра": "Не привлекался",
            "Причина решения и расхождения": "Объём ВОР 2 против ЛСР 1.5",
        },
        {
            "ВОР №": "2", "ВОР строка": 2, "ВОР: наименование": vor[1].name,
            "ЛСР №": "2", "ЛСР: наименование": lsr[1].name, "ЛСР шифр": lsr[1].code,
            "Результат алгоритма": "Расхождение единиц", "Верхний статус": "Расхождение",
            "financial_risk": 1200.5, "Решение ИИ-арбитра": "Подобрано ИИ",
            "Причина решения и расхождения": "Единицы шт и компл несовместимы",
        },
        {
            "ВОР №": "3", "ВОР строка": 3, "ВОР: наименование": vor[2].name,
            "ЛСР №": "", "ЛСР: наименование": "", "ЛСР шифр": "",
            "Результат алгоритма": "Нет в рассматриваемой смете", "Верхний статус": "Отсутствует в документе",
            "financial_risk": 0.0, "Решение ИИ-арбитра": "Не привлекался",
            "Причина решения и расхождения": "Позиция отсутствует в смете",
        },
    ]
    return rows, vor, lsr


class TestRegistryAndStatusMapping:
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
        # Сумма взаимоисключающих групп + совпавших == числу строк таблицы
        assert sum(g["count"] for g in reg["groups"]) + p["status_counts"]["Совпало"] == len(rows)

    @pytest.mark.parametrize(
        "cls_val,upper_val,expected_group",
        [
            ("Совпало", "Совпало", None),
            ("Совпало (с пересчетом единиц)", "Совпало", None),
            ("Совпало (с пересчётом единиц)", "Совпало", None),
            ("Расхождение единиц", "Расхождение", "unit_mismatch"),
            ("Расхождение объёма", "Расхождение", "qty_mismatch"),
            ("Расхождение характеристик", "Расхождение", "char_mismatch"),
            ("Нет в рассматриваемой смете", "Отсутствует в документе", "missing_in_lsr"),
            ("Нет в ВОР", "Отсутствует в документе", "missing_in_vor"),
            ("Кандидат — требуется проверка", "Требует проверки", "needs_review"),
            ("Дубль", "Требует проверки", "needs_review"),
            ("Совпало (с пересчетом единиц)", "Требует проверки", "needs_review"),
        ],
    )
    def test_exact_status_mapping_for_every_constant(self, cls_val, upper_val, expected_group):
        vor = [Item("VOR", 1, "1", "", "Монтаж кабеля", "м", 10.0)]
        lsr = [Item("LSR", 1, "1", "ГЭСН08", "Монтаж кабеля", "100 м", 0.1, unit_price=100.0, total_price=10.0)]
        rows = [{
            "ВОР №": "1", "ВОР строка": 1, "ВОР: наименование": "Монтаж кабеля",
            "ЛСР №": "1" if upper_val != "Отсутствует в документе" else "",
            "ЛСР: наименование": "Монтаж кабеля" if upper_val != "Отсутствует в документе" else "",
            "ЛСР шифр": "ГЭСН08",
            "Результат алгоритма": cls_val,
            "Верхний статус": upper_val,
            "financial_risk": 0.0,
            "Решение ИИ-арбитра": "Не привлекался",
        }]
        reg = rs.build_claims_registry(rows, vor, lsr, mode="algo")
        gids = [g["id"] for g in reg["groups"]]
        if expected_group is None:
            assert gids == []
            assert reg["passport"]["status_counts"]["Совпало"] == 1
        else:
            assert gids == [expected_group]
            assert "unit_mismatch" not in gids or expected_group == "unit_mismatch"
        # Инвариант: сумма групп + Совпало == len(rows)
        assert sum(g["count"] for g in reg["groups"]) + reg["passport"]["status_counts"]["Совпало"] == 1

    def test_status_with_word_edinits_in_other_sense_not_unit_mismatch(self):
        vor = [
            Item("VOR", 1, "1", "", "Монтаж кабеля", "м", 10.0),
            Item("VOR", 2, "2", "", "Установка щита", "шт", 2.0),
        ]
        lsr = [
            Item("LSR", 1, "1", "ГЭСН08", "Монтаж кабеля", "100 м", 0.1, unit_price=100.0, total_price=10.0),
            Item("LSR", 2, "2", "ГЭСН08-2", "Установка щита", "шт", 2.0, unit_price=500.0, total_price=1000.0),
        ]
        rows = [
            {
                "ВОР №": "1", "ВОР строка": 1, "ВОР: наименование": "Монтаж кабеля",
                "ЛСР №": "1", "ЛСР: наименование": "Монтаж кабеля", "ЛСР шифр": "ГЭСН08",
                "Результат алгоритма": "Совпало (с пересчетом единиц)",
                "Верхний статус": "",
                "financial_risk": 0.0, "Решение ИИ-арбитра": "Не привлекался",
            },
            {
                "ВОР №": "2", "ВОР строка": 2, "ВОР: наименование": "Установка щита",
                "ЛСР №": "2", "ЛСР: наименование": "Установка щита", "ЛСР шифр": "ГЭСН08-2",
                "Результат алгоритма": "Требуется уточнение пересчёта единиц",
                "Верхний статус": "",
                "financial_risk": 0.0, "Решение ИИ-арбитра": "Не привлекался",
            },
        ]
        reg = rs.build_claims_registry(rows, vor, lsr, mode="algo")
        gids = [g["id"] for g in reg["groups"]]
        assert "unit_mismatch" not in gids
        assert reg["group_counts"]["unit_mismatch"] == 0
        assert reg["passport"]["status_counts"]["Совпало"] == 1
        assert reg["group_counts"]["needs_review"] == 1

    def test_all_real_pairs_group_sums_match_rows_and_format_rows_stats(self):
        import match
        from parsers import parse_vor, parse_lsr
        from web_app import format_rows
        from tools.measure_summary import PAIRS

        checked = 0
        for name, vor_path, lsr_path in PAIRS:
            if not vor_path.exists() or not lsr_path.exists():
                continue
            checked += 1
            vor = parse_vor(str(vor_path))
            lsr = parse_lsr(str(lsr_path))
            res = match.match(vor, lsr, thr=0.50, min_text_threshold=0.20)
            rows, stats = format_rows(res, vor, lsr, llm_active=False)
            reg = rs.build_claims_registry(rows, vor, lsr, mode="algo")

            sc = reg["passport"]["status_counts"]
            # Счётчики статусов в реестре совпадают с stats из format_rows
            for k, v in stats.items():
                assert sc.get(k, 0) == v, f"{name}: расхождение status_counts[{k}]={sc.get(k)} vs stats={v}"
            # Сумма проблемных групп + Совпало == числу строк таблицы
            total_grouped = sum(g["count"] for g in reg["groups"]) + sc["Совпало"]
            assert total_grouped == len(rows), f"{name}: сумма групп {total_grouped} != {len(rows)}"

        assert checked >= 7

    def test_empty_discrepancies_does_not_invent_problems(self):
        vor = [Item("VOR", 1, "1", "", "Монтаж датчика", "шт", 5.0)]
        lsr = [Item("LSR", 1, "1", "ГЭСН10-06", "Монтаж датчика", "шт", 5.0, unit_price=100.0, total_price=500.0)]
        rows = [{
            "ВОР №": "1", "ВОР строка": 1, "ВОР: наименование": "Монтаж датчика",
            "ЛСР №": "1", "ЛСР: наименование": "Монтаж датчика", "ЛСР шифр": "ГЭСН10-06",
            "Результат алгоритма": "Совпало (с пересчетом единиц)", "Верхний статус": "Совпало",
            "financial_risk": 0.0, "Решение ИИ-арбитра": "Не привлекался",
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
                "financial_risk": float(i * 100) if i in (10, 250, 500, 534) else 0.0,
                "Решение ИИ-арбитра": "Не привлекался",
            }
            for i in range(1, 535)
        ]
        reg = rs.build_claims_registry(rows, vor, lsr, mode="algo")
        top3 = [x["risk_rub"] for x in reg["passport"]["top_risk_items"]]
        assert top3 == [53400.0, 50000.0, 25000.0]

    def test_row_num_uses_table_position_not_excel_physical_row(self):
        # Регрессия: в Excel строка с №78 в таблице лежит на физической строке 84 (из-за шапки).
        # Резюме и фильтр группы должны ссылаться на №78 (номер в таблице), а не 84.
        vor = [Item("VOR", i + 6, str(i), "", f"Позиция {i}", "шт", 2.0) for i in range(1, 87)]
        lsr = [Item("LSR", i + 6, str(i), f"ТЦ-{i}", f"Позиция {i}", "шт", 1.0 if i == 78 else 2.0, unit_price=1003.28, total_price=1003.28) for i in range(1, 87)]
        rows = []
        for i in range(1, 87):
            is_diff = (i == 78)
            rows.append({
                "ВОР №": str(i),
                "ВОР строка": i + 6,  # физическая строка Excel: для позиции 78 это 84!
                "ВОР: наименование": "Этикетка для кабеля" if is_diff else f"Позиция {i}",
                "ЛСР №": str(i),
                "ЛСР: наименование": "Этикетка для кабеля" if is_diff else f"Позиция {i}",
                "ЛСР шифр": f"ТЦ-{i}",
                "Результат алгоритма": "Расхождение объёма" if is_diff else "Совпало",
                "Верхний статус": "Расхождение" if is_diff else "Совпало",
                "financial_risk": 1003.28 if is_diff else 0.0,
                "Решение ИИ-арбитра": "Не привлекался",
            })

        reg = rs.build_claims_registry(rows, vor, lsr, mode="algo")
        tpl = rs.render_template_summary(reg)

        qty_group = next(g for g in reg["groups"] if g["id"] == "qty_mismatch")
        assert qty_group["row_nums"] == [78]
        assert reg["passport"]["top_risk_items"][0]["row_num"] == 78
        assert "№78" in tpl["overview"]
        assert "№84" not in tpl["overview"]


class TestPlaceholdersAbsenceAndSecurity:
    def test_substitutes_placeholders_and_rejects_raw_numbers_or_unknown_tags(self, tmp_path):
        rows, vor, lsr = _sample_rows_and_items()
        reg = rs.build_claims_registry(rows, vor, lsr, mode="hybrid")

        # 1. Валидный ответ только с метками -> проходит и подставляется кодом
        good_payload = {
            "overview": (
                "Проверено {passport.vor_count} поз. ВОР, расхождений единиц: {group.unit_mismatch.count}, "
                "объёма: {group.qty_mismatch.count}, общий риск {passport.total_risk_rub}."
            ),
            "top_notes": [
                {"row_num": 1, "text": "Строка {row.1.num}: риск {row.1.risk}."}
            ],
            "topic": "Электромонтажные работы",
        }
        ok, errs = rs.verify_ai_summary(good_payload, reg)
        assert ok is True, f"Неожиданные ошибки: {errs}"
        rendered = rs.render_ai_placeholders(good_payload, reg)
        assert "3 поз. ВОР" in rendered["overview"]
        assert "6 200,50 ₽" in rendered["overview"]
        assert "Строка 1: риск 5 000 ₽." == rendered["top_notes"][0]["text"]

        # 2. Сырое число в тексте (без метки) -> отклоняется
        ok_raw, errs_raw = rs.verify_ai_summary(
            {"overview": "Обнаружен риск 5000 руб. по {passport.vor_count} позициям.", "top_notes": [], "topic": "Монтаж"},
            reg,
        )
        assert ok_raw is False
        assert any("числ" in e.lower() or "цифр" in e.lower() for e in errs_raw)

        # 3. Неизвестная метка -> отклоняется
        ok_unk, errs_unk = rs.verify_ai_summary(
            {"overview": "Проверено {group.nonexistent.count} позиций.", "top_notes": [], "topic": "Монтаж"},
            reg,
        )
        assert ok_unk is False
        assert any("nonexistent" in e for e in errs_unk)

    def test_absence_claims_rejected_when_count_nonzero_and_allowed_when_zero(self):
        rows, vor, lsr = _sample_rows_and_items()
        reg = rs.build_claims_registry(rows, vor, lsr, mode="hybrid")

        # В реестре unit_mismatch == 1 -> утверждение «Отсутствуют расхождения единиц» отклоняется
        ok_bad, errs_bad = rs.verify_ai_summary(
            {
                "overview": "Проверено {passport.vor_count} поз. Отсутствуют расхождения единиц измерения.",
                "top_notes": [],
                "topic": "Монтаж",
            },
            reg,
        )
        assert ok_bad is False
        assert any("единиц" in e.lower() or "отсутств" in e.lower() for e in errs_bad)

        # В реестре char_mismatch == 0 -> утверждение «Расхождений характеристик не обнаружено» допускается
        ok_good, errs_good = rs.verify_ai_summary(
            {
                "overview": "Проверено {passport.vor_count} поз. Расхождений характеристик не обнаружено.",
                "top_notes": [],
                "topic": "Монтаж",
            },
            reg,
        )
        assert ok_good is True, f"Неожиданные ошибки: {errs_good}"

    def test_fallback_to_template_on_violation(self, tmp_path):
        rows, vor, lsr = _sample_rows_and_items()
        reg = rs.build_claims_registry(rows, vor, lsr, mode="hybrid")

        class _BadClient:
            provider = "fake"
            model = "fake-1"
            total_input_tokens = 100
            total_output_tokens = 50
            def ask(self, sys_p, usr_p):
                return json.dumps({
                    "overview": "Риск составляет 99 999 руб.",
                    "top_notes": [],
                    "topic": "Электромонтаж",
                }, ensure_ascii=False)

        res = rs.generate_summary(
            reg, mode="hybrid", client=_BadClient(),
            cache_path=str(tmp_path / "sum_cache.json"),
        )
        tpl = rs.render_template_summary(reg)
        assert res["source"] == "template"
        assert res["violations"] >= 1
        assert res["overview"] == tpl["overview"]
        assert "99 999" not in res["overview"]

    def test_lsr_sheet_placeholder_substituted_from_passport(self):
        rows, vor, lsr = _sample_rows_and_items()
        reg = rs.build_claims_registry(rows, vor, lsr, mode="hybrid")
        payload = {
            "overview": "Проверено {passport.vor_count} поз. ВОР по листу ЛСР «{passport.lsr_sheet}».",
            "top_notes": [],
            "topic": "Электромонтажные работы",
        }
        ok, errs = rs.verify_ai_summary(payload, reg)
        assert ok is True, f"Ожидали принятие метки {{passport.lsr_sheet}}, получили ошибки: {errs}"
        rendered = rs.render_ai_placeholders(payload, reg)
        assert "«02-21-21»" in rendered["overview"]

    def test_absence_claims_ne_naydeno_and_propuschennyh_rejected_on_contradiction(self):
        rows, vor, lsr = _sample_rows_and_items()
        # В _sample_rows_and_items: Расхождение == 2, Отсутствует в документе == 1
        reg = rs.build_claims_registry(rows, vor, lsr, mode="hybrid")

        for bad_text in (
            "Проверено {passport.vor_count} поз. Расхождений не найдено.",
            "Проверено {passport.vor_count} поз. Пропущенных позиций нет.",
            "Проверено {passport.vor_count} поз. Пропущенных позиций не найдено.",
            "Проверено {passport.vor_count} поз. Расхождений нет.",
        ):
            ok, errs = rs.verify_ai_summary(
                {"overview": bad_text, "top_notes": [], "topic": "Монтаж"},
                reg,
            )
            assert ok is False, f"Фраза «{bad_text}» должна быть отклонена при противоречии паспорту"
            assert len(errs) >= 1

        # Составная клауза: Отсутствует == 0, но Расхождение == 2 -> «Расхождений и пропущенных позиций нет» отклоняется
        rows_no_missing = rows[:2]
        reg_no_missing = rs.build_claims_registry(rows_no_missing, vor[:2], lsr, mode="hybrid")
        ok_combo, errs_combo = rs.verify_ai_summary(
            {
                "overview": "Проверено {passport.vor_count} поз. Расхождений и пропущенных позиций нет.",
                "top_notes": [],
                "topic": "Монтаж",
            },
            reg_no_missing,
        )
        assert ok_combo is False, f"Ожидали отклонение составной фразы, ошибок нет: {errs_combo}"

        # Расхождение == 0, но Отсутствует == 1 -> «Проблем не найдено» отклоняется
        rows_only_missing = [rows[2]]
        reg_only_missing = rs.build_claims_registry(rows_only_missing, [vor[2]], [], mode="hybrid")
        ok_prob, errs_prob = rs.verify_ai_summary(
            {
                "overview": "Проверено {passport.vor_count} поз. Проблем не найдено.",
                "top_notes": [],
                "topic": "Монтаж",
            },
            reg_only_missing,
        )
        assert ok_prob is False, f"Ожидали отклонение «Проблем не найдено», ошибок нет: {errs_prob}"

    def test_absence_claims_ne_naydeno_and_propuschennyh_allowed_when_zero(self):
        # Все позиции совпали: Расхождение == 0, Отсутствует == 0
        vor = [Item("VOR", 1, "1", "", "Монтаж датчика", "шт", 5.0)]
        lsr = [Item("LSR", 1, "1", "ГЭСН10-06", "Монтаж датчика", "шт", 5.0, unit_price=100.0, total_price=500.0)]
        rows_clean = [{
            "ВОР №": "1", "ВОР строка": 1, "ВОР: наименование": "Монтаж датчика",
            "ЛСР №": "1", "ЛСР: наименование": "Монтаж датчика", "ЛСР шифр": "ГЭСН10-06",
            "Результат алгоритма": "Совпало", "Верхний статус": "Совпало",
            "financial_risk": 0.0, "Решение ИИ-арбитра": "Не привлекался",
        }]
        reg_clean = rs.build_claims_registry(rows_clean, vor, lsr, mode="hybrid")
        ok_clean, errs_clean = rs.verify_ai_summary(
            {
                "overview": "Проверено {passport.vor_count} поз. Расхождений нет, пропущенных позиций не найдено.",
                "top_notes": [],
                "topic": "Монтаж",
            },
            reg_clean,
        )
        assert ok_clean is True, f"Неожиданные ошибки при нулевых расхождениях: {errs_clean}"

        # Есть расхождение, но пропущенных позиций 0 -> «Пропущенных позиций нет» допускается
        rows_all, vor_all, lsr_all = _sample_rows_and_items()
        reg_no_missing = rs.build_claims_registry(rows_all[:2], vor_all[:2], lsr_all, mode="hybrid")
        ok_ok, errs_ok = rs.verify_ai_summary(
            {
                "overview": "Проверено {passport.vor_count} поз. Пропущенных позиций нет, но есть {status.discrepancy} расхождения.",
                "top_notes": [],
                "topic": "Монтаж",
            },
            reg_no_missing,
        )
        assert ok_ok is True, f"Неожиданные ошибки при нуле пропущенных позиций: {errs_ok}"

    def test_excel_summary_sheet_sanitizes_formulas_and_script_tags(self):
        from openpyxl import load_workbook
        from web.web_app import generate_discrepancy_act_excel

        rows, vor, lsr = _sample_rows_and_items()
        reg = rs.build_claims_registry(rows, vor, lsr, mode="algo")
        summary = rs.render_template_summary(reg)
        summary["overview"] = "=HYPERLINK(\"http://evil\") <script>alert(1)</script>"

        buf = generate_discrepancy_act_excel(
            rows, title="Тест",
            summary_bundle={"passport": reg["passport"], "groups": reg["groups"], "summary": summary},
        )
        wb = load_workbook(buf)
        assert "Акт разногласий" in wb.sheetnames
        assert "Резюме сверки" in wb.sheetnames
        ws = wb["Резюме сверки"]
        all_vals = [str(cell.value or "") for row in ws.iter_rows() for cell in row if cell.value is not None]
        assert not any(v.startswith("=") for v in all_vals)
        assert any("HYPERLINK" in v for v in all_vals)
