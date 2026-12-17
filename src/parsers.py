"""Универсальное и надежное чтение позиций ВОР и ЛСР из Excel.

Извлекает позиции с сохранением исходных номеров, строк, ссылок,
наименований, единиц измерения, объемов и нормализованных метаданных.
"""
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any, Tuple
import ast
import operator
import os
import re
import openpyxl

_PARSE_WARNINGS: List[Dict[str, Any]] = []

def get_parse_warnings() -> List[Dict[str, Any]]:
    return list(_PARSE_WARNINGS)

def _formula_value(expr: str) -> Optional[float]:
    expr = expr.replace(',', '.').replace('−', '-')
    if not re.fullmatch(r'[\d.()+*/\-\s]+', expr): return None
    try: tree = ast.parse(expr, mode='eval')
    except SyntaxError: return None
    ops = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
           ast.UAdd: operator.pos, ast.USub: operator.neg}
    def ev(n):
        if isinstance(n, ast.Expression): return ev(n.body)
        if isinstance(n, ast.Constant) and type(n.value) in (int, float): return float(n.value)
        if isinstance(n, ast.BinOp) and type(n.op) in ops: return ops[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in ops: return ops[type(n.op)](ev(n.operand))
        raise ValueError
    try: return ev(tree)
    except (ValueError, ZeroDivisionError, OverflowError): return None


@dataclass
class Item:
    doc: str                        # 'VOR' или 'LSR'
    row: int                        # Номер строки в файле Excel (1-based)
    num: str                        # Номер позиции по порядку (например '1', '1.1')
    ref: str                        # Ссылка (для ВОР: '№ в ЛСР'; для ЛСР: шифр норматива/расценки)
    name: str                       # Исходное наименование
    unit: str                       # Исходная единица измерения
    qty: Optional[float]            # Количество
    sheet: str = ""                 # Название листа
    section: str = ""               # Название раздела сметы / этажа / помещения
    name_norm: str = ""             # Нормализованное наименование для поиска
    code: str = ""                  # Нормативный шифр или артикул (ГЭСН, ФЕР, ФСБЦ, ТЦ)
    characteristics: Dict[str, Any] = field(default_factory=dict)
    unit_price: Optional[float] = None     # Цена за единицу измерения в текущем уровне цен (Колонка 14 ЛСР 421/пр)
    total_price: Optional[float] = None    # Сметная стоимость позиции (Колонка 16 ЛСР 421/пр / «Всего по позиции»)
    base_price: Optional[float] = None     # Цена за единицу в базисном уровне цен (Колонка 12 ЛСР 421/пр)
    page: int = 0                   # Номер страницы PDF или таблицы Word (0 для Excel)
    source: str = ""                # Источник / имя файла документа (или 'ocr')
    ocr_confidence: Optional[float] = None  # Минимальная уверенность OCR в числовых полях (ед./кол-во)
    ocr_low_conf: bool = False      # True, если уверенность OCR в числовых полях ниже порога

    def __post_init__(self):
        if not self.name_norm:
            self.name_norm = normalize_text(self.name)
        if not self.code and self.ref:
            self.code = self.ref.strip()
        if not self.characteristics and self.name:
            self.characteristics = extract_technical_characteristics(self.name)


def normalize_text(text: str) -> str:
    """Приводит текст к каноническому виду для сопоставления."""
    if not text:
        return ""
    s = text.lower().replace("ё", "е")
    # Заменяем латинские схожие буквы на кириллические в смешанном тексте
    # (например 'x' на 'х' в размерах 3х1.5)
    s = s.replace("x", "х").replace("×", "х").replace("*", "х")
    # Оставляем буквы, цифры, дефисы, точки и пробелы
    s = re.sub(r"[^\w\s\.\-,/]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _s(value) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _key(value) -> str:
    s = _s(value).lower().replace("ё", "е")
    s = s.replace("№", " номер ")
    return re.sub(r"[^a-zа-я0-9]+", " ", s).strip()


def _f(value) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    # В закупочных ВОР количество нередко записано как результат расчёта:
    # "1,26\n(2,5+2,5+...) / 10". Для сопоставления берём только ведущий
    # объём, не пытаясь повторно вычислять формулу. Поддерживаем Unicode-минусы.
    s = str(value).replace("\u00a0", " ").replace("−", "-").replace("–", "-").strip()
    m = re.match(r"^([+-]?\s*(?:\d{1,3}(?:[ \u202f]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d*)?|[.,]\d+))(.*)$", s, re.S)
    if not m:
        return None
    head, tail = m.group(1), m.group(2)
    try:
        result = float(head.replace(" ", "").replace("\u202f", "").replace(",", "."))
    except ValueError:
        return None
    calc = _formula_value(tail.strip())
    if calc is not None and abs(calc-result) > .01 * max(abs(result), 1e-12):
        _PARSE_WARNINGS.append(dict(doc="", sheet="", row=None, text=str(value), reason=f"Формула даёт {calc:g}, число {result:g}"))
    return result


def _is_noise_row_number(raw_num: str, has_qty: bool, has_unit: bool) -> bool:
    """Определяет, является ли строка шумом (ресурсы 'Н', 'П,Н' или заголовки разделов без объемов/единиц).

    Шум:
    1. Пустой номер.
    2. Служебный заголовок таблицы ('№', 'п/п', 'номер' и т.д.).
    3. Номер состоит только из букв и запятых (маркеры ресурсов: 'Н', 'П,Н', 'Н,П', 'М', 'Э' и т.п.).
    4. В строке нет ни количества, ни единицы (заголовок раздела или пустая строка).
    Всё остальное с непустым номером остаётся значимой строкой (не шумом, False).
    """
    s = (raw_num or "").strip()
    if not s:
        return True

    s_lower = s.lower()
    if s_lower in ("раздел", "итог", "всего", "номер", "№", "п/п", "№ п/п", "№п/п"):
        return True
    if any(s_lower.startswith(prefix) for prefix in ("раздел ", "подраздел ")):
        return True

    letters_only = re.sub(r'[\s,]+', '', s)
    if letters_only and letters_only.isalpha():
        return True

    if not has_qty and not has_unit:
        return True

    return False


def _clean_num(value) -> str:
    """Извлекает строковый номер позиции: '1', '1.1', '2 О', 'п.5', '№7', '1,5'."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    s = _s(value).strip()
    s = re.sub(r'^(?:п\.?|№|поз\.?)\s*', '', s, flags=re.IGNORECASE)
    s = re.sub(r'(\d+),(\d+)', r'\1.\2', s)
    # Если номер вида "2\nО" или "2 О" (оборудование)
    m = re.match(r"^(\d+(?:[\.\-]\d+)*)", s)
    if m:
        return m.group(1)
    return s


def _is_num_header(v: str) -> bool:
    return v in {"п п", "номер п п", "номер позиции", "номер по порядку", "n п п", "no п п"} or \
        ("п п" in v and "номер" not in v) or v.startswith("номер п п")


def _is_name_header(v: str) -> bool:
    return v in {"наименование", "наименование работ", "наименование работ и затрат",
                 "наименование затрат", "описание работ"} or (
        v.startswith("наименование") and any(w in v for w in ("работ", "затрат", "материал", "оборудован")))


def _is_unit_header(v: str) -> bool:
    return v.startswith(("ед изм", "единица измерения", "единицы измерения", "ед измерения", "измеритель")) or \
        v in {"ед", "ед изм", "изм"}


def _is_qty_header(v: str) -> bool:
    return v in {"кол во", "количество", "кол", "объем", "объем работ"} or \
        v.startswith(("количество", "кол во", "объем работ"))


def _is_ref_header(v: str, doc: str) -> bool:
    """Определяет, является ли колонка ссылочной."""
    if doc == "VOR":
        # В ВОР ссылка — это ссылка на номер в ЛСР / смете
        return any(k in v for k in ("лср", "номер в лср", "в лср", "по смете", "ссылка на смет", "пункт лср", "обоснование"))
    else:
        # В ЛСР ссылка — это шифр расценки, обоснование норматива, код ресурса
        return any(k in v for k in ("обоснование", "шифр", "код расценки", "шифр норматива", "код ресурса"))


def _refine_qty_col(ws, header_row: int, qty_col: int, width: int = 4) -> Tuple[int, int]:
    """В сметах ЛСР под 'Количество' часто идут подзаголовки:
    'на единицу', 'коэффициенты', 'всего с учетом коэффициентов'.
    Ищет колонку итогового объема работ."""
    for r in range(header_row + 1, min(header_row + 4, ws.max_row + 1)):
        row = next(ws.iter_rows(min_row=r, max_row=r, values_only=True), ())
        for c in range(qty_col, min(qty_col + width, len(row))):
            k = _key(row[c])
            if k.startswith("всего") or "с учетом коэф" in k or "всего с" in k:
                return c, r
    return qty_col, header_row


def _find_price_cols(ws, header_row: int, max_scan: int = 4) -> Dict[str, Optional[int]]:
    """Находит колонки стоимостей в ЛСР (Методика 421/пр):
    - unit_price: колонка 14 (на единицу измерения в текущем уровне цен)
    - total_price: колонка 16 (всего в текущем уровне цен)
    - base_price: колонка 12 (на единицу измерения в базисном уровне цен)
    """
    res = {"unit_price": None, "total_price": None, "base_price": None}
    for r in range(header_row, min(header_row + max_scan + 1, ws.max_row + 1)):
        row = next(ws.iter_rows(min_row=r, max_row=r, values_only=True), ())
        for c, val in enumerate(row):
            k = _key(val)
            if not k:
                continue
            if "на единиц" in k and ("текущ" in k or "в текущ" in k):
                if res["unit_price"] is None:
                    res["unit_price"] = c
            elif "всего" in k and ("текущ" in k or "в текущ" in k):
                if res["total_price"] is None:
                    res["total_price"] = c
            elif "на единиц" in k and ("базисн" in k or "в базисн" in k):
                if res["base_price"] is None:
                    res["base_price"] = c
    return res


def _find_header(ws, doc: str, scan_rows: int = 100):
    """Находит строку заголовков и карту колонок: num, ref, name, unit, qty."""
    for row_idx, row in enumerate(
            ws.iter_rows(min_row=1, max_row=min(scan_rows, ws.max_row), values_only=True), 1):
        vals = [_key(v) for v in row]
        num_col = next((i for i, v in enumerate(vals) if _is_num_header(v)), None)
        name_col = next((i for i, v in enumerate(vals) if _is_name_header(v)), None)
        unit_col = next((i for i, v in enumerate(vals) if _is_unit_header(v)), None)
        qty_col = next((i for i, v in enumerate(vals) if _is_qty_header(v)), None)

        if None in (num_col, name_col, unit_col, qty_col):
            continue

        # Ищем колонку со ссылкой (№ в ЛСР для ВОР, обоснование/шифр для ЛСР)
        ref_col = next((i for i, v in enumerate(vals) if _is_ref_header(v, doc)), None)
        # Если в ВОР колонка № в ЛСР стоит второй (сразу после № п/п), а заголовок короткий
        if ref_col is None and doc == "VOR":
            for i, v in enumerate(vals):
                if i != num_col and i != name_col and ("лср" in v or "смет" in v):
                    ref_col = i
                    break

        if doc != "VOR":
            qty_col, row_idx = _refine_qty_col(ws, row_idx, qty_col)

        price_cols = _find_price_cols(ws, row_idx) if doc != "VOR" else {}

        return row_idx, {
            "num": num_col,
            "ref": ref_col,
            "name": name_col,
            "unit": unit_col,
            "qty": qty_col,
            "unit_price": price_cols.get("unit_price"),
            "total_price": price_cols.get("total_price"),
            "base_price": price_cols.get("base_price"),
        }
    return None


def extract_technical_characteristics(text: str) -> Dict[str, Any]:
    """Извлекает ключевые технические характеристики из наименования."""
    chars: Dict[str, Any] = {}
    if not text:
        return chars

    # Фракционные диапазоны и размеры: дефис и различные тире приводим к одной форме.
    # Сначала извлекаем кандидаты, затем требуем доменный контекст или единицу измерения,
    # чтобы не трактовать нормативные шифры вроде ГОСТ 8736-2014 как диапазон.
    range_pattern = re.compile(
        r"(?<![\w.])(?P<lo>\d+(?:[.,]\d+)?)\s*[-‐‑‒–—−]\s*"
        r"(?P<hi>\d+(?:[.,]\d+)?)(?![\w.])"
    )
    ranges = set()
    for match_range in range_pattern.finditer(text):
        before = text[max(0, match_range.start() - 40):match_range.start()]
        after = text[match_range.end():match_range.end() + 12]
        has_label = bool(re.search(r"(?:фракц\w*|размер\w*)\D{0,30}$", before, re.IGNORECASE))
        has_unit = bool(re.match(r"\s*(?:мм|см|м)\b", after, re.IGNORECASE))
        if has_label or has_unit:
            lo = f"{float(match_range.group('lo').replace(',', '.')):g}"
            hi = f"{float(match_range.group('hi').replace(',', '.')):g}"
            ranges.add(f"{lo}-{hi}")
    if ranges:
        chars["ranges"] = sorted(ranges)

    # 1. Сечения кабелей и проводов (например 3х1.5, 3х2,5, 5х16)
    cables = re.findall(r"\b(\d+)\s*[хx×*]\s*(\d+(?:[.,]\d+)?)\b", text, re.IGNORECASE)
    if cables:
        chars["cables"] = [f"{c[0]}х{c[1].replace(',', '.')}" for c in cables]

    # 2. Диаметры (например Ду50, Ду 100, d=50, диам. 150)
    diameters = re.findall(r"\b(?:ду|диам|d|диаметр)[\.\s]*(\d+(?:[.,]\d+)?)\b", text, re.IGNORECASE)
    if diameters:
        chars["diameters"] = [d.replace(',', '.') for d in diameters]

    # 3. Марки оборудования и материалов (буквенно-цифровые обозначения с дефисом, например ВД-АК-149, БУ32-И, ПФ-115)
    models = re.findall(r"\b([А-Яа-яA-Za-z]+[-][А-Яа-яA-Za-z0-9\-]+)\b", text)
    if models:
        chars["models"] = [m.lower() for m in models if len(m) >= 3]

    # 4. Все числа в тексте
    raw_nums = re.findall(r"\b\d+(?:[.,]\d+)?\b", text)
    chars["raw_nums"] = [n.replace(',', '.') for n in raw_nums]

    return chars


def _read_sheet(ws, doc: str):
    """Читает один лист Excel-книги. Возвращает (items, header_row) или None."""
    found = _find_header(ws, doc)
    if not found:
        return None
    header_row, cols = found
    items = []
    seen_nums = set()
    current_section = ""

    for row_idx, row in enumerate(
            ws.iter_rows(min_row=header_row + 1, values_only=True),
            header_row + 1):
        row = list(row)

        def cell(col):
            return row[col] if col is not None and col < len(row) else None

        # Проверяем, не является ли строка заголовком раздела / объекта / помещения
        row_cells = [_s(c) for c in row if c is not None and _s(c)]
        row_text = " ".join(row_cells)
        row_key = _key(row_text)
        if any(pfx in row_key for pfx in ("раздел", "подраздел", "помещение", "этаж", "участок")):
            for c_text in row_cells:
                ck = _key(c_text)
                if any(pfx in ck for pfx in ("раздел", "подраздел", "помещение", "этаж", "участок")):
                    if len(c_text) > 3 and not re.fullmatch(r"\d+", c_text):
                        current_section = c_text[:120].strip()
                        break

        raw_num = cell(cols["num"])
        num = _clean_num(raw_num)
        raw_num_str = _s(raw_num).strip()
        # В ЛСР номер позиции — целое число. Строки ресурсов («Н», «П,Н», «1.1») — это не
        # самостоятельные позиции, их пропускаем. В ВОР допускаем номера вида «1.1».
        if not num or not re.fullmatch(r"\d+" if doc != "VOR" else r"\d+(?:\.\d+)*", num):
            if doc == "LSR" and items:
                name_check = _s(cell(cols["name"]) or "").lower()
                if "всего по позиции" in name_check:
                    raw_tp = cell(cols.get("total_price"))
                    tp = _f(raw_tp)
                    if tp is not None and abs(tp) > 0:
                        last_item = items[-1]
                        if last_item.total_price is None:
                            last_item.total_price = round(tp, 2)
                        if last_item.unit_price is None and last_item.qty and abs(last_item.qty) > 0:
                            last_item.unit_price = round(abs(tp / last_item.qty), 2)
            has_qty = (cols.get("qty") is not None and cell(cols["qty"]) is not None and str(cell(cols["qty"])).strip() != "")
            has_unit = (cols.get("unit") is not None and cell(cols["unit"]) is not None and str(cell(cols["unit"])).strip() != "")
            if raw_num_str and not _is_noise_row_number(raw_num_str, has_qty, has_unit):
                _PARSE_WARNINGS.append(dict(
                    doc=doc, sheet=ws.title, row=row_idx,
                    text=_s(cell(cols.get("name"))),
                    reason=f"Пропущена строка с нестандартным номером '{raw_num_str}'"
                ))
            continue

        raw_ref = cell(cols["ref"]) if cols["ref"] is not None else ""
        ref = _clean_num(raw_ref) if (doc == "VOR" and raw_ref is not None) else _s(raw_ref)

        name = _s(cell(cols["name"]))
        unit = _s(cell(cols["unit"]))
        raw_qty = cell(cols["qty"])
        warning_start = len(_PARSE_WARNINGS)
        qty = _f(raw_qty)
        for warning in _PARSE_WARNINGS[warning_start:]:
            warning.update(doc=doc, sheet=ws.title, row=row_idx, text=name)

        # Исключаем служебные строки и строки разделов
        if not name or not unit:
            continue
        if qty is None:
            _PARSE_WARNINGS.append(dict(doc=doc, sheet=ws.title, row=row_idx, text=name,
                                        reason=f"Не удалось прочитать объём: {raw_qty!r}"))
            continue

        # Строка с номерами колонок ("1", "2", "3", ...)
        if re.fullmatch(r"\d+(?:[.,]\d+)?", name) or re.fullmatch(r"\d+(?:[.,]\d+)?", unit):
            continue

        name_lower = _key(name)
        if name_lower.startswith(("раздел", "итого", "всего", "накладные расходы",
                                  "сметная прибыль", "непредвиденные затраты", "сметная стоимость")):
            continue

        if unit == "%" or name_lower in {"наименование работ и затрат", "наименование", "наименование работ"}:
            continue

        if num in seen_nums:
            _PARSE_WARNINGS.append(dict(
                doc=doc, sheet=ws.title, row=row_idx, text=name,
                reason=f"Повторный номер позиции: '{num}'"
            ))
        seen_nums.add(num)

        unit_price = None
        total_price = None
        base_price = None

        if doc != "VOR":
            raw_up = cell(cols.get("unit_price"))
            raw_tp = cell(cols.get("total_price"))
            raw_bp = cell(cols.get("base_price"))

            up = _f(raw_up)
            tp = _f(raw_tp)
            bp = _f(raw_bp)

            if up is not None and abs(up) > 0:
                unit_price = round(abs(up), 2)
            elif tp is not None and abs(tp) > 0 and qty is not None and abs(qty) > 0:
                unit_price = round(abs(tp / qty), 2)

            if tp is not None:
                total_price = round(tp, 2)
            if bp is not None:
                base_price = round(bp, 2)

        item = Item(
            doc=doc,
            row=row_idx,
            num=num,
            ref=ref,
            name=name,
            unit=unit,
            qty=qty,
            sheet=ws.title,
            section=current_section or ws.title,
            code=ref if doc != "VOR" else "",
            characteristics=extract_technical_characteristics(name),
            unit_price=unit_price,
            total_price=total_price,
            base_price=base_price
        )
        items.append(item)

    return items, header_row


def _read(path: str, doc: str) -> List[Item]:
    wb = openpyxl.load_workbook(path, data_only=True)
    try:
        best = None
        with_header = []
        for ws in wb.worksheets:
            res = _read_sheet(ws, doc)
            if res is None:
                continue
            with_header.append(ws.title)
            items, header_row = res
            if items and (best is None or len(items) > len(best[0])):
                best = (items, header_row)
        if not with_header:
            sheet_names = ", ".join(wb.sheetnames[:8])
            raise ValueError(
                f"Не удалось определить заголовки {doc} ни на одном листе. "
                f"Листы книги: {sheet_names}. Проверьте названия колонок."
            )
        if best is None:
            raise ValueError(
                f"Заголовки {doc} найдены (листы: {', '.join(with_header)}), "
                "но позиции не распознаны. Возможно, формат таблицы отличается "
                "или ячейки с количеством пусты."
            )
        return best[0]
    finally:
        wb.close()


def _dispatch_read(path: str, doc: str) -> List[Item]:
    """Выбирает парсер по расширению файла (.xlsx, .docx, .pdf, изображения)."""
    ext = os.path.splitext(str(path))[1].lower()
    if ext in (".xlsx", ".xlsm", ""):
        return _read(path, doc)
    if ext in (".docx", ".pdf"):
        from parsers_docs import parse_doc
        return parse_doc(path, doc)
    if ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff"):
        from ocr_input import parse_image_ocr
        return parse_image_ocr(path, doc)
    raise ValueError(
        f"Неподдерживаемый формат файла: {ext}. Поддерживаются .xlsx, .docx, .pdf, .png, .jpg, .jpeg, .tif."
    )


def parse_vor(path: str) -> List[Item]:
    """Читает позиции ВОР из Excel, Word (.docx) или PDF с автоматическим определением структуры."""
    _PARSE_WARNINGS.clear()
    return _dispatch_read(path, "VOR")


def parse_lsr(path: str) -> List[Item]:
    """Читает позиции ЛСР из Excel, Word (.docx) или PDF с автоматическим определением структуры."""
    _PARSE_WARNINGS.clear()
    items = _dispatch_read(path, "LSR")
    for item in items:
        if item.unit_price is None:
            _PARSE_WARNINGS.append(dict(
                doc="LSR",
                sheet=item.sheet,
                row=item.row,
                text=item.name,
                reason="цена не найдена"
            ))
    return items
