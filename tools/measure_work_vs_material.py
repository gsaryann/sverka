"""Замер сопоставления (режим «только алгоритм», без подсказок ref/code)
для всех пар из data/ и локальной пары «Владивосток» по четырём состояниям правил 1–3.

Запуск:
    python tools/measure_work_vs_material.py
"""

from __future__ import annotations

import copy
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import match
from parsers import parse_lsr, parse_vor
from risk import calculate_item_risk
from tools.measure_no_hints import is_disputed

PAIRS: List[Tuple[str, Path, Path]] = [
    ("Дворец молодёжи", ROOT / "data" / "ВОР.xlsx", ROOT / "data" / "ЛСР.xlsx"),
    ("Кристалл (освещение)", ROOT / "data" / "ВОР освещение КОРР.xlsx", ROOT / "data" / "ЛСР освещение КОРР.xlsx"),
    ("Калуга (1 этаж кабинеты)", ROOT / "data" / "ВОР (1 этаж кабинеты).xlsx", ROOT / "data" / "ЛСР (1 этаж кабинеты).xlsx"),
    ("Помещение 163", ROOT / "data" / "ВЕДОМОСТЬ ОБЪЕМОВ РАБОТ.xlsx", ROOT / "data" / "ЛОКАЛЬНЫЙ СМЕТНЫЙ РАСЧЕТ.xlsx"),
    (
        "Чайная Анастасьевка",
        ROOT / "data" / "02_01_01_чайная_Анастасьевка__Текущий_ремонт___Дефектная_ведомость_по_смете_2.xlsx",
        ROOT / "data" / "02_01_01_чайная_Анастасьевка__Текущий_ремонт___ЛСР_по_Методике_2020__РИМ__2.xlsx",
    ),
    ("Ремонт и утеплитель", ROOT / "data" / "ВОР ремонт и утеплитель.xlsx", ROOT / "data" / "ЛСР по Методике 2020 (РИМ).xlsx"),
    (
        "Приложение №2.3",
        ROOT / "data" / "Приложение №2.3.1 Ведомость объемов работ №2.xlsx",
        ROOT / "data" / "Приложение №2.3 Локальный сметный расчет №2.xlsx",
    ),
    (
        "Владивосток (PDF+XLSX)",
        ROOT / "scratch" / "kits" / "vladivostok" / "Раздел_ПД_№12_05_2026-ПД.СМ.ВОР_дог.189.pdf",
        ROOT / "scratch" / "kits" / "vladivostok" / "Раздел_ПД_№12_05_2026-ПД.СМ.xlsx",
    ),
]


def _set_rules(r1: bool, r2: bool, r3: bool) -> None:
    if hasattr(match, "ENABLE_RULE_UNIT_PRIORITY"):
        match.ENABLE_RULE_UNIT_PRIORITY = r1
    if hasattr(match, "ENABLE_RULE_CODE_NOTE"):
        match.ENABLE_RULE_CODE_NOTE = r2
    if hasattr(match, "ENABLE_RULE_WORK_VS_MATERIAL"):
        match.ENABLE_RULE_WORK_VS_MATERIAL = r3


def _compute_topk_recall(vor_clean: List[Any], lsr: List[Any], truth: Dict[str, str], k: int = 5) -> Tuple[int, int]:
    """Считает, для скольких позиций ВОР верный ответ ЛСР входит в Top-k кандидатов по score."""
    if not truth:
        return 0, 0
    sim_mat = match.similarity(vor_clean, lsr)
    hits = 0
    total = 0
    for i, v in enumerate(vor_clean):
        t_num = truth.get(str(v.num))
        if not t_num:
            continue
        total += 1
        scored: List[Tuple[float, str]] = []
        for j, l in enumerate(lsr):
            sim_t = float(sim_mat[i, j])
            if sim_t < 0.20:
                continue
            cand = match.evaluate_pair(v, l, sim_t)
            sc = cand.confidence + (0.1 if cand.qty_matched else 0.0)
            scored.append((sc, str(l.num).strip()))
        scored.sort(key=lambda x: -x[0])
        top_nums = [num for _, num in scored[:k]]
        if t_num in top_nums:
            hits += 1
    return hits, total


def _measure_pair(name: str, vor_raw: List[Any], lsr_raw: List[Any]) -> Dict[str, Any]:
    lsr_nums = {str(l.num).strip() for l in lsr_raw}
    # Эталон считается валидным, если ref заполнен хотя бы у 50% позиций и ссылается на номера ЛСР
    raw_truth = {str(v.num): (v.ref or "").strip() for v in vor_raw if (v.ref or "").strip()}
    valid_truth = {k: val for k, val in raw_truth.items() if val in lsr_nums}
    has_truth = len(valid_truth) >= max(1, int(0.5 * len(vor_raw)))

    vor_clean = []
    for v in vor_raw:
        c = copy.deepcopy(v)
        c.ref = ""
        c.code = ""
        vor_clean.append(c)

    res = match.match(vor_clean, lsr_raw, thr=0.50, min_text_threshold=0.20)
    vor_rows = [r for r in res if r.get("vor") is not None]

    correct = 0
    wrong = 0
    no_pair = 0
    review = 0
    false_unit = 0
    false_qty = 0
    total_risk = 0.0
    cls_counts = Counter()
    by_vor: Dict[str, Dict[str, Any]] = {}

    for r in vor_rows:
        vn = str(r.get("vor"))
        ln = r.get("lsr")
        cls = str(r.get("cls") or "")
        cls_counts[cls] += 1
        if is_disputed(r):
            review += 1

        v_it = r.get("vor_item")
        l_it = r.get("lsr_item")
        if v_it is not None and l_it is not None:
            _, risk_rub, _ = calculate_item_risk(
                v_it.qty, v_it.unit, l_it.qty, l_it.unit, getattr(l_it, "unit_price", None)
            )
            if risk_rub:
                total_risk += float(risk_rub)

        by_vor[vn] = {"lsr": str(ln) if ln is not None else None, "cls": cls, "score": r.get("score")}

        if ln is None or str(ln).strip() == "":
            no_pair += 1
        elif has_truth:
            if str(ln).strip() == valid_truth.get(vn):
                correct += 1
            else:
                wrong += 1
                if cls == "Расхождение единиц":
                    false_unit += 1
                elif cls == "Расхождение объёма":
                    false_qty += 1

    k5_hits, k5_tot = _compute_topk_recall(vor_clean, lsr_raw, valid_truth, k=5) if has_truth else (0, 0)

    return {
        "name": name,
        "total_vor": len(vor_raw),
        "has_truth": has_truth,
        "truth_count": len(valid_truth),
        "correct": correct if has_truth else None,
        "wrong": wrong if has_truth else None,
        "no_pair": no_pair,
        "review": review,
        "false_unit": false_unit,
        "false_qty": false_qty,
        "total_risk": round(total_risk, 2),
        "k5_hits": k5_hits,
        "k5_tot": k5_tot,
        "cls_counts": dict(cls_counts),
        "by_vor": by_vor,
        "truth": valid_truth,
    }


def main() -> None:
    loaded: List[Tuple[str, List[Any], List[Any]]] = []
    for name, vp, lp in PAIRS:
        if not vp.exists() or not lp.exists():
            print(f"[SKIP] {name}: файл не найден ({vp.name})")
            continue
        vor = parse_vor(str(vp))
        lsr = parse_lsr(str(lp))
        loaded.append((name, vor, lsr))

    has_switches = all(
        hasattr(match, attr)
        for attr in ("ENABLE_RULE_UNIT_PRIORITY", "ENABLE_RULE_CODE_NOTE", "ENABLE_RULE_WORK_VS_MATERIAL")
    )
    states = (
        [
            ("0: все выкл (база)", False, False, False),
            ("1: только П1 (единицы)", True, False, False),
            ("2: П1 + П2 (+обоснование)", True, True, False),
            ("3: П1 + П2 + П3 (+тай-брейк)", True, True, True),
        ]
        if has_switches
        else [("база (правила ещё не добавлены)", False, False, False)]
    )

    all_runs: Dict[str, Dict[str, Dict[str, Any]]] = {}

    for label, r1, r2, r3 in states:
        _set_rules(r1, r2, r3)
        print(f"\n================ {label} ================")
        print(f"{'Пара':<26} | {'ВОР':>3} | {'Эталон':>6} | {'Верно':>5} | {'Неверн':>6} | {'БезПар':>6} | {'НаПров':>6} | {'k=5':>7}")
        print("-" * 86)
        run_map: Dict[str, Dict[str, Any]] = {}
        for name, vor, lsr in loaded:
            m = _measure_pair(name, vor, lsr)
            run_map[name] = m
            eth = f"{m['truth_count']}" if m["has_truth"] else "нет"
            cor = f"{m['correct']}" if m["has_truth"] else "—"
            wrg = f"{m['wrong']}" if m["has_truth"] else "—"
            k5 = f"{m['k5_hits']}/{m['k5_tot']}" if m["has_truth"] else "—"
            print(f"{name:<26} | {m['total_vor']:>3} | {eth:>6} | {cor:>5} | {wrg:>6} | {m['no_pair']:>6} | {m['review']:>6} | {k5:>7}")
        all_runs[label] = run_map

    # Детальный разбор по Владивостоку: до vs после
    vl_key = "Владивосток (PDF+XLSX)"
    if vl_key in all_runs[states[0][0]]:
        print("\n=== ДЕТАЛИ ПО ВЛАДИВОСТОКУ ===")
        for label, *_ in states:
            m = all_runs[label][vl_key]
            print(
                f"  {label:<30}: верно={m['correct']}, неверно={m['wrong']}, без_пары={m['no_pair']}, "
                f"на_проверку={m['review']}, ложн_ед={m['false_unit']}, ложн_объём={m['false_qty']}, "
                f"риск_руб={m['total_risk']:.2f}, k5={m['k5_hits']}/{m['k5_tot']}"
            )
        if len(states) > 1:
            base_vl = all_runs[states[0][0]][vl_key]
            final_vl = all_runs[states[-1][0]][vl_key]
            print("\n  Изменившиеся позиции Владивостока (база -> П1+П2+П3):")
            for vn in sorted(base_vl["by_vor"].keys(), key=lambda x: int(x) if x.isdigit() else 9999):
                b = base_vl["by_vor"][vn]
                f = final_vl["by_vor"][vn]
                if b["lsr"] != f["lsr"] or b["cls"] != f["cls"]:
                    t = base_vl["truth"].get(vn, "?")
                    print(f"    ВОР №{vn:>2} (истина ЛСР №{t:>2}): {b['lsr']} ({b['cls']}) -> {f['lsr']} ({f['cls']})")

    # Восстановим значения по умолчанию (все включены)
    _set_rules(True, True, True)


if __name__ == "__main__":
    main()
