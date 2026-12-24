"""Резюме сверки и паспорт пары документов («Provenance Before Prose»).

Архитектура:
1. Детерминированный реестр фактов (`build_claims_registry`): точная классификация
   строк по реальным константам статусов из `match.py` / `format_rows` (без поиска
   подстрок), подсчёт сумм и построение словаря меток `placeholder_map`.
2. Шаблонное резюме (`render_template_summary`): работает всегда и без ИИ
   (в режиме `algo` языковая модель никогда не вызывается).
3. Опциональный слой ИИ-формулировок (`generate_summary`): модель НЕ пишет числа
   вручную, а вставляет метки из реестра (`{passport.vor_count}`,
   `{group.unit_mismatch.count}`, `{row.34.risk}` и т.д.). Код проверяет каждую
   метку, отсутствие сырых цифр, запрещённые слова и утверждения об отсутствии
   («нет», «отсутствуют», «не обнаружено» допустимы только при нулевом значении
   в реестре), после чего сам подставляет числа (`render_ai_placeholders`).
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

# Точные константы статусов из src/match.py и web/web_app.py (format_rows)
EXACT_MATCHED_STATUSES = frozenset({
    "Совпало",
    "Совпало (с пересчетом единиц)",
    "Совпало (с пересчётом единиц)",
})
EXACT_UNIT_MISMATCH_STATUSES = frozenset({"Расхождение единиц"})
EXACT_QTY_MISMATCH_STATUSES = frozenset({"Расхождение объёма", "Расхождение объема"})
EXACT_CHAR_MISMATCH_STATUSES = frozenset({"Расхождение характеристик"})
EXACT_MISSING_LSR_STATUSES = frozenset({"Нет в рассматриваемой смете"})
EXACT_MISSING_VOR_STATUSES = frozenset({"Нет в ВОР"})
EXACT_REVIEW_STATUSES = frozenset({"Кандидат — требуется проверка", "Дубль"})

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

# Взаимоисключающие группы проблем (в сумме с «Совпало» всегда равны len(rows))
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
        "missing_in_vor",
        "Отсутствует в ВОР",
        "Проверьте, является ли позиция ЛСР материалом/ресурсом к работе или лишней строкой сметы.",
    ),
    (
        "needs_review",
        "Требует проверки сметчика",
        "Проверьте соответствие формулировки, распознанных цифр (OCR) и выбранной расценки вручную.",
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
        return f if f == f else 0.0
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


def classify_row_group(cls_raw: str, upper: str) -> Optional[str]:
    """Точная классификация строки по реальным константам статусов (без поиска подстрок).

    Возвращает ID проблемной группы или None, если строка относится к «Совпало».
    Гарантирует взаимоисключаемость и полное соответствие `stats` из `format_rows`.
    """
    c = (cls_raw or "").strip()
    u = (upper or "").strip()

    if u == "Отсутствует в документе" or c in EXACT_MISSING_LSR_STATUSES or c in EXACT_MISSING_VOR_STATUSES:
        if c in EXACT_MISSING_VOR_STATUSES:
            return "missing_in_vor"
        return "missing_in_lsr"

    if u == "Требует проверки" or c in EXACT_REVIEW_STATUSES:
        return "needs_review"

    if c in EXACT_UNIT_MISMATCH_STATUSES:
        return "unit_mismatch"
    if c in EXACT_QTY_MISMATCH_STATUSES:
        return "qty_mismatch"
    if c in EXACT_CHAR_MISMATCH_STATUSES:
        return "char_mismatch"

    if c in EXACT_MATCHED_STATUSES or u == "Совпало":
        return None

    return "needs_review"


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
    """Строит детерминированный реестр фактов сверки (паспорт, группы, метки)."""
    parse_warnings_list = list(parse_warnings or [])
    llm_stats_dict = dict(llm_stats or {})

    ocr_used = any(getattr(it, "source", "") == "ocr" for it in vor) or any(
        getattr(it, "source", "") == "ocr" for it in lsr
    )
    ocr_low_conf_count = sum(1 for it in vor if getattr(it, "ocr_low_conf", False)) + sum(
        1 for it in lsr if getattr(it, "ocr_low_conf", False)
    )

    lsr_sheet = ""
    for it in lsr:
        sh = (getattr(it, "sheet", "") or "").strip()
        if sh:
            lsr_sheet = sh
            break
    sheet_count = max(1, int(lsr_sheet_count or 1))
    lsr_sheet_warning = MULTISHEET_LSR_WARNING if sheet_count > 1 else ""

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
    row_risk_map: Dict[int, float] = {}

    group_rows: Dict[str, List[Tuple[int, str, float]]] = {spec[0]: [] for spec in GROUP_SPECS}

    for idx, row in enumerate(rows, start=1):
        rnum = _row_num(row, idx)
        vnum = str(row.get("ВОР №") or "").strip()
        valid_row_nums.append(rnum)
        if vnum:
            valid_vor_nums.append(vnum)

        upper = str(row.get("Верхний статус") or "").strip()
        cls_raw = str(row.get("Результат алгоритма") or "").strip()
        gid = classify_row_group(cls_raw, upper)

        # Если верхний статус не передан, выводим его согласованно с группой
        if not upper:
            if gid is None:
                upper = "Совпало"
            elif gid in ("unit_mismatch", "qty_mismatch", "char_mismatch"):
                upper = "Расхождение"
            elif gid in ("missing_in_lsr", "missing_in_vor"):
                upper = "Отсутствует в документе"
            else:
                upper = "Требует проверки"
        status_counts[upper] = status_counts.get(upper, 0) + 1

        ai_dec = str(row.get("Решение ИИ-арбитра") or "").strip()
        has_lsr_pair = bool(str(row.get("ЛСР №") or "").strip() or str(row.get("ЛСР: наименование") or "").strip())

        if has_lsr_pair:
            if ai_dec in ("Подобрано ИИ", "Переназначено ИИ"):
                matched_by_ai += 1
            else:
                matched_by_algo += 1

        risk = _row_risk(row)
        total_risk += risk
        row_risk_map[rnum] = round(risk, 2)
        if risk > 0:
            risk_candidates.append(
                {
                    "row_num": rnum,
                    "vor_num": vnum or str(rnum),
                    "vor_name": str(row.get("ВОР: наименование") or row.get("ЛСР: наименование") or "").strip()[:120],
                    "status": cls_raw or upper,
                    "risk_rub": round(risk, 2),
                }
            )

        if gid is not None:
            group_rows[gid].append((rnum, vnum, risk))

    total_risk_rub = round(total_risk, 2)
    risk_candidates.sort(key=lambda x: (-x["risk_rub"], x["row_num"]))
    top_risk_items = risk_candidates[:3]

    groups: List[Dict[str, Any]] = []
    group_counts: Dict[str, int] = {}
    group_risks: Dict[str, float] = {}
    for gid, title, hint in GROUP_SPECS:
        entries = group_rows[gid]
        cnt = len(entries)
        r_sum = round(sum(e[2] for e in entries), 2)
        group_counts[gid] = cnt
        group_risks[gid] = r_sum
        if cnt > 0:
            groups.append(
                {
                    "id": gid,
                    "title": title,
                    "count": cnt,
                    "risk_rub": r_sum,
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

    # Словарь меток-плейсхолдеров (только из них код подставляет числа в текст ИИ)
    placeholder_map: Dict[str, str] = {
        "passport.vor_count": str(len(vor)),
        "passport.lsr_count": str(len(lsr)),
        "passport.rows_count": str(len(rows)),
        "passport.total_risk_rub": _format_rub(total_risk_rub),
        "passport.lsr_sheet_count": str(sheet_count),
        "passport.parse_warnings_count": str(len(parse_warnings_list)),
        "passport.ocr_low_conf_count": str(ocr_low_conf_count),
        "passport.matched_by_algo": str(matched_by_algo),
        "passport.matched_by_ai": str(matched_by_ai),
        "passport.blocked_by_guard": str(blocked_by_guard),
        "status.matched": str(status_counts.get("Совпало", 0)),
        "status.discrepancy": str(status_counts.get("Расхождение", 0)),
        "status.missing": str(status_counts.get("Отсутствует в документе", 0)),
        "status.needs_review": str(status_counts.get("Требует проверки", 0)),
    }
    if lsr_rates_sum_rub is not None:
        placeholder_map["passport.lsr_rates_sum_rub"] = _format_rub(lsr_rates_sum_rub)
    if lsr_sheet:
        placeholder_map["passport.lsr_sheet"] = lsr_sheet

    for gid, _, _ in GROUP_SPECS:
        placeholder_map[f"group.{gid}.count"] = str(group_counts[gid])
        placeholder_map[f"group.{gid}.risk"] = _format_rub(group_risks[gid])

    for rnum, rval in row_risk_map.items():
        placeholder_map[f"row.{rnum}.num"] = str(rnum)
        placeholder_map[f"row.{rnum}.risk"] = _format_rub(rval)

    # Компактный список меток для промпта (не раздуваем 534 строками — даём только нужные!)
    prompt_placeholders: Dict[str, str] = {
        k: v for k, v in placeholder_map.items() if not k.startswith("row.")
    }
    featured_rows: List[int] = [it["row_num"] for it in top_risk_items]
    for g in groups:
        for rn in g["row_nums"][:3]:
            if rn not in featured_rows:
                featured_rows.append(rn)
    for rn in featured_rows[:12]:
        prompt_placeholders[f"row.{rn}.num"] = placeholder_map[f"row.{rn}.num"]
        prompt_placeholders[f"row.{rn}.risk"] = placeholder_map[f"row.{rn}.risk"]

    sample_names = [
        str(it.name).strip()[:80]
        for it in vor[:5]
        if getattr(it, "name", "")
    ]
    compact_for_llm = {
        "vor_count": len(vor),
        "lsr_count": len(lsr),
        "mode": mode,
        "status_counts": status_counts,
        "group_counts": group_counts,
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
                "sample_row_nums": g["row_nums"][:3],
            }
            for g in groups
        ],
        "top_risk_items": top_risk_items,
        "sample_work_names": sample_names,
        "placeholders": prompt_placeholders,
    }

    return {
        "passport": passport,
        "groups": groups,
        "group_counts": group_counts,
        "valid_row_nums": sorted(set(valid_row_nums)),
        "valid_vor_nums": valid_vor_nums,
        "placeholder_map": placeholder_map,
        "compact_for_llm": compact_for_llm,
    }


def render_template_summary(registry: Dict[str, Any]) -> Dict[str, Any]:
    """Детерминированное шаблонное резюме по реестру фактов (без обращения к ИИ)."""
    p = registry["passport"]
    groups = registry["groups"]
    sc = p.get("status_counts") or {}
    matched = int(sc.get("Совпало", 0))
    rates = p.get("lsr_rates_sum_rub")
    rates_bit = f" (сумма расценок — {_format_rub(rates)} без НР, СП и НДС)" if rates is not None else ""

    parts: List[str] = []
    if not groups and p["total_risk_rub"] == 0.0:
        parts.append(
            f"Сверили {p['vor_count']} поз. ВОР и {p['lsr_count']} поз. ЛСР{rates_bit}. "
            "Расхождений не обнаружено: объёмы и единицы сошлись, суммарный финансовый риск — 0 ₽."
        )
    else:
        parts.append(f"Сверили {p['vor_count']} поз. ВОР и {p['lsr_count']} поз. ЛСР{rates_bit}.")
        group_bits = [f"{g['title'].lower()} ({g['count']})" for g in groups[:4]]
        if matched > 0 and group_bits:
            parts.append(f"По {matched} позициям замечаний нет; среди остальных выделяются: " + ", ".join(group_bits) + ".")
        elif group_bits:
            parts.append("Основные проблемные группы: " + ", ".join(group_bits) + ".")

        top_items = p.get("top_risk_items") or []
        if p["total_risk_rub"] > 0.0 and top_items:
            t0 = top_items[0]
            short_name = str(t0.get("vor_name") or "").strip()[:70]
            parts.append(
                f"Суммарный финансовый риск — {_format_rub(p['total_risk_rub'])}; "
                f"наибольший по строке №{t0['row_num']} («{short_name}», {_format_rub(t0['risk_rub'])}). "
                "С неё стоит начать проверку перед согласованием сметы."
            )
        elif p["total_risk_rub"] > 0.0:
            parts.append(f"Суммарный финансовый риск составляет {_format_rub(p['total_risk_rub'])}.")
        else:
            parts.append("Финансовый риск по расценкам не зафиксирован (0 ₽), но отмеченные строки стоит просмотреть вручную.")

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


_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")
_CLAUSE_SPLIT_RE = re.compile(r"[.!?;]+|\s*,\s*(?:но|однако|при этом|а)\s+", re.IGNORECASE)
_ABSENCE_RE = re.compile(
    r"\b(?:нет|отсутствуют|отсутствует|не\s+обнаружен[оыа]?|не\s+выявлен[оыа]?|не\s+найден[оыа]?|не\s+зафиксирован[оыа]?|без\s+расхождени[йя]|полное\s+совпадение)\b",
    re.IGNORECASE,
)
# Исключения: констатация названия статуса («нет в вор», «нет в лср», «отсутствует в лср/вор»)
_STATUS_LABEL_ABSENCE_RE = re.compile(
    r"\b(?:нет|отсутству\w*)\s+в\s+(?:вор|лср|рассматриваемой\s+смете|смете|документе)\b",
    re.IGNORECASE,
)


def _substitute_placeholders(text: str, pmap: Dict[str, str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda m: pmap[m.group(1)], text or "")


def render_ai_placeholders(ai_payload: Dict[str, Any], registry: Dict[str, Any]) -> Dict[str, Any]:
    """Подставляет значения из реестра вместо всех меток `{...}` в проверенном ответе модели."""
    pmap = registry["placeholder_map"]
    out_notes = []
    for note in ai_payload.get("top_notes") or []:
        out_notes.append(
            {
                "row_num": int(note["row_num"]),
                "text": _substitute_placeholders(str(note.get("text") or ""), pmap).strip(),
            }
        )
    return {
        "overview": _substitute_placeholders(str(ai_payload.get("overview") or ""), pmap).strip(),
        "top_notes": out_notes,
        "topic": _substitute_placeholders(str(ai_payload.get("topic") or ""), pmap).strip(),
    }


def _check_absence_claims(rendered_text: str, field_name: str, registry: Dict[str, Any]) -> List[str]:
    """Проверяет утверждения об отсутствии («нет», «отсутствуют», «не обнаружено» и т.д.)."""
    errors: List[str] = []
    p = registry["passport"]
    sc = p["status_counts"]
    gc = registry.get("group_counts") or {}

    for clause in _CLAUSE_SPLIT_RE.split(rendered_text or ""):
        cl = clause.strip()
        if not cl:
            continue
        # Убираем упоминания названий статусов «нет в ВОР» / «отсутствует в ЛСР», чтобы не путать с отрицанием
        cl_for_neg = _STATUS_LABEL_ABSENCE_RE.sub("", cl)
        if not _ABSENCE_RE.search(cl_for_neg):
            continue

        low = cl_for_neg.lower()
        checked_discrepancy_subtype = False
        non_matched = (
            sc.get("Расхождение", 0)
            + sc.get("Отсутствует в документе", 0)
            + sc.get("Требует проверки", 0)
        )

        if "полное совпадение" in low:
            if non_matched != 0:
                errors.append(
                    f"Ложное утверждение о полном совпадении в {field_name} (несовпавших позиций: {non_matched})"
                )

        if "единиц" in low:
            checked_discrepancy_subtype = True
            if gc.get("unit_mismatch", 0) != 0:
                errors.append(
                    f"Ложное утверждение об отсутствии расхождений единиц в {field_name} (в реестре: {gc.get('unit_mismatch', 0)})"
                )
        if "объём" in low or "объем" in low:
            checked_discrepancy_subtype = True
            if gc.get("qty_mismatch", 0) != 0:
                errors.append(
                    f"Ложное утверждение об отсутствии расхождений объёма в {field_name} (в реестре: {gc.get('qty_mismatch', 0)})"
                )
        if "характеристик" in low:
            checked_discrepancy_subtype = True
            if gc.get("char_mismatch", 0) != 0:
                errors.append(
                    f"Ложное утверждение об отсутствии расхождений характеристик в {field_name} (в реестре: {gc.get('char_mismatch', 0)})"
                )
        if "проверк" in low:
            if gc.get("needs_review", 0) != 0:
                errors.append(
                    f"Ложное утверждение об отсутствии позиций на проверку в {field_name} (в реестре: {gc.get('needs_review', 0)})"
                )
        if "отсутствующ" in low or "пропущен" in low or "пропуск" in low:
            if sc.get("Отсутствует в документе", 0) != 0:
                errors.append(
                    f"Ложное утверждение об отсутствии пропущенных позиций в {field_name} (в реестре: {sc.get('Отсутствует в документе', 0)})"
                )
        if "предупреждени" in low:
            if p.get("parse_warnings_count", 0) != 0:
                errors.append(
                    f"Ложное утверждение об отсутствии предупреждений в {field_name} (в реестре: {p.get('parse_warnings_count', 0)})"
                )
        if "блокировк" in low:
            if p.get("blocked_by_guard", 0) != 0:
                errors.append(
                    f"Ложное утверждение об отсутствии блокировок в {field_name} (в реестре: {p.get('blocked_by_guard', 0)})"
                )
        if "риск" in low:
            if float(p.get("total_risk_rub", 0.0)) > 0.0:
                errors.append(
                    f"Ложное утверждение об отсутствии риска в {field_name} (в реестре: {p.get('total_risk_rub')})"
                )

        if not checked_discrepancy_subtype and "расхождени" in low:
            if sc.get("Расхождение", 0) != 0:
                errors.append(
                    f"Ложное утверждение об отсутствии расхождений в {field_name} (в реестре: {sc.get('Расхождение', 0)})"
                )
        if "проблем" in low or "ошибок" in low:
            if non_matched != 0:
                errors.append(
                    f"Ложное утверждение об отсутствии проблем в {field_name} (несовпавших позиций: {non_matched})"
                )

    return errors


def verify_ai_summary(ai_payload: Any, registry: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Строгая программная проверка резюме от ИИ:
    1) только метки `{key}` из `placeholder_map`, никаких сырых цифр;
    2) валидные `row_num` в `top_notes`;
    3) отсутствие запрещённых слов;
    4) проверка утверждений об отсутствии по реестру.
    """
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
    valid_vor_ints: Set[int] = {int(vn) for vn in registry.get("valid_vor_nums", []) if str(vn).isdigit()}
    valid_any_ref = valid_rows | valid_vor_ints
    pmap: Dict[str, str] = registry.get("placeholder_map") or {}

    fields_to_check: List[Tuple[str, str]] = [("overview", overview)]
    if topic:
        fields_to_check.append(("topic", topic))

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
            fields_to_check.append((f"top_notes[{i}]", ntext))

    for field_name, raw_txt in fields_to_check:
        # 1. Проверка незакрытых фигурных скобок
        if raw_txt.count("{") != raw_txt.count("}"):
            errors.append(f"Непарные фигурные скобки в {field_name}")

        # 2. Каждая метка {key} обязана присутствовать в реестре
        unknown_tags: List[str] = []
        for tag in _PLACEHOLDER_RE.findall(raw_txt):
            if tag not in pmap:
                unknown_tags.append(tag)
        if unknown_tags:
            errors.append(f"Неизвестные метки в {field_name}: {', '.join('{' + t + '}' for t in unknown_tags)}")

        # 3. В тексте вне меток запрещены любые цифры (числа модель писать не должна!)
        stripped = _PLACEHOLDER_RE.sub("", raw_txt)
        if re.search(r"\d", stripped):
            errors.append(
                f"В {field_name} указаны сырые цифры вне меток — используйте только метки {{...}} из placeholders"
            )

        # 4. Проверка запрещённых слов и утверждений об отсутствии (на подставленном тексте, если все метки валидны)
        check_txt = _substitute_placeholders(raw_txt, pmap) if not unknown_tags else stripped
        low = check_txt.lower()
        for bad in FORBIDDEN_AI_WORDS:
            if bad in low:
                errors.append(f"Запрещённая формулировка «{bad}» в {field_name}")

        if field_name != "topic":
            errors.extend(_check_absence_claims(check_txt, field_name, registry))

    return (len(errors) == 0), errors


SUMMARY_SYSTEM_PROMPT = (
    "Ты помощник инженера-сметчика. Тебе передан JSON-реестр фактов сверки ВОР и ЛСР "
    "и словарь меток `placeholders`.\n"
    "СТРОГИЕ ПРАВИЛА:\n"
    "1. ЗАПРЕЩЕНО писать любые цифры и числа вручную в полях `overview`, `top_notes[].text` и `topic`! "
    "Вместо каждого числа, суммы или номера строки вставляй ТОЛЬКО точную метку из `placeholders`, "
    "например: `{passport.vor_count}`, `{status.matched}`, `{group.unit_mismatch.count}`, "
    "`{passport.total_risk_rub}`, `{row.34.num}`, `{row.34.risk}`.\n"
    "2. Символ `₽` уже входит в метки риска и сумм — не дописывай «руб.» после метки риска.\n"
    "3. НЕ пиши слова «нет», «отсутствуют», «не обнаружено», «не выявлено», «не найдено», «полное совпадение» "
    "про категорию, у которой значение в реестре больше нуля.\n"
    "4. Запрещены слова: «гарантируем», «гарантировано», «точно верно», «100%», «очевидно», «безусловно».\n"
    "5. `top_notes` — не более 3 элементов (только если есть позиции с риском или проблемами; "
    "если проблем нет — пустой список `[]`). `row_num` в `top_notes` — целое число.\n"
    "6. Верни СТРОГО JSON без markdown-обёрток:\n"
    '{"overview": "2–3 предложения с метками {key}", '
    '"top_notes": [{"row_num": 1, "text": "Строка {row.1.num}: риск {row.1.risk}"}], '
    '"topic": "короткая тема работ без цифр"}'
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
    """Возвращает резюме: в режиме `algo` всегда шаблон; в ИИ-режимах — проверенный текст с подстановкой меток."""
    tpl = render_template_summary(registry)

    if mode not in AI_MODES or client is None:
        return tpl

    compact = registry["compact_for_llm"]
    provider = str(getattr(client, "provider", "unknown"))
    model_name = str(getattr(client, "model", "unknown"))
    cache_key = hashlib.sha1(
        json.dumps({"v": 2, "p": provider, "m": model_name, "c": compact}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

    if use_cache and cache_path:
        cache_data = _load_cache(cache_path)
        cached_raw = cache_data.get(cache_key)
        if isinstance(cached_raw, dict):
            ok_c, _ = verify_ai_summary(cached_raw, registry)
            if ok_c:
                rendered_c = render_ai_placeholders(cached_raw, registry)
                return {
                    **rendered_c,
                    "raw_overview": cached_raw.get("overview", ""),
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
        "Реестр фактов сверки и доступные метки (JSON):\n"
        + json.dumps(compact, ensure_ascii=False)
    )

    in_before = int(getattr(client, "total_input_tokens", 0) or 0)
    out_before = int(getattr(client, "total_output_tokens", 0) or 0)
    t0 = time.perf_counter()

    violations = 0
    all_errors: List[str] = []
    attempts = 0
    user_prompt = base_user_prompt

    for _ in range(2):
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

            raw_clean = {
                "overview": parsed["overview"].strip(),
                "top_notes": parsed.get("top_notes", []),
                "topic": str(parsed.get("topic", "")).strip(),
            }
            if use_cache and cache_path:
                cache_data = _load_cache(cache_path)
                cache_data[cache_key] = raw_clean
                _save_cache(cache_path, cache_data)

            rendered = render_ai_placeholders(raw_clean, registry)
            return {
                **rendered,
                "raw_overview": raw_clean["overview"],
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
        user_prompt = (
            base_user_prompt
            + "\n\nПредыдущий ответ отклонён проверкой из-за нарушений:\n- "
            + "\n- ".join(errs[:5])
            + "\nИсправь ответ: НЕ пиши ни одной цифры вручную, используй ТОЛЬКО метки {key} из `placeholders`."
        )

    elapsed_s = round(time.perf_counter() - t0, 3)
    in_tok = max(0, int(getattr(client, "total_input_tokens", 0) or 0) - in_before)
    out_tok = max(0, int(getattr(client, "total_output_tokens", 0) or 0) - out_before)

    fallback = dict(tpl)
    fallback.update(
        {
            "raw_overview": "",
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
