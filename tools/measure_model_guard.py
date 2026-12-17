"""Воспроизводимый замер защитных правил ИИ-арбитра S0 / S1 / S2 (Задание 15).

Переиспользует пары, метрики и хелперы из tools/measure_modes.py.
Для каждого независимого повтора (свежий временный кэш) состояния S0, S1 и S2
прогоняются на одних и тех же сырых ответах модели — это устраняет случайный шум
между состояниями и сокращает расход облака в 3 раза.

Запуск:
    python tools/measure_model_guard.py --repeats 3
    python tools/measure_model_guard.py --repeats 3 --with-local
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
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

import llm_resolver
import match
from parsers import parse_lsr, parse_vor
from tools import measure_modes as mm
from tools.measure_no_hints import get_git_short_hash
from tools.measure_work_vs_material import PAIRS

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

STATES: List[Tuple[str, bool, bool]] = [
    ("S0", False, False),  # защиты выключены (как в задании 13)
    ("S1", True, False),   # только правило 1 (работа не превращается в материал)
    ("S2", True, True),    # правила 1 и 2 (модель только спасает, не перебивает пару алгоритма)
]

TRUTH_PAIR_KEYS = ("Дворец молодёжи", "Кристалл (освещение)", "Владивосток (PDF+XLSX)")


def _set_guards(g1: bool, g2: bool) -> None:
    llm_resolver.ENABLE_GUARD_WORK_TO_MATERIAL = g1
    llm_resolver.ENABLE_GUARD_NO_OVERRIDE_ALGO = g2


def _set_match_rules(enabled: bool) -> None:
    match.ENABLE_RULE_UNIT_PRIORITY = enabled
    match.ENABLE_RULE_CODE_NOTE = enabled
    match.ENABLE_RULE_WORK_VS_MATERIAL = enabled


def _classify_guard_events(events: List[Dict[str, Any]], truth: Dict[str, str]) -> Tuple[int, int]:
    """Считает, сколько заблокированных защитой решений были бы вредны (useful_blocks) vs полезны (harmful_blocks)."""
    useful = 0
    harmful = 0
    for ev in events:
        vn = str(ev.get("vor"))
        t = truth.get(vn)
        algo_l = ev.get("algo_lsr")
        prop_l = ev.get("proposed_lsr")
        # Блокировка полезна, если алгоритм был прав (или модель предлагала неверную пару),
        # и вредна, если модель предлагала верный ответ, а алгоритм был неправ.
        if prop_l is not None and prop_l == t and algo_l != t:
            harmful += 1
        else:
            useful += 1
    return useful, harmful


def _eval_states_on_pair(
    pair_name: str,
    vor_path: Path,
    lsr_path: Path,
    mode: str,
    repeats: int,
    *,
    match_rules_enabled: bool = True,
) -> Dict[str, Any]:
    vor_raw = parse_vor(str(vor_path))
    lsr_raw = parse_lsr(str(lsr_path))
    vor_clean, truth, has_truth = mm.extract_truth_and_clean_vor(vor_raw, lsr_raw)

    _set_match_rules(match_rules_enabled)
    algo_res = match.match(vor_clean, lsr_raw, thr=mm.DEFAULT_THR, min_text_threshold=mm.DEFAULT_MIN_TEXT_THR)
    algo_metrics = mm.evaluate_predictions(algo_res, truth=truth, has_truth=has_truth)

    per_state_runs: Dict[str, List[Dict[str, Any]]] = {name: [] for name, _, _ in STATES}
    total_cost_rub = 0.0

    for rep in range(1, repeats + 1):
        fd, tmp_cache = tempfile.mkstemp(prefix="guard_bench_", suffix=".json")
        os.close(fd)
        try:
            os.unlink(tmp_cache)
        except OSError:
            pass
        try:
            for st_name, g1, g2 in STATES:
                _set_guards(g1, g2)
                client = mm._build_client(mode, env_path=ROOT / ".env", local_base_url=None, local_model=None)
                t0 = time.perf_counter()
                res_llm, llm_stats = llm_resolver.resolve(
                    [dict(r) for r in algo_res],
                    vor_clean,
                    lsr_raw,
                    client,
                    mode="arbitration",
                    weak_text=mm.DEFAULT_WEAK_TEXT,
                    top_k=mm.DEFAULT_TOP_K,
                    min_conf=mm.DEFAULT_MIN_CONF,
                    prune_threshold=mm.DEFAULT_PRUNE_THR,
                    max_workers=mm.DEFAULT_MAX_WORKERS,
                    cache_path=tmp_cache,
                    verbose=False,
                )
                dt_s = time.perf_counter() - t0
                if st_name == "S0":
                    total_cost_rub += float(llm_stats.get("cost_rub", 0.0) or 0.0)
                metrics = mm.evaluate_predictions(res_llm, truth=truth, has_truth=has_truth)
                diff = mm.diff_against_algo(algo_res, res_llm, truth) if has_truth else {}
                useful_blk, harmful_blk = _classify_guard_events(llm_stats.get("guard_events", []), truth)
                per_state_runs[st_name].append({
                    "repeat": rep,
                    "correct": metrics["correct"],
                    "wrong": metrics["wrong"],
                    "no_pair": metrics["no_pair"],
                    "review": metrics["review"],
                    "fixed": diff.get("fixed_count", 0),
                    "broken": diff.get("broken_count", 0),
                    "blocked": int(llm_stats.get("blocked_by_guard", 0)),
                    "blocked_useful": useful_blk,
                    "blocked_harmful": harmful_blk,
                    "calls": int(llm_stats.get("calls", 0)),
                    "cache_hits": int(llm_stats.get("cache_hits", 0)),
                    "seconds": round(dt_s, 2),
                })
        finally:
            if os.path.exists(tmp_cache):
                try:
                    os.unlink(tmp_cache)
                except OSError:
                    pass

    _set_match_rules(True)
    summary_by_state: Dict[str, Any] = {}
    for st_name, _, _ in STATES:
        runs = per_state_runs[st_name]
        summary_by_state[st_name] = {
            "repeats": repeats,
            "correct": mm.summarize_series([r["correct"] for r in runs]),
            "wrong": mm.summarize_series([r["wrong"] for r in runs]),
            "no_pair": mm.summarize_series([r["no_pair"] for r in runs]),
            "review": mm.summarize_series([r["review"] for r in runs]),
            "fixed": mm.summarize_series([r["fixed"] for r in runs]),
            "broken": mm.summarize_series([r["broken"] for r in runs]),
            "blocked": mm.summarize_series([r["blocked"] for r in runs]),
            "blocked_useful": mm.summarize_series([r["blocked_useful"] for r in runs]),
            "blocked_harmful": mm.summarize_series([r["blocked_harmful"] for r in runs]),
            "runs": runs,
        }

    return {
        "pair": pair_name,
        "mode": mode,
        "match_rules_enabled": match_rules_enabled,
        "algo_baseline": algo_metrics,
        "cloud_cost_rub": round(total_cost_rub, 4),
        "states": summary_by_state,
    }


def _fmt(s: Dict[str, Optional[float]]) -> str:
    return mm._fmt_stat(s, digits=0)


def main() -> int:
    parser = argparse.ArgumentParser(description="Замер защитных правил S0 / S1 / S2 (Задание 15)")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--with-local", action="store_true", help="Также прогнать локальную модель (1 повтор)")
    parser.add_argument("--out-json", default=None)
    args = parser.parse_args()

    pair_map = {name: (vp, lp) for name, vp, lp in PAIRS if name in TRUTH_PAIR_KEYS and vp.exists() and lp.exists()}

    report: Dict[str, Any] = {
        "meta": {
            "date": dt.date.today().isoformat(),
            "commit": get_git_short_hash(),
            "python": platform.python_version(),
            "repeats_cloud": args.repeats,
        },
        "cloud": [],
        "stress_vladivostok_rules_off": None,
        "local": [],
    }

    cloud_avail = mm.check_mode_availability("hybrid")
    if cloud_avail["available"]:
        print("=== Облако (Alice AI LLM Flash), S0 / S1 / S2 ===", flush=True)
        for name in TRUTH_PAIR_KEYS:
            if name not in pair_map:
                continue
            vp, lp = pair_map[name]
            res = _eval_states_on_pair(name, vp, lp, mode="hybrid", repeats=args.repeats, match_rules_enabled=True)
            report["cloud"].append(res)
            a = res["algo_baseline"]
            print(f"\n[{name}] algo={a['correct']}/{a['wrong']}/{a['no_pair']} | cost={res['cloud_cost_rub']:.3f}₽", flush=True)
            for st_name in ("S0", "S1", "S2"):
                s = res["states"][st_name]
                print(
                    f"  {st_name}: ok={_fmt(s['correct'])}, wrong={_fmt(s['wrong'])}, np={_fmt(s['no_pair'])}, "
                    f"rev={_fmt(s['review'])}, fix={_fmt(s['fixed'])}, brk={_fmt(s['broken'])}, "
                    f"blk={_fmt(s['blocked'])} (полезн={_fmt(s['blocked_useful'])}, вредн={_fmt(s['blocked_harmful'])})",
                    flush=True,
                )

        # Стресс-сценарий: Владивосток с выключенными правилами задания 12 (algo = 11/8/11)
        vl_key = "Владивосток (PDF+XLSX)"
        if vl_key in pair_map:
            vp, lp = pair_map[vl_key]
            print("\n=== Стресс-сценарий: Владивосток (правила 12 ВЫКЛ, облако, 1 повтор) ===", flush=True)
            stress = _eval_states_on_pair(vl_key, vp, lp, mode="hybrid", repeats=1, match_rules_enabled=False)
            report["stress_vladivostok_rules_off"] = stress
            a = stress["algo_baseline"]
            print(f"  algo(rules OFF)={a['correct']}/{a['wrong']}/{a['no_pair']} | cost={stress['cloud_cost_rub']:.3f}₽", flush=True)
            for st_name in ("S0", "S1", "S2"):
                s = stress["states"][st_name]
                print(
                    f"  {st_name}: ok={_fmt(s['correct'])}, wrong={_fmt(s['wrong'])}, np={_fmt(s['no_pair'])}, "
                    f"fix={_fmt(s['fixed'])}, brk={_fmt(s['broken'])}, "
                    f"blk={_fmt(s['blocked'])} (полезн={_fmt(s['blocked_useful'])}, вредн={_fmt(s['blocked_harmful'])})",
                    flush=True,
                )
    else:
        print(f"[SKIP CLOUD] {cloud_avail['reason']}")

    if args.with_local:
        loc_avail = mm.check_mode_availability("hybrid_local")
        if loc_avail["available"]:
            print("\n=== Локальная модель (qwen2.5:7b-instruct), 1 повтор (Дворец + Владивосток) ===", flush=True)
            for name in ("Дворец молодёжи", "Владивосток (PDF+XLSX)"):
                if name not in pair_map:
                    continue
                vp, lp = pair_map[name]
                res = _eval_states_on_pair(name, vp, lp, mode="hybrid_local", repeats=1, match_rules_enabled=True)
                report["local"].append(res)
                a = res["algo_baseline"]
                print(f"\n[LOCAL {name}] algo={a['correct']}/{a['wrong']}/{a['no_pair']}", flush=True)
                for st_name in ("S0", "S1", "S2"):
                    s = res["states"][st_name]
                    print(
                        f"  {st_name}: ok={_fmt(s['correct'])}, wrong={_fmt(s['wrong'])}, np={_fmt(s['no_pair'])}, "
                        f"fix={_fmt(s['fixed'])}, brk={_fmt(s['broken'])}, "
                        f"blk={_fmt(s['blocked'])} (полезн={_fmt(s['blocked_useful'])}, вредн={_fmt(s['blocked_harmful'])})",
                        flush=True,
                    )
        else:
            print(f"[SKIP LOCAL] {loc_avail['reason']}")

    out_path = (
        Path(args.out_json)
        if args.out_json
        else (ROOT / "results" / f"model_guard_{dt.date.today().isoformat()}.json")
    )
    if not out_path.is_absolute():
        out_path = ROOT / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nСохранено: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
