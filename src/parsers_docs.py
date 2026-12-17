"""Чтение табличных ВОР и ЛСР из Word (.docx) и PDF с текстовым слоем (.pdf).

Двухслойная архитектура:
- Слой (а): извлечение таблиц из .docx (python-docx) и .pdf (pdfplumber) в list[list[str]].
- Слой (б): чистый разбор строк таблицы `parse_table_rows` / `parse_tables`,
  переиспользующий хелперы из `parsers.py` и не зависящий от внешних библиотек.
"""

from __future__ import annotations

import os
import re
import time
import zipfile
from typing import Dict, List, Optional, Sequence, Tuple

from parsers import (
    Item,
    _PARSE_WARNINGS,
    _clean_num,
    _f,
    _is_name_header,
    _is_noise_row_number,
    _is_num_header,
    _is_qty_header,
    _is_ref_header,
    _is_unit_header,
    _key,
    _s,
)

# Стоп-слова для итоговых строк
_TOTAL_PREFIXES = (
    "итого",
    "всего",
    "в том числе",
    "в т.ч",
    "в т ч",
    "накладные расходы",
    "сметная прибыль",
    "ндс",
    "фоп",
    "фот",
)


def _is_col_numbering_row(row: Sequence[str]) -> bool:
    """Проверяет, является ли строка нумерацией колонок вида ['1', '2', '3', '4', ...]."""
    nums: List[int] = []
    for cell in row:
        s = _s(cell)
        if not s:
            continue
        if not re.fullmatch(r"\d{1,2}", s):
            return False
        nums.append(int(s))
    if len(nums) < 3:
        return False
    return nums[0] == 1 and nums == list(range(1, len(nums) + 1))


def _is_total_row(text: str) -> bool:
    t = _s(text).lower().replace("ё", "е")
    if not t:
        return False
    return any(t == p or t.startswith(p + " ") or t.startswith(p + ":") for p in _TOTAL_PREFIXES)


def _find_header_in_rows(
    rows: Sequence[Sequence[str]],
    doc: str,
    scan_rows: int = 25,
) -> Optional[Tuple[int, Dict[str, Optional[int]]]]:
    """Находит строку шапки (1- или 2-строчной) и возвращает (end_header_idx, col_map)."""
    limit = min(len(rows), scan_rows)
    for r_idx in range(limit):
        row = rows[r_idx]
        vals = [_key(v) for v in row]

        num_col = next((i for i, v in enumerate(vals) if _is_num_header(v)), None)
        name_col = next((i for i, v in enumerate(vals) if _is_name_header(v)), None)
        unit_col = next((i for i, v in enumerate(vals) if _is_unit_header(v)), None)
        qty_col = next((i for i, v in enumerate(vals) if _is_qty_header(v)), None)

        end_idx = r_idx
        # Попытка объединить с соседней строкой (двухстрочная шапка)
        if None in (num_col, name_col, unit_col, qty_col) and r_idx + 1 < limit:
            next_row = rows[r_idx + 1]
            width = max(len(row), len(next_row))
            merged_vals = []
            for c in range(width):
                a = _s(row[c]) if c < len(row) else ""
                b = _s(next_row[c]) if c < len(next_row) else ""
                merged_vals.append(_key(f"{a} {b}".strip()))
            num_col = next((i for i, v in enumerate(merged_vals) if _is_num_header(v)), None)
            name_col = next((i for i, v in enumerate(merged_vals) if _is_name_header(v)), None)
            unit_col = next((i for i, v in enumerate(merged_vals) if _is_unit_header(v)), None)
            qty_col = next((i for i, v in enumerate(merged_vals) if _is_qty_header(v)), None)
            if None not in (num_col, name_col, unit_col, qty_col):
                vals = merged_vals
                end_idx = r_idx + 1

        if None in (num_col, name_col, unit_col, qty_col):
            continue

        ref_col = next((i for i, v in enumerate(vals) if _is_ref_header(v, doc)), None)
        if ref_col is None and doc == "VOR":
            for i, v in enumerate(vals):
                if i not in (num_col, name_col) and ("лср" in v or "смет" in v):
                    ref_col = i
                    break

        # Уточнение колонки количества для ЛСР при двухстрочной шапке ("всего с учетом коэф.")
        if doc != "VOR" and end_idx + 1 < len(rows):
            sub_row = rows[end_idx + 1]
            for c in range(qty_col, min(qty_col + 4, len(sub_row))):
                k = _key(sub_row[c])
                if k.startswith("всего") or "с учетом коэф" in k or "всего с" in k:
                    qty_col = c
                    end_idx = end_idx + 1
                    break

        # Поиск колонок цен для ЛСР (если присутствуют)
        unit_price_col = None
        total_price_col = None
        base_price_col = None
        if doc != "VOR":
            for scan_r in range(r_idx, min(end_idx + 2, len(rows))):
                for c, val in enumerate(rows[scan_r]):
                    k = _key(val)
                    if not k:
                        continue
                    if "на единиц" in k and "текущ" in k and unit_price_col is None:
                        unit_price_col = c
                    elif "всего" in k and "текущ" in k and total_price_col is None:
                        total_price_col = c
                    elif "на единиц" in k and "базисн" in k and base_price_col is None:
                        base_price_col = c

        col_map: Dict[str, Optional[int]] = {
            "num": num_col,
            "ref": ref_col,
            "name": name_col,
            "unit": unit_col,
            "qty": qty_col,
            "unit_price": unit_price_col,
            "total_price": total_price_col,
            "base_price": base_price_col,
            "ncols": len(vals),
        }
        return end_idx, col_map

    return None


def _cell(row: Sequence[str], idx: Optional[int]) -> str:
    if idx is None or idx < 0 or idx >= len(row):
        return ""
    return _s(row[idx])


def _detect_section_row(row: Sequence[str], col_map: Dict[str, Optional[int]]) -> Optional[str]:
    """Если строка — заголовок раздела (текст без количества и единицы), возвращает её текст."""
    non_empty = [_s(c) for c in row if _s(c)]
    if not non_empty:
        return None
    qty_val = _f(_cell(row, col_map["qty"]))
    unit_val = _cell(row, col_map["unit"])
    if qty_val is not None or unit_val:
        return None
    # Если заполнена одна уникальная строка текста (учитывая объединённые ячейки)
    unique_texts = list(dict.fromkeys(non_empty))
    if len(unique_texts) == 1:
        cand = unique_texts[0]
        if len(cand) >= 3 and not _is_total_row(cand) and not re.fullmatch(r"[\d\.\-\s]+", cand):
            return cand
    return None


def parse_table_rows(
    rows: Sequence[Sequence[str]],
    doc: str = "VOR",
    *,
    col_map: Optional[Dict[str, Optional[int]]] = None,
    section: str = "",
    page: int = 0,
    source: str = "",
    row_offset: int = 0,
) -> Tuple[List[Item], Optional[Dict[str, Optional[int]]], str]:
    """Разбирает одну таблицу (матрицу строк) в список Item.

    Возвращает `(items, active_col_map, current_section)`.
    Если в таблице есть собственная шапка, она имеет приоритет над переданным `col_map`.
    Если шапки нет, используется `col_map` от предыдущей таблицы (продолжение на следующей странице).
    """
    if not rows:
        return [], col_map, section

    found = _find_header_in_rows(rows, doc)
    if found is not None:
        header_end_idx, active_map = found
        start_idx = header_end_idx + 1
    elif col_map is not None:
        active_map = col_map
        start_idx = 0
    else:
        return [], None, section

    items: List[Item] = []
    cur_section = section

    for r_idx in range(start_idx, len(rows)):
        row = rows[r_idx]
        if not any(_s(c) for c in row):
            continue
        if _is_col_numbering_row(row):
            continue

        sec = _detect_section_row(row, active_map)
        if sec is not None:
            cur_section = sec
            continue

        raw_num = _cell(row, active_map["num"])
        name = _cell(row, active_map["name"])
        unit = _cell(row, active_map["unit"])
        qty_raw = _cell(row, active_map["qty"])
        qty = _f(qty_raw)
        ref = _cell(row, active_map["ref"])

        if _is_total_row(raw_num) or _is_total_row(name):
            continue

        if _is_noise_row_number(raw_num, has_qty=(qty is not None), has_unit=bool(unit)):
            continue

        num = _clean_num(raw_num)
        if not num or not name:
            continue

        # Позиция без распознанного количества пропускается
        if qty is None:
            continue

        unit_price = _f(_cell(row, active_map.get("unit_price")))
        total_price = _f(_cell(row, active_map.get("total_price")))
        base_price = _f(_cell(row, active_map.get("base_price")))

        items.append(
            Item(
                doc=doc,
                row=row_offset + r_idx + 1,
                num=num,
                ref=ref,
                name=name,
                unit=unit,
                qty=qty,
                sheet=f"стр. {page}" if page else "",
                section=cur_section,
                unit_price=unit_price,
                total_price=total_price,
                base_price=base_price,
                page=page,
                source=source,
            )
        )

    return items, active_map, cur_section


def _can_continue_table(rows: Sequence[Sequence[str]], col_map: Dict[str, Optional[int]]) -> bool:
    """Проверяет, может ли таблица без шапки быть продолжением предыдущей таблицы."""
    if not rows:
        return False
    first_non_empty = next((r for r in rows if any(_s(c) for c in r)), None)
    if first_non_empty is None:
        return False
    if _is_col_numbering_row(first_non_empty):
        return True
    expected_cols = col_map.get("ncols") or 0
    if expected_cols and len(first_non_empty) == expected_cols:
        return True
    # Допускаем расхождение на ±1 колонку, если все обязательные индексы внутри строки
    required_max = max(
        idx for k, idx in col_map.items()
        if k in ("num", "name", "unit", "qty") and idx is not None
    )
    return len(first_non_empty) > required_max


def parse_tables(
    tables: Sequence[Tuple[int, Sequence[Sequence[str]]]],
    doc: str = "VOR",
    *,
    source: str = "",
) -> List[Item]:
    """Разбирает последовательность таблиц `(page_num, rows)` с наследованием шапки и раздела."""
    all_items: List[Item] = []
    active_col_map: Optional[Dict[str, Optional[int]]] = None
    cur_section = ""
    had_header = False

    for page_num, rows in tables:
        if not rows:
            continue
        has_own_header = _find_header_in_rows(rows, doc) is not None
        if has_own_header:
            had_header = True
            items, active_col_map, cur_section = parse_table_rows(
                rows,
                doc=doc,
                col_map=active_col_map,
                section=cur_section,
                page=page_num,
                source=source,
            )
            all_items.extend(items)
        elif active_col_map is not None and _can_continue_table(rows, active_col_map):
            items, active_col_map, cur_section = parse_table_rows(
                rows,
                doc=doc,
                col_map=active_col_map,
                section=cur_section,
                page=page_num,
                source=source,
            )
            all_items.extend(items)

    if not had_header:
        raise ValueError(
            f"Не удалось определить заголовки {doc} в таблицах документа. "
            "Проверьте наличие колонок «№ п/п», «Наименование работ», «Ед. изм.», «Кол-во»."
        )
    if not all_items:
        raise ValueError(
            f"Заголовки {doc} найдены, но позиции не распознаны. "
            "Проверьте, заполнены ли ячейки с наименованиями и количеством."
        )
    return all_items


def parse_doc(path: str, doc: str = "VOR") -> List[Item]:
    """Диспетчер для Word (.docx) и PDF (.pdf)."""
    ext = os.path.splitext(str(path))[1].lower()
    if ext == ".docx":
        return parse_docx(path, doc)
    if ext == ".pdf":
        return parse_pdf(path, doc)
    raise ValueError(
        f"Неподдерживаемый формат файла: {ext}. Поддерживаются .xlsx, .docx, .pdf."
    )


# Защитные лимиты
MAX_DOCX_UNCOMPRESSED_BYTES: int = 100 * 1024 * 1024  # 100 МБ в распакованном виде
MAX_PDF_PAGES: int = 200
PDF_PARSE_TIMEOUT_SEC: float = 60.0
MIN_CYRILLIC_RATIO: float = 0.15


def _validate_docx_archive(path: str) -> None:
    """Проверяет целостность zip-архива .docx и защищает от zip-бомб."""
    if not zipfile.is_zipfile(path):
        raise ValueError(
            "Файл не является корректным документом Word (.docx) или повреждён."
        )
    total_size = 0
    try:
        with zipfile.ZipFile(path, "r") as zf:
            for info in zf.infolist():
                total_size += info.file_size
                if total_size > MAX_DOCX_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        "Документ Word (.docx) превышает допустимый размер в распакованном виде (защита от zip-бомбы)."
                    )
    except zipfile.BadZipFile as exc:
        raise ValueError(
            "Документ Word (.docx) повреждён и не может быть прочитан."
        ) from exc


def _extract_docx_cell_text(cell) -> str:
    """Извлекает текст ячейки Word, склеивая абзацы через пробел."""
    parts = [_s(p.text) for p in cell.paragraphs]
    return " ".join(p for p in parts if p).strip()


def parse_docx(path: str, doc: str = "VOR") -> List[Item]:
    """Читает таблицы ВОР/ЛСР из документа Word (.docx)."""
    _validate_docx_archive(path)
    try:
        import docx  # type: ignore
    except ImportError as exc:
        raise ValueError(
            "Поддержка Word (.docx) не установлена. Установите пакет python-docx."
        ) from exc

    try:
        document = docx.Document(path)
    except Exception as exc:
        raise ValueError(
            "Не удалось открыть документ Word (.docx): файл повреждён или имеет неподдерживаемый формат."
        ) from exc

    source = os.path.basename(str(path))
    extracted_tables: List[Tuple[int, List[List[str]]]] = []

    for tbl_idx, table in enumerate(document.tables, start=1):
        matrix: List[List[str]] = []
        nested_warned = False
        for row_idx, row in enumerate(table.rows, start=1):
            row_vals: List[str] = []
            prev_tc = None
            for cell in row.cells:
                if cell.tables and not nested_warned:
                    _PARSE_WARNINGS.append(
                        dict(
                            doc=doc,
                            sheet=f"табл. {tbl_idx}",
                            row=row_idx,
                            text="",
                            reason="обнаружена вложенная таблица в ячейке Word (пропущена)",
                        )
                    )
                    nested_warned = True
                if cell._tc is prev_tc:
                    row_vals.append("")
                else:
                    row_vals.append(_extract_docx_cell_text(cell))
                    prev_tc = cell._tc
            matrix.append(row_vals)
        if matrix:
            extracted_tables.append((tbl_idx, matrix))

    if not extracted_tables:
        raise ValueError(
            f"В документе Word ({source}) не найдено таблиц для разбора {doc}."
        )

    return parse_tables(extracted_tables, doc=doc, source=source)


_CYR_RE = re.compile(r"[А-Яа-яЁё]")


def _clean_pdf_table(raw_table: Sequence[Sequence[Optional[str]]]) -> List[List[str]]:
    """Приводит ячейки таблицы pdfplumber к чистым строкам (переносы -> пробелы)."""
    cleaned: List[List[str]] = []
    for row in raw_table:
        if not row:
            continue
        vals = [_s(cell) for cell in row]
        if any(vals):
            cleaned.append(vals)
    return cleaned


def parse_pdf(path: str, doc: str = "VOR") -> List[Item]:
    """Читает табличные ВОР/ЛСР из PDF с текстовым слоем (без OCR)."""
    try:
        import pdfplumber  # type: ignore
    except ImportError as exc:
        raise ValueError(
            "Поддержка PDF (.pdf) не установлена. Установите пакет pdfplumber."
        ) from exc

    source = os.path.basename(str(path))
    started = time.monotonic()

    try:
        pdf = pdfplumber.open(path)
    except Exception as exc:
        raise ValueError(
            "Не удалось открыть PDF-файл: файл повреждён или имеет неподдерживаемый формат."
        ) from exc

    extracted_tables: List[Tuple[int, List[List[str]]]] = []
    total_nonspace = 0
    total_cyr = 0
    pages_with_images = 0

    try:
        num_pages = len(pdf.pages)
        if num_pages == 0:
            raise ValueError("PDF-документ не содержит страниц.")
        if num_pages > MAX_PDF_PAGES:
            raise ValueError(
                f"Слишком много страниц в PDF ({num_pages} > {MAX_PDF_PAGES}). Разбейте документ на части."
            )

        for page_idx, page in enumerate(pdf.pages, start=1):
            if time.monotonic() - started > PDF_PARSE_TIMEOUT_SEC:
                raise ValueError("Превышено допустимое время разбора PDF-документа.")

            if page.images:
                pages_with_images += 1

            raw_text = page.extract_text() or ""
            nonspace = re.sub(r"\s+", "", raw_text)
            total_nonspace += len(nonspace)
            total_cyr += len(_CYR_RE.findall(raw_text))

            # Фильтруем повёрнутые символы штампов (upright=False), чтобы не засорять таблицы
            try:
                work_page = page.filter(
                    lambda obj: obj.get("object_type") != "char" or obj.get("upright", True)
                )
            except Exception:
                work_page = page

            raw_tables = work_page.extract_tables() or []
            if not raw_tables and len(nonspace) >= 20:
                raw_tables = work_page.extract_tables(
                    {"vertical_strategy": "text", "horizontal_strategy": "text"}
                ) or []

            for tbl in raw_tables:
                cleaned = _clean_pdf_table(tbl)
                if cleaned:
                    extracted_tables.append((page_idx, cleaned))
    finally:
        pdf.close()

    # Проверка 1: растровый скан без текстового слоя
    if total_nonspace < 20 and pages_with_images > 0:
        import ocr_input
        if ocr_input.is_ocr_available():
            return ocr_input.parse_pdf_ocr(path, doc)
        raise ValueError(
            "Похоже, это скан без текстового слоя. "
            + ocr_input.get_ocr_unavailable_message()
        )

    # Проверка 2: текстовый слой есть, но кодировка битая (почти нет кириллицы)
    if total_nonspace >= 50 and (total_cyr / total_nonspace) < MIN_CYRILLIC_RATIO:
        import ocr_input
        if ocr_input.is_ocr_available():
            return ocr_input.parse_pdf_ocr(path, doc)
        raise ValueError(
            "Похоже, текст в PDF не читается (повреждённая кодировка шрифтов или скан). "
            + ocr_input.get_ocr_unavailable_message()
        )

    if not extracted_tables:
        raise ValueError(
            f"В PDF-документе ({source}) не найдено таблиц для разбора {doc}. "
            "Поддерживаются только табличные PDF с текстовым слоем."
        )

    return parse_tables(extracted_tables, doc=doc, source=source)
