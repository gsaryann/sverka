import zipfile
import pytest

from parsers import Item, parse_vor, parse_lsr, get_parse_warnings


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


class TestDocxParser:
    def test_docx_two_tables_merged_cells_multiline_and_continuation(self, tmp_path):
        docx = pytest.importorskip("docx")
        doc = docx.Document()

        # Таблица 1: титульные реквизиты (без позиций)
        t_meta = doc.add_table(rows=2, cols=2)
        t_meta.cell(0, 0).text = "Объект"
        t_meta.cell(0, 1).text = "Ремонт кровли"
        t_meta.cell(1, 0).text = "Заказчик"
        t_meta.cell(1, 1).text = "ГБУЗ Тест"

        doc.add_paragraph("Ведомость объемов работ")

        # Таблица 2: основная ВОР с объединённым разделом и многострочной ячейкой
        t1 = doc.add_table(rows=5, cols=5)
        headers = ["№ п/п", "№ в ЛСР", "Наименование работ", "Ед. изм.", "Кол-во"]
        for c, h in enumerate(headers):
            t1.cell(0, c).text = h
        for c in range(5):
            t1.cell(1, c).text = str(c + 1)

        # Объединённая строка раздела
        sec_cell = t1.cell(2, 0).merge(t1.cell(2, 4))
        sec_cell.text = "Раздел 1. Кровельные работы"

        # Многострочная ячейка
        t1.cell(3, 0).text = "1"
        t1.cell(3, 1).text = "4"
        name_cell = t1.cell(3, 2)
        name_cell.text = "Разборка покрытий кровель"
        name_cell.add_paragraph("из рулонных материалов")
        t1.cell(3, 3).text = "м2"
        t1.cell(3, 4).text = "125,5"

        t1.cell(4, 0).text = "2"
        t1.cell(4, 1).text = "5"
        t1.cell(4, 2).text = "Устройство стяжки цементной"
        t1.cell(4, 3).text = "м2"
        t1.cell(4, 4).text = "125,5"

        doc.add_page_break()

        # Таблица 3: продолжение без шапки после разрыва страницы
        t2 = doc.add_table(rows=2, cols=5)
        for c in range(5):
            t2.cell(0, c).text = str(c + 1)
        t2.cell(1, 0).text = "3"
        t2.cell(1, 1).text = "7"
        t2.cell(1, 2).text = "Устройство примыканий"
        t2.cell(1, 3).text = "м"
        t2.cell(1, 4).text = "18,4"

        path = tmp_path / "vor_sample.docx"
        doc.save(str(path))

        items = parse_vor(str(path))
        assert len(items) == 3
        assert [it.num for it in items] == ["1", "2", "3"]
        assert [it.ref for it in items] == ["4", "5", "7"]
        assert items[0].name == "Разборка покрытий кровель из рулонных материалов"
        assert items[0].qty == pytest.approx(125.5)
        assert items[0].section == "Раздел 1. Кровельные работы"
        assert items[2].qty == pytest.approx(18.4)
        assert items[2].section == "Раздел 1. Кровельные работы"
        assert items[0].source == "vor_sample.docx"

    def test_docx_nested_table_adds_warning(self, tmp_path):
        docx = pytest.importorskip("docx")
        doc = docx.Document()
        t = doc.add_table(rows=2, cols=4)
        for c, h in enumerate(["№ п/п", "Наименование работ", "Ед. изм.", "Кол-во"]):
            t.cell(0, c).text = h
        t.cell(1, 0).text = "1"
        t.cell(1, 1).text = "Монтаж двери"
        t.cell(1, 1).add_table(rows=1, cols=1).cell(0, 0).text = "Вложенная заметка"
        t.cell(1, 2).text = "шт"
        t.cell(1, 3).text = "2"

        path = tmp_path / "nested.docx"
        doc.save(str(path))

        items = parse_vor(str(path))
        assert len(items) == 1
        warns = get_parse_warnings()
        assert any("вложенн" in w.get("reason", "").lower() for w in warns)

    def test_docx_corrupt_file_raises_value_error(self, tmp_path):
        bad = tmp_path / "broken.docx"
        bad.write_bytes(b"not a valid zip archive")
        with pytest.raises(ValueError, match="Word|docx|поврежд"):
            parse_vor(str(bad))

    def test_docx_zip_bomb_protection(self, tmp_path, monkeypatch):
        import parsers_docs

        zpath = tmp_path / "bomb.docx"
        with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", "A" * 5000)

        monkeypatch.setattr(parsers_docs, "MAX_DOCX_UNCOMPRESSED_BYTES", 1024)
        with pytest.raises(ValueError, match="распакованном виде|zip"):
            parse_vor(str(zpath))

    def test_docx_missing_dependency_message(self, tmp_path, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "docx":
                raise ImportError("No module named 'docx'")
            return real_import(name, *args, **kwargs)

        zpath = tmp_path / "ok.docx"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("word/document.xml", "<w:document/>")

        monkeypatch.setattr(builtins, "__import__", fake_import)
        with pytest.raises(ValueError, match="Поддержка Word.*не установлена"):
            parse_vor(str(zpath))

