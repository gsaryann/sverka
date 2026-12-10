import copy
from pathlib import Path
import pytest

import match
from parsers import Item, parse_vor, parse_lsr


def _item(doc: str, num: str, name: str, unit: str, qty: float, code: str = "", ref: str = "") -> Item:
    return Item(
        doc=doc,
        row=int(num) if num.isdigit() else 1,
        num=num,
        ref=ref,
        name=name,
        unit=unit,
        qty=qty,
        code=code,
    )


class TestRuleSwitchesAndHelpers:
    def test_rule_switches_exist_and_enabled_by_default(self):
        assert match.ENABLE_RULE_UNIT_PRIORITY is True
        assert match.ENABLE_RULE_CODE_NOTE is True
        assert match.ENABLE_RULE_WORK_VS_MATERIAL is True

    def test_split_lsr_code_extracts_code_and_note(self):
        code, note = match.split_lsr_code(
            "ГЭСН15-01-047-08 Прим.: Монтаж обрешетки из деревянных брусков"
        )
        assert code == "ГЭСН15-01-047-08"
        assert "Монтаж обрешетки" in note

        code2, note2 = match.split_lsr_code("ФСБЦ-11.2.11.04-0016")
        assert code2 == "ФСБЦ-11.2.11.04-0016"
        assert note2 == ""

        code3, note3 = match.split_lsr_code("ТЦ_12.1.02.10_25_2536271976_18.08.2026_01_3.1")
        assert code3.startswith("ТЦ_")
        assert note3 == ""

    def test_classify_lsr_code_work_vs_material(self):
        assert match.classify_lsr_code("ГЭСН15-01-047-08 Монтаж") == "work"
        assert match.classify_lsr_code("ГЭСНр58-01-013-02") == "work"
        assert match.classify_lsr_code("ГЭСНм08-01-001-01") == "work"
        assert match.classify_lsr_code("ФЕР09-03-014-01") == "work"
        assert match.classify_lsr_code("ТЕР12-01-013-07") == "work"
        assert match.classify_lsr_code("ФСБЦ-11.2.11.04-0016") == "material"
        assert match.classify_lsr_code("ФССЦ-14.5.01.06-0014") == "material"
        assert match.classify_lsr_code("ТЦ_12.1.02.10_25_01") == "material"
        assert match.classify_lsr_code("ТСЦ-101-0001") == "material"
        assert match.classify_lsr_code("49-1") == "unknown"


class TestRule1UnitPriority:
    def test_prefers_compatible_unit_over_incompatible_material(self, monkeypatch):
        monkeypatch.setattr(match, "ENABLE_RULE_UNIT_PRIORITY", True)
        monkeypatch.setattr(match, "ENABLE_RULE_CODE_NOTE", False)
        monkeypatch.setattr(match, "ENABLE_RULE_WORK_VS_MATERIAL", False)

        vor = [
            _item(
                "VOR",
                "1",
                "Утепление покрытий плитами из минеральной ваты плотность 90 кг/м3 толщина 200 мм",
                "м2",
                18.27,
            )
        ]
        lsr = [
            _item(
                "LSR",
                "12",
                "Утепление покрытий плитами из минеральной ваты насухо",
                "100 м2",
                0.1827,
                code="ГЭСН12-01-013-07",
            ),
            _item(
                "LSR",
                "13",
                "Плиты теплоизоляционные из минеральной ваты плотность 90 кг/м3",
                "м3",
                3.76362,
                code="ФСБЦ-12.2.05.02-0001",
            ),
        ]
        res = match.match(vor, lsr, thr=0.50, min_text_threshold=0.20)
        vor_res = [r for r in res if r["vor"] == "1"][0]
        assert vor_res["lsr"] == "12"
        assert vor_res["cls"] == "Совпало (с пересчетом единиц)"

    def test_countertest_single_incompatible_candidate_still_gives_unit_mismatch(self, monkeypatch):
        monkeypatch.setattr(match, "ENABLE_RULE_UNIT_PRIORITY", True)
        monkeypatch.setattr(match, "ENABLE_RULE_CODE_NOTE", True)
        monkeypatch.setattr(match, "ENABLE_RULE_WORK_VS_MATERIAL", True)

        vor = [_item("VOR", "1", "Утепление покрытий плитами из минеральной ваты", "м2", 18.27)]
        lsr = [_item("LSR", "13", "Утепление покрытий плитами из минеральной ваты", "м3", 3.76, code="ГЭСН12-01-013-07")]
        res = match.match(vor, lsr, thr=0.50, min_text_threshold=0.20)
        vor_res = [r for r in res if r["vor"] == "1"][0]
        assert vor_res["lsr"] == "13"
        assert vor_res["cls"] == "Расхождение единиц"


class TestRule2CodeNote:
    def test_code_note_matches_work_without_changing_item_name(self, monkeypatch):
        monkeypatch.setattr(match, "ENABLE_RULE_UNIT_PRIORITY", False)
        monkeypatch.setattr(match, "ENABLE_RULE_CODE_NOTE", True)
        monkeypatch.setattr(match, "ENABLE_RULE_WORK_VS_MATERIAL", False)

        orig_lsr_name = "Облицовка потолков гипсокартонными листами по деревянному каркасу"
        vor = [
            _item(
                "VOR",
                "7",
                "Монтаж обрешетки из деревянных брусков 50х50 мм, подшивка потолка фанерой ФК 12 мм",
                "м2",
                18.27,
            )
        ]
        lsr = [
            _item(
                "LSR",
                "8",
                orig_lsr_name,
                "100 м2",
                0.1827,
                code="ГЭСН15-01-047-08 Монтаж обрешетки из деревянных брусков 50х50 мм, подшивка потолка фанерой ФК 12 мм",
            ),
            _item(
                "LSR",
                "9",
                "Фанера березовая марка ФК сорт I/II толщина 12 мм",
                "м3",
                0.2258,
                code="ФСБЦ-11.2.11.04-0016",
            ),
        ]
        res = match.match(vor, lsr, thr=0.50, min_text_threshold=0.20)
        vor_res = [r for r in res if r["vor"] == "7"][0]
        assert vor_res["lsr"] == "8"
        # Поле Item.name не должно изменяться
        assert lsr[0].name == orig_lsr_name


class TestRule3WorkVsMaterialTiebreak:
    def test_work_verb_prefers_gesn_over_tc_material_on_close_scores(self, monkeypatch):
        monkeypatch.setattr(match, "ENABLE_RULE_UNIT_PRIORITY", False)
        monkeypatch.setattr(match, "ENABLE_RULE_CODE_NOTE", False)
        monkeypatch.setattr(match, "ENABLE_RULE_WORK_VS_MATERIAL", True)

        vor = [
            _item(
                "VOR",
                "15",
                "Устройство подкладочного кровельного ковра Docke Премиум Гласс EL",
                "м2",
                23.2,
            )
        ]
        lsr = [
            _item(
                "LSR",
                "23",
                "Устройство подкладочного кровельного ковра из рулонных материалов",
                "100 м2",
                0.232,
                code="ГЭСНр58-01-013-02",
            ),
            _item(
                "LSR",
                "24",
                "Ковер подкладочный кровельный Docke Премиум Гласс EL",
                "м2",
                26.68,
                code="ТЦ_12.1.02.10_25_01_3.1",
            ),
        ]
        res = match.match(vor, lsr, thr=0.50, min_text_threshold=0.20)
        vor_res = [r for r in res if r["vor"] == "15"][0]
        assert vor_res["lsr"] == "23"

    def test_countertest_equipment_without_work_verb_stays_with_tc(self, monkeypatch):
        monkeypatch.setattr(match, "ENABLE_RULE_UNIT_PRIORITY", True)
        monkeypatch.setattr(match, "ENABLE_RULE_CODE_NOTE", True)
        monkeypatch.setattr(match, "ENABLE_RULE_WORK_VS_MATERIAL", True)

        vor = [_item("VOR", "1", "Светильник светодиодный ДПО-18Вт 4000К IP65", "шт", 12.0)]
        lsr = [
            _item("LSR", "1", "Установка светильников светодиодных потолочных", "100 шт", 0.12, code="ГЭСНм08-03-593-01"),
            _item("LSR", "2", "Светильник светодиодный ДПО-18Вт 4000К IP65", "шт", 12.0, code="ТЦ_20.3.01.01_01"),
        ]
        res = match.match(vor, lsr, thr=0.50, min_text_threshold=0.20)
        vor_res = [r for r in res if r["vor"] == "1"][0]
        assert vor_res["lsr"] == "2"


class TestVladivostokEightCases:
    def test_vladivostok_eight_known_cases_improved(self):
        vl_pdf = Path(__file__).resolve().parent.parent / "scratch" / "kits" / "vladivostok" / "Раздел_ПД_№12_05_2026-ПД.СМ.ВОР_дог.189.pdf"
        vl_xlsx = Path(__file__).resolve().parent.parent / "scratch" / "kits" / "vladivostok" / "Раздел_ПД_№12_05_2026-ПД.СМ.xlsx"
        if not vl_pdf.exists() or not vl_xlsx.exists():
            pytest.skip("Локальные файлы Владивостока отсутствуют в scratch/kits/vladivostok/")

        vor_raw = parse_vor(str(vl_pdf))
        lsr = parse_lsr(str(vl_xlsx))
        vor = []
        for it in vor_raw:
            c = copy.deepcopy(it)
            c.ref = ""
            c.code = ""
            vor.append(c)

        res = match.match(vor, lsr, thr=0.50, min_text_threshold=0.20)
        by_vor = {str(r["vor"]): r for r in res if r.get("vor") is not None}

        expected_eight = {
            "7": "8",
            "8": "10",
            "9": "12",
            "10": "14",
            "13": "19",
            "15": "23",
            "19": "29",
            "30": "47",
        }
        fixed = [vn for vn, exp_lsr in expected_eight.items() if str(by_vor[vn]["lsr"]) == exp_lsr]
        assert len(fixed) == 8, f"Исправлено {len(fixed)}/8: { {vn: by_vor[vn]['lsr'] for vn in expected_eight} }"
