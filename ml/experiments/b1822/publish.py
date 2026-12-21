"""Таблицы и шесть панелей одного воспроизводимого рисунка."""

from .archive import DOC, read, REASONS
from html import escape
import numpy as np


def tables(r):
    lines = [
        "# Численные результаты",
        "",
        "## Ложные тревоги при потере данных",
        "",
        "Δ и 95% интервалы выражены в процентных пунктах. Указана доля FP на оставшихся отрицательных окнах и полнота на положительных.",
        "",
        "|Источник|Потеря|Метод|FP/N−|Δ|95%|Recall|Смена решения|",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name in ("sim", "lab"):
        for mode, methods in r[name]["loss"].items():
            for k, x in methods.items():
                lo, hi = x["ci"]
                recall = "—" if x["recall"] is None else f'{x["recall"]:.3f}'
                lines.append(
                    f'|{name}|{mode}|{k}|{x["fp"]}/{x["negative"]}|{100*x["delta"]:.2f}|{lo*100:.2f} … {hi*100:.2f}|{recall}|{x["changed"]}/{x["n"]}|'
                )
    lines += [
        "",
        "## Диагностика ошибок",
        "",
        "Положительное событие — ошибка указанного метода. Непойманные ошибки обозначены как пропуски. Выигрыш — снижение риска при 80% покрытия в п.п.",
        "",
        "|Набор|Метод|Ошибок|Поймано|Пропуски|Лишние|AP конфликта|Выигрыш|95%|",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for name in ("sim", "lab", "B7"):
        for k, x in r[name]["risk"].items():
            lo, hi = x["gainCI"]
            ap = x["scores"]["conflict"]["ap"]
            lines.append(
                f'|{name}|{k}|{x["errors"]}/{x["n"]}|{x["caught"]}|{x["bothWrong"]}|{x["false"]}|{round(ap,3) if ap is not None else "—"}|{100*x["gain"]:.3f}|{lo*100:.3f} … {hi*100:.3f}|'
            )
    lines += [
        "",
        "## Риск среди принятых окон",
        "",
        "|Источник|Метод|Ранг|AUROC|AP|AURC|Избыток|"
        + "|".join(f"{p:.0%}" for p in r["coverage"])
        + "|",
        "|" + "---|" * 15,
    ]
    for name in ("sim", "lab", "B7"):
        for k, x in r[name]["risk"].items():
            for key, s in x["scores"].items():
                nums = [s["roc"], s["ap"], s["aurc"], s["excess"], *s["risk"]]
                lines.append(
                    f"|{name}|{k}|{key}|"
                    + "|".join("—" if v is None else f"{v:.4f}" for v in nums)
                    + "|"
                )
    return "\n".join(lines) + "\n"


def chart(r):
    out = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1160" height="1020" viewBox="0 0 1160 1020"><rect width="100%" height="100%" fill="#edf2f6"/><g font-family="Arial,sans-serif" fill="#163043" font-size="15">'
    ]

    def label(x, y, t, size=15):
        out.append(f'<text x="{x}" y="{y}" font-size="{size}">{escape(t)}</text>')

    def panel(n, title):
        x = 15 + 575 * (n % 2)
        y = 15 + 335 * (n // 2)
        out.append(
            f'<rect x="{x}" y="{y}" width="555" height="315" rx="12" fill="white"/>'
        )
        label(x + 17, y + 32, title, 19)
        return x + 17, y + 65

    def bars(n, title, items, scale):
        x, y = panel(n, title)
        for key, val in items:
            label(x, y, key)
            start = x + 195 + (115 if n == 1 else 0)
            width = abs(val) * scale
            color = "#bc5035" if val < 0 else "#12756e"
            out.append(
                f'<rect x="{start-width if val<0 else start}" y="{y-13}" width="{width}" height="15" fill="{color}"/>'
            )
            label(x + 450, y, str(round(val, 3)))
            y += 32

    a = r["B18"]["matrix"]
    bars(
        0,
        "D1 · причины отказа, окон",
        [
            (n, a[k][k])
            for k, n in zip(
                REASONS, ["Нет источника", "Малый отрыв", "Дистанция", "Конфликт"]
            )
        ],
        240 / 2980,
    )
    b = r["B19"]
    vals = np.mean([p["case"]["terms"] for p in b["pairs"]], axis=0)
    bars(
        1,
        "D2 · средний вклад в logit семи ошибок",
        sorted(zip(b["features"], vals), key=lambda p: -abs(p[1]))[:7],
        110 / max(abs(vals)),
    )
    bars(
        2,
        "HTTP против обучения · статистика KS",
        sorted(
            [(k, v["ks"]) for k, v in r["lab"]["shift"]["fields"].items() if "ks" in v],
            key=lambda p: -p[1],
        )[:7],
        240,
    )
    for n, title in [
        (3, "HTTP · FPR при потере событий"),
        (4, "B12 · риск D3 при заданном покрытии"),
    ]:
        x, y = panel(n, title)
        ticks = (
            [0, 5, 10, 25, 50] if n == 3 else [round(100 * p) for p in r["coverage"]]
        )
        series = (
            {
                k: [r["lab"]["metrics"][k]["fpr"]]
                + [r["lab"]["loss"][str(j)][k]["fpr"] for j in ticks[1:]]
                for k in ("D2", "D3")
            }
            if n == 3
            else {
                k: r["sim"]["risk"]["D3"]["scores"][k]["risk"]
                for k in ("distance", "combined", "conflict")
            }
        )
        top = max(max(v) for v in series.values()) * 1.1
        for i, t in enumerate(ticks):
            label(x + 45 + i * 450 / (len(ticks) - 1), y + 222, str(t) + "%", 13)
        for j in range(5):
            yy = y + 196 - j * 42
            label(x, yy, f"{top*j/4:.1%}", 12)
            out.append(f'<path d="M{x+50} {yy}h450" stroke="#dee6ea"/>')
        for j, (k, v) in enumerate(series.items()):
            color = ["#17578b", "#de6129", "#149375"][j]
            points = " ".join(
                f"{x+50+i*450/(len(v)-1)},{y+196-168*val/top}"
                for i, val in enumerate(v)
            )
            out.append(
                f'<polyline points="{points}" stroke="{color}" stroke-width="3" fill="none"/><rect x="{x+155*j}" y="{y-10}" width="12" height="12" fill="{color}"/>'
            )
            label(
                x + 18 + 155 * j,
                y,
                {
                    "distance": "Уверенность",
                    "combined": "Комбинация",
                    "conflict": "Конфликт",
                }.get(k, k),
            )
    bars(
        5,
        "D3 · AP диагностики ошибки",
        [
            (src + " " + k, r[s]["risk"]["D3"]["scores"][k]["ap"])
            for src, s in [("B12", "sim"), ("HTTP", "lab")]
            for k in ["distance", "conflict", "combined"]
        ],
        240,
    )
    return "\n".join(out + ["</g></svg>"]) + "\n"


if __name__ == "__main__":
    for name, fn in [("tables.md", tables), ("summary.svg", chart)]:
        output = fn(read(DOC / "results.json"))
        if fn(read(DOC / "results.json")) != output:
            raise ValueError("unstable")
        (DOC / name).write_text(output, encoding="utf8", newline="\n")
