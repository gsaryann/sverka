"""Резюме сверки и паспорт пары документов («Provenance Before Prose»).

Архитектура:
1. Детерминированный реестр фактов (`build_claims_registry`): все числа, статусы,
   суммы рисков, предупреждения парсера и состав групп считаются строго в коде.
2. Шаблонное резюме (`render_template_summary`): работает всегда и без ИИ
   (в режиме `algo` языковая модель никогда не вызывается).
3. Опциональный слой ИИ-формулировок (`generate_summary`): в режимах `hybrid`
   и `hybrid_local` отправляет модели ТОЛЬКО компактный реестр фактов (не таблицу
   целиком) и строго проверяет ответ (`verify_ai_summary`): каждое число и номер
   строки в тексте модели обязаны присутствовать в реестре. При нарушении — один
   повтор и тихий откат к шаблонному резюме.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from parsers import Item

LSR_RATES_SUM_LABEL = "Сумма по расценкам ЛСР без накладных расходов, прибыли и НДС"
MULTISHEET_LSR_WARNING = "Выбран автоматически по наибольшему числу позиций, проверьте"

FORBIDDEN_AI_WORDS: Tuple[str, ...] = (
    "гарантируем",
    "гарантировано",
    "гарантия",
    "точно верно",
    "100%",
    "стопроцент",
    "безусловно",
    "очевидно",
    "рекомендую подать в суд",
    "нарушение закона",
    "мошенничеств",
)

# Приоритет групп проблем (от самых критичных для сметчика к информационным)
GROUP_SPECS: List[Tuple[str, str, str]] = [
    (
        "unit_mismatch",
        "Расхождение единиц измерения",
        "Проверьте коэффициент пересчёта и совместимость единиц ВОР и ЛСР.",
    ),
    (
        "qty_mismatch",
        "Расхождение объёмов",
        "Сверьте объёмы по чертежам и ведомости объёмов работ.",
    ),
    (
        "char_mismatch",
        "Расхождение характеристик",
        "Уточните марку, сечение, диаметр или материал в проекте и смете.",
    ),
    (
        "missing_in_lsr",
        "Отсутствует в ЛСР",
        "Проверьте, учтена ли позиция в другой расценке или другом разделе сметы.",
    ),
    (
        "needs_review",
        "Требует проверки сметчика",
        "Проверьте соответствие формулировки и выбранной расценки вручную.",
    ),
    (
        "ocr_low_conf",
        "Низкая уверенность OCR",
        "Сверьте распознанные цифры (количество и единицы) с исходным сканом.",
    ),
]

AI_MODES = frozenset({"hybrid", "hybrid_local", "arbitration", "hybrid_weak", "model_only"})

_CACHED_APP_VERSION: Optional[str] = None


def get_app_version() -> str:
    """Возвращает короткий хэш текущего коммита git (кэшируется в процессе)."""
    global _CACHED_APP_VERSION
    if _CACHED_APP_VERSION is not None:
        return _CACHED_APP_VERSION
    try:
        repo_root = Path(__file__).resolve().parent.parent
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        _CACHED_APP_VERSION = out.decode("utf-8", errors="ignore").strip() or "unknown"
    except Exception:
        _CACHED_APP_VERSION = "unknown"
    return _CACHED_APP_VERSION


def count_excel_sheets(path: Any) -> int:
    """Возвращает число листов в Excel-книге (или 1 для не-Excel / при ошибке)."""
    if not path:
        return 1
    p = Path(str(path))
    ext = p.suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        try:
            import openpyxl

            wb = openpyxl.load_workbook(str(p), read_only=True, data_only=True)
            try:
                return max(1, len(wb.sheetnames))
            finally:
                wb.close()
        except Exception:
            return 1
    if ext == ".xls":
        try:
            import xlrd

            wb = xlrd.open_workbook(str(p), on_demand=True)
            try:
                return max(1, wb.nsheets)
            finally:
                wb.release_resources()
        except Exception:
            return 1
    return 1


def _detect_source_kind(filename: str, items: Sequence[Item]) -> str:
    """Определяет способ чтения документа (Excel / Word / PDF / OCR)."""
    if any(getattr(it, "source", "") == "ocr" for it in items):
        ext = Path(filename).suffix.lower() if filename else ""
        if ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"):
            return "Изображение (OCR)"
        return "PDF / скан (OCR)"
    ext = Path(filename).suffix.lower() if filename else ""
    if ext in (".xlsx", ".xls", ".xlsm"):
        return "Excel"
    if ext in (".docx", ".doc"):
        return "Word (.docx)"
    if ext == ".pdf":
        return "PDF (текстовый слой)"
    if ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"):
        return "Изображение (OCR)"
    return "Документ"


def _row_risk(row: Dict[str, Any]) -> float:
    val = row.get("financial_risk")
    if val is None or val == "":
        val = row.get("Финансовый риск (руб.)")
    if val is None or val == "":
        return 0.0
    try:
        f = float(val)
        return f if f == f else 0.0  # NaN guard
    except (TypeError, ValueError):
        return 0.0


def _row_num(row: Dict[str, Any], fallback_idx: int) -> int:
    raw = row.get("ВОР строка")
    try:
        n = int(raw)
        if n > 0:
            return n
    except (TypeError, ValueError):
        pass
    return fallback_idx


def _format_rub(amount: float) -> str:
    """Форматирует сумму в рублях: '6 200,50 ₽' или '5 000 ₽'."""
    val = round(float(amount), 2)
    if abs(val - round(val)) < 1e-6:
        s = f"{int(round(val)):,}".replace(",", " ")
    else:
        s = f"{val:,.2f}".replace(",", " ").replace(".", ",")
    return f"{s} ₽"


_NUM_TOKEN_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё\d])"
    r"(\d{1,3}(?:[\s\u00a0]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"(?![A-Za-zА-Яа-яЁё\d])"
)
# Для извлечения чисел из наименований/шифров (включая «3х2.5», «ЩРН-12», «02-21-21»)
_EMBEDDED_NUM_RE = re.compile(r"\d+(?:[.,]\d+)?")


def _parse_num_token(tok: str) -> Optional[float]:
    cleaned = tok.replace("\u00a0", "").replace(" ", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def _extract_numbers(text: str) -> List[Tuple[str, float]]:
    out: List[Tuple[str, float]] = []
    for m in _NUM_TOKEN_RE.finditer(text or ""):
        raw = m.group(1)
        val = _parse_num_token(raw)
        if val is not None:
            out.append((raw, val))
    return out


def _add_allowed_number(bucket: Set[float], val: Optional[float], include_rounded: bool = False) -> None:
    if val is None:
        return
    try:
        f = float(val)
    except (TypeError, ValueError):
        return
    if f != f:  # NaN
        return
    bucket.add(round(f, 4))
    bucket.add(round(f, 2))
    if include_rounded:
        bucket.add(float(round(f)))


def build_claims_registry(
    rows: Sequence[Dict[str, Any]],
    vor: Sequence[Item],
    lsr: Sequence[Item],
    *,
    vor_filename: str = "",
    lsr_filename: str = "",
    mode: str = "algo",
    parse_warnings: Optional[Sequence[Any]] = None,
    llm_stats: Optional[Dict[str, Any]] = None,
    lsr_sheet_count: int = 1,
    app_version: Optional[str] = None,
    threshold: float = 0.50,
) -> Dict[str, Any]:
    """Строит детерминированный реестр фактов сверки (паспорт, группы, разрешённые числа)."""
    parse_warnings_list = list(parse_warnings or [])
    llm_stats_dict = dict(llm_stats or {})

    # Индекс OCR-пометок по номеру строки / позиции ВОР
    ocr_low_rows: Set[int] = set()
    ocr_low_vor_nums: Set[str] = set()
    for it in vor:
        if getattr(it, "ocr_low_conf", False):
            if getattr(it, "row", None):
                try:
                    ocr_low_rows.add(int(it.row))
                except (TypeError, ValueError):
                    pass
            if getattr(it, "num", None) is not None:
                ocr_low_vor_nums.add(str(it.num))

    ocr_used = any(getattr(it, "source", "") == "ocr" for it in vor) or any(
        getattr(it, "source", "") == "ocr" for it in lsr
    )
    ocr_low_conf_count = sum(1 for it in vor if getattr(it, "ocr_low_conf", False)) + sum(
        1 for it in lsr if getattr(it, "ocr_low_conf", False)
    )

    # Лист ЛСР
    lsr_sheet = ""
    for it in lsr:
        sh = (getattr(it, "sheet", "") or "").strip()
        if sh:
            lsr_sheet = sh
            break
    sheet_count = max(1, int(lsr_sheet_count or 1))
    lsr_sheet_warning = MULTISHEET_LSR_WARNING if sheet_count > 1 else ""

    # Сумма по расценкам ЛСР (без НР, СП и НДС)
    lsr_priced_count = 0
    lsr_rates_sum = 0.0
    for it in lsr:
        tp = getattr(it, "total_price", None)
        up = getattr(it, "unit_price", None)
        qty = getattr(it, "qty", None)
        if tp is not None:
            lsr_rates_sum += float(tp)
            lsr_priced_count += 1
        elif up is not None and qty is not None:
            lsr_rates_sum += float(up) * float(qty)
            lsr_priced_count += 1
    lsr_rates_sum_rub: Optional[float] = round(lsr_rates_sum, 2) if lsr_priced_count > 0 else None

    # Обход строк таблицы результатов
    status_counts: Dict[str, int] = {
        "Совпало": 0,
        "Расхождение": 0,
        "Отсутствует в документе": 0,
        "Требует проверки": 0,
    }
    matched_by_algo = 0
    matched_by_ai = 0
    total_risk = 0.0
    valid_row_nums: List[int] = []
    valid_vor_nums: List[str] = []
    risk_candidates: List[Dict[str, Any]] = []

    group_rows: Dict[str, List[Tuple[int, str, float]]] = {spec[0]: [] for spec in GROUP_SPECS}

    for idx, row in enumerate(rows, start=1):
        rnum = _row_num(row, idx)
        vnum = str(row.get("ВОР №") or "").strip()
        valid_row_nums.append(rnum)
        if vnum:
            valid_vor_nums.append(vnum)

        upper = str(row.get("Верхний статус") or "").strip()
        if upper:
            status_counts[upper] = status_counts.get(upper, 0) + 1

        cls_raw = str(row.get("Результат алгоритма") or "").strip()
        cls_low = cls_raw.lower()
        ai_dec = str(row.get("Решение ИИ-арбитра") or "").strip()
        has_lsr_pair = bool(str(row.get("ЛСР №") or "").strip() or str(row.get("ЛСР: наименование") or "").strip())

        if has_lsr_pair:
            if ai_dec in ("Подобрано ИИ", "Переназначено ИИ"):
                matched_by_ai += 1
            else:
                matched_by_algo += 1

        risk = _row_risk(row)
        total_risk += risk
        if risk > 0:
            risk_candidates.append(
                {
                    "row_num": rnum,
                    "vor_num": vnum or str(rnum),
                    "vor_name": str(row.get("ВОР: наименование") or "").strip()[:120],
                    "status": cls_raw or upper,
                    "risk_rub": round(risk, 2),
                }
            )

        # Классификация в группы проблем
        if "единиц" in cls_low:
            group_rows["unit_mismatch"].append((rnum, vnum, risk))
        elif "объём" in cls_low or "объем" in cls_low:
            group_rows["qty_mismatch"].append((rnum, vnum, risk))
        elif "характеристик" in cls_low:
            group_rows["char_mismatch"].append((rnum, vnum, risk))
        elif cls_raw in ("Нет в рассматриваемой смете", "Нет в ВОР") or upper == "Отсутствует в документе":
            group_rows["missing_in_lsr"].append((rnum, vnum, risk))
        elif upper == "Требует проверки" or "требуется проверка" in cls_low or cls_raw == "Дубль":
            group_rows["needs_review"].append((rnum, vnum, risk))

        if rnum in ocr_low_rows or (vnum and vnum in ocr_low_vor_nums):
            group_rows["ocr_low_conf"].append((rnum, vnum, risk))

    total_risk_rub = round(total_risk, 2)
    risk_candidates.sort(key=lambda x: (-x["risk_rub"], x["row_num"]))
    top_risk_items = risk_candidates[:3]

    groups: List[Dict[str, Any]] = []
    for gid, title, hint in GROUP_SPECS:
        entries = group_rows[gid]
        if not entries:
            continue
        groups.append(
            {
                "id": gid,
                "title": title,
                "count": len(entries),
                "risk_rub": round(sum(e[2] for e in entries), 2),
                "row_nums": [e[0] for e in entries],
                "vor_nums": [e[1] for e in entries if e[1]],
                "hint": hint,
            }
        )

    blocked_by_guard = int(llm_stats_dict.get("blocked_by_guard", 0) or 0)
    resolved_app_version = app_version or get_app_version()

    passport: Dict[str, Any] = {
        "vor_filename": vor_filename,
        "lsr_filename": lsr_filename,
        "vor_count": len(vor),
        "lsr_count": len(lsr),
        "rows_count": len(rows),
        "date": _dt.date.today().isoformat(),
        "mode": mode,
        "vor_source_kind": _detect_source_kind(vor_filename, vor),
        "lsr_source_kind": _detect_source_kind(lsr_filename, lsr),
        "lsr_sheet": lsr_sheet,
        "lsr_sheet_count": sheet_count,
        "lsr_sheet_warning": lsr_sheet_warning,
        "ocr_used": ocr_used,
        "ocr_low_conf_count": ocr_low_conf_count,
        "parse_warnings_count": len(parse_warnings_list),
        "matched_by_algo": matched_by_algo,
        "matched_by_ai": matched_by_ai,
        "blocked_by_guard": blocked_by_guard,
        "status_counts": status_counts,
        "total_risk_rub": total_risk_rub,
        "lsr_rates_sum_rub": lsr_rates_sum_rub,
        "lsr_rates_sum_label": LSR_RATES_SUM_LABEL,
        "top_risk_items": top_risk_items,
        "app_version": resolved_app_version,
        "threshold": float(threshold),
    }

    # Собираем множество всех допустимых чисел строго из реестра
    allowed: Set[float] = set()
    for int_val in (
        len(vor),
        len(lsr),
        len(rows),
        sheet_count,
        ocr_low_conf_count,
        len(parse_warnings_list),
        matched_by_algo,
        matched_by_ai,
        matched_by_algo + matched_by_ai,
        blocked_by_guard,
        len(groups),
        len(top_risk_items),
    ):
        _add_allowed_number(allowed, float(int_val))

    for cnt in status_counts.values():
        _add_allowed_number(allowed, float(cnt))

    # Допускаем 0 как базовый факт при отсутствии рисков/расхождений
    _add_allowed_number(allowed, 0.0)
    _add_allowed_number(allowed, total_risk_rub, include_rounded=True)
    if lsr_rates_sum_rub is not None:
        _add_allowed_number(allowed, lsr_rates_sum_rub, include_rounded=True)
    _add_allowed_number(allowed, float(threshold))

    for rn in valid_row_nums:
        _add_allowed_number(allowed, float(rn))
    for vn in valid_vor_nums:
        for m in _EMBEDDED_NUM_RE.finditer(vn):
            val = _parse_num_token(m.group(0))
            _add_allowed_number(allowed, val)

    for g in groups:
        _add_allowed_number(allowed, float(g["count"]))
        _add_allowed_number(allowed, g["risk_rub"], include_rounded=True)

    for item in top_risk_items:
        _add_allowed_number(allowed, float(item["row_num"]))
        _add_allowed_number(allowed, item["risk_rub"], include_rounded=True)
        for m in _EMBEDDED_NUM_RE.finditer(item["vor_name"]):
            _add_allowed_number(allowed, _parse_num_token(m.group(0)))

    if lsr_sheet:
        for m in _EMBEDDED_NUM_RE.finditer(lsr_sheet):
            _add_allowed_number(allowed, _parse_num_token(m.group(0)))

    # Компактный пакет для LLM (никогда не включает полную таблицу)
    sample_names = [
        str(it.name).strip()[:80]
        for it in vor[:5]
        if getattr(it, "name", "")
    ]
    compact_for_llm = {
        "vor_count": len(vor),
        "lsr_count": len(lsr),
        "mode": mode,
        "matched_by_algo": matched_by_algo,
        "matched_by_ai": matched_by_ai,
        "blocked_by_guard": blocked_by_guard,
        "status_counts": status_counts,
        "total_risk_rub": total_risk_rub,
        "lsr_rates_sum_rub": lsr_rates_sum_rub,
        "lsr_sheet": lsr_sheet,
        "lsr_sheet_count": sheet_count,
        "lsr_sheet_warning": lsr_sheet_warning,
        "ocr_used": ocr_used,
        "ocr_low_conf_count": ocr_low_conf_count,
        "parse_warnings_count": len(parse_warnings_list),
        "groups": [
            {
                "id": g["id"],
                "title": g["title"],
                "count": g["count"],
                "risk_rub": g["risk_rub"],
                "sample_row_nums": g["row_nums"][:5],
            }
            for g in groups
        ],
        "top_risk_items": top_risk_items,
        "sample_work_names": sample_names,
    }

    return {
        "passport": passport,
        "groups": groups,
        "valid_row_nums": sorted(set(valid_row_nums)),
        "valid_vor_nums": valid_vor_nums,
        "allowed_numbers": sorted(allowed),
        "compact_for_llm": compact_for_llm,
    }


def render_template_summary(registry: Dict[str, Any]) -> Dict[str, Any]:
    """Детерминированное шаблонное резюме по реестру фактов (без обращения к ИИ)."""
    p = registry["passport"]
    groups = registry["groups"]

    parts: List[str] = []
    if not groups and p["total_risk_rub"] == 0.0:
        parts.append(
            f"Проверено {p['vor_count']} поз. ВОР против {p['lsr_count']} поз. ЛСР. "
            "Расхождений не обнаружено, суммарный финансовый риск 0 ₽."
        )
    else:
        group_bits = [f"{g['title'].lower()}: {g['count']}" for g in groups[:4]]
        summary_line = (
            f"Проверено {p['vor_count']} поз. ВОР против {p['lsr_count']} поз. ЛСР; "
            f"суммарный финансовый риск — {_format_rub(p['total_risk_rub'])}."
        )
        if group_bits:
            summary_line += " Основные группы: " + ", ".join(group_bits) + "."
        parts.append(summary_line)

    if p.get("lsr_sheet_warning"):
        parts.append(
            f"Внимание: в книге ЛСР {p['lsr_sheet_count']} листов, прочитан лист «{p['lsr_sheet']}» "
            f"({p['lsr_sheet_warning'].lower()})."
        )
    if p.get("ocr_used"):
        parts.append(
            f"Использовано автоматическое распознавание (OCR); строк с низкой уверенностью: {p['ocr_low_conf_count']}."
        )

    top_notes: List[Dict[str, Any]] = []
    for it in p.get("top_risk_items", []):
        top_notes.append(
            {
                "row_num": it["row_num"],
                "text": (
                    f"Строка №{it['row_num']} ({it['vor_name']}): "
                    f"{it['status'].lower()}, риск {_format_rub(it['risk_rub'])}."
                ),
            }
        )

    return {
        "overview": " ".join(parts),
        "top_notes": top_notes,
        "topic": "",
        "source": "template",
        "badge": "автоматический отчёт",
        "violations": 0,
        "violation_details": [],
    }


_ROW_REF_RE = re.compile(
    r"(?:строк[аеиу]?\s*№?\s*|поз(?:ици[яиейю]|[\.\s])\s*№?\s*|№\s*)(\d+)",
    re.IGNORECASE,
)


def verify_ai_summary(ai_payload: Any, registry: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Строгая программная проверка резюме от ИИ по реестру фактов."""
    errors: List[str] = []
    if not isinstance(ai_payload, dict):
        return False, ["Ответ модели не является JSON-объектом"]

    overview = ai_payload.get("overview")
    if not isinstance(overview, str) or not overview.strip():
        errors.append("Отсутствует или пусто поле overview")
        overview = ""
    elif len(overview) > 1200:
        errors.append(f"Поле overview слишком длинное ({len(overview)} > 1200)")

    topic = ai_payload.get("topic", "")
    if not isinstance(topic, str):
        errors.append("Поле topic должно быть строкой")
        topic = ""
    elif len(topic) > 200:
        errors.append("Поле topic слишком длинное")

    top_notes = ai_payload.get("top_notes", [])
    if not isinstance(top_notes, list):
        errors.append("Поле top_notes должно быть списком")
        top_notes = []
    elif len(top_notes) > 5:
        errors.append("Слишком много элементов в top_notes")

    valid_rows: Set[int] = set(int(x) for x in registry.get("valid_row_nums", []))
    valid_vor_ints: Set[int] = set()
    for vn in registry.get("valid_vor_nums", []):
        if str(vn).isdigit():
            valid_vor_ints.add(int(vn))
    valid_any_ref = valid_rows | valid_vor_ints

    allowed_nums: List[float] = list(registry.get("allowed_numbers", []))

    def _is_number_allowed(v: float) -> bool:
        for a in allowed_nums:
            if abs(v - a) <= 0.015:
                return True
        return False

    texts_to_check: List[Tuple[str, str]] = [("overview", overview)]
    if topic:
        texts_to_check.append(("topic", topic))

    for i, note in enumerate(top_notes):
        if not isinstance(note, dict):
            errors.append(f"top_notes[{i}] не является объектом")
            continue
        rnum = note.get("row_num")
        try:
            rnum_int = int(rnum)
            if rnum_int not in valid_any_ref:
                errors.append(f"Несуществующий номер строки в top_notes[{i}]: {rnum_int}")
        except (TypeError, ValueError):
            errors.append(f"Некорректный row_num в top_notes[{i}]: {rnum!r}")
        ntext = note.get("text", "")
        if not isinstance(ntext, str) or not ntext.strip():
            errors.append(f"Пустой текст в top_notes[{i}]")
        else:
            texts_to_check.append((f"top_notes[{i}]", ntext))

    # Проверка запрещённых слов, ссылок на строки и всех чисел
    for field_name, txt in texts_to_check:
        low = txt.lower()
        for bad in FORBIDDEN_AI_WORDS:
            if bad in low:
                errors.append(f"Запрещённая формулировка «{bad}» в {field_name}")

        if field_name != "topic":
            for m in _ROW_REF_RE.finditer(txt):
                ref_num = int(m.group(1))
                if ref_num not in valid_any_ref:
                    errors.append(f"Несуществующая строка №{ref_num} в {field_name}")

            for raw_tok, val in _extract_numbers(txt):
                if not _is_number_allowed(val):
                    errors.append(f"Число «{raw_tok}» ({val}) из {field_name} отсутствует в реестре фактов")

    return (len(errors) == 0), errors


SUMMARY_SYSTEM_PROMPT = (
    "Ты помощник инженера-сметчика. Тебе передан компактный JSON-реестр уже посчитанных "
    "фактов сверки ВОР и ЛСР. Сформулируй краткое деловое резюме на русском языке.\n"
    "СТРОГИЕ ПРАВИЛА:\n"
    "1. Используй ТОЛЬКО числа и номера строк, которые есть в переданном JSON. "
    "НЕ округляй с выдумыванием новых чисел, НЕ складывай и НЕ вычисляй новые проценты или суммы.\n"
    "2. Запрещены слова: «гарантируем», «гарантировано», «точно верно», «100%», «очевидно», «безусловно».\n"
    "3. Верни СТРОГО JSON без markdown-обёрток вида:\n"
    '{"overview": "2–3 предложения резюме", '
    '"top_notes": [{"row_num": 1, "text": "краткий комментарий"}], '
    '"topic": "короткая тема работ (3–6 слов без чисел)"}'
)


def _extract_json_obj(raw: str) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{.*\}", s, re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def _load_cache(cache_path: str) -> Dict[str, Any]:
    p = Path(cache_path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache(cache_path: str, data: Dict[str, Any]) -> None:
    p = Path(cache_path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def generate_summary(
    registry: Dict[str, Any],
    *,
    mode: str = "algo",
    client: Any = None,
    cache_path: Optional[str] = "results/summary_cache.json",
    use_cache: bool = True,
) -> Dict[str, Any]:
    """Возвращает резюме: в режиме `algo` всегда шаблон; в ИИ-режимах — проверенный текст ИИ с откатом к шаблону."""
    tpl = render_template_summary(registry)

    if mode not in AI_MODES or client is None:
        return tpl

    compact = registry["compact_for_llm"]
    provider = str(getattr(client, "provider", "unknown"))
    model_name = str(getattr(client, "model", "unknown"))
    cache_key = hashlib.sha1(
        json.dumps({"p": provider, "m": model_name, "c": compact}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

    if use_cache and cache_path:
        cache_data = _load_cache(cache_path)
        cached_item = cache_data.get(cache_key)
        if isinstance(cached_item, dict):
            ok_c, _ = verify_ai_summary(cached_item, registry)
            if ok_c:
                return {
                    "overview": cached_item["overview"].strip(),
                    "top_notes": cached_item.get("top_notes", []),
                    "topic": cached_item.get("topic", "").strip(),
                    "source": "ai",
                    "badge": "составлено ИИ",
                    "cached": True,
                    "attempts": 0,
                    "violations": 0,
                    "violation_details": [],
                    "elapsed_s": 0.0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                }

    base_user_prompt = (
        "Реестр фактов сверки (JSON):\n"
        + json.dumps(compact, ensure_ascii=False)
    )

    in_before = int(getattr(client, "total_input_tokens", 0) or 0)
    out_before = int(getattr(client, "total_output_tokens", 0) or 0)
    t0 = time.perf_counter()

    violations = 0
    all_errors: List[str] = []
    attempts = 0
    user_prompt = base_user_prompt

    for attempt in range(2):
        attempts += 1
        try:
            raw = client.ask(SUMMARY_SYSTEM_PROMPT, user_prompt)
        except Exception as exc:
            violations += 1
            all_errors.append(f"Ошибка вызова модели: {exc}")
            break

        parsed = _extract_json_obj(raw)
        ok, errs = verify_ai_summary(parsed, registry)
        if ok and parsed is not None:
            elapsed_s = round(time.perf_counter() - t0, 3)
            in_tok = max(0, int(getattr(client, "total_input_tokens", 0) or 0) - in_before)
            out_tok = max(0, int(getattr(client, "total_output_tokens", 0) or 0) - out_before)

            clean_payload = {
                "overview": parsed["overview"].strip(),
                "top_notes": parsed.get("top_notes", []),
                "topic": str(parsed.get("topic", "")).strip(),
            }
            if use_cache and cache_path:
                cache_data = _load_cache(cache_path)
                cache_data[cache_key] = clean_payload
                _save_cache(cache_path, cache_data)

            return {
                **clean_payload,
                "source": "ai",
                "badge": "составлено ИИ",
                "cached": False,
                "attempts": attempts,
                "violations": violations,
                "violation_details": all_errors,
                "elapsed_s": elapsed_s,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
            }

        violations += 1
        all_errors.extend(errs)
        # Один повтор с указанием конкретных нарушений
        user_prompt = (
            base_user_prompt
            + "\n\nПредыдущий ответ отклонён проверкой из-за нарушений:\n- "
            + "\n- ".join(errs[:5])
            + "\nИсправь ответ, используя ТОЛЬКО числа и номера строк из JSON выше."
        )

    elapsed_s = round(time.perf_counter() - t0, 3)
    in_tok = max(0, int(getattr(client, "total_input_tokens", 0) or 0) - in_before)
    out_tok = max(0, int(getattr(client, "total_output_tokens", 0) or 0) - out_before)

    fallback = dict(tpl)
    fallback.update(
        {
            "cached": False,
            "attempts": attempts,
            "violations": violations,
            "violation_details": all_errors,
            "elapsed_s": elapsed_s,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
        }
    )
    return fallback
