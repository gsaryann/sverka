"""Воспроизводимый замер трёх режимов сопоставления (algo / hybrid / hybrid_local)
по качеству, времени, стоимости и вкладу ИИ-арбитра (Задание 13).

Запуск:
    python tools/measure_modes.py
    python tools/measure_modes.py --modes algo hybrid hybrid_local --repeats 3
    python tools/measure_modes.py --print-from-json results/modes_2026-12-15.json
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import match
import llm_resolver
from parsers import parse_lsr, parse_vor
from tools.measure_no_hints import get_git_short_hash, is_disputed
from tools.measure_work_vs_material import PAIRS

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# Параметры алгоритма и ИИ по умолчанию (как в web/web_app.py и src/llm_resolver.py)
DEFAULT_THR = 0.50
DEFAULT_MIN_TEXT_THR = 0.20
DEFAULT_TOP_K = 5
DEFAULT_WEAK_TEXT = 0.45
DEFAULT_MIN_CONF = 0.50
DEFAULT_PRUNE_THR = 0.20
DEFAULT_MAX_WORKERS = 5

# Тарифы Yandex Cloud AI Studio для Alice AI LLM Flash (с НДС, руб. за 1 000 токенов)
# Источник: https://yandex.cloud/ru/docs/ai-studio/pricing (проверено 2026-12-15)
YANDEX_FLASH_INPUT_RUB_PER_1K = 0.10
YANDEX_FLASH_OUTPUT_RUB_PER_1K = 0.20


def sanitize_model_name(model_name: str) -> str:
    """Убирает folder_id из строки вида gpt://<folder_id>/<model> перед сохранением/печатью."""
    s = (model_name or "").strip()
    if s.startswith("gpt://"):
        parts = s[len("gpt://") :].split("/", 1)
        if len(parts) == 2:
            return parts[1]
    return s


def percentile(values: Sequence[float], p: float) -> float:
    """Линейно интерполированный p-й процентиль (0..100)."""
    if not values:
        return 0.0
    xs = sorted(float(x) for x in values)
    if len(xs) == 1:
        return xs[0]
    rank = (p / 100.0) * (len(xs) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return xs[lo]
    frac = rank - lo
    return xs[lo] + frac * (xs[hi] - xs[lo])


def summarize_series(values: Sequence[Optional[float]]) -> Dict[str, Optional[float]]:
    """Возвращает медиану, минимум и максимум по числовой серии."""
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return {"median": None, "min": None, "max": None}
    return {
        "median": round(float(statistics.median(clean)), 4),
        "min": round(min(clean), 4),
        "max": round(max(clean), 4),
    }


def project_per_100(total_vor: int, total_s: float, cost_rub: float) -> Dict[str, float]:
    """Пересчёт времени и стоимости на типовой документ из 100 позиций ВОР."""
    if total_vor <= 0:
        return {"time_per_100_s": 0.0, "cost_per_100_rub": 0.0}
    factor = 100.0 / float(total_vor)
    return {
        "time_per_100_s": round(float(total_s) * factor, 3),
        "cost_per_100_rub": round(float(cost_rub) * factor, 4),
    }


def load_yandex_credentials(env_path: Optional[Path] = ROOT / ".env") -> Tuple[str, str, str]:
    """Возвращает (api_key, folder_id, model_name) из окружения или первого непустого значения в .env.

    Никогда не печатает секреты. При env_path=None читает только os.environ.
    """
    api_key = (os.environ.get("YANDEX_API_KEY") or os.environ.get("YANDEX_CLOUD_API_KEY") or "").strip()
    folder_id = (os.environ.get("YANDEX_FOLDER_ID") or os.environ.get("YANDEX_CLOUD_FOLDER") or "").strip()
    model = (os.environ.get("YANDEX_MODEL") or os.environ.get("YANDEX_CLOUD_MODEL") or "").strip()

    if env_path is not None and env_path.exists() and (not api_key or not folder_id or not model):
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if not v:
                continue
            if k in ("YANDEX_API_KEY", "YANDEX_CLOUD_API_KEY") and not api_key:
                api_key = v
            elif k in ("YANDEX_FOLDER_ID", "YANDEX_CLOUD_FOLDER") and not folder_id:
                folder_id = v
            elif k in ("YANDEX_MODEL", "YANDEX_CLOUD_MODEL") and not model:
                model = v

    if not model:
        model = llm_resolver.DEFAULT_MODEL
    return api_key, folder_id, model


def check_ollama_model(base_url: str, model: str, timeout: float = 5.0) -> Tuple[bool, str]:
    """Проверяет доступность сервера Ollama и наличие конкретной модели."""
    models_url = f"{base_url.rstrip('/')}/models"
    try:
        req = urllib.request.Request(models_url, headers={"User-Agent": "SverkaSmet-Bench/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        available: List[str] = []
        for item in data.get("data", []):
            if isinstance(item, dict) and "id" in item:
                available.append(str(item["id"]))
            elif isinstance(item, str):
                available.append(item)
        if not available and "models" in data:
            for item in data.get("models", []):
                if isinstance(item, dict) and "name" in item:
                    available.append(str(item["name"]))
        found = any(m == model or m.startswith(f"{model}:") or model.startswith(f"{m}:") for m in available)
        if not found:
            return False, f"Модель '{model}' не найдена в Ollama (доступны: {', '.join(available) or 'нет'})"
        return True, f"Ollama доступна, модель '{model}' найдена"
    except urllib.error.URLError:
        return False, f"Сервер Ollama недоступен по адресу {base_url}"
    except Exception as exc:
        return False, f"Ошибка подключения к Ollama ({base_url}): {exc}"


def check_mode_availability(
    mode: str,
    env_path: Optional[Path] = ROOT / ".env",
    local_base_url: Optional[str] = None,
    local_model: Optional[str] = None,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Проверяет, можно ли замерить указанный режим; при недоступности не падает."""
    if mode == "algo":
        return {"available": True, "status": "ok", "reason": "", "model": "SmartMatcher v2 (rules 1-3)"}

    if mode == "hybrid":
        api_key, folder_id, model = load_yandex_credentials(env_path=env_path)
        if not api_key or not folder_id:
            return {
                "available": False,
                "status": "not_measured",
                "reason": "Не заданы YANDEX_API_KEY или YANDEX_FOLDER_ID",
                "model": sanitize_model_name(model),
            }
        return {
            "available": True,
            "status": "ok",
            "reason": "",
            "model": sanitize_model_name(model),
        }

    if mode in ("hybrid_local", "hybrid_local_3b"):
        url = (local_base_url or os.environ.get("LOCAL_LLM_BASE_URL") or "http://localhost:11434/v1").rstrip("/")
        default_m = "qwen2.5:3b" if mode == "hybrid_local_3b" else (os.environ.get("LOCAL_LLM_MODEL") or "qwen2.5:7b-instruct")
        model = (local_model or default_m).strip()
        ok, msg = check_ollama_model(url, model, timeout=timeout)
        if not ok:
            return {
                "available": False,
                "status": "not_measured",
                "reason": msg,
                "model": model,
            }
        return {"available": True, "status": "ok", "reason": "", "model": model}

    return {
        "available": False,
        "status": "not_measured",
        "reason": f"Неизвестный режим: {mode}",
        "model": "",
    }


def extract_truth_and_clean_vor(vor_raw: List[Any], lsr_raw: List[Any]) -> Tuple[List[Any], Dict[str, str], bool]:
    """Извлекает эталон по ref (как в tools/measure_work_vs_material.py) и очищает ref/code у ВОР."""
    lsr_nums = {str(l.num).strip() for l in lsr_raw}
    raw_truth = {str(v.num): (v.ref or "").strip() for v in vor_raw if (v.ref or "").strip()}
    valid_truth = {k: val for k, val in raw_truth.items() if val in lsr_nums}
    has_truth = len(valid_truth) >= max(1, int(0.5 * len(vor_raw))) if vor_raw else False

    vor_clean = []
    for v in vor_raw:
        c = copy.deepcopy(v)
        c.ref = ""
        c.code = ""
        vor_clean.append(c)
    return vor_clean, valid_truth, has_truth


def evaluate_predictions(
    results: List[Dict[str, Any]],
    truth: Dict[str, str],
    has_truth: bool,
) -> Dict[str, Any]:
    """Считает метрики качества (верно / неверно / без пары / на проверку) для одного прогона."""
    vor_rows = [r for r in results if r.get("vor") is not None]
    correct = 0
    wrong = 0
    no_pair = 0
    review = 0

    for r in vor_rows:
        vn = str(r.get("vor"))
        ln = r.get("lsr")
        if is_disputed(r):
            review += 1
        if ln is None or str(ln).strip() == "":
            no_pair += 1
        elif has_truth:
            if str(ln).strip() == truth.get(vn):
                correct += 1
            else:
                wrong += 1

    return {
        "total_vor": len(vor_rows),
        "truth_count": len(truth) if has_truth else 0,
        "has_truth": has_truth,
        "correct": correct if has_truth else None,
        "wrong": wrong if has_truth else None,
        "no_pair": no_pair,
        "review": review,
    }


def _row_status(lsr_val: Any, true_lsr: Optional[str]) -> str:
    if lsr_val is None or str(lsr_val).strip() == "":
        return "no_pair"
    if true_lsr is not None and str(lsr_val).strip() == true_lsr:
        return "correct"
    return "wrong"


def _was_sent_to_llm(row: Dict[str, Any]) -> bool:
    dec = str(row.get("ai_decision") or "").strip()
    if not dec:
        return False
    if dec.startswith("Отсечено Smart Pruning"):
        return False
    return True


def diff_against_algo(
    algo_results: List[Dict[str, Any]],
    llm_results: List[Dict[str, Any]],
    truth: Dict[str, str],
) -> Dict[str, Any]:
    """Сравнивает результаты режима с моделью против algo: исправлено / испорчено / без изменений."""
    algo_by_vor = {str(r["vor"]): r for r in algo_results if r.get("vor") is not None}
    llm_by_vor = {str(r["vor"]): r for r in llm_results if r.get("vor") is not None}

    fixed_items: List[Dict[str, Any]] = []
    broken_items: List[Dict[str, Any]] = []
    unchanged_count = 0
    disputed_sent = 0
    disputed_correct = 0

    for vn, algo_r in algo_by_vor.items():
        llm_r = llm_by_vor.get(vn)
        if llm_r is None:
            continue
        t = truth.get(vn)
        a_lsr = str(algo_r["lsr"]).strip() if algo_r.get("lsr") not in (None, "") else None
        l_lsr = str(llm_r["lsr"]).strip() if llm_r.get("lsr") not in (None, "") else None
        a_st = _row_status(a_lsr, t)
        l_st = _row_status(l_lsr, t)

        if _was_sent_to_llm(llm_r):
            disputed_sent += 1
            if l_st == "correct":
                disputed_correct += 1

        vor_name = llm_r.get("vor_name") or (
            getattr(llm_r.get("vor_item"), "name", "") if llm_r.get("vor_item") is not None else ""
        ) or algo_r.get("vor_name") or (
            getattr(algo_r.get("vor_item"), "name", "") if algo_r.get("vor_item") is not None else ""
        )

        item_info = {
            "vor": vn,
            "vor_name": str(vor_name)[:180],
            "algo_lsr": a_lsr,
            "llm_lsr": l_lsr,
            "truth_lsr": t,
            "algo_status": a_st,
            "llm_status": l_st,
            "ai_decision": str(llm_r.get("ai_decision") or ""),
            "ai_reason": str(llm_r.get("ai_reason") or "")[:200],
        }

        if a_st in ("no_pair", "wrong") and l_st == "correct":
            fixed_items.append(item_info)
        elif a_st == "correct" and l_st in ("wrong", "no_pair"):
            broken_items.append(item_info)
        else:
            unchanged_count += 1

    return {
        "fixed_count": len(fixed_items),
        "broken_count": len(broken_items),
        "unchanged_count": unchanged_count,
        "disputed_sent_to_llm": disputed_sent,
        "disputed_resolved_correctly": disputed_correct,
        "fixed_items": fixed_items,
        "broken_items": broken_items,
    }


class _TimingClient:
    """Потокобезопасная обёртка над клиентом LLM для замера длительности каждого вызова и таймаутов."""

    def __init__(self, inner: Any):
        self.inner = inner
        self.provider = getattr(inner, "provider", "unknown")
        self.model = getattr(inner, "model", "")
        self.latencies_s: List[float] = []
        self.timeouts: int = 0
        self.errors: int = 0
        self._lock = threading.Lock()

    @property
    def total_input_tokens(self) -> int:
        return int(getattr(self.inner, "total_input_tokens", 0) or 0)

    @property
    def total_output_tokens(self) -> int:
        return int(getattr(self.inner, "total_output_tokens", 0) or 0)

    def ask(self, system: str, user: str) -> str:
        t0 = time.perf_counter()
        try:
            ans = self.inner.ask(system, user)
            dt_s = time.perf_counter() - t0
            with self._lock:
                self.latencies_s.append(dt_s)
            return ans
        except Exception as exc:
            dt_s = time.perf_counter() - t0
            msg = f"{type(exc).__name__}: {exc}".lower()
            is_to = "timeout" in msg or "timed out" in msg
            with self._lock:
                self.latencies_s.append(dt_s)
                self.errors += 1
                if is_to:
                    self.timeouts += 1
            raise


def _unload_ollama_model(base_url: str, model: str) -> None:
    """Выгружает модель из памяти Ollama (keep_alive=0), чтобы честно замерить холодный старт."""
    ollama_root = base_url.rstrip("/")
    if ollama_root.endswith("/v1"):
        ollama_root = ollama_root[:-3]
    url = f"{ollama_root}/api/generate"
    payload = json.dumps({"model": model, "keep_alive": 0}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15.0):
            pass
    except Exception:
        pass


def _get_ollama_ps() -> str:
    try:
        out = subprocess.check_output(["ollama", "ps"], stderr=subprocess.DEVNULL, text=True, timeout=5)
        return out.strip()
    except Exception:
        return ""


def _collect_hardware_info() -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "processor": platform.processor(),
    }
    if os.name == "nt":
        try:
            ps_cmd = (
                "$cpu = (Get-CimInstance Win32_Processor | Select-Object -First 1); "
                "$ram = (Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory; "
                "$gpu = (Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name) -join '; '; "
                "Write-Output ($cpu.Name + '|' + $cpu.NumberOfCores + '|' + $cpu.NumberOfLogicalProcessors + '|' + $ram + '|' + $gpu)"
            )
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=10,
            ).strip()
            parts = out.split("|")
            if len(parts) >= 5:
                info["cpu_name"] = parts[0].strip()
                info["cpu_cores"] = int(parts[1]) if parts[1].isdigit() else parts[1]
                info["cpu_threads"] = int(parts[2]) if parts[2].isdigit() else parts[2]
                info["ram_gb"] = round(int(parts[3]) / (1024 ** 3), 2) if parts[3].isdigit() else parts[3]
                info["gpu"] = parts[4].strip()
        except Exception:
            pass
    try:
        ov = subprocess.check_output(["ollama", "--version"], stderr=subprocess.STDOUT, text=True, timeout=5).strip()
        info["ollama_version"] = ov
    except Exception:
        info["ollama_version"] = "unavailable"
    return info


def _build_client(mode: str, env_path: Optional[Path], local_base_url: Optional[str], local_model: Optional[str]) -> _TimingClient:
    if mode == "hybrid":
        api_key, folder_id, model = load_yandex_credentials(env_path=env_path)
        inner = llm_resolver.make_client("yandex", api_key=api_key, folder_id=folder_id, model=model)
        return _TimingClient(inner)
    if mode in ("hybrid_local", "hybrid_local_3b"):
        url = (local_base_url or os.environ.get("LOCAL_LLM_BASE_URL") or "http://localhost:11434/v1").rstrip("/")
        default_m = "qwen2.5:3b" if mode == "hybrid_local_3b" else (os.environ.get("LOCAL_LLM_MODEL") or "qwen2.5:7b-instruct")
        model = (local_model or default_m).strip()
        inner = llm_resolver.make_client("local", base_url=url, model=model)
        return _TimingClient(inner)
    raise ValueError(f"Режим {mode} не использует LLM-клиент")


def run_single(
    pair_name: str,
    vor_path: Path,
    lsr_path: Path,
    mode: str,
    env_path: Optional[Path] = ROOT / ".env",
    local_base_url: Optional[str] = None,
    local_model: Optional[str] = None,
    algo_baseline_results: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Выполняет один прогон указанного режима на одной паре с раздельными замерами времени."""
    t_parse0 = time.perf_counter()
    vor_raw = parse_vor(str(vor_path))
    lsr_raw = parse_lsr(str(lsr_path))
    parse_s = time.perf_counter() - t_parse0

    vor_clean, truth, has_truth = extract_truth_and_clean_vor(vor_raw, lsr_raw)

    t_algo0 = time.perf_counter()
    algo_res = match.match(vor_clean, lsr_raw, thr=DEFAULT_THR, min_text_threshold=DEFAULT_MIN_TEXT_THR)
    algo_s = time.perf_counter() - t_algo0

    llm_total_s = 0.0
    llm_call_latencies: List[float] = []
    llm_stats: Dict[str, Any] = {}
    timeouts = 0
    final_res = algo_res

    if mode != "algo":
        client = _build_client(mode, env_path=env_path, local_base_url=local_base_url, local_model=local_model)
        fd, tmp_cache = tempfile.mkstemp(prefix="measure_modes_cache_", suffix=".json")
        os.close(fd)
        try:
            os.unlink(tmp_cache)
        except OSError:
            pass
        try:
            t_llm0 = time.perf_counter()
            final_res, llm_stats = llm_resolver.resolve(
                [dict(r) for r in algo_res],
                vor_clean,
                lsr_raw,
                client,
                mode="arbitration",
                weak_text=DEFAULT_WEAK_TEXT,
                top_k=DEFAULT_TOP_K,
                min_conf=DEFAULT_MIN_CONF,
                prune_threshold=DEFAULT_PRUNE_THR,
                max_workers=DEFAULT_MAX_WORKERS,
                cache_path=tmp_cache,
                verbose=False,
            )
            llm_total_s = time.perf_counter() - t_llm0
            llm_call_latencies = list(client.latencies_s)
            timeouts = client.timeouts
        finally:
            if os.path.exists(tmp_cache):
                try:
                    os.unlink(tmp_cache)
                except OSError:
                    pass

    total_s = parse_s + algo_s + llm_total_s
    metrics = evaluate_predictions(final_res, truth=truth, has_truth=has_truth)

    in_tok = int(llm_stats.get("input_tokens", 0) or 0)
    out_tok = int(llm_stats.get("output_tokens", 0) or 0)
    tot_tok = in_tok + out_tok
    if mode == "hybrid":
        cost_rub = round(
            (in_tok / 1000.0) * YANDEX_FLASH_INPUT_RUB_PER_1K
            + (out_tok / 1000.0) * YANDEX_FLASH_OUTPUT_RUB_PER_1K,
            4,
        )
    else:
        cost_rub = 0.0

    calls_ok = int(llm_stats.get("calls", 0) or 0)
    errors = int(llm_stats.get("errors", 0) or 0)
    invalid = int(llm_stats.get("invalid", 0) or 0)
    disputed_sent = int(llm_stats.get("ambiguities_checked", 0) or 0)
    pruned = int(llm_stats.get("pruned", 0) or 0)

    diff_info: Optional[Dict[str, Any]] = None
    if mode != "algo" and has_truth:
        base_res = algo_baseline_results if algo_baseline_results is not None else algo_res
        diff_info = diff_against_algo(base_res, final_res, truth)

    record: Dict[str, Any] = {
        "pair": pair_name,
        "mode": mode,
        "total_vor": metrics["total_vor"],
        "total_lsr": len(lsr_raw),
        "has_truth": has_truth,
        "truth_count": metrics["truth_count"],
        "correct": metrics["correct"],
        "wrong": metrics["wrong"],
        "no_pair": metrics["no_pair"],
        "review": metrics["review"],
        "timing": {
            "parse_s": round(parse_s, 4),
            "algo_s": round(algo_s, 4),
            "llm_total_s": round(llm_total_s, 4),
            "llm_call_median_s": round(percentile(llm_call_latencies, 50), 4),
            "llm_call_p95_s": round(percentile(llm_call_latencies, 95), 4),
            "llm_first_call_s": round(llm_call_latencies[0], 4) if llm_call_latencies else 0.0,
            "total_s": round(total_s, 4),
            "call_latencies_s": [round(x, 4) for x in llm_call_latencies],
        },
        "llm": {
            "calls_total": calls_ok + errors,
            "calls_ok": calls_ok,
            "errors": errors,
            "timeouts": timeouts,
            "invalid": invalid,
            "no_answer": errors + invalid,
            "disputed_sent": disputed_sent,
            "pruned": pruned,
            "confirmed": int(llm_stats.get("confirmed", 0) or 0),
            "reassigned": int(llm_stats.get("reassigned", 0) or 0),
            "accepted": int(llm_stats.get("accepted", 0) or 0),
            "rejected": int(llm_stats.get("rejected", 0) or 0),
            "unverified": int(llm_stats.get("unverified", 0) or 0),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "total_tokens": tot_tok,
            "cost_rub": cost_rub,
        },
        "per_100": project_per_100(metrics["total_vor"], total_s, cost_rub),
        "diff_vs_algo": diff_info,
    }
    return record, final_res


def aggregate_runs(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Агрегирует повторы одного режима на одной паре (медиана и min–max)."""
    if not runs:
        return {}
    first = runs[0]
    all_latencies: List[float] = []
    for r in runs:
        all_latencies.extend(r["timing"]["call_latencies_s"])

    agg: Dict[str, Any] = {
        "pair": first["pair"],
        "mode": first["mode"],
        "repeats": len(runs),
        "total_vor": first["total_vor"],
        "total_lsr": first["total_lsr"],
        "has_truth": first["has_truth"],
        "truth_count": first["truth_count"],
        "correct": summarize_series([r["correct"] for r in runs]),
        "wrong": summarize_series([r["wrong"] for r in runs]),
        "no_pair": summarize_series([r["no_pair"] for r in runs]),
        "review": summarize_series([r["review"] for r in runs]),
        "timing": {
            "parse_s": summarize_series([r["timing"]["parse_s"] for r in runs]),
            "algo_s": summarize_series([r["timing"]["algo_s"] for r in runs]),
            "llm_total_s": summarize_series([r["timing"]["llm_total_s"] for r in runs]),
            "llm_call_median_s": round(percentile(all_latencies, 50), 4),
            "llm_call_p95_s": round(percentile(all_latencies, 95), 4),
            "total_s": summarize_series([r["timing"]["total_s"] for r in runs]),
        },
        "llm": {
            "calls_total": summarize_series([r["llm"]["calls_total"] for r in runs]),
            "disputed_sent": summarize_series([r["llm"]["disputed_sent"] for r in runs]),
            "no_answer": summarize_series([r["llm"]["no_answer"] for r in runs]),
            "timeouts": summarize_series([r["llm"]["timeouts"] for r in runs]),
            "input_tokens": summarize_series([r["llm"]["input_tokens"] for r in runs]),
            "output_tokens": summarize_series([r["llm"]["output_tokens"] for r in runs]),
            "total_tokens": summarize_series([r["llm"]["total_tokens"] for r in runs]),
            "cost_rub": summarize_series([r["llm"]["cost_rub"] for r in runs]),
        },
    }
    med_total_s = agg["timing"]["total_s"]["median"] or 0.0
    med_cost = agg["llm"]["cost_rub"]["median"] or 0.0
    agg["per_100"] = project_per_100(first["total_vor"], med_total_s, med_cost)

    diffs = [r["diff_vs_algo"] for r in runs if r.get("diff_vs_algo") is not None]
    if diffs:
        agg["diff_vs_algo"] = {
            "fixed_count": summarize_series([d["fixed_count"] for d in diffs]),
            "broken_count": summarize_series([d["broken_count"] for d in diffs]),
            "unchanged_count": summarize_series([d["unchanged_count"] for d in diffs]),
            "disputed_sent_to_llm": summarize_series([d["disputed_sent_to_llm"] for d in diffs]),
            "disputed_resolved_correctly": summarize_series([d["disputed_resolved_correctly"] for d in diffs]),
            "sample_run_fixed": diffs[0]["fixed_items"],
            "sample_run_broken": diffs[0]["broken_items"],
        }
    return agg


def _fmt_stat(s: Dict[str, Optional[float]], digits: int = 0) -> str:
    if not s or s.get("median") is None:
        return "—"
    med, mn, mx = s["median"], s["min"], s["max"]
    if digits == 0:
        if mn == mx:
            return f"{int(round(med))}"
        return f"{med:g} ({int(round(mn))}–{int(round(mx))})"
    if mn == mx:
        return f"{med:.{digits}f}"
    return f"{med:.{digits}f} ({mn:.{digits}f}–{mx:.{digits}f})"


def print_tables(report: Dict[str, Any]) -> None:
    """Печатает сводные таблицы по качеству, времени, стоимости и вкладу моделей."""
    meta = report.get("meta", {})
    print(f"\n=== Замер режимов СверкаСмет | commit={meta.get('commit')} | Python={meta.get('python')} ===")
    print("Статус режимов:")
    for mode, info in report.get("modes_status", {}).items():
        if info.get("available"):
            print(f"  - {mode}: измерено ({info.get('model')})")
        else:
            print(f"  - {mode}: не измерено ({info.get('reason')})")

    aggs: List[Dict[str, Any]] = report.get("summary", [])

    print("\n--- Таблица 1. Качество (медиана и разброс min–max) ---")
    print(f"{'Пара':<26} | {'Режим':<15} | {'ВОР':>3} | {'Повт':>4} | {'Верно':<13} | {'Неверно':<11} | {'Без пары':<11} | {'На пров.':<11} | {'Не отв.':<9}")
    print("-" * 124)
    for a in aggs:
        print(
            f"{a['pair']:<26} | {a['mode']:<15} | {a['total_vor']:>3} | {a['repeats']:>4} | "
            f"{_fmt_stat(a['correct']):<13} | {_fmt_stat(a['wrong']):<11} | "
            f"{_fmt_stat(a['no_pair']):<11} | {_fmt_stat(a['review']):<11} | "
            f"{_fmt_stat(a['llm']['no_answer']):<9}"
        )

    print("\n--- Таблица 2. Время по этапам (сек., медиана и разброс) ---")
    print(f"{'Пара':<26} | {'Режим':<15} | {'Парсинг':<15} | {'Алгоритм':<15} | {'ИИ всего':<17} | {'ИИ мед/p95':<13} | {'Итого':<17} | {'На 100 поз':>10}")
    print("-" * 145)
    for a in aggs:
        t = a["timing"]
        med_p95 = f"{t['llm_call_median_s']:.2f}/{t['llm_call_p95_s']:.2f}" if a["mode"] != "algo" else "—"
        print(
            f"{a['pair']:<26} | {a['mode']:<15} | "
            f"{_fmt_stat(t['parse_s'], 2):<15} | {_fmt_stat(t['algo_s'], 2):<15} | "
            f"{_fmt_stat(t['llm_total_s'], 2):<17} | {med_p95:<13} | "
            f"{_fmt_stat(t['total_s'], 2):<17} | {a['per_100']['time_per_100_s']:>9.2f}с"
        )

    print("\n--- Таблица 3. Обращения, токены и стоимость ---")
    print(f"{'Пара':<26} | {'Режим':<15} | {'Спорных':<9} | {'Запросов':<10} | {'Вход ток.':<12} | {'Выход ток.':<11} | {'Стоим., ₽':<12} | {'₽ / 100 поз':>11}")
    print("-" * 124)
    for a in aggs:
        if a["mode"] == "algo":
            continue
        l = a["llm"]
        print(
            f"{a['pair']:<26} | {a['mode']:<15} | "
            f"{_fmt_stat(l['disputed_sent']):<9} | {_fmt_stat(l['calls_total']):<10} | "
            f"{_fmt_stat(l['input_tokens']):<12} | {_fmt_stat(l['output_tokens']):<11} | "
            f"{_fmt_stat(l['cost_rub'], 3):<12} | {a['per_100']['cost_per_100_rub']:>10.3f}₽"
        )

    print("\n--- Таблица 4. Исправлено / Испорчено относительно algo (пары с эталоном) ---")
    print(f"{'Пара':<26} | {'Режим':<15} | {'Исправлено':<12} | {'Испорчено':<11} | {'Без изм.':<10} | {'Спорных->верно':<18}")
    print("-" * 105)
    for a in aggs:
        d = a.get("diff_vs_algo")
        if not d:
            continue
        disp = f"{_fmt_stat(d['disputed_resolved_correctly'])} / {_fmt_stat(d['disputed_sent_to_llm'])}"
        print(
            f"{a['pair']:<26} | {a['mode']:<15} | "
            f"{_fmt_stat(d['fixed_count']):<12} | {_fmt_stat(d['broken_count']):<11} | "
            f"{_fmt_stat(d['unchanged_count']):<10} | {disp:<18}"
        )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Замер режимов algo / hybrid / hybrid_local (Задание 13)")
    parser.add_argument(
        "--modes",
        nargs="+",
        default=["algo", "hybrid", "hybrid_local"],
        choices=["algo", "hybrid", "hybrid_local", "hybrid_local_3b"],
        help="Какие режимы прогнать",
    )
    parser.add_argument("--repeats", type=int, default=3, help="Число повторов на каждую пару (по умолчанию 3)")
    parser.add_argument("--pairs", nargs="*", default=None, help="Подстроки названий пар для фильтрации")
    parser.add_argument("--no-cold", action="store_true", help="Не делать отдельный холодный замер Ollama")
    parser.add_argument("--out-json", default=None, help="Путь сохранения JSON (по умолчанию results/modes_<дата>.json)")
    parser.add_argument("--print-from-json", default=None, help="Только напечатать таблицы из сохранённого JSON")
    args = parser.parse_args(argv)

    if args.print_from_json:
        p = Path(args.print_from_json)
        data = json.loads(p.read_text(encoding="utf-8"))
        print_tables(data)
        return 0

    selected_pairs: List[Tuple[str, Path, Path]] = []
    for name, vp, lp in PAIRS:
        if args.pairs and not any(sub.lower() in name.lower() for sub in args.pairs):
            continue
        if not vp.exists() or not lp.exists():
            print(f"[SKIP] {name}: файл не найден ({vp.name})")
            continue
        selected_pairs.append((name, vp, lp))

    modes_status: Dict[str, Dict[str, Any]] = {}
    for m in args.modes:
        modes_status[m] = check_mode_availability(m)

    hw = _collect_hardware_info()
    report: Dict[str, Any] = {
        "meta": {
            "date": dt.date.today().isoformat(),
            "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
            "commit": get_git_short_hash(),
            "python": platform.python_version(),
            "hardware": hw,
            "defaults": {
                "thr": DEFAULT_THR,
                "min_text_threshold": DEFAULT_MIN_TEXT_THR,
                "top_k": DEFAULT_TOP_K,
                "weak_text": DEFAULT_WEAK_TEXT,
                "min_conf": DEFAULT_MIN_CONF,
                "prune_threshold": DEFAULT_PRUNE_THR,
                "max_workers": DEFAULT_MAX_WORKERS,
                "ENABLE_RULE_UNIT_PRIORITY": getattr(match, "ENABLE_RULE_UNIT_PRIORITY", None),
                "ENABLE_RULE_CODE_NOTE": getattr(match, "ENABLE_RULE_CODE_NOTE", None),
                "ENABLE_RULE_WORK_VS_MATERIAL": getattr(match, "ENABLE_RULE_WORK_VS_MATERIAL", None),
            },
            "pricing": {
                "yandex_flash_input_rub_per_1k": YANDEX_FLASH_INPUT_RUB_PER_1K,
                "yandex_flash_output_rub_per_1k": YANDEX_FLASH_OUTPUT_RUB_PER_1K,
                "source": "https://yandex.cloud/ru/docs/ai-studio/pricing",
                "checked_date": "2026-12-15",
            },
            "repeats": args.repeats,
        },
        "modes_status": modes_status,
        "cold_runs": {},
        "runs": [],
        "summary": [],
    }

    # Базовый прогон algo (заодно сохраняем результаты для diff_vs_algo)
    algo_baselines: Dict[str, List[Dict[str, Any]]] = {}

    for mode in args.modes:
        st = modes_status[mode]
        if not st["available"]:
            print(f"[NOT MEASURED] {mode}: {st['reason']}")
            continue

        # Отдельный холодный прогон для локальной модели на первой паре
        if mode in ("hybrid_local", "hybrid_local_3b") and not args.no_cold and selected_pairs:
            local_url = (os.environ.get("LOCAL_LLM_BASE_URL") or "http://localhost:11434/v1").rstrip("/")
            cold_pair_name, cold_vp, cold_lp = selected_pairs[0]
            print(f"\n[COLD] {mode} ({st['model']}) на паре «{cold_pair_name}»...", flush=True)
            _unload_ollama_model(local_url, st["model"])
            time.sleep(1.0)
            cold_rec, _ = run_single(
                cold_pair_name,
                cold_vp,
                cold_lp,
                mode=mode,
                local_model=st["model"],
                algo_baseline_results=algo_baselines.get(cold_pair_name),
            )
            cold_rec["ollama_ps"] = _get_ollama_ps()
            report["cold_runs"][mode] = cold_rec
            print(
                f"  cold total={cold_rec['timing']['total_s']:.2f}s, "
                f"first_call={cold_rec['timing']['llm_first_call_s']:.2f}s, "
                f"llm_total={cold_rec['timing']['llm_total_s']:.2f}s",
                flush=True,
            )

        for pair_name, vp, lp in selected_pairs:
            pair_runs: List[Dict[str, Any]] = []
            for rep in range(1, args.repeats + 1):
                print(f"[{mode}] {pair_name} (прогон {rep}/{args.repeats})...", end=" ", flush=True)
                rec, final_res = run_single(
                    pair_name,
                    vp,
                    lp,
                    mode=mode,
                    local_model=st["model"] if mode in ("hybrid_local", "hybrid_local_3b") else None,
                    algo_baseline_results=algo_baselines.get(pair_name),
                )
                rec["repeat"] = rep
                if mode == "algo" and rep == 1:
                    algo_baselines[pair_name] = final_res
                pair_runs.append(rec)
                report["runs"].append(rec)
                print(
                    f"total={rec['timing']['total_s']:.2f}s, "
                    f"ok={rec['correct']}, wrong={rec['wrong']}, np={rec['no_pair']}, "
                    f"calls={rec['llm']['calls_total']}, cost={rec['llm']['cost_rub']:.3f}₽",
                    flush=True,
                )
            report["summary"].append(aggregate_runs(pair_runs))

    out_path = (
        Path(args.out_json)
        if args.out_json
        else (ROOT / "results" / f"modes_{dt.date.today().isoformat()}.json")
    )
    if not out_path.is_absolute():
        out_path = ROOT / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nРезультаты сохранены: {out_path}")
    print_tables(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
