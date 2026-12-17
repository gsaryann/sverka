"""Воспроизводимый замер локального OCR (Задание 14):
- сравнение моделей (cyrillic vs eslav) и разрешений (150 dpi, 300 dpi, ухудшенный скан 100 dpi + наклон + шум);
- сравнение с текстовым слоем по строкам, наименованиям, единицам и цифрам (количество);
- сквозной замер «Владивосток» (растеризованный ВОР + Excel ЛСР) в режиме algo против 30/0/0.

Запуск:
    python tools/measure_ocr.py
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import difflib
import json
import platform
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import match
import ocr_input
from parsers import parse_lsr, parse_vor
from tools.measure_no_hints import get_git_short_hash, is_disputed

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def _norm_unit(u: str) -> str:
    return (u or "").strip().lower().replace("ё", "е").replace("²", "2").replace("³", "3").replace(" ", "")


def _name_sim(a: str, b: str) -> float:
    sa = " ".join((a or "").lower().replace("ё", "е").split())
    sb = " ".join((b or "").lower().replace("ё", "е").split())
    if not sa or not sb:
        return 0.0
    return difflib.SequenceMatcher(None, sa, sb).ratio()


def _rasterize_to_scan_pdf(
    src_pdf: Path,
    out_pdf: Path,
    dpi: int,
    *,
    degrade: bool = False,
) -> int:
    """Растеризует PDF в растровый PDF без текстового слоя (опционально с наклоном 1.5° и шумом)."""
    import numpy as np
    import pypdfium2 as pdfium
    from PIL import Image

    doc = pdfium.PdfDocument(str(src_pdf))
    n_pages = len(doc)
    images: List[Image.Image] = []
    rng = np.random.default_rng(42)
    try:
        for i in range(n_pages):
            img = doc[i].render(scale=dpi / 72.0).to_pil().convert("RGB")
            if degrade:
                img = img.rotate(1.5, resample=Image.BICUBIC, expand=False, fillcolor=(255, 255, 255))
                arr = np.array(img, dtype=np.float32)
                noise = rng.normal(0.0, 12.0, size=arr.shape)
                arr = np.clip(arr + noise, 0, 255).astype(np.uint8)
                img = Image.fromarray(arr)
            images.append(img)
    finally:
        doc.close()

    if len(images) == 1:
        images[0].save(str(out_pdf), format="PDF", resolution=float(dpi))
    else:
        images[0].save(
            str(out_pdf),
            format="PDF",
            resolution=float(dpi),
            save_all=True,
            append_images=images[1:],
        )
    return n_pages


def compare_ocr_vs_text(
    ref_items: List[Any],
    ocr_items: List[Any],
) -> Dict[str, Any]:
    """Сравнивает позиции OCR с эталонными позициями из текстового слоя."""
    ref_by_num = {str(it.num).strip(): it for it in ref_items}
    ocr_by_num = {str(it.num).strip(): it for it in ocr_items}

    found_nums = 0
    name_ok = 0
    unit_ok = 0
    qty_ok = 0
    all_ok = 0
    qty_errors = 0
    low_conf_count = 0
    wrong_qty_confs: List[float] = []
    right_qty_confs: List[float] = []
    error_examples: List[Dict[str, Any]] = []

    for num, ref in ref_by_num.items():
        got = ocr_by_num.get(num)
        if got is None:
            error_examples.append({
                "num": num,
                "kind": "missing",
                "ref_unit": ref.unit,
                "ref_qty": ref.qty,
                "ocr_unit": None,
                "ocr_qty": None,
                "ocr_conf": None,
            })
            continue
        found_nums += 1
        if getattr(got, "ocr_low_conf", False):
            low_conf_count += 1
        nsim = _name_sim(ref.name, got.name)
        u_match = _norm_unit(ref.unit) == _norm_unit(got.unit)
        q_match = (
            ref.qty is not None
            and got.qty is not None
            and abs(float(ref.qty) - float(got.qty)) <= max(1e-4, 0.01 * abs(float(ref.qty)))
        )
        n_match = nsim >= 0.80

        if n_match:
            name_ok += 1
        if u_match:
            unit_ok += 1
        if q_match:
            qty_ok += 1
            if got.ocr_confidence is not None:
                right_qty_confs.append(float(got.ocr_confidence))
        else:
            qty_errors += 1
            if got.ocr_confidence is not None:
                wrong_qty_confs.append(float(got.ocr_confidence))
        if n_match and u_match and q_match:
            all_ok += 1
        else:
            error_examples.append({
                "num": num,
                "kind": "field_mismatch",
                "name_sim": round(nsim, 3),
                "ref_unit": ref.unit,
                "ocr_unit": got.unit,
                "ref_qty": ref.qty,
                "ocr_qty": got.qty,
                "ocr_conf": got.ocr_confidence,
            })

    n_ref = max(1, len(ref_items))
    return {
        "ref_count": len(ref_items),
        "ocr_count": len(ocr_items),
        "found_by_num": found_nums,
        "name_ok": name_ok,
        "unit_ok": unit_ok,
        "qty_ok": qty_ok,
        "all_ok": all_ok,
        "all_ok_pct": round(100.0 * all_ok / n_ref, 1),
        "qty_ok_pct": round(100.0 * qty_ok / n_ref, 1),
        "digit_error_pct": round(100.0 * (len(ref_items) - qty_ok) / n_ref, 1),
        "low_conf_count": low_conf_count,
        "wrong_qty_confs": [round(x, 3) for x in wrong_qty_confs],
        "right_qty_min_conf": round(min(right_qty_confs), 3) if right_qty_confs else None,
        "error_examples": error_examples[:12],
    }


def evaluate_e2e_vladivostok(
    vor_items: List[Any],
    lsr_raw: List[Any],
    truth: Dict[str, str],
) -> Dict[str, Any]:
    """Сквозной замер Владивостока (режим algo, без подсказок ref/code)."""
    vor_clean = []
    for v in vor_items:
        c = copy.deepcopy(v)
        c.ref = ""
        c.code = ""
        vor_clean.append(c)

    t0 = time.perf_counter()
    res = match.match(vor_clean, lsr_raw, thr=0.50, min_text_threshold=0.20)
    algo_s = time.perf_counter() - t0

    vor_rows = [r for r in res if r.get("vor") is not None]
    correct = wrong = no_pair = review = low_conf_review = 0
    bad_positions: List[Dict[str, Any]] = []

    seen_nums = set()
    for r in vor_rows:
        vn = str(r.get("vor")).strip()
        seen_nums.add(vn)
        ln = r.get("lsr")
        v_it = r.get("vor_item")
        is_low = bool(v_it is not None and getattr(v_it, "ocr_low_conf", False))
        if is_disputed(r) or is_low:
            review += 1
        if is_low:
            low_conf_review += 1

        t = truth.get(vn)
        if ln is None or str(ln).strip() == "":
            no_pair += 1
            bad_positions.append({"vor": vn, "status": "no_pair", "pred": None, "truth": t, "cls": r.get("cls")})
        elif str(ln).strip() == t:
            correct += 1
        else:
            wrong += 1
            bad_positions.append({"vor": vn, "status": "wrong", "pred": str(ln), "truth": t, "cls": r.get("cls")})

    missing_nums = sorted(set(truth.keys()) - seen_nums, key=lambda x: int(x) if x.isdigit() else 9999)
    return {
        "algo_s": round(algo_s, 4),
        "vor_parsed": len(vor_rows),
        "truth_total": len(truth),
        "correct": correct,
        "wrong": wrong,
        "no_pair": no_pair,
        "missing_from_ocr": len(missing_nums),
        "missing_nums": missing_nums,
        "review": review,
        "low_conf_review": low_conf_review,
        "bad_positions": bad_positions[:10],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Замер локального OCR (Задание 14)")
    parser.add_argument("--out-json", default=None, help="Путь сохранения JSON")
    parser.add_argument("--skip-chelyabinsk", action="store_true", help="Пропустить Челябинск (9 стр.)")
    args = parser.parse_args()

    if not ocr_input.is_ocr_available():
        print("OCR не установлен:", ocr_input.get_ocr_unavailable_message())
        return 1

    vl_pdf = ROOT / "scratch" / "kits" / "vladivostok" / "Раздел_ПД_№12_05_2026-ПД.СМ.ВОР_дог.189.pdf"
    vl_lsr = ROOT / "scratch" / "kits" / "vladivostok" / "Раздел_ПД_№12_05_2026-ПД.СМ.xlsx"
    chel_pdf = Path(r"C:\Users\GAGIK\Downloads\Ведомость объемов работ №227сп-23-АС.pdf")

    report: Dict[str, Any] = {
        "meta": {
            "date": dt.date.today().isoformat(),
            "commit": get_git_short_hash(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "conf_threshold": ocr_input.OCR_NUMERIC_CONF_THRESHOLD,
        },
        "benchmarks": [],
        "vladivostok_e2e": {},
    }

    # Прогрев моделей до замеров времени
    ocr_input._get_engine("cyrillic")
    ocr_input._get_engine("eslav")

    # 1. Эталонный текст Владивостока + ЛСР
    if vl_pdf.exists() and vl_lsr.exists():
        t0 = time.perf_counter()
        vl_text_vor = parse_vor(str(vl_pdf))
        vl_text_parse_s = time.perf_counter() - t0
        t1 = time.perf_counter()
        vl_lsr_items = parse_lsr(str(vl_lsr))
        vl_lsr_parse_s = time.perf_counter() - t1

        lsr_nums = {str(l.num).strip() for l in vl_lsr_items}
        vl_truth = {
            str(v.num).strip(): (v.ref or "").strip()
            for v in vl_text_vor
            if (v.ref or "").strip() in lsr_nums
        }

        base_e2e = evaluate_e2e_vladivostok(vl_text_vor, vl_lsr_items, vl_truth)
        base_e2e["vor_parse_s"] = round(vl_text_parse_s, 3)
        base_e2e["lsr_parse_s"] = round(vl_lsr_parse_s, 3)
        base_e2e["total_s"] = round(vl_text_parse_s + vl_lsr_parse_s + base_e2e["algo_s"], 3)
        report["vladivostok_e2e"]["text_layer"] = base_e2e

        configs = [
            ("cyrillic", 150, False, "cyrillic_150dpi"),
            ("cyrillic", 300, False, "cyrillic_300dpi"),
            ("cyrillic", 100, True, "cyrillic_degraded_100dpi"),
            ("eslav", 150, False, "eslav_150dpi"),
            ("eslav", 300, False, "eslav_300dpi"),
        ]

        with tempfile.TemporaryDirectory(prefix="ocr_bench_") as td:
            td_path = Path(td)
            scan_cache: Dict[Tuple[int, bool], Tuple[Path, int]] = {}
            for lang, dpi, deg, tag in configs:
                key = (dpi, deg)
                if key not in scan_cache:
                    sp = td_path / f"vl_{dpi}_{'deg' if deg else 'clean'}.pdf"
                    n_pg = _rasterize_to_scan_pdf(vl_pdf, sp, dpi=dpi, degrade=deg)
                    scan_cache[key] = (sp, n_pg)
                scan_pdf, n_pages = scan_cache[key]

                t_ocr0 = time.perf_counter()
                try:
                    ocr_vor = ocr_input.parse_pdf_ocr(str(scan_pdf), doc="VOR", dpi=dpi, lang=lang)
                    ocr_err = None
                except Exception as exc:
                    ocr_vor = []
                    ocr_err = str(exc)
                ocr_s = time.perf_counter() - t_ocr0

                cmp_res = compare_ocr_vs_text(vl_text_vor, ocr_vor)
                sec_pg = ocr_s / max(1, n_pages)
                row = {
                    "doc": "Владивосток ВОР",
                    "tag": tag,
                    "lang": lang,
                    "dpi": dpi,
                    "degraded": deg,
                    "pages": n_pages,
                    "ocr_s": round(ocr_s, 2),
                    "sec_per_page": round(sec_pg, 2),
                    "proj_5p_s": round(sec_pg * 5, 1),
                    "proj_20p_s": round(sec_pg * 20, 1),
                    "error": ocr_err,
                    **cmp_res,
                }
                report["benchmarks"].append(row)
                print(
                    f"[Владивосток | {tag:<24}] стр={n_pages}, время={ocr_s:.1f}с ({sec_pg:.2f}с/стр), "
                    f"поз={cmp_res['ocr_count']}/{cmp_res['ref_count']}, "
                    f"все_поля={cmp_res['all_ok']}/{cmp_res['ref_count']} ({cmp_res['all_ok_pct']}%), "
                    f"цифры={cmp_res['qty_ok']}/{cmp_res['ref_count']} ({cmp_res['qty_ok_pct']}%), "
                    f"low_conf={cmp_res['low_conf_count']}",
                    flush=True,
                )

                if lang == "cyrillic" and ocr_vor:
                    e2e = evaluate_e2e_vladivostok(ocr_vor, vl_lsr_items, vl_truth)
                    e2e["vor_parse_s"] = round(ocr_s, 2)
                    e2e["lsr_parse_s"] = round(vl_lsr_parse_s, 3)
                    e2e["total_s"] = round(ocr_s + vl_lsr_parse_s + e2e["algo_s"], 2)
                    report["vladivostok_e2e"][tag] = e2e

    # 2. Челябинск ВОР (если файл на диске)
    if not args.skip_chelyabinsk and chel_pdf.exists():
        chel_text_vor = parse_vor(str(chel_pdf))
        with tempfile.TemporaryDirectory(prefix="ocr_bench_chel_") as td:
            td_path = Path(td)
            for dpi, deg, tag in [
                (150, False, "cyrillic_150dpi"),
                (300, False, "cyrillic_300dpi"),
            ]:
                sp = td_path / f"chel_{dpi}.pdf"
                n_pages = _rasterize_to_scan_pdf(chel_pdf, sp, dpi=dpi, degrade=deg)
                t_ocr0 = time.perf_counter()
                try:
                    ocr_vor = ocr_input.parse_pdf_ocr(str(sp), doc="VOR", dpi=dpi, lang="cyrillic")
                    ocr_err = None
                except Exception as exc:
                    ocr_vor = []
                    ocr_err = str(exc)
                ocr_s = time.perf_counter() - t_ocr0
                cmp_res = compare_ocr_vs_text(chel_text_vor, ocr_vor)
                sec_pg = ocr_s / max(1, n_pages)
                row = {
                    "doc": "Челябинск ВОР",
                    "tag": tag,
                    "lang": "cyrillic",
                    "dpi": dpi,
                    "degraded": deg,
                    "pages": n_pages,
                    "ocr_s": round(ocr_s, 2),
                    "sec_per_page": round(sec_pg, 2),
                    "proj_5p_s": round(sec_pg * 5, 1),
                    "proj_20p_s": round(sec_pg * 20, 1),
                    "error": ocr_err,
                    **cmp_res,
                }
                report["benchmarks"].append(row)
                print(
                    f"[Челябинск   | {tag:<24}] стр={n_pages}, время={ocr_s:.1f}с ({sec_pg:.2f}с/стр), "
                    f"поз={cmp_res['ocr_count']}/{cmp_res['ref_count']}, "
                    f"все_поля={cmp_res['all_ok']}/{cmp_res['ref_count']} ({cmp_res['all_ok_pct']}%), "
                    f"цифры={cmp_res['qty_ok']}/{cmp_res['ref_count']} ({cmp_res['qty_ok_pct']}%), "
                    f"low_conf={cmp_res['low_conf_count']}",
                    flush=True,
                )

    print("\n=== Сквозной замер Владивостока (ВОР + Excel ЛСР, режим algo, без подсказок) ===")
    print(f"{'Источник ВОР':<26} | {'Поз':>3} | {'Верно':>5} | {'Неверн':>6} | {'БезПар':>6} | {'Потер':>5} | {'НаПров':>6} | {'Итого, с':>8}")
    print("-" * 86)
    for k, e in report["vladivostok_e2e"].items():
        print(
            f"{k:<26} | {e['vor_parsed']:>3} | {e['correct']:>5} | {e['wrong']:>6} | "
            f"{e['no_pair']:>6} | {e['missing_from_ocr']:>5} | {e['review']:>6} | {e['total_s']:>8.2f}"
        )

    out_path = (
        Path(args.out_json)
        if args.out_json
        else (ROOT / "results" / f"ocr_{dt.date.today().isoformat()}.json")
    )
    if not out_path.is_absolute():
        out_path = ROOT / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nРезультаты сохранены: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
