import pytest

from parsers import Item, parse_vor, parse_lsr


class TestParseTableRows:
    def test_single_row_header_and_basic_items(self):
        from parsers_docs import parse_table_rows

        rows = [
            ["№ п/п", "№ в ЛСР", "Наименование работ", "Ед. изм.", "Кол-во", "Примечание"],
            ["1", "2", "3", "4", "5", "6"],
            ["Раздел 1. Демонтажные работы", "", "", "", "", ""],
            ["1", "1", "Демонтаж ограждения входной группы", "м", "4,6", "(1,8+2,8)"],
            ["2", "3", "Огнебиозащитное покрытие", "м2", "137,34", ""],
            ["3", "5", "Штукатурка стен", "м2", "1 000,5", ""],
        ]
        items, col_map, section = parse_table_rows(rows, doc="VOR", page=4, source="test.pdf")
        assert len(items) == 3
        assert col_map is not None
        assert section == "Раздел 1. Демонтажные работы"

        assert items[0].num == "1"
        assert items[0].ref == "1"
        assert items[0].unit == "м"
        assert items[0].qty == pytest.approx(4.6)
        assert items[0].section == "Раздел 1. Демонтажные работы"
        assert items[0].page == 4
        assert items[0].source == "test.pdf"

        assert items[1].qty == pytest.approx(137.34)
        assert items[2].qty == pytest.approx(1000.5)

    def test_two_row_header(self):
        from parsers_docs import parse_table_rows

        rows = [
            ["№ п/п", "Обоснование", "Наименование работ и затрат", "Ед. изм.", "Количество", "Количество"],
            ["", "", "", "", "на единицу", "всего с учетом коэффициентов"],
            ["1", "2", "3", "4", "5", "6"],
            ["1", "ГЭСН09-03-014-01", "Монтаж конструкции каркаса", "т", "0,1", "0,18"],
        ]
        items, col_map, _ = parse_table_rows(rows, doc="LSR", page=1, source="lsr.pdf")
        assert len(items) == 1
        assert items[0].num == "1"
        assert items[0].ref == "ГЭСН09-03-014-01"
        assert items[0].qty == pytest.approx(0.18)

    def test_skips_empty_qty_and_totals_keeps_fractional_num(self):
        from parsers_docs import parse_table_rows

        rows = [
            ["№ п/п", "Наименование работ", "Ед. изм.", "Кол-во"],
            ["1.1", "Монтаж балок стальных", "т", "2,5"],
            ["1.2", "Пустая строка без количества", "шт", ""],
            ["", "Итого по разделу 1", "", "2,5"],
            ["Итого", "Всего по смете", "т", "2,5"],
            ["Всего", "Всего по разделу", "т", "2,5"],
        ]
        items, _, _ = parse_table_rows(rows, doc="VOR", page=1, source="doc.docx")
        assert len(items) == 1
        assert items[0].num == "1.1"
        assert items[0].ref == ""
        assert items[0].qty == pytest.approx(2.5)

    def test_continuation_table_without_header_inherits_col_map(self):
        from parsers_docs import parse_tables

        page4 = [
            ["№ п/п", "№ в ЛСР", "Наименование работ", "Ед. изм.", "Кол-во"],
            ["1", "2", "3", "4", "5"],
            ["Раздел 2. Монтажные работы", "", "", "", ""],
            ["18", "28", "Монтаж планки примыкания", "м", "6,3"],
        ]
        page5 = [
            ["1", "2", "3", "4", "5"],
            ["19", "29", "Герметизация стыка", "м", "6,3"],
            ["20", "31", "Установка профилей", "м2", "5,04"],
        ]
        items = parse_tables([(4, page4), (5, page5)], doc="VOR", source="vl.pdf")
        assert [it.num for it in items] == ["18", "19", "20"]
        assert [it.ref for it in items] == ["28", "29", "31"]
        assert [it.page for it in items] == [4, 5, 5]
        assert all(it.section == "Раздел 2. Монтажные работы" for it in items)

    def test_item_default_page_and_source(self):
        it = Item(doc="VOR", row=1, num="1", ref="", name="Работа", unit="шт", qty=1.0)
        assert it.page == 0
        assert it.source == ""

    def test_unsupported_extension_raises_value_error(self, tmp_path):
        bad = tmp_path / "doc.txt"
        bad.write_text("hello", encoding="utf-8")
        with pytest.raises(ValueError, match="Неподдерживаемый формат"):
            parse_vor(str(bad))
        with pytest.raises(ValueError, match="Неподдерживаемый формат"):
            parse_lsr(str(bad))
