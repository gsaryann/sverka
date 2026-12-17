"""Модуль сопоставления и арбитража спорных позиций с помощью Алисы (Yandex AI Studio).

Реализует двухуровневую гибридную архитектуру:
1. Уровень 1: SmartMatcher выполняет детерминированное сопоставление и выявляет неоднозначности.
2. Уровень 2: Алиса привлекается в качестве эксперта-арбитра для разрешения коллизий:
   - конкуренция близких кандидатов-двойников;
   - скрытые расхождения характеристик (сечения, диаметры, марки);
   - скачки объёмов при схожем тексте;
   - сопоставление позиций со слабым текстовым сходством.
"""
import os
import re
import json
import logging
import time
import math
import copy
import tempfile
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple, Callable

_env_path = Path(__file__).resolve().parent.parent / ".env"
if _env_path.exists():
    try:
        from dotenv import load_dotenv
        load_dotenv(_env_path)
    except Exception:
        for _line in _env_path.read_text(encoding="utf-8").splitlines():
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip().strip("'\""))

try:
    import openai
except (ImportError, ModuleNotFoundError):
    openai = None

from parsers import Item, normalize_text
from match import (
    similarity,
    evaluate_pair,
    apply_formulation_warnings,
    classify_lsr_code,
    is_vor_work_item,
)
from units import to_base

logger = logging.getLogger(__name__)

# ==============================================================================
# Защитные правила применения ответов ИИ-арбитра (Задание 15)
# Применяются ПОСЛЕ получения ответа модели (кэш хранит сырой ответ без изменений).
# ==============================================================================
ENABLE_GUARD_WORK_TO_MATERIAL: bool = True   # Правило 1: работа ВОР не переназначается на материал (ФСБЦ/ФССЦ/ТЦ/ТСЦ)
ENABLE_GUARD_NO_OVERRIDE_ALGO: bool = True   # Правило 2: модель только спасает «без пары», не перебивает пару алгоритма

_EXTRA_EARTHWORK_VERBS = {
    "планировка", "срезка", "валка", "трелевка", "корчевка",
    "отсыпка", "дробление", "фрезерование",
}


def is_guard_work_item(name: str) -> bool:
    """Проверяет, начинается ли позиция ВОР с глагола работы (включая земляные/подготовительные работы)."""
    if is_vor_work_item(name):
        return True
    norm = normalize_text(name)
    if not norm:
        return False
    return norm.split()[0] in _EXTRA_EARTHWORK_VERBS

WORK_PREFIXES = (
    "монтаж", "установка", "демонтаж", "прокладка", "подключение",
    "затягивание", "подвешивание", "разборка", "врезка", "окраска", "сборка", "устройство"
)


def is_work_item(name: str) -> bool:
    """Определяет, описывает ли позиция работу (монтаж, прокладка и т.д.)."""
    return (name or "").strip().lower().startswith(WORK_PREFIXES)


def is_work_item_lsr(item) -> bool:
    """Определяет, относится ли расценка ЛСР к работам (ГЭСН, ФЕР, ТЕР)."""
    code = (getattr(item, "code", "") or "").upper().strip()
    return code.startswith(("ГЭСН", "ФЕР", "ТЕР", "ТЭР", "ЕПР"))


def rank_candidates_for_item(v: Item, i: int, candidate_indices: List[int], lsr: List[Item],
                             sim_matrix, top_k: int = 5) -> List[int]:
    """Формирует ранжированный список кандидатов с учетом типа позиции, размерностей и объемов."""
    dim_v, q_v = to_base(v.qty, v.unit)
    is_v_work = is_work_item(v.name)

    scored = []
    for j in candidate_indices:
        l = lsr[j]
        is_l_work = is_work_item_lsr(l)
        s = float(sim_matrix[i, j])

        # Доменный приоритет соответствия типов позиций:
        if is_v_work:
            if is_l_work:
                s += 0.50  # приоритет работам по расценкам ГЭСН/ФЕР
            else:
                s -= 0.50
        else:
            if not is_l_work:
                s += 0.20  # приоритет материалам для позиций материалов
            else:
                s -= 0.30

        # Бонус за совместимость единиц измерения и объемов:
        dim_l, q_l = to_base(l.qty, l.unit)
        if dim_v is not None and dim_l is not None:
            if dim_v == dim_l:
                s += 0.20
                if q_v is not None and q_l is not None:
                    ratio = q_v / q_l if q_l > 0 else 0
                    if 0.9 <= ratio <= 1.1:
                        s += 0.30
                    elif 0.5 <= ratio <= 2.0:
                        s += 0.10
            else:
                s -= 0.20

        scored.append((j, s))

    scored.sort(key=lambda x: -x[1])
    return [j for j, _ in scored[:top_k]]

DEFAULT_FOLDER = ""
DEFAULT_MODEL = "aliceai-llm-flash/latest"
BASE_URL = "https://ai.api.cloud.yandex.net/v1"

SYSTEM_PROMPT_ARBITRATION = (
    "Ты ведущий инженер-эксперт по сметному аудиту и ценообразованию в строительстве. "
    "Твоя задача — арбитраж спорных и неоднозначных позиций между Ведомостью объёмов работ (ВОР) "
    "и Локальным сметным расчётом (ЛСР).\n\n"
    "Тебе передают позицию ВОР, предварительный выбор алгоритма сопоставления, выявленное противоречие "
    "(конкуренция двойников, расхождение объёма, различие характеристик или разделов) и список кандидатов сметы.\n\n"
    "Ты должен принять одно из трёх экспертных решений (action):\n"
    "1. 'CONFIRM' — подтвердить текущего кандидата алгоритма (если расхождение допустимо, является проектной неточностью или обусловлено сметными нормативами);\n"
    "2. 'REASSIGN' — переназначить на другого кандидата из списка (укажи 'candidate': <номер 1..K>), если он точнее соответствует технологии, разделу или характеристикам;\n"
    "3. 'REJECT' — отклонить все варианты ('candidate': null), если ни один кандидат технологически не соответствует работе.\n\n"
    "Отвечай СТРОГО в формате JSON:\n"
    '{"action": "CONFIRM"|"REASSIGN"|"REJECT", "candidate": <номер 1..K или null>, "confidence": <0.0..1.0>, "reason": "<краткое экспертное обоснование>"}'
)

SYSTEM_PROMPT_LEGACY = (
    "Ты помощник инженера-сметчика. Тебе дают позицию из ведомости объёмов работ (ВОР) и "
    "пронумерованные строки из локального сметного расчёта (ЛСР). Выбери строку ЛСР, которая "
    "технологически описывает ту же работу или материал. В смете часто используются обобщённые "
    "нормативные названия (например «Прибор или аппарат»), а в ВОР - конкретные названия. "
    "Единицы могут отличаться масштабом (м2 и 100 м2) - это не мешает совпадению. "
    "Если ни одна строка уверенно не подходит, укажи candidate: null. Ничего не выдумывай. "
    "Отвечай ТОЛЬКО в формате JSON: "
    '{"candidate": <номер или null>, "confidence": <0..1>, "reason": "<краткое объяснение>"}'
)


class YandexClient:
    """Простой клиент для работы с Алисой через официальную библиотеку openai."""

    def __init__(self, api_key: Optional[str] = None, folder_id: Optional[str] = None, model: Optional[str] = None):
        self.api_key = (api_key or os.environ.get("YANDEX_API_KEY") or
                        os.environ.get("YANDEX_CLOUD_API_KEY") or "").strip()
        self.folder_id = (folder_id or os.environ.get("YANDEX_FOLDER_ID") or
                          os.environ.get("YANDEX_CLOUD_FOLDER") or DEFAULT_FOLDER).strip()
        model_name = (model or os.environ.get("YANDEX_MODEL") or
                      os.environ.get("YANDEX_CLOUD_MODEL") or DEFAULT_MODEL).strip()

        if openai is None:
            raise RuntimeError('Не установлена библиотека openai. Выполните: pip install openai python-dotenv')

        if not self.api_key or not self.folder_id:
            raise RuntimeError(
                "Не заданы ключ или каталог Yandex Cloud. Откройте файл .env в папке sverka и впишите:\n"
                "  YANDEX_API_KEY=ваш_ключ\n  YANDEX_FOLDER_ID=идентификатор_каталога"
            )

        self.model = f"gpt://{self.folder_id}/{model_name}" if not model_name.startswith("gpt://") else model_name
        self.provider = "yandex"

        self.client = openai.OpenAI(
            api_key=self.api_key,
            base_url=BASE_URL,
            project=self.folder_id,
        )
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self._tokens_lock = threading.Lock()

    def ask(self, system: str, user: str) -> str:
        """Отправляет запрос к модели Алисы."""
        try:
            resp = self.client.responses.create(
                model=self.model,
                temperature=0,
                instructions=system,
                input=user,
                max_output_tokens=1000,
            )
            usage = getattr(resp, "usage", None)
            if usage:
                inp = getattr(usage, "input_tokens", 0) or 0
                outp = getattr(usage, "output_tokens", 0) or 0
                with self._tokens_lock:
                    self.total_input_tokens += inp
                    self.total_output_tokens += outp
            if hasattr(resp, "output_text") and resp.output_text:
                return resp.output_text
            if hasattr(resp, "output") and resp.output:
                return resp.output[0].text
        except Exception:
            # Responses API может быть недоступен для конкретной модели;
            # пробуем совместимый Chat Completions интерфейс.
            pass

        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                temperature=0,
                max_tokens=1000,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user}
                ]
            )
        except Exception:
            logger.exception("Оба интерфейса Yandex AI завершились ошибкой")
            raise
        usage = getattr(resp, "usage", None)
        if usage:
            inp = getattr(usage, "prompt_tokens", 0) or 0
            outp = getattr(usage, "completion_tokens", 0) or 0
            with self._tokens_lock:
                self.total_input_tokens += inp
                self.total_output_tokens += outp
        return resp.choices[0].message.content


class LocalClient:
    """Клиент для работы с локальной моделью через Ollama (OpenAI-совместимый Chat Completions API)."""

    def __init__(self, base_url: Optional[str] = None, model: Optional[str] = None, timeout: Optional[float] = None):
        self.provider: str = "local"
        self.base_url: str = (base_url or os.environ.get("LOCAL_LLM_BASE_URL") or "http://localhost:11434/v1").rstrip("/")
        self.model: str = (model or os.environ.get("LOCAL_LLM_MODEL") or "qwen2.5:7b-instruct").strip()
        self.timeout: float = float(timeout) if timeout is not None else float(os.environ.get("LOCAL_LLM_TIMEOUT") or 120.0)
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0
        self._tokens_lock = threading.Lock()

        try:
            import openai as _openai
        except (ImportError, ModuleNotFoundError):
            _openai = None

        if _openai is None or not hasattr(_openai, "OpenAI"):
            raise RuntimeError("Не установлена библиотека openai. Выполните: pip install openai python-dotenv")

        self.client = _openai.OpenAI(
            base_url=self.base_url,
            api_key="ollama",
            timeout=self.timeout
        )

    def ask(self, system: str, user: str) -> str:
        """Отправляет запрос к локальной модели через Chat Completions API."""
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                temperature=0,
                max_tokens=1000,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user}
                ],
                timeout=self.timeout
            )
        except Exception:
            logger.exception("Ошибка запроса к локальной модели Ollama")
            raise

        usage = getattr(resp, "usage", None)
        if usage:
            inp = getattr(usage, "prompt_tokens", 0) or 0
            outp = getattr(usage, "completion_tokens", 0) or 0
            with self._tokens_lock:
                self.total_input_tokens += inp
                self.total_output_tokens += outp
        return resp.choices[0].message.content


def make_client(provider: str = "yandex", **kwargs) -> Any:
    """Фабрика клиентов ИИ-арбитра (допустимые провайдеры: 'yandex', 'local')."""
    if provider == "yandex":
        return YandexClient(**kwargs)
    elif provider == "local":
        return LocalClient(**kwargs)
    else:
        raise ValueError(f"Неизвестный провайдер ИИ: '{provider}'. Допустимые: 'yandex', 'local'.")


def check_local_llm(base_url: Optional[str] = None, timeout: float = 5.0) -> Tuple[bool, str]:
    """Проверяет доступность сервера Ollama и наличие скачанной модели."""
    import urllib.request
    import urllib.error

    url = (base_url or os.environ.get("LOCAL_LLM_BASE_URL") or "http://localhost:11434/v1").rstrip("/")
    model = (os.environ.get("LOCAL_LLM_MODEL") or "qwen2.5:7b-instruct").strip()
    models_url = f"{url}/models"

    try:
        req = urllib.request.Request(models_url, headers={"User-Agent": "SverkaSmet/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        available_models = []
        for item in data.get("data", []):
            if isinstance(item, dict) and "id" in item:
                available_models.append(item["id"])
            elif isinstance(item, str):
                available_models.append(item)
        if not available_models and "models" in data:
            for item in data.get("models", []):
                if isinstance(item, dict) and "name" in item:
                    available_models.append(item["name"])

        found = any(m == model or m.startswith(f"{model}:") or model.startswith(f"{m}:") for m in available_models)
        if not found:
            return False, f"Модель '{model}' не найдена на сервере Ollama. Выполните: ollama pull {model}"
        return True, f"Локальная модель '{model}' готова к работе."
    except urllib.error.URLError as e:
        return False, f"Сервер Ollama не запущен или недоступен по адресу {url}. Запустите Ollama."
    except Exception as e:
        return False, f"Ошибка при обращении к серверу Ollama по адресу {url}: {e}"


def _fmt(item: Item) -> str:
    qty_str = f"{item.qty:g}" if item.qty is not None else "не указано"
    code_str = f"; шифр: {item.code}" if getattr(item, "code", "") else ""
    sec_str = f"; раздел: {item.section}" if getattr(item, "section", "") else ""
    return f"«{item.name}»; единица: {item.unit}; количество: {qty_str}{sec_str}{code_str}"


def build_prompt(v: Item, cands: List[Item], cur_cand: Optional[Item] = None,
                 conflict_reason: str = "", ambiguity_type: str = "") -> str:
    """Формирует объяснимый промпт для арбитража с контекстом разделов и коллизий."""
    lines = [f"Позиция ВОР: {_fmt(v)}", ""]
    if cur_cand is not None:
        lines.extend([
            f"Предварительный выбор алгоритма (Кандидат №1): {_fmt(cur_cand)}",
            f"Выявленная коллизия: {conflict_reason or 'Неоднозначность сопоставления'}",
            ""
        ])

    lines.append("Варианты расценок из сметы ЛСР:")
    for n, c in enumerate(cands, 1):
        lines.append(f"{n}. {_fmt(c)}")
    lines.append("")
    lines.append(
        "Какое экспертное решение принять? Подтвердить выбор алгоритма ('CONFIRM'), "
        "переназначить на другого кандидата ('REASSIGN') или отклонить ('REJECT')? "
        "Ответь строго JSON-объектом: {\"action\": \"CONFIRM\"|\"REASSIGN\"|\"REJECT\", \"candidate\": <1..K или null>, \"confidence\": <0..1>, \"reason\": \"<причина>\"}"
    )
    return "\n".join(lines)


def parse_answer(text: str, k: int):
    """Извлекает выбранный номер, уверенность, причину и действие."""
    if not text:
        return None

    # Извлечение JSON объекта с помощью JSONDecoder().raw_decode
    obj = None
    for m in re.finditer(r'\{', text):
        try:
            cand_obj, _ = json.JSONDecoder().raw_decode(text[m.start():])
            if isinstance(cand_obj, dict) and any(key in cand_obj for key in ("action", "candidate", "confidence")):
                obj = cand_obj
                break
        except Exception:
            continue

    if not isinstance(obj, dict):
        return None

    VALID_ACTIONS = {"CONFIRM", "REASSIGN", "REJECT"}
    raw_action = str(obj.get("action", "")).upper().strip()

    # candidate: строго целое число (не float, не bool)
    cand = obj.get("candidate")
    if cand is not None:
        if isinstance(cand, bool) or not isinstance(cand, int):
            return None
        if not (1 <= cand <= k):
            return None

    # confidence: строго число (не NaN, не bool), нормализация процентов
    conf_raw = obj.get("confidence")
    if conf_raw is None or isinstance(conf_raw, bool):
        return None
    try:
        conf = float(conf_raw)
    except (TypeError, ValueError):
        return None

    if math.isnan(conf) or math.isinf(conf):
        return None
    if conf > 1.0:
        if conf <= 100.0:
            conf = conf / 100.0
        else:
            return None
    if not (0.0 <= conf <= 1.0):
        return None

    conf = round(conf, 4)
    reason = str(obj.get("reason", ""))[:300]

    if raw_action in VALID_ACTIONS:
        action = raw_action
    elif not raw_action:
        # Для обратной совместимости со старыми записями кэша без поля action:
        if cand is None:
            action = "REJECT"
        else:
            action = "CONFIRM" if cand == 1 else "REASSIGN"
    else:
        # Неизвестное значение действия строго отклоняется как некорректное
        return None

    if action == "CONFIRM":
        cand = 1
    elif action == "REASSIGN":
        if cand is None:
            return None
    elif action == "REJECT":
        cand = None

    return cand, conf, reason, action


_CACHE_LOCK = threading.Lock()

class Cache:
    """Кэширует ответы Алисы в файл, чтобы не тратить запросы повторно (потокобезопасно и атомарно)."""
    def __init__(self, path="results/llm_cache.json"):
        self.path = Path(path)
        self.data: Dict[str, str] = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                self.data = {}

    def get(self, key):
        with _CACHE_LOCK:
            return self.data.get(key)

    def put(self, key, value):
        with _CACHE_LOCK:
            current_data = {}
            if self.path.exists():
                try:
                    current_data = json.loads(self.path.read_text(encoding="utf-8"))
                except Exception:
                    current_data = copy.deepcopy(self.data)
            current_data[key] = value
            self.data = current_data

            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_fd, tmp_path = tempfile.mkstemp(dir=str(self.path.parent), prefix="cache_", suffix=".tmp")
            with os.fdopen(tmp_fd, 'w', encoding='utf-8') as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, str(self.path))


def model_only_results(vor: List[Item], lsr: List[Item]) -> List[Dict[str, Any]]:
    """Начальное состояние для режима 'только модель'."""
    res = [dict(vor=v.num, lsr=None, cls="Нет в рассматриваемой смете", score=0.0, text_sim=0.0,
                explanation="", vor_item=v, lsr_item=None, vor_row=v.row, lsr_row=None,
                is_ambiguous=True, ambiguity_type="unmatched", conflict_reason="Режим прямой оценки моделью",
                competing_candidates=[]) for v in vor]
    res += [dict(vor=None, lsr=l.num, cls="Нет в ВОР", score=0.0, text_sim=0.0, explanation="",
                 vor_item=None, lsr_item=l, vor_row=None, lsr_row=l.row,
                 is_ambiguous=False, ambiguity_type=None, conflict_reason="",
                 competing_candidates=[]) for l in lsr]
    return res


def resolve(results: List[Dict[str, Any]], vor: List[Item], lsr: List[Item], client,
            mode: str = "arbitration",
            weak_text: float = 0.45, top_k: int = 5, min_conf: float = 0.5,
            prune_threshold: float = 0.20,
            max_workers: int = 5,
            cache_path: str = "results/llm_cache.json", verbose: bool = True,
            progress_callback: Optional[Callable[[int, int, Dict[str, Any]], None]] = None):
    """Арбитраж и уточнение спорных позиций с помощью Алисы.

    Режимы (mode):
    - 'arbitration': Двухуровневый гибрид (проверка коллизий, конкуренции и слабых пар).
    - 'weak_only': Базовый режим (обращение только при text_sim < weak_text или отсутствии пары).
    - 'model_only': Прямое сопоставление позиций моделью.
    """
    cache = Cache(cache_path)
    t0 = time.time()
    stats = {
        "calls": 0, "cache_hits": 0, "accepted": 0, "confirmed": 0,
        "reassigned": 0, "rejected": 0, "said_null": 0, "invalid": 0,
        "errors": 0, "ambiguities_checked": 0, "unverified": 0, "pruned": 0,
        "blocked_by_guard": 0, "blocked_work_to_material": 0, "blocked_override_algo": 0,
        "guard_events": [],
    }

    vi = {id(v): i for i, v in enumerate(vor)}
    li = {id(l): j for j, l in enumerate(lsr)}
    sim = similarity(vor, lsr)

    vor_by_num = {str(v.num): v for v in vor}
    lsr_by_num = {str(l.num): l for l in lsr}

    out = []
    for r in results:
        if r.get("vor_item") is None and r.get("vor") is None:
            continue
        r = dict(r)
        if r.get("vor_item") is None:
            r["vor_item"] = vor_by_num.get(str(r["vor"]))
        if r.get("lsr_item") is None and r.get("lsr") is not None:
            r["lsr_item"] = lsr_by_num.get(str(r["lsr"]))
        if r["vor_item"] is None:
            continue
        if "text_sim" not in r:
            r["text_sim"] = (float(sim[vi[id(r["vor_item"])], li[id(r["lsr_item"])]])
                             if r.get("lsr_item") is not None else 0.0)
        out.append(r)

    taken = {li[id(r["lsr_item"])]: r for r in out if r.get("lsr_item") is not None and r["cls"] != "Дубль"}
    free = [j for j in range(len(lsr)) if j not in taken]

    system_prompt = SYSTEM_PROMPT_ARBITRATION if mode == "arbitration" else SYSTEM_PROMPT_LEGACY

    tasks = []
    for r in out:
        v = r["vor_item"]
        i = vi[id(v)]
        cur_j = li[id(r["lsr_item"])] if r.get("lsr_item") is not None else None

        # Определение необходимости обращения к модели:
        unmatched = (r["cls"] == "Нет в рассматриваемой смете" and cur_j is None)
        weak = (cur_j is not None and r["cls"] != "Дубль" and float(r.get("text_sim", 1.0)) < weak_text)
        ambig = bool(mode == "arbitration" and r.get("is_ambiguous", False) and r["cls"] != "Дубль")

        if not (unmatched or weak or ambig):
            continue

        # Smart Pruning (Этап 1):
        # Если максимальное сходство со всей сметой < prune_threshold (0.20),
        # в смете гарантированно нет подходящей расценки. Не отправляем в модель заведомый отказ.
        # Для позиций работ не отсекаем, если в смете есть расценки-работы (ГЭСН/ФЕР с обобщенным названием).
        is_work_v = is_work_item(v.name)
        has_work_in_lsr = any(is_work_item_lsr(l) for l in lsr)
        max_sim_for_row = float(sim[i].max()) if len(lsr) > 0 else 0.0
        if max_sim_for_row < prune_threshold and mode != "model_only" and not (is_work_v and has_work_in_lsr):
            stats["pruned"] += 1
            if cur_j is None:
                r["explanation"] = f"В смете ЛСР нет подходящей расценки (макс. сходство {max_sim_for_row:.2f} < {prune_threshold:.2f})"
                r["ai_decision"] = "Отсечено Smart Pruning (<0.20)"
            else:
                r["cls"] = "Кандидат — требуется проверка"
                r["explanation"] = f"{r.get('explanation', '')}; Крайне низкое сходство со сметой ({max_sim_for_row:.2f} < {prune_threshold:.2f}) — требуется проверка".strip("; ")
                r["ai_decision"] = "Отсечено Smart Pruning (<0.20, на проверку)"
            continue

        stats["ambiguities_checked"] += 1

        # Формирование пула кандидатов с учетом предметной области (Smart Candidate Selection)
        slots_needed = top_k - (1 if cur_j is not None else 0)
        if is_work_v:
            # Для работ приоритетно ищем расценки ГЭСН/ФЕР среди свободных и альтернативных
            work_cands = [j for j in free if is_work_item_lsr(lsr[j]) and j != cur_j]
            if len(work_cands) < slots_needed:
                all_works = [j for j in range(len(lsr)) if is_work_item_lsr(lsr[j]) and j != cur_j]
                work_cands = list(dict.fromkeys(work_cands + all_works))
            pool = rank_candidates_for_item(v, i, work_cands, lsr, sim, top_k=slots_needed)
            if len(pool) < slots_needed:
                remaining = [j for j in free if j != cur_j and j not in pool]
                pool.extend(rank_candidates_for_item(v, i, remaining, lsr, sim, top_k=slots_needed - len(pool)))
        else:
            candidates_to_rank = [j for j in free if j != cur_j]
            pool = rank_candidates_for_item(v, i, candidates_to_rank, lsr, sim, top_k=slots_needed)

        cand_idx = ([cur_j] if cur_j is not None else []) + pool
        if not cand_idx:
            continue

        prompt = build_prompt(
            v=v,
            cands=[lsr[j] for j in cand_idx],
            cur_cand=lsr[cur_j] if cur_j is not None else None,
            conflict_reason=r.get("conflict_reason", ""),
            ambiguity_type=r.get("ambiguity_type", "")
        )

        provider_name = getattr(client, "provider", "yandex")
        model_name = getattr(client, "model", "")
        cache_key = hashlib.sha1(
            (provider_name + "\n" + model_name + "\n" + system_prompt + "\n" + prompt).encode("utf-8")
        ).hexdigest()

        tasks.append({
            "r": r,
            "v": v,
            "i": i,
            "cur_j": cur_j,
            "cand_idx": cand_idx,
            "prompt": prompt,
            "cache_key": cache_key,
            "weak": weak
        })

    # Сбор ответов: из кэша либо параллельными сетевыми запросами
    uncached = []
    responses = {}

    for t in tasks:
        cached_text = cache.get(t["cache_key"])
        if cached_text:
            stats["cache_hits"] += 1
            responses[t["cache_key"]] = cached_text
        else:
            uncached.append(t)

    total_tasks = len(tasks)
    cached_count = len(tasks) - len(uncached)
    if progress_callback and cached_count > 0:
        try:
            progress_callback(cached_count, total_tasks, {
                "message": f"Извлечено из кэша: {cached_count} из {total_tasks}"
            })
        except Exception:
            pass

    if uncached:
        def _fetch(t):
            try:
                res = client.ask(system_prompt, t["prompt"])
                return t["cache_key"], res, None, t
            except Exception as e:
                return t["cache_key"], None, e, t

        actual_workers = min(len(uncached), max_workers) if max_workers > 1 else 1
        with ThreadPoolExecutor(max_workers=actual_workers) as executor:
            fut_map = {executor.submit(_fetch, t): t for t in uncached}
            done_count = cached_count
            for fut in as_completed(fut_map):
                ck, ans, err, t = fut.result()
                done_count += 1
                if err:
                    stats["errors"] += 1
                    logger.error(
                        "ИИ не ответил для позиции ВОР №%s: %s",
                        t["v"].num, err,
                        exc_info=(type(err), err, err.__traceback__)
                    )
                    r = t["r"]
                    r["ai_decision"] = "Модель не ответила"
                    r["ai_reason"] = str(err)
                    note = f"Модель не ответила: {err}"
                    r["explanation"] = f"{r.get('explanation', '')}; {note}".strip("; ")
                    if verbose:
                        print(f"  Ошибка запроса к ИИ: {err}")
                elif ans:
                    stats["calls"] += 1
                    responses[ck] = ans
                    if parse_answer(ans, len(t["cand_idx"])) is not None:
                        cache.put(ck, ans)
                if progress_callback:
                    try:
                        progress_callback(done_count, total_tasks, {
                            "vor_num": str(t["v"].num),
                            "name": t["v"].name,
                            "error": bool(err)
                        })
                    except Exception:
                        pass

    # Применение экспертных решений арбитра с детерминированным разрешением коллизий
    evaluated_tasks = []
    for t in tasks:
        ans_text = responses.get(t["cache_key"])
        if not ans_text:
            continue

        parsed = parse_answer(ans_text, len(t["cand_idx"]))
        if not parsed:
            stats["invalid"] += 1
            r = t["r"]
            r["ai_decision"] = "Модель не ответила"
            r["ai_reason"] = "Некорректный формат ответа модели"
            note = "Модель не ответила: некорректный формат ответа"
            r["explanation"] = f"{r.get('explanation', '')}; {note}".strip("; ")
            continue

        pick, conf, reason, action = parsed
        t["pick"] = pick
        t["conf"] = conf
        t["reason"] = reason
        t["action"] = action
        t["new_j"] = t["cand_idx"][pick - 1] if pick is not None else None
        t["resolved"] = False
        evaluated_tasks.append(t)

    # Фаза 0: Защитные правила применения ответов модели (Задание 15)
    for t in evaluated_tasks:
        cur_j = t["cur_j"]
        new_j = t["new_j"]
        conf = t["conf"]
        reason = t["reason"]
        action = t["action"]
        r = t["r"]
        v = t["v"]

        # Правило 1: работа ВОР не переназначается/не привязывается к материалу (ФСБЦ/ФССЦ/ТЦ/ТСЦ)
        if (
            ENABLE_GUARD_WORK_TO_MATERIAL
            and conf >= min_conf
            and action != "REJECT"
            and new_j is not None
            and new_j != cur_j
            and is_guard_work_item(v.name)
            and classify_lsr_code(getattr(lsr[new_j], "code", "") or "") == "material"
        ):
            stats["blocked_by_guard"] += 1
            stats["blocked_work_to_material"] += 1
            proposed_num = str(lsr[new_j].num)
            stats["guard_events"].append({
                "vor": str(v.num),
                "rule": "work_to_material",
                "action": action,
                "algo_lsr": str(lsr[cur_j].num) if cur_j is not None else None,
                "proposed_lsr": proposed_num,
                "reason": reason,
            })
            r["ai_decision"] = "Отклонено защитой (работа не переназначается на материал)"
            r["ai_reason"] = reason
            note = f"Защита отклонила назначение материала ЛСР №{proposed_num} для работы (довод ИИ: {reason})"
            r["explanation"] = f"{r.get('explanation', '')}; {note}".strip("; ")
            if cur_j is not None:
                r["cls"] = "Кандидат — требуется проверка"
            t["resolved"] = True
            continue

        # Правило 2: модель только спасает позиции «без пары», не перебивает существующую пару алгоритма
        if (
            ENABLE_GUARD_NO_OVERRIDE_ALGO
            and cur_j is not None
            and conf >= min_conf
            and (action == "REJECT" or (action == "REASSIGN" and new_j != cur_j))
        ):
            stats["blocked_by_guard"] += 1
            stats["blocked_override_algo"] += 1
            proposed_num = str(lsr[new_j].num) if (action == "REASSIGN" and new_j is not None) else None
            stats["guard_events"].append({
                "vor": str(v.num),
                "rule": "no_override_algo",
                "action": action,
                "algo_lsr": str(lsr[cur_j].num),
                "proposed_lsr": proposed_num,
                "reason": reason,
            })
            r["cls"] = "Кандидат — требуется проверка"
            r["ai_decision"] = "Заблокировано защитой (сохранена пара алгоритма)"
            r["ai_reason"] = reason
            prop_txt = f"переназначить на ЛСР №{proposed_num}" if proposed_num else "отклонить пару"
            note = f"Защита сохранила выбор алгоритма (ИИ предлагал {prop_txt}: {reason})"
            r["explanation"] = f"{r.get('explanation', '')}; {note}".strip("; ")
            t["resolved"] = True

    # Фаза 1: Обработка явных отказов (REJECT) и низкой уверенности модели
    for t in evaluated_tasks:
        if t["resolved"]:
            continue
        cur_j = t["cur_j"]
        conf = t["conf"]
        reason = t["reason"]
        action = t["action"]
        r = t["r"]

        # Вариант A: Явный отказ с достаточной уверенностью (action == "REJECT" и conf >= min_conf)
        if action == "REJECT" and conf >= min_conf:
            stats["rejected"] += 1
            stats["said_null"] += 1
            if cur_j is not None:
                if cur_j not in free:
                    free.append(cur_j)
                taken.pop(cur_j, None)
                r.update(
                    lsr=None, lsr_item=None, lsr_row=None,
                    cls="Нет в рассматриваемой смете",
                    explanation=f"ИИ-арбитр отклонил совпадение ({reason})",
                    ai_decision="Отклонено ИИ",
                    ai_reason=reason
                )
            else:
                r["ai_decision"] = "Отклонено ИИ"
                r["ai_reason"] = reason
            t["resolved"] = True

        # Вариант B: Низкая уверенность модели (conf < min_conf) или отказ с низкой уверенностью
        elif conf < min_conf or t["pick"] is None or action == "REJECT":
            stats["unverified"] += 1
            # Единое детерминированное поведение:
            # Если у SmartMatcher была исходная пара (cur_j is not None), мы её сохраняем
            # как непроверенную для ручного решения сметчика (BPMN human-in-the-loop).
            # В статистике rejected НЕ увеличивается, said_null НЕ увеличивается.
            if cur_j is not None:
                r["cls"] = "Кандидат — требуется проверка"
                expl_note = (f"Низкая уверенность ИИ ({conf:.2f}): {reason}"
                             if conf < min_conf else f"ИИ не подтвердил пару: {reason}")
                r["explanation"] = f"{r.get('explanation', '')}; {expl_note}".strip("; ")
                r["ai_decision"] = "Требует решения сметчика (низкая уверенность ИИ)"
                r["ai_reason"] = reason
            else:
                # Позиция изначально была без пары и модель не смогла уверенно подобрать кандидата
                stats["said_null"] += 1
                r["cls"] = "Нет в рассматриваемой смете"
                expl_note = f"ИИ не подобрал пару с достаточной уверенностью ({conf:.2f}): {reason}"
                r["explanation"] = f"{r.get('explanation', '')}; {expl_note}".strip("; ")
                r["ai_decision"] = "Не подобрано ИИ (низкая уверенность)"
                r["ai_reason"] = reason
            t["resolved"] = True

    # Фаза 2: Обработка подтверждений (CONFIRM)
    # Позиции подтверждают свои исходные расценки (уже уникальные из SmartMatcher)
    for t in evaluated_tasks:
        if t["resolved"]:
            continue
        cur_j = t["cur_j"]
        new_j = t["new_j"]
        action = t["action"]
        r = t["r"]

        if cur_j is not None and (action == "CONFIRM" or new_j == cur_j):
            stats["confirmed"] += 1
            r["explanation"] = f"{r.get('explanation', '')}; ИИ-арбитр подтвердил выбор ({t['reason']})".strip("; ")
            r["ai_decision"] = "Подтверждено ИИ"
            r["ai_reason"] = t["reason"]
            t["resolved"] = True

    # Фаза 3: Разрешение переназначений и новых назначений по приоритету уверенности
    # Исключает зависимость результата от порядка обхода строк
    reassign_tasks = [t for t in evaluated_tasks if not t["resolved"]]

    # Временно освобождаем cur_j у тех, кто хочет переназначиться на другую расценку
    for t in reassign_tasks:
        cur_j = t["cur_j"]
        if cur_j is not None:
            if cur_j not in free:
                free.append(cur_j)
            taken.pop(cur_j, None)

    # Сортируем претендентов по убыванию уверенности модели и текстового сходства
    def _priority_key(t):
        v_num_val = 0.0
        try:
            v_num_val = float(re.sub(r"[^\d.]", "", str(t["v"].num)))
        except Exception:
            pass
        return (
            t["conf"],
            float(sim[t["i"], t["new_j"]]) if t["new_j"] is not None else 0.0,
            -v_num_val
        )

    reassign_tasks.sort(key=_priority_key, reverse=True)

    for t in reassign_tasks:
        r = t["r"]
        v = t["v"]
        i = t["i"]
        cur_j = t["cur_j"]
        new_j = t["new_j"]
        conf = t["conf"]
        reason = t["reason"]

        if new_j is not None and new_j in free:
            free.remove(new_j)
            l = lsr[new_j]
            cand = evaluate_pair(v, l, float(sim[i, new_j]))
            act_name = "Пару подобрала Алиса" if cur_j is None else "Пару переназначил ИИ-арбитр"
            r.update(
                lsr=l.num,
                lsr_item=l,
                lsr_row=l.row,
                cls=cand.classification,
                score=round(conf, 4),
                text_sim=round(float(sim[i, new_j]), 4),
                explanation=f"{act_name} ({reason}); {cand.explanation}",
                ai_decision="Подобрано ИИ" if cur_j is None else "Переназначено ИИ",
                ai_reason=reason
            )
            taken[new_j] = r
            if cur_j is None:
                stats["accepted"] += 1
            else:
                stats["reassigned"] += 1
                stats["accepted"] += 1
        else:
            # Коллизия: желаемая расценка уже занята более приоритетным сопоставлением
            if cur_j is not None and cur_j in free:
                # Возвращаем исходную расценку
                free.remove(cur_j)
                taken[cur_j] = r
                r["explanation"] = (
                    f"{r.get('explanation', '')}; ИИ предложил смету №{lsr[new_j].num if new_j is not None else '—'}, "
                    f"но она занята с более высокой уверенностью. Сохранен исходный выбор"
                ).strip("; ")
                r["ai_decision"] = "Коллизия назначения (сохранен выбор)"
            else:
                r["cls"] = "Кандидат — требуется проверка"
                r["explanation"] = (
                    f"{r.get('explanation', '')}; ИИ рекомендовал смету №{lsr[new_j].num if new_j is not None else '—'}, "
                    f"но позиция занята более приоритетным соответствием"
                ).strip("; ")
                r["ai_decision"] = "Коллизия назначения"

    for j in sorted(set(range(len(lsr))) - set(taken)):
        l = lsr[j]
        out.append(dict(
            vor=None, lsr=l.num, cls="Нет в ВОР", score=0.0, text_sim=0.0,
            explanation="Сметная расценка отсутствует в ведомости объемов работ",
            vor_item=None, lsr_item=l, vor_row=None, lsr_row=l.row,
            is_ambiguous=False, ambiguity_type=None, conflict_reason="",
            competing_candidates=[]
        ))

    apply_formulation_warnings(out, vor, lsr)
    stats["seconds"] = round(time.time() - t0, 1)
    stats["input_tokens"] = getattr(client, "total_input_tokens", 0)
    stats["output_tokens"] = getattr(client, "total_output_tokens", 0)
    stats["total_tokens"] = stats["input_tokens"] + stats["output_tokens"]
    stats["provider"] = getattr(client, "provider", "yandex")
    stats["model"] = getattr(client, "model", "")
    if stats["provider"] == "local":
        stats["cost_rub"] = 0.0
    else:
        stats["cost_rub"] = round((stats["input_tokens"] / 1000.0) * 0.10 + (stats["output_tokens"] / 1000.0) * 0.20, 4)
    return out, stats
