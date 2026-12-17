import io
import os
import zipfile
from pathlib import Path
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


def _find_cyrillic_ttf() -> str | None:
    candidates = [
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\times.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def _build_synthetic_vor_pdf(path: Path) -> None:
    reportlab = pytest.importorskip("reportlab")
    _ = reportlab
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import PageBreak, SimpleDocTemplate, Table, TableStyle

    ttf = _find_cyrillic_ttf()
    if not ttf:
        pytest.skip("Нет системного TTF-шрифта с кириллицей для генерации PDF")
    font_name = "TestCyrFont"
    if font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(font_name, ttf))

    doc = SimpleDocTemplate(str(path), pagesize=A4)
    style = TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), font_name),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
    ])
    t1_data = [
        ["№ п/п", "№ в ЛСР", "Наименование работ", "Ед. изм.", "Кол-во"],
        ["1", "2", "3", "4", "5"],
        ["Раздел 1. Демонтаж", "", "", "", ""],
        ["1", "1", "Демонтаж ограждения", "м", "4,6"],
        ["2", "2", "Разборка плитки", "м2", "12,5"],
    ]
    t2_data = [
        ["1", "2", "3", "4", "5"],
        ["3", "4", "Вывоз мусора строительного", "т", "0,5"],
    ]
    t1 = Table(t1_data, colWidths=[40, 50, 240, 55, 60])
    t1.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), font_name),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
        ("SPAN", (0, 2), (-1, 2)),
    ]))
    t2 = Table(t2_data, colWidths=[40, 50, 240, 55, 60])
    t2.setStyle(style)
    doc.build([t1, PageBreak(), t2])


class TestPdfParser:
    def test_pdf_synthetic_table_and_continuation(self, tmp_path):
        pytest.importorskip("pdfplumber")
        pdf_path = tmp_path / "vor_synth.pdf"
        _build_synthetic_vor_pdf(pdf_path)

        items = parse_vor(str(pdf_path))
        assert len(items) == 3
        assert [it.num for it in items] == ["1", "2", "3"]
        assert [it.ref for it in items] == ["1", "2", "4"]
        assert [it.page for it in items] == [1, 1, 2]
        assert items[0].qty == pytest.approx(4.6)
        assert items[0].unit == "м"
        assert items[0].section == "Раздел 1. Демонтаж"
        assert items[2].section == "Раздел 1. Демонтаж"
        assert items[0].source == "vor_synth.pdf"

    def test_pdf_scan_raises_friendly_value_error(self, tmp_path):
        pytest.importorskip("pdfplumber")
        pytest.importorskip("reportlab")
        from PIL import Image
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas

        img_path = tmp_path / "scan.png"
        Image.new("RGB", (100, 100), color="white").save(img_path)

        pdf_path = tmp_path / "scan.pdf"
        c = canvas.Canvas(str(pdf_path), pagesize=A4)
        c.drawImage(str(img_path), 50, 400, width=400, height=300)
        c.showPage()
        c.save()

        with pytest.raises(ValueError, match="скан|распознавание"):
            parse_vor(str(pdf_path))

    def test_pdf_garbled_encoding_raises_ocr_value_error(self, tmp_path):
        pytest.importorskip("pdfplumber")
        pytest.importorskip("reportlab")
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas

        pdf_path = tmp_path / "garbled.pdf"
        c = canvas.Canvas(str(pdf_path), pagesize=A4)
        # Имитация битого ToUnicode CMap как в первом наборе (#@8;>65=85...)
        for y in range(750, 500, -20):
            c.drawString(50, y, "#@8;>65=85 2 : 4>3>2>@C !;>6=K5 @01>BK 123.45 !#$%&*()")
        c.showPage()
        c.save()

        with pytest.raises(ValueError, match="кодировк|скан|распознавание"):
            parse_vor(str(pdf_path))

    def test_pdf_plain_text_without_tables_raises_value_error(self, tmp_path):
        pytest.importorskip("pdfplumber")
        pytest.importorskip("reportlab")
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.pdfgen import canvas

        ttf = _find_cyrillic_ttf()
        if not ttf:
            pytest.skip("Нет системного TTF-шрифта с кириллицей")
        font_name = "TestCyrFont"
        if font_name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(font_name, ttf))

        pdf_path = tmp_path / "plain_text.pdf"
        c = canvas.Canvas(str(pdf_path), pagesize=A4)
        c.setFont(font_name, 11)
        c.drawString(50, 750, "Пояснительная записка к проекту капитального ремонта здания.")
        c.drawString(50, 730, "Работы выполняются в соответствии со строительными нормами и правилами.")
        c.showPage()
        c.save()

        with pytest.raises(ValueError, match="таблиц|заголовк"):
            parse_vor(str(pdf_path))

    def test_pdf_corrupt_file_raises_value_error(self, tmp_path):
        pytest.importorskip("pdfplumber")
        bad = tmp_path / "corrupt.pdf"
        bad.write_bytes(b"%PDF-1.4\nnot a valid pdf body")
        with pytest.raises(ValueError, match="PDF|поврежд"):
            parse_vor(str(bad))

    def test_pdf_page_limit_exceeded(self, tmp_path, monkeypatch):
        pytest.importorskip("pdfplumber")
        import parsers_docs

        pdf_path = tmp_path / "two_pages.pdf"
        _build_synthetic_vor_pdf(pdf_path)

        monkeypatch.setattr(parsers_docs, "MAX_PDF_PAGES", 1)
        with pytest.raises(ValueError, match="страниц"):
            parse_vor(str(pdf_path))

    def test_pdf_missing_dependency_message(self, tmp_path, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "pdfplumber":
                raise ImportError("No module named 'pdfplumber'")
            return real_import(name, *args, **kwargs)

        fake_pdf = tmp_path / "any.pdf"
        fake_pdf.write_bytes(b"%PDF-1.4\n")

        monkeypatch.setattr(builtins, "__import__", fake_import)
        with pytest.raises(ValueError, match="Поддержка PDF.*не установлена"):
            parse_vor(str(fake_pdf))

    def test_pdf_vladivostok_real_sample(self):
        pytest.importorskip("pdfplumber")
        vl_pdf = Path(__file__).resolve().parent.parent / "scratch" / "kits" / "vladivostok" / "Раздел_ПД_№12_05_2026-ПД.СМ.ВОР_дог.189.pdf"
        if not vl_pdf.exists():
            pytest.skip("Локальный образец Владивостока отсутствует в scratch/kits/vladivostok/")

        items = parse_vor(str(vl_pdf))
        assert len(items) == 30
        assert [it.num for it in items] == [str(i) for i in range(1, 31)]
        refs = [int(it.ref) for it in items]
        assert min(refs) == 1 and max(refs) == 47
        assert len(set(refs)) == 30
        # Позиция 1: Демонтаж ограждения входной группы — 4,6 м (стр. 4)
        assert items[0].qty == pytest.approx(4.6)
        assert items[0].unit == "м"
        assert items[0].page == 4
        # Позиция 4: Перевозка строительного мусора — 0,025284 1т груза (стр. 4)
        assert items[3].qty == pytest.approx(0.025284)
        assert items[3].unit == "1т груза"
        assert items[3].page == 4
        # Позиция 19 находится на странице 5 (продолжение таблицы)
        assert items[18].num == "19"
        assert items[18].page == 5


def _build_synthetic_docx(path: Path, *, title: str, is_lsr: bool = False) -> None:
    docx = pytest.importorskip("docx")
    doc = docx.Document()
    doc.add_paragraph(title)
    if is_lsr:
        t = doc.add_table(rows=3, cols=5)
        headers = ["№ п/п", "Обоснование", "Наименование работ и затрат", "Ед. изм.", "Количество"]
        for c, h in enumerate(headers):
            t.cell(0, c).text = h
        t.cell(1, 0).text = "1"
        t.cell(1, 1).text = "ГЭСН01-01-001"
        t.cell(1, 2).text = "Демонтаж ограждения"
        t.cell(1, 3).text = "м"
        t.cell(1, 4).text = "4,6"
        t.cell(2, 0).text = "2"
        t.cell(2, 1).text = "ГЭСН01-01-002"
        t.cell(2, 2).text = "Разборка плитки"
        t.cell(2, 3).text = "м2"
        t.cell(2, 4).text = "12,5"
    else:
        t = doc.add_table(rows=3, cols=5)
        headers = ["№ п/п", "№ в ЛСР", "Наименование работ", "Ед. изм.", "Кол-во"]
        for c, h in enumerate(headers):
            t.cell(0, c).text = h
        t.cell(1, 0).text = "1"
        t.cell(1, 1).text = "1"
        t.cell(1, 2).text = "Демонтаж ограждения"
        t.cell(1, 3).text = "м"
        t.cell(1, 4).text = "4,6"
        t.cell(2, 0).text = "2"
        t.cell(2, 1).text = "2"
        t.cell(2, 2).text = "Разборка плитки"
        t.cell(2, 3).text = "м2"
        t.cell(2, 4).text = "12,5"
    doc.save(str(path))


class TestWebApiDocUpload:
    @pytest.fixture
    def auth_client(self):
        from web.web_app import app

        app.config["TESTING"] = True
        with app.test_client() as client:
            with client.session_transaction() as sess:
                sess["user_id"] = 1
                sess["role"] = "lead"
            yield client

    def test_doc_validation_supports_docx_and_pdf(self, tmp_path):
        from doc_validation import _document_kind

        vor_docx = tmp_path / "vor.docx"
        lsr_docx = tmp_path / "lsr.docx"
        _build_synthetic_docx(vor_docx, title="Ведомость объемов работ", is_lsr=False)
        _build_synthetic_docx(lsr_docx, title="Локальный сметный расчет", is_lsr=True)

        assert _document_kind(vor_docx) == "vor"
        assert _document_kind(lsr_docx) == "lsr"

        pytest.importorskip("pdfplumber")
        vor_pdf = tmp_path / "vor.pdf"
        _build_synthetic_vor_pdf(vor_pdf)
        # Синтетический PDF не содержит заголовка 'Ведомость объемов работ', главное — не падает с ошибкой openpyxl
        assert _document_kind(vor_pdf) in (None, "vor")

    def test_api_compare_accepts_docx_and_pdf_and_returns_page_source(self, auth_client, tmp_path):
        pytest.importorskip("pdfplumber")
        vor_pdf = tmp_path / "vor_test.pdf"
        lsr_docx = tmp_path / "lsr_test.docx"
        _build_synthetic_vor_pdf(vor_pdf)
        _build_synthetic_docx(lsr_docx, title="Локальный сметный расчет", is_lsr=True)

        resp = auth_client.post(
            "/api/compare",
            data={
                "vor": (io.BytesIO(vor_pdf.read_bytes()), "vor_test.pdf"),
                "lsr": (io.BytesIO(lsr_docx.read_bytes()), "lsr_test.docx"),
                "mode": "algo",
            },
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()
        assert data["rows"], "Ожидались строки результата сверки"
        first = data["rows"][0]
        assert first["ВОР страница"] == 1
        assert "ВОР источник" in first
        assert first["ЛСР страница"] == 1
        assert "ЛСР источник" in first

    def test_api_compare_rejects_disallowed_extension(self, auth_client):
        resp = auth_client.post(
            "/api/compare",
            data={
                "vor": (io.BytesIO(b"plain text"), "notes.txt"),
                "lsr": (io.BytesIO(b"plain text"), "lsr.doc"),
                "mode": "algo",
            },
            content_type="multipart/form-data",
        )
        assert resp.status_code == 400
        body = resp.get_json()
        assert "формат" in (body.get("error", "") + body.get("error_message", "")).lower()

    def test_api_compare_scan_pdf_returns_400_without_traceback(self, auth_client, tmp_path):
        pytest.importorskip("pdfplumber")
        pytest.importorskip("reportlab")
        from PIL import Image
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas

        img_path = tmp_path / "s.png"
        Image.new("RGB", (80, 80), color="white").save(img_path)
        scan_pdf = tmp_path / "scan.pdf"
        c = canvas.Canvas(str(scan_pdf), pagesize=A4)
        c.drawImage(str(img_path), 50, 400, width=300, height=200)
        c.showPage()
        c.save()

        lsr_docx = tmp_path / "lsr.docx"
        _build_synthetic_docx(lsr_docx, title="Локальный сметный расчет", is_lsr=True)

        resp = auth_client.post(
            "/api/compare",
            data={
                "vor": (io.BytesIO(scan_pdf.read_bytes()), "scan.pdf"),
                "lsr": (io.BytesIO(lsr_docx.read_bytes()), "lsr.docx"),
                "mode": "algo",
            },
            content_type="multipart/form-data",
        )
        assert resp.status_code == 400
        text_resp = str(resp.get_json())
        assert "скан" in text_resp.lower() or "распознавание" in text_resp.lower()
        assert "Traceback" not in text_resp
        assert "C:\\" not in text_resp

    def test_api_compare_corrupt_docx_returns_400_without_500(self, auth_client, tmp_path):
        lsr_docx = tmp_path / "lsr.docx"
        _build_synthetic_docx(lsr_docx, title="Локальный сметный расчет", is_lsr=True)

        resp = auth_client.post(
            "/api/compare",
            data={
                "vor": (io.BytesIO(b"corrupt docx bytes"), "broken.docx"),
                "lsr": (io.BytesIO(lsr_docx.read_bytes()), "lsr.docx"),
                "mode": "algo",
            },
            content_type="multipart/form-data",
        )
        assert resp.status_code == 400
        text_resp = str(resp.get_json())
        assert "Traceback" not in text_resp

    def test_index_html_accept_attribute(self):
        html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(encoding="utf-8")
        assert 'id="f-vor" accept=".xlsx,.docx,.pdf,.png,.jpg,.jpeg,.tif,.tiff"' in html
        assert 'id="f-lsr" accept=".xlsx,.docx,.pdf,.png,.jpg,.jpeg,.tif,.tiff"' in html



