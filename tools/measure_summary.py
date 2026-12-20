"""Замер модуля резюме сверки и паспорта пары документов (Задание 17).

Прогоняет 8 пар (7 из data/ + Владивосток из scratch/kits/vladivostok/):
- детерминированный шаблон (всегда 0 обращений к ИИ);
- облачная модель Yandex (aliceai-llm-flash/latest), по умолчанию 3 повтора на пару;
- локальная модель Ollama (qwen2.5:7b-instruct), 1 повтор на 2 парах (Дворец, Владивосток).

Сохраняет результаты без секретов в results/summary_<дата>.json и печатает таблицы.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "src", ROOT / "web", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env", override=False)

import match
import report_summary as rs
from parsers import parse_vor, parse_lsr, get_parse_warnings
from web_app import format_rows

# Тарифы Yandex AI Studio для aliceai-llm-flash (руб. за 1000 токенов, подтверждено в Задании 13)
YANDEX_PRICE_IN_PER_1K = 0.10
YANDEX_PRICE_OUT_PER_1K = 0.20

PAIRS: List[Tuple[str, Path, Path]] = [
    ("Дворец молодёжи", ROOT / "data/ВОР.xlsx", ROOT / "data/ЛСР.xlsx"),
    ("Кристалл (освещение)", ROOT / "data/ВОР освещение КОРР.xlsx", ROOT / "data/ЛСР освещение КОРР.xlsx"),
    ("Кабинеты 1 этаж", ROOT / "data/ВОР (1 этаж кабинеты).xlsx", ROOT / "data/ЛСР (1 этаж кабинеты).xlsx"),
    (
        "Помещение 163 (Прил. 2.3)",
        ROOT / "data/Приложение №2.3.1 Ведомость объемов работ №2.xlsx",
        ROOT / "data/Приложение №2.3 Локальный сметный расчет №2.xlsx",
    ),
    (
        "Чайная Анастасьевка",
        ROOT / "data/02_01_01_чайная_Анастасьевка__Текущий_ремонт___Дефектная_ведомость_по_смете_2.xlsx",
        ROOT / "data/02_01_01_чайная_Анастасьевка__Текущий_ремонт___ЛСР_по_Методике_2020__РИМ__2.xlsx",
    ),
    ("Ремонт и утеплитель", ROOT / "data/ВОР ремонт и утеплитель.xlsx", ROOT / "data/ЛСР по Методике 2020 (РИМ).xlsx"),
    ("Ведомость объемов (23 поз.)", ROOT / "data/ВЕДОМОСТЬ ОБЪЕМОВ РАБОТ.xlsx", ROOT / "data/ЛОКАЛЬНЫЙ СМЕТНЫЙ РАСЧЕТ.xlsx"),
    (
        "Владивосток (PDF+Excel)",
        ROOT / "scratch/kits/vladivostok/Раздел_ПД_№12_05_2026-ПД.СМ.ВОР_дог.189.pdf",
        ROOT / "scratch/kits/vladivostok/Раздел_ПД_№12_05_2026-ПД.СМ.xlsx",
    ),
]

LOCAL_PAIR_NAMES = {p[0] for p in PAIRS}


def _sanitize_model_name(name: str) -> str:
    """Убирает folder_id из URI вида gpt://<folder_id>/model."""
    return re.sub(r"gpt://[^/]+/", "gpt://<redacted>/", str(name or ""))


def _estimate_cost_rub(in_tok: int, out_tok: int) -> float:
    return round((in_tok / 1000.0) * YANDEX_PRICE_IN_PER_1K + (out_tok / 1000.0) * YANDEX_PRICE_OUT_PER_1K, 4)


def run_eval(
    repeats: int = 3,
    run_local: bool = True,
    out_path: Optional[Path] = None,
    pair_filters: Optional[List[str]] = None,
) -> Dict[str, Any]:
    from llm_resolver import make_client, check_local_llm

    cloud_client = None
    cloud_error = None
    try:
        cloud_client = make_client("yandex")
    except Exception as exc:
        cloud_error = str(exc)

    local_client = None
    local_error = None
    if run_local:
        ok_loc, msg_loc = check_local_llm()
        if ok_loc:
            try:
                local_client = make_client("local")
            except Exception as exc:
                local_error = str(exc)
        else:
            local_error = msg_loc
    else:
        local_error = "пропущено флагом --skip-local"

    report: Dict[str, Any] = {
        "date": dt.date.today().isoformat(),
        "app_version": rs.get_app_version(),
        "repeats_cloud": repeats,
        "cloud_model": _sanitize_model_name(getattr(cloud_client, "model", "")) if cloud_client else None,
        "cloud_error": cloud_error,
        "local_model": _sanitize_model_name(getattr(local_client, "model", "")) if local_client else None,
        "local_error": local_error,
        "pairs": [],
    }

    for name, vor_path, lsr_path in PAIRS:
        if pair_filters and not any(f.lower() in name.lower() for f in pair_filters):
            continue
        if not vor_path.exists() or not lsr_path.exists():
            print(f"[SKIP] {name}: файл не найден ({vor_path.name} / {lsr_path.name})")
            continue

        print(f"=== {name} ===", flush=True)
        vor = parse_vor(str(vor_path))
        pw = get_parse_warnings()
        lsr = parse_lsr(str(lsr_path))
        pw += get_parse_warnings()
        lsr_sheets = rs.count_excel_sheets(lsr_path)

        res = match.match(vor, lsr, thr=0.50, min_text_threshold=0.20)
        rows, _ = format_rows(res, vor, lsr, llm_active=False)

        t0 = time.perf_counter()
        reg = rs.build_claims_registry(
            rows,
            vor,
            lsr,
            vor_filename=vor_path.name,
            lsr_filename=lsr_path.name,
            mode="algo",
            parse_warnings=pw,
            lsr_sheet_count=lsr_sheets,
            threshold=0.50,
        )
        tpl = rs.render_template_summary(reg)
        tpl_s = round(time.perf_counter() - t0, 4)

        pair_rec: Dict[str, Any] = {
            "name": name,
            "vor_count": reg["passport"]["vor_count"],
            "lsr_count": reg["passport"]["lsr_count"],
            "lsr_sheet": reg["passport"]["lsr_sheet"],
            "lsr_sheet_count": lsr_sheets,
            "groups_count": len(reg["groups"]),
            "status_counts": reg["passport"]["status_counts"],
            "group_counts": reg["group_counts"],
            "total_risk_rub": reg["passport"]["total_risk_rub"],
            "lsr_rates_sum_rub": reg["passport"]["lsr_rates_sum_rub"],
            "template": {
                "elapsed_s": tpl_s,
                "overview": tpl["overview"],
                "top_notes_count": len(tpl["top_notes"]),
            },
            "cloud": None,
            "local": None,
        }

        if cloud_client is not None:
            runs = []
            for r_i in range(repeats):
                s_ai = rs.generate_summary(reg, mode="hybrid", client=cloud_client, use_cache=False)
                runs.append(
                    {
                        "run": r_i + 1,
                        "source": s_ai["source"],
                        "attempts": s_ai.get("attempts", 0),
                        "violations": s_ai.get("violations", 0),
                        "violation_details": s_ai.get("violation_details", []),
                        "elapsed_s": s_ai.get("elapsed_s", 0.0),
                        "input_tokens": s_ai.get("input_tokens", 0),
                        "output_tokens": s_ai.get("output_tokens", 0),
                        "cost_rub": _estimate_cost_rub(s_ai.get("input_tokens", 0), s_ai.get("output_tokens", 0)),
                        "raw_overview": s_ai.get("raw_overview", ""),
                        "overview": s_ai["overview"],
                        "topic": s_ai.get("topic", ""),
                        "top_notes": s_ai.get("top_notes", []),
                    }
                )
            times = [x["elapsed_s"] for x in runs]
            pair_rec["cloud"] = {
                "runs": runs,
                "first_pass_ok": sum(1 for x in runs if x["source"] == "ai" and x["attempts"] == 1),
                "total_ai_ok": sum(1 for x in runs if x["source"] == "ai"),
                "fallbacks": sum(1 for x in runs if x["source"] != "ai"),
                "total_violations": sum(x["violations"] for x in runs),
                "median_s": round(statistics.median(times), 3),
                "min_s": round(min(times), 3),
                "max_s": round(max(times), 3),
                "total_in_tokens": sum(x["input_tokens"] for x in runs),
                "total_out_tokens": sum(x["output_tokens"] for x in runs),
                "total_cost_rub": round(sum(x["cost_rub"] for x in runs), 4),
            }
            print(
                f"  cloud: ok={pair_rec['cloud']['total_ai_ok']}/{repeats} "
                f"(1st={pair_rec['cloud']['first_pass_ok']}/{repeats}), "
                f"viol={pair_rec['cloud']['total_violations']}, "
                f"med={pair_rec['cloud']['median_s']}s, "
                f"cost={pair_rec['cloud']['total_cost_rub']} ₽",
                flush=True,
            )

        if local_client is not None and name in LOCAL_PAIR_NAMES:
            s_loc = rs.generate_summary(reg, mode="hybrid_local", client=local_client, use_cache=False)
            pair_rec["local"] = {
                "source": s_loc["source"],
                "attempts": s_loc.get("attempts", 0),
                "violations": s_loc.get("violations", 0),
                "violation_details": s_loc.get("violation_details", []),
                "elapsed_s": s_loc.get("elapsed_s", 0.0),
                "input_tokens": s_loc.get("input_tokens", 0),
                "output_tokens": s_loc.get("output_tokens", 0),
                "raw_overview": s_loc.get("raw_overview", ""),
                "overview": s_loc["overview"],
                "topic": s_loc.get("topic", ""),
                "top_notes": s_loc.get("top_notes", []),
            }
            print(
                f"  local: src={s_loc['source']}, att={s_loc.get('attempts')}, "
                f"viol={s_loc.get('violations')}, t={s_loc.get('elapsed_s')}s",
                flush=True,
            )

        report["pairs"].append(pair_rec)

    if out_path is None:
        out_path = ROOT / "results" / f"summary_{report['date']}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nСохранено в {out_path}")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Замер резюме сверки (Задание 17)")
    parser.add_argument("--repeats", type=int, default=3, help="Число повторов для облачной модели")
    parser.add_argument("--skip-local", action="store_true", help="Не запускать локальную модель Ollama")
    parser.add_argument("--out", type=str, default="", help="Путь к выходному JSON")
    parser.add_argument("--pairs", nargs="*", default=None, help="Фильтр имён пар (подстроки)")
    args = parser.parse_args()

    out_path = Path(args.out) if args.out else None
    run_eval(repeats=args.repeats, run_local=not args.skip_local, out_path=out_path, pair_filters=args.pairs)


if __name__ == "__main__":
    main()
