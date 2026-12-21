"""Таблицы и диаграммы из сохранённой сводки без исходных данных."""

from .audit import OUT, read


def fmt(x):
    return "—" if x is None else f"{x:.3f}"


def ci(x):
    return " … ".join(map(fmt, x["limits"])) if x["limits"] else "—"


def render(r):
    a, l = r["B12"], r["lab"]
    n = l["metrics"]["D2"]["n"]
    rows = [
        "# Результаты B16 и B17",
        "",
        "Доли без округления доступны в [JSON](results.json). Знак «—» означает отсутствие оценки. Recall и FPR среди принятых и FP на все отрицательные окна различаются при отказах. Интервалы относятся ко второй величине.",
        "",
        "|Источник|Метод|FP / отрицательные|Отказ|Покрытие|FPR|95% для FP/N−|Recall|Риск|Brier|",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, s in [("B12", a), ("HTTP", l)]:
        for k, m in sorted(s["metrics"].items()):
            rows.append(
                f'|{name}|{k}|{m["fp"]} / {480 if name=="B12" else n}|{m["abstain"]}|{fmt(m["coverage"])}|{fmt(m["fpr"])}|{ci(s["intervals"][k])}|{fmt(m["recall"])}|{fmt(m["risk"])}|{fmt(m.get("brier"))}|'
            )
    rows += [
        "",
        "## Условия и потери свидетельств",
        "",
        "|Условие|Окон|D2 FP|D3 FP|D2 FPR|D3 FPR|D2 Recall|D3 Recall|",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, s in (
        [("Режим " + k, x) for k, x in l["env"].items()]
        + [(["http.client", "urllib"][int(k)], x) for k, x in l["client"].items()]
        + [
            ("B12 без DNS и Auth", a["masked"]),
            ("B12 без HTTP", a["without_http"]),
            ("Стенд без HTTP", l["masked"]),
        ]
    ):
        x, y = s["D2"], s["D3"]
        rows.append(
            f'|{name}|{x["n"]}|{x["fp"]}|{y["fp"]}|{fmt(x["fpr"])}|{fmt(y["fpr"])}|{fmt(x["recall"])}|{fmt(y["recall"])}|'
        )
    rows += [
        "",
        "## Риск ошибки D3",
        "",
        "|Источник|Конфликт / согласие, риск|Δ и 95%|Найдено|Пропущено|Лишних сигналов|",
        "|---|---|---|---|---|---|",
    ]
    for name, x in [("B12", a["G8"]), ("HTTP", l["G8"])]:
        rows.append(
            f'|{name}|{fmt(x["riskConflict"])} / {fmt(x["riskAgree"])}|{fmt(x["delta"])} ({ci(x["ci"])})|{x["caught"]}|{x["missed"]}|{x["false"]}|'
        )
    rows += [
        "",
        "|Источник|Ранжирование|AUROC|AP|AURC|Риск 80%|",
        "|---|---|---|---|---|---|",
    ]
    for name, g in [("B12", a["G8"]), ("HTTP", l["G8"])]:
        for k, x in g["scores"].items():
            rows.append(
                f'|{name}|{k}|{fmt(x["roc"])}|{fmt(x["ap"])}|{fmt(x["aurc"])}|{fmt(x["risk80"])}|'
            )
    rows += [
        "",
        "## Цена ложных тревог",
        "",
        "Сценарий на 100 000 окон с 100 положительными. Для 99 900 отрицательных применена лабораторная доля сигналов. Верхняя граница точности при такой частоте предполагает обнаружение всех 100 случаев.",
        "",
    ]
    for k in ["D2", "D3", "D4", "C5-R"]:
        fp = l["metrics"][k]["alarmRate"] * 99900
        if not fp:
            rows.append(
                f"- {k} не дал наблюдаемых FP. Экстраполяция нуля и оценка Precision не обоснованы."
            )
            continue
        rows.append(
            f"- {k} даёт около {fp:.0f} ложных тревог. Условный потолок Precision {10000/(100+fp):.2f}%."
        )
    rows += ["", "![Ложные тревоги и конфликт](comparison.svg)"]
    return "\n".join(rows) + "\n"


def svg(r):
    items = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="470" viewBox="0 0 800 470">',
        '<rect width="800" height="470" fill="#f3f6fa"/>',
        '<g font-family="Arial,sans-serif" fill="#132e45" font-size="16">',
    ]

    def label(x, y, t):
        items.append(f'<text x="{x}" y="{y}">{t}</text>')

    label(22, 32, "Доля ложных тревог на отрицательных окнах")
    label(22, 239, "Риск ошибки D3 при согласии и конфликте")
    for i, (name, color) in enumerate([("B12", "#35628d"), ("Стенд", "#008276")]):
        s = r[["B12", "lab"][i]]
        for j, (k, v) in enumerate(
            [(k, s["metrics"][k]["alarmRate"]) for k in ["D2", "D3"]]
            + [
                ("Согласие", s["G8"]["riskAgree"]),
                ("Конфликт", s["G8"]["riskConflict"]),
            ]
        ):
            y = 66 + 96 * j + i * 34 + (14 if j >= 2 else 0)
            label(22, y, k + " · " + name)
            if v is not None:
                items.append(
                    f'<rect x="200" y="{y-15}" width="{v*500:.2f}" height="17" rx="3" fill="{color}"/>'
                )
                label(710, y, f"{100*v:.1f}%")
    label(200, 454, "Шкала от 0 до 100%. Исходные числа приведены в таблицах.")
    return "\n".join(items + ["</g></svg>"]) + "\n"


if __name__ == "__main__":
    r = read(OUT / "results.json")
    for f, fn in [("tables.md", render), ("comparison.svg", svg)]:
        (OUT / f).write_text(fn(r), encoding="utf8", newline="\n")
