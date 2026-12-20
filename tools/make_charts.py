"""Генерация диаграмм с цифрами для презентации (Задание 18, Часть Б).

Все числа читаются программно из файлов отчётов репозитория:
- docs/research/modes_comparison.md
- docs/research/model_guard.md
- docs/research/ocr_input.md

Выходные файлы (PNG 1800x900, белый фон):
- docs/diagrams/chart_correct_pairs.png
- docs/diagrams/chart_time.png
- docs/diagrams/chart_guard_vladivostok.png
- docs/diagrams/chart_ocr.png
- docs/diagrams/chart_disputed.png
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
RESEARCH_DIR = ROOT / "docs" / "research"
OUT_DIR = ROOT / "docs" / "diagrams"

# Палитра презентации (Задание 18)
BLUE = "#2563EB"
BLUE_LIGHT = "#60A5FA"
BLUE_SOFT = "#DBEAFE"
GREEN = "#16A34A"
GREEN_FILL = "#DCFCE7"
YELLOW = "#D97706"
YELLOW_FILL = "#FEF3C7"
RED = "#DC2626"
RED_FILL = "#FEE2E2"
GRAY = "#64748B"
GRAY_FILL = "#E2E8F0"
TEXT_DARK = "#0F172A"
GRID_COLOR = "#E2E8F0"

plt.rcParams.update({
    "font.family": "DejaVu Sans",
    "axes.edgecolor": "#CBD5E1",
    "axes.linewidth": 1.0,
    "axes.titlesize": 16,
    "axes.titleweight": "bold",
    "axes.labelsize": 13,
    "xtick.labelsize": 12,
    "ytick.labelsize": 12,
    "text.color": TEXT_DARK,
    "axes.labelcolor": TEXT_DARK,
    "xtick.color": TEXT_DARK,
    "ytick.color": TEXT_DARK,
    "figure.facecolor": "white",
    "axes.facecolor": "white",
})


def _clean_cell(cell: str) -> str:
    return re.sub(r"[`*]", "", cell).strip()


def _parse_md_tables(path: Path) -> List[Tuple[int, List[str]]]:
    """Возвращает список (номер_строки_1based, [ячейки]) для всех строк таблиц Markdown."""
    rows: List[Tuple[int, List[str]]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not (line.startswith("|") and line.endswith("|")):
            continue
        cells = [_clean_cell(c) for c in line.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
            continue
        rows.append((lineno, cells))
    return rows


def _parse_val_and_range(text: str) -> Tuple[float, Optional[Tuple[float, float]]]:
    """Парсит '80 (80–81)' -> (80.0, (80.0, 81.0)) или '71' -> (71.0, None)."""
    s = text.replace(",", ".").strip()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*\((\d+(?:\.\d+)?)[–\-](\d+(?:\.\d+)?)\)", s)
    if m:
        return float(m.group(1)), (float(m.group(2)), float(m.group(3)))
    m2 = re.match(r"^(\d+(?:\.\d+)?)", s)
    if not m2:
        raise ValueError(f"Не удалось извлечь число из '{text}'")
    return float(m2.group(1)), None


def _parse_ratio_and_pct(text: str) -> Tuple[int, int, float]:
    """Парсит '28 / 30 (93.3%)' -> (28, 30, 93.3) или '30 / 30' -> (30, 30, 100.0)."""
    m = re.search(r"(\d+)\s*/\s*(\d+)(?:\s*\((\d+(?:\.\d+)?)%\))?", text)
    if not m:
        raise ValueError(f"Не удалось извлечь долю из '{text}'")
    num, den = int(m.group(1)), int(m.group(2))
    pct = float(m.group(3)) if m.group(3) else round(num / den * 100.0, 1)
    return num, den, pct


def _find_row(rows: List[Tuple[int, List[str]]], predicate) -> Tuple[int, List[str]]:
    for lineno, cells in rows:
        if predicate(cells):
            return lineno, cells
    raise RuntimeError("Не найдена ожидаемая строка таблицы в источнике")


def _style_ax(ax) -> None:
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.grid(axis="y", linestyle="--", linewidth=0.8, color=GRID_COLOR, alpha=0.9)
    ax.set_axisbelow(True)


def _fmt_ru(val: float, decimals: int = 1) -> str:
    if decimals == 0:
        return f"{int(round(val))}"
    return f"{val:.{decimals}f}".replace(".", ",")


def make_chart_correct_pairs(modes_rows: List[Tuple[int, List[str]]]) -> Dict[str, str]:
    """1. Верных пар на «Дворце молодёжи» (86): algo, hybrid, hybrid_local."""
    r_algo = _find_row(modes_rows, lambda c: len(c) >= 9 and c[0] == "Дворец молодёжи" and c[2] == "algo")
    r_hyb = _find_row(modes_rows, lambda c: len(c) >= 9 and c[0] == "Дворец молодёжи" and c[2] == "hybrid")
    r_loc = _find_row(modes_rows, lambda c: len(c) >= 9 and c[0] == "Дворец молодёжи" and c[2] == "hybrid_local")

    total = int(r_algo[1][3])
    v_algo, rng_algo = _parse_val_and_range(r_algo[1][4])
    v_hyb, rng_hyb = _parse_val_and_range(r_hyb[1][4])
    v_loc, rng_loc = _parse_val_and_range(r_loc[1][4])

    labels = [
        "Только алгоритм\n(algo)",
        "Алгоритм + облако\n(hybrid, Alice Flash)",
        "Алгоритм + локально\n(hybrid_local, Qwen 7B)",
    ]
    values = [v_algo, v_hyb, v_loc]
    colors = [GRAY_FILL, BLUE, BLUE_LIGHT]
    edges = [GRAY, "#1D4ED8", BLUE]

    fig, ax = plt.subplots(figsize=(12, 6), dpi=150)
    _style_ax(ax)
    bars = ax.bar(labels, values, width=0.52, color=colors, edgecolor=edges, linewidth=1.8)

    ax.axhline(total, color=GREEN, linestyle=":", linewidth=1.6, label=f"Всего позиций ВОР ({total})")
    ax.set_ylim(0, 100)
    ax.set_yticks([0, 20, 40, 60, 80, 100])
    ax.set_ylabel("Верных пар (из 86)")
    ax.set_title("Качество сопоставления на «Дворце молодёжи» (86 позиций ВОР)", pad=16)

    val_texts = [
        f"{_fmt_ru(v_algo, 0)} / {total}\n({_fmt_ru(v_algo / total * 100, 1)}%)",
        (
            f"{_fmt_ru(rng_hyb[0], 0)}–{_fmt_ru(rng_hyb[1], 0)} / {total}\n"
            f"(медиана {_fmt_ru(v_hyb, 0)}, {_fmt_ru(v_hyb / total * 100, 1)}%)"
            if rng_hyb
            else f"{_fmt_ru(v_hyb, 0)} / {total}"
        ),
        f"{_fmt_ru(v_loc, 0)} / {total}\n({_fmt_ru(v_loc / total * 100, 1)}%)",
    ]
    for bar, txt in zip(bars, val_texts):
        h = bar.get_height()
        # Если столбец близок к линии total (86), выносим подпись строго НАД пунктирной линией
        y_pos = (total + 1.5) if h >= total - 10 else (h + 1.5)
        ax.text(
            bar.get_x() + bar.get_width() / 2,
            y_pos,
            txt,
            ha="center",
            va="bottom",
            fontsize=12,
            fontweight="bold",
        )

    ax.legend(loc="lower right", frameon=True, facecolor="white", edgecolor="#CBD5E1")
    fig.tight_layout()
    fig.savefig(OUT_DIR / "chart_correct_pairs.png", dpi=150, facecolor="white")
    plt.close(fig)

    return {
        "algo": f"{int(v_algo)}/{total} — docs/research/modes_comparison.md:{r_algo[0]}",
        "hybrid": f"{r_hyb[1][4]}/{total} — docs/research/modes_comparison.md:{r_hyb[0]}",
        "hybrid_local": f"{int(v_loc)}/{total} — docs/research/modes_comparison.md:{r_loc[0]}",
    }


def make_chart_time(modes_rows: List[Tuple[int, List[str]]]) -> Dict[str, str]:
    """2. Время режимов на «Дворце молодёжи», логарифмическая шкала."""
    r_algo = _find_row(modes_rows, lambda c: len(c) >= 9 and c[0] == "Дворец молодёжи" and c[1] == "algo")
    r_hyb = _find_row(modes_rows, lambda c: len(c) >= 9 and c[0] == "Дворец молодёжи" and c[1] == "hybrid")
    r_loc = _find_row(modes_rows, lambda c: len(c) >= 9 and c[0] == "Дворец молодёжи" and c[1] == "hybrid_local")

    t_algo, _ = _parse_val_and_range(r_algo[1][7])
    t_hyb, _ = _parse_val_and_range(r_hyb[1][7])
    t_loc, _ = _parse_val_and_range(r_loc[1][7])

    labels = [
        "Только алгоритм\n(algo)",
        "Алгоритм + облако\n(hybrid, Alice Flash)",
        "Алгоритм + локально\n(hybrid_local, Qwen 7B CPU)",
    ]
    values = [t_algo, t_hyb, t_loc]
    colors = [GREEN_FILL, BLUE, YELLOW_FILL]
    edges = [GREEN, "#1D4ED8", YELLOW]

    fig, ax = plt.subplots(figsize=(12, 6), dpi=150)
    _style_ax(ax)
    bars = ax.bar(labels, values, width=0.52, color=colors, edgecolor=edges, linewidth=1.8)
    ax.set_yscale("log")
    ax.set_ylim(0.5, 1200)
    ax.set_ylabel("Время сверки, сек (логарифмическая шкала)")
    ax.set_title("Время работы трёх режимов на «Дворце молодёжи» (86 позиций, медиана)", pad=16)

    for bar, val in zip(bars, values):
        mult = f" (×{val / t_algo:.0f})" if val > t_algo * 2 else ""
        ax.text(
            bar.get_x() + bar.get_width() / 2,
            val * 1.18,
            f"{_fmt_ru(val, 2)} с{mult}",
            ha="center",
            va="bottom",
            fontsize=12.5,
            fontweight="bold",
        )

    fig.tight_layout()
    fig.savefig(OUT_DIR / "chart_time.png", dpi=150, facecolor="white")
    plt.close(fig)

    return {
        "algo": f"{t_algo} с — docs/research/modes_comparison.md:{r_algo[0]}",
        "hybrid": f"{t_hyb} с — docs/research/modes_comparison.md:{r_hyb[0]}",
        "hybrid_local": f"{t_loc} с — docs/research/modes_comparison.md:{r_loc[0]}",
    }


def make_chart_guard_vladivostok(guard_rows: List[Tuple[int, List[str]]]) -> Dict[str, str]:
    """3. «Владивосток» (30 позиций): до (S0) и после (S2) правил защиты, облако и локально."""
    vl_s0 = [r for r in guard_rows if len(r[1]) >= 8 and r[1][0].startswith("Владивосток") and r[1][1] == "S0"]
    vl_s2 = [r for r in guard_rows if len(r[1]) >= 8 and r[1][0].startswith("Владивосток") and r[1][1] == "S2"]
    if len(vl_s0) < 2 or len(vl_s2) < 2:
        raise RuntimeError("Не найдены строки Владивостока (облако и локально) в model_guard.md")

    cloud_s0_row, local_s0_row = vl_s0[0], vl_s0[1]
    cloud_s2_row, local_s2_row = vl_s2[0], vl_s2[1]

    c_s0, c_s0_rng = _parse_val_and_range(cloud_s0_row[1][2])
    c_s2, _ = _parse_val_and_range(cloud_s2_row[1][2])
    l_s0, _ = _parse_val_and_range(local_s0_row[1][2])
    l_s2, _ = _parse_val_and_range(local_s2_row[1][2])

    x = np.arange(2)
    w = 0.34
    before = [c_s0, l_s0]
    after = [c_s2, l_s2]

    fig, ax = plt.subplots(figsize=(12, 6), dpi=150)
    _style_ax(ax)
    b1 = ax.bar(x - w / 2, before, width=w, color=RED_FILL, edgecolor=RED, linewidth=1.8, label="До защиты (S0)")
    b2 = ax.bar(x + w / 2, after, width=w, color=GREEN_FILL, edgecolor=GREEN, linewidth=1.8, label="После защиты (S2)")

    ax.axhline(30, color=BLUE, linestyle=":", linewidth=1.5, label="Эталон / алгоритм (30 из 30)")
    ax.set_xticks(x)
    ax.set_xticklabels(["Облачная модель\n(Alice Flash)", "Локальная модель\n(Qwen 2.5 7B)"])
    ax.set_ylim(0, 32)
    ax.set_ylabel("Верных пар (из 30)")
    ax.set_title("Эффект правил защиты на «Владивостоке» (30 позиций ВОР)", pad=16)

    lbl_c_s0 = (
        f"{_fmt_ru(c_s0_rng[0], 0)}–{_fmt_ru(c_s0_rng[1], 0)} / 30 (мед. {_fmt_ru(c_s0, 0)})"
        if c_s0_rng
        else f"{_fmt_ru(c_s0, 0)} / 30"
    )
    for bar, txt in zip(b1, [lbl_c_s0, f"{_fmt_ru(l_s0, 0)} / 30"]):
        ax.text(
            bar.get_x() + bar.get_width() / 2,
            bar.get_height() + 0.45,
            txt,
            ha="center",
            va="bottom",
            fontsize=11.5,
            fontweight="bold",
            bbox=dict(facecolor="white", edgecolor="none", pad=1.5, alpha=0.92),
        )
    for bar, val in zip(b2, after):
        ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.45, f"{_fmt_ru(val, 0)} / 30", ha="center", va="bottom", fontsize=12, fontweight="bold", color=GREEN)

    ax.legend(loc="lower right", frameon=True, facecolor="white", edgecolor="#CBD5E1")
    fig.tight_layout()
    fig.savefig(OUT_DIR / "chart_guard_vladivostok.png", dpi=150, facecolor="white")
    plt.close(fig)

    return {
        "cloud_s0": f"{cloud_s0_row[1][2]} — docs/research/model_guard.md:{cloud_s0_row[0]}",
        "cloud_s2": f"{cloud_s2_row[1][2]} — docs/research/model_guard.md:{cloud_s2_row[0]}",
        "local_s0": f"{local_s0_row[1][2]} — docs/research/model_guard.md:{local_s0_row[0]}",
        "local_s2": f"{local_s2_row[1][2]} — docs/research/model_guard.md:{local_s2_row[0]}",
    }


def make_chart_ocr(ocr_rows: List[Tuple[int, List[str]]]) -> Dict[str, str]:
    """4. Владивосток OCR: время (текст vs скан 300 dpi) + качество распознавания."""
    r_300_acc = _find_row(
        ocr_rows, lambda c: len(c) >= 11 and c[0] == "Владивосток ВОР" and c[1] == "cyrillic 300 dpi"
    )
    r_txt_e2e = _find_row(
        ocr_rows, lambda c: len(c) >= 10 and "Текстовый слой" in c[0]
    )
    r_300_e2e = _find_row(
        ocr_rows, lambda c: len(c) >= 10 and c[0] == "OCR cyrillic 300 dpi"
    )

    t_txt, _ = _parse_val_and_range(r_txt_e2e[1][9])
    t_ocr, _ = _parse_val_and_range(r_300_e2e[1][9])
    found_n, found_den, found_pct = _parse_ratio_and_pct(r_300_acc[1][6])
    all_n, all_den, all_pct = _parse_ratio_and_pct(r_300_acc[1][7])
    num_n, num_den, num_pct = _parse_ratio_and_pct(r_300_acc[1][8])

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 6), dpi=150)

    # Левая панель: время
    _style_ax(ax1)
    t_bars = ax1.bar(
        ["Текстовый PDF\n(parse_pdf)", "Скан 300 dpi\n(RapidOCR cyrillic)"],
        [t_txt, t_ocr],
        width=0.5,
        color=[GREEN_FILL, BLUE],
        edgecolor=[GREEN, "#1D4ED8"],
        linewidth=1.8,
    )
    ax1.set_ylim(0, t_ocr * 1.25)
    ax1.set_ylabel("Сквозное время сверки, сек")
    ax1.set_title("Время: текст против скана (300 dpi)", pad=14)
    for bar, val in zip(t_bars, [t_txt, t_ocr]):
        ax1.text(
            bar.get_x() + bar.get_width() / 2,
            val + 0.5,
            f"{_fmt_ru(val, 2)} с",
            ha="center",
            va="bottom",
            fontsize=12.5,
            fontweight="bold",
        )

    # Правая панель: качество OCR
    _style_ax(ax2)
    q_labels = ["Найдено\nпозиций", "Цифры (кол-во)\nверны", "Все поля\nсовпали"]
    q_vals = [found_pct, num_pct, all_pct]
    q_counts = [f"{found_n}/{found_den}", f"{num_n}/{num_den}", f"{all_n}/{all_den}"]
    q_bars = ax2.bar(
        q_labels,
        q_vals,
        width=0.52,
        color=[GREEN_FILL, BLUE_SOFT, YELLOW_FILL],
        edgecolor=[GREEN, BLUE, YELLOW],
        linewidth=1.8,
    )
    ax2.set_ylim(0, 118)
    ax2.set_ylabel("Доля, %")
    ax2.set_title("Точность OCR на скане 300 dpi (30 поз.)", pad=14)
    for bar, pct, cnt in zip(q_bars, q_vals, q_counts):
        ax2.text(
            bar.get_x() + bar.get_width() / 2,
            pct + 2.0,
            f"{_fmt_ru(pct, 1)}%\n({cnt})",
            ha="center",
            va="bottom",
            fontsize=11.5,
            fontweight="bold",
        )

    fig.suptitle("Локальный OCR на «Владивостоке» (5 стр., 30 позиций ВОР)", fontsize=16, fontweight="bold", y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.93])
    fig.savefig(OUT_DIR / "chart_ocr.png", dpi=150, facecolor="white")
    plt.close(fig)

    return {
        "time_text": f"{t_txt} с — docs/research/ocr_input.md:{r_txt_e2e[0]}",
        "time_ocr_300": f"{t_ocr} с — docs/research/ocr_input.md:{r_300_e2e[0]}",
        "found": f"{found_n}/{found_den} ({found_pct}%) — docs/research/ocr_input.md:{r_300_acc[0]}",
        "digits_ok": f"{num_n}/{num_den} ({num_pct}%) — docs/research/ocr_input.md:{r_300_acc[0]}",
        "all_fields_ok": f"{all_n}/{all_den} ({all_pct}%) — docs/research/ocr_input.md:{r_300_acc[0]}",
    }


def make_chart_disputed(modes_rows: List[Tuple[int, List[str]]]) -> Dict[str, str]:
    """5. Спорные строки на «Дворце молодёжи» (25 спорных): облако и локально."""
    r_hyb = _find_row(modes_rows, lambda c: len(c) == 6 and c[0] == "Дворец молодёжи" and c[1] == "hybrid")
    r_loc = _find_row(modes_rows, lambda c: len(c) == 6 and c[0] == "Дворец молодёжи" and c[1] == "hybrid_local")

    # Формат: '19 (19–20) / 25' и '18 / 25'
    def _parse_disputed(cell: str) -> Tuple[float, Optional[Tuple[float, float]], int]:
        left, right = cell.split("/")
        val, rng = _parse_val_and_range(left.strip())
        den = int(right.strip())
        return val, rng, den

    v_hyb, rng_hyb, den = _parse_disputed(r_hyb[1][5])
    v_loc, _, _ = _parse_disputed(r_loc[1][5])

    labels = [
        "Облачная модель\n(Alice Flash, hybrid)",
        "Локальная модель\n(Qwen 2.5 7B, hybrid_local)",
    ]
    values = [v_hyb, v_loc]

    fig, ax = plt.subplots(figsize=(12, 6), dpi=150)
    _style_ax(ax)
    bars = ax.bar(labels, values, width=0.45, color=[BLUE, BLUE_LIGHT], edgecolor=["#1D4ED8", BLUE], linewidth=1.8)
    ax.axhline(den, color=GRAY, linestyle=":", linewidth=1.5, label=f"Всего спорных позиций ({den})")
    ax.set_ylim(0, den + 5)
    ax.set_ylabel(f"Верно решённых спорных строк (из {den})")
    ax.set_title("Решение спорных строк ИИ-арбитром («Дворец молодёжи», 25 спорных)", pad=16)

    lbl_hyb = (
        f"{_fmt_ru(rng_hyb[0], 0)}–{_fmt_ru(rng_hyb[1], 0)} / {den}\n"
        f"(медиана {_fmt_ru(v_hyb, 0)}, {_fmt_ru(v_hyb / den * 100, 0)}%)"
        if rng_hyb
        else f"{_fmt_ru(v_hyb, 0)} / {den}"
    )
    lbl_loc = f"{_fmt_ru(v_loc, 0)} / {den}\n({_fmt_ru(v_loc / den * 100, 0)}%)"

    for bar, txt in zip(bars, [lbl_hyb, lbl_loc]):
        ax.text(
            bar.get_x() + bar.get_width() / 2,
            bar.get_height() + 0.6,
            txt,
            ha="center",
            va="bottom",
            fontsize=12.5,
            fontweight="bold",
        )

    ax.legend(loc="lower right", frameon=True, facecolor="white", edgecolor="#CBD5E1")
    fig.tight_layout()
    fig.savefig(OUT_DIR / "chart_disputed.png", dpi=150, facecolor="white")
    plt.close(fig)

    return {
        "hybrid": f"{r_hyb[1][5]} — docs/research/modes_comparison.md:{r_hyb[0]}",
        "hybrid_local": f"{r_loc[1][5]} — docs/research/modes_comparison.md:{r_loc[0]}",
    }


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    modes_rows = _parse_md_tables(RESEARCH_DIR / "modes_comparison.md")
    guard_rows = _parse_md_tables(RESEARCH_DIR / "model_guard.md")
    ocr_rows = _parse_md_tables(RESEARCH_DIR / "ocr_input.md")

    provenance = {
        "chart_correct_pairs": make_chart_correct_pairs(modes_rows),
        "chart_time": make_chart_time(modes_rows),
        "chart_guard_vladivostok": make_chart_guard_vladivostok(guard_rows),
        "chart_ocr": make_chart_ocr(ocr_rows),
        "chart_disputed": make_chart_disputed(modes_rows),
    }
    for name, src in provenance.items():
        print(f"[OK] {name}.png")
        for k, v in src.items():
            print(f"     {k}: {v}")


if __name__ == "__main__":
    main()
