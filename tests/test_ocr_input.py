"""Тесты для локального OCR-входа (src/ocr_input.py, интеграция в parsers/parsers_docs/web)."""

from __future__ import annotations

import socket
import sys
from pathlib import Path
from typing import List, Tuple

import pytest

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import ocr_input
import parsers
import parsers_docs
from parsers import get_parse_warnings, parse_vor


def _find_cyrillic_ttf() -> str | None:
    candidates = [
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\times.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for p in candidates:
        if Path(p).exists():
            return p
    return None


def _build_synthetic_vor_pdf(path: Path, pages: int = 1) -> None:
    """Генерирует синтетический PDF с таблицей ВОР на лету (без реальных документов)."""
    pytest.importorskip("reportlab")
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import PageBreak, SimpleDocTemplate, Table, TableStyle

    ttf = _find_cyrillic_ttf()
    if not ttf:
        pytest.skip("Нет системного TTF-шрифта с кириллицей для генерации PDF")
    font_name = "TestOcrCyrFont"
    if font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(font_name, ttf))

    doc = SimpleDocTemplate(str(path), pagesize=A4)
    style = TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), font_name),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("GRID", (0, 0), (-1, -1), 0.75, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ])

    col_widths = [45, 255, 65, 75]
    page1_rows = [
        ["№ п/п", "Наименование работ", "Ед. изм.", "Кол-во"],
        ["1", "Демонтаж ограждения входной группы", "м", "4,6"],
        ["2", "Устройство бетонной стяжки пола", "м2", "125,5"],
        ["3", "Окраска металлических поверхностей", "т", "1,25"],
    ]
    story = [Table(page1_rows, colWidths=col_widths, style=style)]
    if pages >= 2:
        story.append(PageBreak())
        page2_rows = [
            ["4", "Монтаж светильников светодиодных", "шт", "18"],
        ]
        story.append(Table(page2_rows, colWidths=col_widths, style=style))
    doc.build(story)


def _rasterize_pdf_to_scan_pdf_and_png(src_pdf: Path, out_scan_pdf: Path, out_png: Path, dpi: int = 200) -> None:
    """Растеризует PDF в PNG и в растровый PDF без текстового слоя."""
    pdfium = pytest.importorskip("pypdfium2")
    from PIL import Image

    doc = pdfium.PdfDocument(str(src_pdf))
    images: List[Image.Image] = []
    try:
        for i in range(len(doc)):
            pil_img = doc[i].render(scale=dpi / 72.0).to_pil().convert("RGB")
            images.append(pil_img)
    finally:
        doc.close()

    images[0].save(str(out_png), format="PNG")
    if len(images) == 1:
        images[0].save(str(out_scan_pdf), format="PDF", resolution=float(dpi))
    else:
        images[0].save(
            str(out_scan_pdf),
            format="PDF",
            resolution=float(dpi),
            save_all=True,
            append_images=images[1:],
        )


class TestOcrTableConfidenceAndWarnings:
    def test_low_confidence_numeric_field_sets_flag_and_parse_warning(self):
        parsers._PARSE_WARNINGS.clear()
        tables = [
            (
                1,
                [
                    ["№ п/п", "Наименование работ", "Ед. изм.", "Кол-во"],
                    ["1", "Устройство стяжки пола", "м2", "120,5"],
                    ["2", "Монтаж кабеля ВВГнг", "100 м", "3,4"],
                ],
                [
                    [0.95, 0.98, 0.95, 0.99],
                    [0.99, 0.97, 0.96, 0.98],
                    [0.98, 0.95, 0.94, 0.52],  # низкая уверенность в количестве
                ],
            )
        ]

        items = ocr_input.parse_ocr_tables(tables, doc="VOR", conf_threshold=0.85)
        warns = get_parse_warnings()

        assert len(items) == 2
        assert all(it.source == "ocr" for it in items)
        assert items[0].ocr_low_conf is False
        assert items[1].ocr_low_conf is True
        assert any("уверенност" in w.get("reason", "").lower() for w in warns)

    def test_missing_sequence_numbers_adds_parse_warning(self):
        parsers._PARSE_WARNINGS.clear()
        tables = [
            (
                1,
                [
                    ["№ п/п", "Наименование работ", "Ед. изм.", "Кол-во"],
                    ["1", "Демонтаж перегородок", "м2", "10"],
                    ["2", "Устройство стяжки", "м2", "20"],
                    ["4", "Окраска стен", "м2", "30"],
                    ["6", "Монтаж светильников", "шт", "5"],
                ],
                [[0.99] * 4 for _ in range(5)],
            )
        ]

        items = ocr_input.parse_ocr_tables(tables, doc="VOR", conf_threshold=0.85)
        warns = get_parse_warnings()

        assert [it.num for it in items] == ["1", "2", "4", "6"]
        gap_warns = [w for w in warns if "пропущ" in w.get("reason", "").lower()]
        assert len(gap_warns) == 1
        assert "3" in gap_warns[0]["reason"]
        assert "5" in gap_warns[0]["reason"]

    def test_header_with_ocr_homoglyphs_is_recognized(self):
        parsers._PARSE_WARNINGS.clear()
        raw_rows = [
            ["$N π/π", "№ в JCP", "Наименование работ", "Eд. ИЗМ.", "Кол-во"],
            ["1", "", "Очистка территории от снега", "м2", "575"],
            ["2", "", "Валка деревьев твердых пород", "шт.", "38"],
        ]
        norm_rows = [[ocr_input._normalize_ocr_cell(c) for c in r] for r in raw_rows]
        tables = [(1, norm_rows, [[0.95] * 5 for _ in range(3)])]

        items = ocr_input.parse_ocr_tables(tables, doc="VOR", conf_threshold=0.85)
        assert len(items) == 2
        assert [it.num for it in items] == ["1", "2"]
        assert [it.qty for it in items] == [575.0, 38.0]

    def test_header_with_bare_greek_pi_slash_pi_and_countertest_normal_text(self):
        assert ocr_input._normalize_ocr_cell("π/π") == "№ п/п"
        assert ocr_input._normalize_ocr_cell("$№ π/π") == "№ п/п"
        assert ocr_input._normalize_ocr_cell("Eд. ИЗМ.") == "Ед. ИЗМ."
        # Контртест: нормальная кириллица и чисто латинские обозначения марок не ломаются
        assert ocr_input._normalize_ocr_cell("Единица") == "Единица"
        assert ocr_input._normalize_ocr_cell("Ед.") == "Ед."
        assert ocr_input._normalize_ocr_cell("Изоспан D") == "Изоспан D"
        assert ocr_input._normalize_ocr_cell("ГОСТ 8267-93") == "ГОСТ 8267-93"


class TestOcrUnavailableAndLimits:
    def test_scan_pdf_and_image_without_ocr_raise_clear_message(self, tmp_path, monkeypatch):
        from PIL import Image

        img_path = tmp_path / "scan.png"
        Image.new("RGB", (200, 100), color="white").save(str(img_path))

        scan_pdf = tmp_path / "scan.pdf"
        Image.new("RGB", (200, 100), color="white").save(str(scan_pdf), format="PDF")

        monkeypatch.setattr(ocr_input, "is_ocr_available", lambda: False)

        with pytest.raises(ValueError, match="OCR|README|установите"):
            parse_vor(str(img_path))

        with pytest.raises(ValueError, match="OCR|README|скан"):
            parse_vor(str(scan_pdf))

    def test_countertest_text_layer_pdf_does_not_call_ocr(self, tmp_path, monkeypatch):
        pdf_path = tmp_path / "text_vor.pdf"
        _build_synthetic_vor_pdf(pdf_path, pages=1)

        def _forbid_ocr(*args, **kwargs):
            raise AssertionError("OCR не должен вызываться для PDF с текстовым слоем")

        monkeypatch.setattr(ocr_input, "parse_pdf_ocr", _forbid_ocr)

        items = parse_vor(str(pdf_path))
        assert len(items) == 3
        assert all(it.source != "ocr" for it in items)

    def test_image_pixel_and_size_limits(self, tmp_path, monkeypatch):
        from PIL import Image

        img_path = tmp_path / "big.png"
        Image.new("RGB", (50, 50), color="white").save(str(img_path))

        monkeypatch.setattr(ocr_input, "is_ocr_available", lambda: True)

        monkeypatch.setattr(ocr_input, "MAX_IMAGE_PIXELS", 100)
        with pytest.raises(ValueError, match="пиксел|размер"):
            ocr_input.parse_image_ocr(str(img_path), doc="VOR")

        monkeypatch.setattr(ocr_input, "MAX_IMAGE_PIXELS", 40_000_000)
        monkeypatch.setattr(ocr_input, "MAX_IMAGE_BYTES", 10)
        with pytest.raises(ValueError, match="размер|превышает"):
            ocr_input.parse_image_ocr(str(img_path), doc="VOR")

    def test_pdf_ocr_page_limit_and_timeout(self, tmp_path, monkeypatch):
        src_pdf = tmp_path / "two_pages.pdf"
        scan_pdf = tmp_path / "two_pages_scan.pdf"
        out_png = tmp_path / "p1.png"
        _build_synthetic_vor_pdf(src_pdf, pages=2)
        _rasterize_pdf_to_scan_pdf_and_png(src_pdf, scan_pdf, out_png, dpi=120)

        monkeypatch.setattr(ocr_input, "is_ocr_available", lambda: True)

        monkeypatch.setattr(ocr_input, "MAX_OCR_PAGES", 1)
        with pytest.raises(ValueError, match="страниц"):
            ocr_input.parse_pdf_ocr(str(scan_pdf), doc="VOR")

        monkeypatch.setattr(ocr_input, "MAX_OCR_PAGES", 200)
        monkeypatch.setattr(ocr_input, "OCR_TIMEOUT_SEC", 0.0)
        with pytest.raises(ValueError, match="время|таймаут"):
            ocr_input.parse_pdf_ocr(str(scan_pdf), doc="VOR")


class TestOcrEndToEndSynthetic:
    def test_synthetic_scan_pdf_and_png_match_text_layer_and_use_no_network(self, tmp_path, monkeypatch):
        if not ocr_input.is_ocr_available():
            pytest.skip("Локальный OCR (rapidocr) не установлен")

        src_pdf = tmp_path / "vor_text.pdf"
        scan_pdf = tmp_path / "vor_scan.pdf"
        scan_png = tmp_path / "vor_scan.png"
        _build_synthetic_vor_pdf(src_pdf, pages=1)
        _rasterize_pdf_to_scan_pdf_and_png(src_pdf, scan_pdf, scan_png, dpi=200)

        text_items = parse_vor(str(src_pdf))
        assert len(text_items) == 3

        # Прогреваем движок один раз до блокировки сети (веса уже лежат локально)
        ocr_input._get_engine()

        # Блокируем любые сетевые сокеты на время распознавания
        def _blocked_socket(*args, **kwargs):
            raise RuntimeError("Сетевые вызовы запрещены при локальном OCR")

        monkeypatch.setattr(socket, "socket", _blocked_socket)

        pdf_ocr_items = parse_vor(str(scan_pdf))
        png_ocr_items = parse_vor(str(scan_png))

        for ocr_items in (pdf_ocr_items, png_ocr_items):
            assert len(ocr_items) == len(text_items)
            assert all(it.source == "ocr" for it in ocr_items)
            for ref, got in zip(text_items, ocr_items):
                assert got.num == ref.num
                assert got.qty == pytest.approx(ref.qty, rel=1e-3)
                assert got.unit.lower().replace("²", "2") == ref.unit.lower()


class TestWebImageExtensions:
    def test_web_allows_image_extensions(self):
        from web.web_app import ALLOWED_UPLOAD_EXTENSIONS

        for ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff"):
            assert ext in ALLOWED_UPLOAD_EXTENSIONS
