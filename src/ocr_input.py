"""Локальное OCR-распознавание табличных ВОР из сканов PDF и изображений.

Работает полностью локально (RapidOCR + ONNX Runtime, PP-OCRv5 mobile, кириллица)
без сетевых вызовов во время распознавания. Зависимости необязательны: импорты ленивые,
при отсутствии движка приложение продолжает работать с Excel/Word/текстовыми PDF.

Архитектура восстановления таблиц (двухступенчатая):
1. Поиск сетки таблицы (горизонтальные и вертикальные линии через OpenCV):
   если обнаружена регулярная сетка (>= 4 колонок и >= 2 строк), каждый OCR-бокс
   помещается в ячейку (row, col) по центру прямоугольника с сохранением минимальной
   уверенности по ячейке.
2. Запасной путь (кластеризация по координатам): если линий сетки нет или они
   разорваны на «грязном» скане, боксы группируются в визуальные строки по Y,
   колонки определяются по шапке/интервалам X, а переносы описаний склеиваются.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from parsers import (
    Item,
    _PARSE_WARNINGS,
    _clean_num,
    _f,
    _is_noise_row_number,
    _s,
)
from parsers_docs import (
    MAX_PDF_PAGES,
    _can_continue_table,
    _cell,
    _detect_section_row,
    _find_header_in_rows,
    _is_col_numbering_row,
    _is_total_row,
)

SUPPORTED_IMAGE_EXTENSIONS: Tuple[str, ...] = (".png", ".jpg", ".jpeg", ".tif", ".tiff")

# Защитные лимиты (согласованы с parsers_docs.py)
MAX_OCR_PAGES: int = MAX_PDF_PAGES
OCR_TIMEOUT_SEC: float = 180.0
MAX_IMAGE_BYTES: int = 50 * 1024 * 1024  # 50 МБ
MAX_IMAGE_PIXELS: int = 40_000_000       # 40 МП (защита от бомбы декомпрессии)
DEFAULT_OCR_DPI: int = 200

# Порог уверенности OCR для числовых полей (кол-во, ед. изм.) — калибруется по замеру
OCR_NUMERIC_CONF_THRESHOLD: float = 0.85

_ENGINE_CACHE: Dict[str, Any] = {}


def is_ocr_available() -> bool:
    """Проверяет, установлены ли необязательные локальные OCR-зависимости."""
    try:
        import rapidocr  # noqa: F401
        import onnxruntime  # noqa: F401
        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401
        return True
    except Exception:
        return False


def get_ocr_unavailable_message() -> str:
    return (
        "Для распознавания сканов и изображений установите локальный OCR "
        "(инструкция в README: pip install -r requirements-ocr.txt)."
    )


def _get_engine(lang: str = "cyrillic") -> Any:
    """Лениво инициализирует и кэширует локальный движок RapidOCR (PP-OCRv5 mobile)."""
    key = (lang or "cyrillic").strip().lower()
    if key in _ENGINE_CACHE:
        return _ENGINE_CACHE[key]

    from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR

    lang_enum = LangRec.ESLAV if key == "eslav" else LangRec.CYRILLIC
    engine = RapidOCR(
        params={
            "Det.limit_side_len": 1600,
            "Det.box_thresh": 0.4,
            "Rec.lang_type": lang_enum,
            "Rec.ocr_version": OCRVersion.PPOCRV5,
            "Rec.model_type": ModelType.MOBILE,
        }
    )
    _ENGINE_CACHE[key] = engine
    return engine


def _validate_image_file(path: str) -> None:
    if not os.path.exists(path):
        raise ValueError(f"Файл изображения не найден: {os.path.basename(str(path))}")
    size = os.path.getsize(path)
    if size > MAX_IMAGE_BYTES:
        raise ValueError(
            f"Размер изображения ({size // (1024 * 1024)} МБ) превышает допустимый предел "
            f"({MAX_IMAGE_BYTES // (1024 * 1024)} МБ)."
        )


def _load_image_pages(path: str, max_pages: int) -> List[Any]:
    """Безопасно загружает изображение (в т.ч. многостраничный TIFF) с защитой от бомбы декомпрессии."""
    _validate_image_file(path)
    from PIL import Image, ImageSequence
    import numpy as np

    prev_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    pages: List[Any] = []
    try:
        with Image.open(path) as img:
            n_frames = getattr(img, "n_frames", 1)
            if n_frames > max_pages:
                raise ValueError(
                    f"Слишком много страниц в изображении ({n_frames} > {max_pages})."
                )
            for frame in ImageSequence.Iterator(img):
                w, h = frame.size
                if w * h > MAX_IMAGE_PIXELS:
                    raise ValueError(
                        f"Слишком большое разрешение изображения ({w}x{h} = {w * h} пикселей > {MAX_IMAGE_PIXELS})."
                    )
                pages.append(np.array(frame.convert("RGB")))
    except ValueError:
        raise
    except Image.DecompressionBombError as exc:
        raise ValueError(
            "Изображение превышает допустимое число пикселей (защита от бомбы декомпрессии)."
        ) from exc
    except Exception as exc:
        raise ValueError(
            "Не удалось открыть изображение: файл повреждён или имеет неподдерживаемый формат."
        ) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_limit
    return pages


def _iter_pdf_images(
    path: str,
    dpi: int,
    max_pages: int,
    timeout_sec: float,
    started: float,
) -> Iterator[Tuple[int, Any]]:
    """Растеризует страницы PDF в память через pypdfium2 без создания временных файлов."""
    try:
        import pypdfium2 as pdfium
        import numpy as np
    except ImportError as exc:
        raise ValueError(
            "Для растеризации сканов PDF требуется пакет pypdfium2 (инструкция в README)."
        ) from exc

    try:
        pdf_doc = pdfium.PdfDocument(str(path))
    except Exception as exc:
        raise ValueError(
            "Не удалось открыть PDF-файл для OCR: файл повреждён или имеет неподдерживаемый формат."
        ) from exc

    try:
        num_pages = len(pdf_doc)
        if num_pages == 0:
            raise ValueError("PDF-документ не содержит страниц.")
        if num_pages > max_pages:
            raise ValueError(
                f"Слишком много страниц в PDF ({num_pages} > {max_pages}). Разбейте документ на части."
            )
        scale = float(dpi) / 72.0
        for idx in range(num_pages):
            if time.monotonic() - started > timeout_sec:
                raise ValueError("Превышено допустимое время распознавания документа (таймаут OCR).")
            page = pdf_doc[idx]
            pil_img = page.render(scale=scale).to_pil().convert("RGB")
            w, h = pil_img.size
            if w * h > MAX_IMAGE_PIXELS:
                raise ValueError(
                    f"Слишком большое разрешение страницы {idx + 1} ({w}x{h} пикселей > {MAX_IMAGE_PIXELS})."
                )
            yield idx + 1, np.array(pil_img)
    finally:
        pdf_doc.close()


def _cluster_1d(coords: Sequence[int], min_gap: int = 8) -> List[int]:
    """Схлопывает соседние координаты линий сетки в центры кластеров."""
    if not coords:
        return []
    xs = sorted(coords)
    clusters: List[List[int]] = [[xs[0]]]
    for v in xs[1:]:
        if v - clusters[-1][-1] <= min_gap:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [int(round(sum(c) / len(c))) for c in clusters]


def _deskew_image(img: Any) -> Any:
    """Выравнивает небольшой перекос скана (0.3°..5.0°) по доминирующим горизонтальным линиям."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return img

    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY) if img.ndim == 3 else img
    edges = cv2.Canny(gray, 50, 150, apertureSize=3)
    lines = cv2.HoughLinesP(
        edges, 1, np.pi / 180.0, threshold=max(60, w // 12),
        minLineLength=max(80, w // 6), maxLineGap=10
    )
    if lines is None or len(lines) < 3:
        return img

    angles: List[float] = []
    for ln in lines:
        x1, y1, x2, y2 = [int(v) for v in np.asarray(ln).reshape(-1)[:4]]
        dx = x2 - x1
        dy = y2 - y1
        if abs(dx) < 20:
            continue
        ang = float(np.degrees(np.arctan2(dy, dx)))
        if -5.0 <= ang <= 5.0:
            angles.append(ang)
    if len(angles) < 3:
        return img

    med_ang = float(np.median(angles))
    if abs(med_ang) < 0.3:
        return img

    M = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), med_ang, 1.0)
    return cv2.warpAffine(
        img, M, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255)
    )


def _detect_grid_lines(img: Any) -> Tuple[List[int], List[int]]:
    """Находит координаты горизонтальных (row_ys) и вертикальных (col_xs) линий таблицы через OpenCV."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return [], []

    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY) if img.ndim == 3 else img
    inv = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 15, 10
    )

    h_len = max(40, w // 12)
    v_len = max(40, h // 15)
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (h_len, 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_len))

    h_mask = cv2.morphologyEx(inv, cv2.MORPH_OPEN, h_kernel, iterations=1)
    v_mask = cv2.morphologyEx(inv, cv2.MORPH_OPEN, v_kernel, iterations=1)

    h_proj = (h_mask > 0).sum(axis=1)
    v_proj = (v_mask > 0).sum(axis=0)

    raw_ys = [int(y) for y in np.where(h_proj >= max(40, int(w * 0.25)))[0]]
    raw_xs = [int(x) for x in np.where(v_proj >= max(30, int(h * 0.08)))[0]]

    row_ys = _cluster_1d(raw_ys, min_gap=max(6, h // 250))
    col_xs = _cluster_1d(raw_xs, min_gap=max(6, w // 250))
    return row_ys, col_xs


_MIXED_LATIN_TO_CYR = str.maketrans({
    "A": "А", "B": "В", "C": "С", "E": "Е", "H": "Н", "K": "К",
    "M": "М", "O": "О", "P": "Р", "T": "Т", "X": "Х",
    "a": "а", "c": "с", "e": "е", "o": "о", "p": "р", "x": "х",
})
_HAS_CYR_RE = re.compile(r"[А-Яа-яЁё]")
_HAS_LAT_HOMOGLYPH_RE = re.compile(r"[ABCEHKMOPTXaceopx]")


def _fix_mixed_script_word(word: str) -> str:
    """В слове, где уже есть кириллица, заменяет латинские омоглифы (Eд. -> Ед.)."""
    if _HAS_CYR_RE.search(word) and _HAS_LAT_HOMOGLYPH_RE.search(word):
        return word.translate(_MIXED_LATIN_TO_CYR)
    return word


def _normalize_ocr_cell(text: str) -> str:
    """Безопасная нормализация типовых OCR-омоглифов (греческие/латинские буквы вместо кириллицы) без подмены цифр."""
    s = _s(text)
    if not s:
        return ""
    # Греческая π/Π в шапках («π/π», «$N π/π», «$№ π/π»)
    if re.fullmatch(r"[$§]?\s*(?:№|no|n)?\s*[пnπΠ]/[пnπΠ]", s, re.I):
        return "№ п/п"
    low = s.lower()
    if low in ("№ b", "№ в"):
        return "№ в"
    if re.fullmatch(r"(?:№\s*в\s*)?(?:jcp|лcp|лсp)", low):
        return "№ в ЛСР" if "№" in low else "ЛСР"
    # Исправляем латинские омоглифы внутри смешанных кириллическо-латинских слов (например «Eд.» -> «Ед.»)
    if _HAS_CYR_RE.search(s) and _HAS_LAT_HOMOGLYPH_RE.search(s):
        s = re.sub(r"[A-Za-zА-Яа-яЁё]+", lambda m: _fix_mixed_script_word(m.group(0)), s)
    # Верхний индекс степени в единицах измерения
    s = s.replace("м²", "м2").replace("м³", "м3")
    return s


def _parse_box_items(boxes: Any, txts: Any, scores: Any) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    if boxes is None or txts is None or scores is None:
        return items
    for box, txt, sc in zip(boxes, txts, scores):
        t = _normalize_ocr_cell(str(txt))
        if not t:
            continue
        xs = [float(pt[0]) for pt in box]
        ys = [float(pt[1]) for pt in box]
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        items.append({
            "x0": x0, "x1": x1, "y0": y0, "y1": y1,
            "cx": (x0 + x1) / 2.0, "cy": (y0 + y1) / 2.0,
            "h": max(1.0, y1 - y0),
            "text": t,
            "conf": float(sc),
        })
    return items


def _split_text_at_ratio(text: str, ratio: float) -> Tuple[str, str]:
    """Делит склеенный через вертикальную границу текст вблизи пропорциональной позиции."""
    n = len(text)
    if n < 2:
        return text, ""
    target = max(1, min(n - 1, int(round(n * ratio))))
    # Ищем ближайший пробел или границу «цифра -> буква» / «|» в окне +-4 символа
    best_pos = None
    best_dist = 999
    for pos in range(max(1, target - 5), min(n, target + 6)):
        ch_prev = text[pos - 1]
        ch_cur = text[pos]
        is_sep = (
            ch_cur == " "
            or ch_prev == " "
            or ch_cur == "|"
            or ch_prev == "|"
            or (ch_prev.isdigit() and ch_cur.isalpha())
        )
        if is_sep:
            dist = abs(pos - target)
            if dist < best_dist:
                best_dist = dist
                best_pos = pos
    cut = best_pos if best_pos is not None else target
    left = text[:cut].strip(" |")
    right = text[cut:].strip(" |")
    return left, right


def _reconstruct_by_grid(
    ocr_items: List[Dict[str, Any]],
    row_ys: List[int],
    col_xs: List[int],
) -> Optional[Tuple[List[List[str]], List[List[float]]]]:
    if len(col_xs) < 5 or len(row_ys) < 3:
        return None
    x_min, x_max = col_xs[0] - 8, col_xs[-1] + 8
    y_min, y_max = row_ys[0] - 8, row_ys[-1] + 8
    inside = [
        it for it in ocr_items
        if x_min <= it["cx"] <= x_max and y_min <= it["cy"] <= y_max
    ]
    if len(inside) < max(6, int(0.45 * len(ocr_items))):
        return None

    nrows = len(row_ys) - 1
    ncols = len(col_xs) - 1
    grid_cells: List[List[List[Dict[str, Any]]]] = [
        [[] for _ in range(ncols)] for _ in range(nrows)
    ]

    for it in inside:
        r_idx = None
        for r in range(nrows):
            if row_ys[r] - 4 <= it["cy"] <= row_ys[r + 1] + 4:
                r_idx = r
                break
        if r_idx is None:
            continue

        # Проверяем, не пересекает ли бокс вертикальную границу между двумя соседними колонками
        box_w = max(1.0, it["x1"] - it["x0"])
        split_done = False
        for c in range(ncols - 1):
            x_div = col_xs[c + 1]
            if (
                it["x0"] < x_div - 4
                and it["x1"] > x_div + 4
                and (x_div - it["x0"]) / box_w >= 0.12
                and (it["x1"] - x_div) / box_w >= 0.12
                and col_xs[c] - 6 <= it["x0"]
            ):
                left_txt, right_txt = _split_text_at_ratio(it["text"], (x_div - it["x0"]) / box_w)
                if left_txt and right_txt:
                    left_it = dict(it, text=left_txt, x1=float(x_div), cx=(it["x0"] + x_div) / 2.0)
                    right_it = dict(it, text=right_txt, x0=float(x_div), cx=(x_div + it["x1"]) / 2.0)
                    grid_cells[r_idx][c].append(left_it)
                    grid_cells[r_idx][c + 1].append(right_it)
                    split_done = True
                    break
        if split_done:
            continue

        c_idx = None
        for c in range(ncols):
            if col_xs[c] - 4 <= it["cx"] <= col_xs[c + 1] + 4:
                c_idx = c
                break
        if c_idx is not None:
            grid_cells[r_idx][c_idx].append(it)

    text_rows: List[List[str]] = []
    conf_rows: List[List[float]] = []
    for r in range(nrows):
        t_row: List[str] = []
        c_row: List[float] = []
        for c in range(ncols):
            frags = grid_cells[r][c]
            if not frags:
                t_row.append("")
                c_row.append(1.0)
            else:
                med_h = sorted(f["h"] for f in frags)[len(frags) // 2]
                frags.sort(key=lambda f: (round(f["cy"] / max(6.0, med_h * 0.6)), f["x0"]))
                t_row.append(_s(" ".join(f["text"] for f in frags)))
                c_row.append(min(f["conf"] for f in frags))
        if any(t_row):
            text_rows.append(t_row)
            conf_rows.append(c_row)

    return text_rows, conf_rows


def _reconstruct_by_coords(ocr_items: List[Dict[str, Any]]) -> Tuple[List[List[str]], List[List[float]]]:
    """Запасной путь без линий сетки: кластеризация боксов в строки по Y и колонки по X."""
    if not ocr_items:
        return [], []
    med_h = sorted(it["h"] for it in ocr_items)[len(ocr_items) // 2]
    y_tol = max(6.0, med_h * 0.6)

    sorted_items = sorted(ocr_items, key=lambda it: (it["cy"], it["x0"]))
    lines: List[List[Dict[str, Any]]] = []
    for it in sorted_items:
        if not lines or abs(it["cy"] - lines[-1][0]["cy"]) > y_tol:
            lines.append([it])
        else:
            lines[-1].append(it)

    for ln in lines:
        ln.sort(key=lambda it: it["x0"])

    # Определяем центры колонок по строке, похожей на шапку, либо по числу боксов
    col_centers: List[float] = []
    for ln in lines[:15]:
        joined = " ".join(it["text"].lower() for it in ln)
        if ("наименование" in joined or "работ" in joined) and ("кол" in joined or "ед" in joined):
            col_centers = [it["cx"] for it in ln]
            break
    if len(col_centers) < 4:
        best_ln = max(lines, key=len)
        col_centers = [it["cx"] for it in best_ln]
    col_centers.sort()

    ncols = len(col_centers)
    text_rows: List[List[str]] = []
    conf_rows: List[List[float]] = []
    for ln in lines:
        buckets: List[List[Dict[str, Any]]] = [[] for _ in range(ncols)]
        for it in ln:
            c_idx = min(range(ncols), key=lambda c: abs(it["cx"] - col_centers[c]))
            buckets[c_idx].append(it)
        t_row = [_s(" ".join(x["text"] for x in b)) for b in buckets]
        c_row = [min(x["conf"] for x in b) if b else 1.0 for b in buckets]
        if any(t_row):
            text_rows.append(t_row)
            conf_rows.append(c_row)

    return text_rows, conf_rows


def reconstruct_table_from_ocr(
    img: Any,
    boxes: Any,
    txts: Any,
    scores: Any,
) -> Tuple[List[List[str]], List[List[float]]]:
    """Восстанавливает табличную матрицу текста и матрицу уверенностей ячеек из выхода OCR."""
    ocr_items = _parse_box_items(boxes, txts, scores)
    if not ocr_items:
        return [], []
    row_ys, col_xs = _detect_grid_lines(img)
    grid_res = _reconstruct_by_grid(ocr_items, row_ys, col_xs)
    if grid_res is not None:
        return grid_res
    return _reconstruct_by_coords(ocr_items)


def _cell_conf(conf_row: Sequence[float], idx: Optional[int]) -> float:
    if idx is None or idx < 0 or idx >= len(conf_row):
        return 1.0
    return float(conf_row[idx])


def _normalize_ocr_unit(unit: str) -> str:
    """Исправляет типовые латинские омоглифы OCR в единицах измерения (m -> м, m2 -> м2, t -> т)."""
    u = _s(unit).replace("м²", "м2").replace("м³", "м3")
    if not u:
        return ""
    # Замена латинских букв-омоглифов в коротких строительных единицах
    table = str.maketrans({"m": "м", "M": "М", "t": "т", "T": "Т", "c": "с", "C": "С", "p": "р", "P": "Р", "k": "к", "K": "К"})
    if re.fullmatch(r"[\d\sA-Za-zА-Яа-яЁё²³\./-]+", u):
        u = re.sub(r"(?<![A-Za-zА-Яа-яЁё])([mM][23]?|[tT]|[kKcCmM][mM])(?![A-Za-zА-Яа-яЁё])", lambda m: m.group(0).translate(table), u)
    return u


def _warn_missing_sequence_numbers(items: Sequence[Item], doc: str) -> None:
    """Проверяет целочисленные номера «№ п/п» на пропуски и добавляет предупреждение парсера."""
    int_nums = sorted({int(it.num) for it in items if re.fullmatch(r"\d+", str(it.num).strip())})
    if len(int_nums) < 2:
        return
    start_n = 1 if int_nums[0] <= 3 else int_nums[0]
    end_n = int_nums[-1]
    if end_n - start_n > 5000:
        return
    missing = sorted(set(range(start_n, end_n + 1)) - set(int_nums))
    if not missing:
        return
    preview = ", ".join(str(x) for x in missing[:15])
    suffix = "..." if len(missing) > 15 else ""
    _PARSE_WARNINGS.append(
        dict(
            doc=doc,
            sheet="OCR",
            row=0,
            text=f"№ п/п {start_n}..{end_n}",
            reason=(
                f"возможно пропущены строки при OCR (пропуски в нумерации № п/п: "
                f"{preview}{suffix}; всего пропущено {len(missing)})"
            ),
        )
    )


def parse_ocr_tables(
    tables: Sequence[Tuple[int, Sequence[Sequence[str]], Sequence[Sequence[float]]]],
    doc: str = "VOR",
    *,
    conf_threshold: float = OCR_NUMERIC_CONF_THRESHOLD,
) -> List[Item]:
    """Разбирает восстановленные OCR-таблицы в список Item с source='ocr' и контролем уверенности."""
    all_items: List[Item] = []
    active_col_map: Optional[Dict[str, Optional[int]]] = None
    cur_section = ""
    had_header = False

    for page_num, rows, confs in tables:
        if not rows:
            continue
        found = _find_header_in_rows(rows, doc)
        if found is not None:
            had_header = True
            header_end_idx, active_col_map = found
            start_idx = header_end_idx + 1
        elif active_col_map is not None and _can_continue_table(rows, active_col_map):
            start_idx = 0
        else:
            continue

        for r_idx in range(start_idx, len(rows)):
            row = rows[r_idx]
            conf_row = confs[r_idx] if r_idx < len(confs) else [1.0] * len(row)
            if not any(_s(c) for c in row):
                continue
            if _is_col_numbering_row(row):
                continue

            sec = _detect_section_row(row, active_col_map)
            if sec is not None:
                cur_section = sec
                continue

            raw_num = _cell(row, active_col_map["num"])
            name = _cell(row, active_col_map["name"])
            unit = _normalize_ocr_unit(_cell(row, active_col_map["unit"]))
            qty_raw = _cell(row, active_col_map["qty"])
            qty = _f(qty_raw)
            ref = _cell(row, active_col_map["ref"])

            if _is_total_row(raw_num) or _is_total_row(name):
                continue
            if _is_noise_row_number(raw_num, has_qty=(qty is not None), has_unit=bool(unit)):
                continue

            num = _clean_num(raw_num)
            if not num or not name or qty is None:
                continue

            unit_conf = _cell_conf(conf_row, active_col_map["unit"])
            qty_conf = _cell_conf(conf_row, active_col_map["qty"])
            num_field_conf = min(unit_conf, qty_conf)
            low_conf = num_field_conf < conf_threshold

            if low_conf:
                _PARSE_WARNINGS.append(
                    dict(
                        doc=doc,
                        sheet=f"стр. {page_num}" if page_num else "OCR",
                        row=r_idx + 1,
                        text=f"№{num} {name[:60]} (ед.: {unit}, кол-во: {qty_raw})",
                        reason=(
                            f"низкая уверенность OCR в числовых полях "
                            f"(ед.={unit_conf:.2f}, кол-во={qty_conf:.2f} < {conf_threshold:.2f}) — проверьте вручную"
                        ),
                    )
                )

            unit_price = _f(_cell(row, active_col_map.get("unit_price")))
            total_price = _f(_cell(row, active_col_map.get("total_price")))
            base_price = _f(_cell(row, active_col_map.get("base_price")))

            all_items.append(
                Item(
                    doc=doc,
                    row=r_idx + 1,
                    num=num,
                    ref=ref,
                    name=name,
                    unit=unit,
                    qty=qty,
                    sheet=f"стр. {page_num}" if page_num else "OCR",
                    section=cur_section,
                    unit_price=unit_price,
                    total_price=total_price,
                    base_price=base_price,
                    page=page_num,
                    source="ocr",
                    ocr_confidence=round(num_field_conf, 4),
                    ocr_low_conf=low_conf,
                )
            )

    if not had_header:
        raise ValueError(
            f"Не удалось распознать таблицу {doc} на скане: не найдены заголовки колонок "
            "(«№ п/п», «Наименование работ», «Ед. изм.», «Кол-во»)."
        )
    if not all_items:
        raise ValueError(
            f"На скане найдены заголовки {doc}, но распознать позиции не удалось. "
            "Проверьте качество изображения или загрузите документ в Excel/Word."
        )
    _warn_missing_sequence_numbers(all_items, doc=doc)
    return all_items


def _ocr_single_page(img: Any, lang: str = "cyrillic") -> Tuple[List[List[str]], List[List[float]]]:
    deskewed = _deskew_image(img)
    engine = _get_engine(lang=lang)
    res = engine(deskewed)
    return reconstruct_table_from_ocr(deskewed, res.boxes, res.txts, res.scores)


def parse_image_ocr(
    path: str,
    doc: str = "VOR",
    *,
    lang: str = "cyrillic",
    conf_threshold: float = OCR_NUMERIC_CONF_THRESHOLD,
) -> List[Item]:
    """Читает табличный ВОР/ЛСР из изображения (.png, .jpg, .jpeg, .tif, .tiff) через локальный OCR."""
    if not is_ocr_available():
        raise ValueError(get_ocr_unavailable_message())

    started = time.monotonic()
    page_imgs = _load_image_pages(path, max_pages=MAX_OCR_PAGES)
    tables: List[Tuple[int, List[List[str]], List[List[float]]]] = []
    for idx, img in enumerate(page_imgs, start=1):
        if time.monotonic() - started > OCR_TIMEOUT_SEC:
            raise ValueError("Превышено допустимое время распознавания изображения (таймаут OCR).")
        t_rows, c_rows = _ocr_single_page(img, lang=lang)
        if t_rows:
            tables.append((idx, t_rows, c_rows))

    return parse_ocr_tables(tables, doc=doc, conf_threshold=conf_threshold)


def parse_pdf_ocr(
    path: str,
    doc: str = "VOR",
    *,
    dpi: int = DEFAULT_OCR_DPI,
    lang: str = "cyrillic",
    conf_threshold: float = OCR_NUMERIC_CONF_THRESHOLD,
) -> List[Item]:
    """Читает скан PDF или PDF с битой кодировкой через локальный OCR."""
    if not is_ocr_available():
        raise ValueError(get_ocr_unavailable_message())

    started = time.monotonic()
    tables: List[Tuple[int, List[List[str]], List[List[float]]]] = []
    for page_num, img in _iter_pdf_images(
        path, dpi=dpi, max_pages=MAX_OCR_PAGES, timeout_sec=OCR_TIMEOUT_SEC, started=started
    ):
        if time.monotonic() - started > OCR_TIMEOUT_SEC:
            raise ValueError("Превышено допустимое время распознавания PDF (таймаут OCR).")
        t_rows, c_rows = _ocr_single_page(img, lang=lang)
        if t_rows:
            tables.append((page_num, t_rows, c_rows))

    return parse_ocr_tables(tables, doc=doc, conf_threshold=conf_threshold)
