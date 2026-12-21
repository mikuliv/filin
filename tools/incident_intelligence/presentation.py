"""Bounded text projections shared by standalone HTML and Markdown."""
from collections import Counter
from html import escape
from itertools import islice
import re
import unicodedata

from .cards import validate_incident
from .identity import Row, check, encode

STYLE = """
*{box-sizing:border-box}body{margin:0;background:#eff3f6;color:#172e42;font:16px/1.5 system-ui,sans-serif}
main{max-width:1120px;margin:auto;padding:3vw}header{background:#102e43;color:white;padding:2rem;border-radius:12px}
h1{font-size:clamp(23px,4vw,36px);line-height:1.2;margin:.6em 0}small{letter-spacing:.13em;color:#a6e7dc}
b{display:inline-block;padding:.28rem .65rem;background:#20485d;border-radius:4px;margin:.2rem .25rem .2rem 0}
section{margin:18px 0;background:white;border:1px solid #d2dfe7;border-radius:9px;padding:1.25rem;overflow:auto}
h2{font-size:1.14rem;margin:0 0 .85rem;border-left:4px solid #08786d;padding-left:.65rem}
.assumption h2{border-color:#9c5714}.unknown h2{border-color:#6a568b}
table{width:100%;border-collapse:collapse;text-align:left;font-size:.91rem}
td,th{padding:.6rem;vertical-align:top;border-bottom:1px solid #dce5eb;overflow-wrap:anywhere;min-width:6em}
th{background:#f0f5f8;color:#304e61;font-size:.84rem}p,header{overflow-wrap:anywhere}svg{max-width:100%;height:auto}
@media(max-width:600px){section,header{padding:.85rem}td,th{padding:.38rem}}
@media print{body,header,b{background:white;color:black}main{padding:0}section{overflow:visible;padding:.4rem}
td,th{min-width:0;font-size:9pt}tr,h2{break-inside:avoid}h2{break-after:avoid}small{color:black}}
"""


def clean(value: object) -> str:
    if isinstance(value, list):
        value = ", ".join(map(str, value[:12])) + (" …" if len(value) > 12 else "")
    text = str(value if value != "" and value is not None else "—")
    return "".join(c if not unicodedata.category(c).startswith("C") else "�" for c in text[:240]) + (
        "…" if len(text) > 240 else "")


def sections(c: Row, mode: str):
    d, g, policy = c["inputs"][-1], c["reconstruction"], c["policy"]
    yield "Оценка последствий", "Вывод|Основание", [
        ("Серьёзность", policy["severity_text"]), ("Приоритет", policy["priority_text"]),
        ("Поддержка гипотезы", c["analytical_support"]), ("Достоверность", c["confidence_type"])]
    if mode == "internal":
        if len(d["events"]) > 40:
            yield "Граф целиком", "Тип связи|Количество", sorted(
                Counter(edge["type"] for edge in g["relations"]).items())
            yield "Частые сущности", "ID|Число наблюдений", Counter(
                ref for event in d["events"] for ref in event["entities"]).most_common(10)
            yield "Основания", "Тип|Число", [
                ("Факты", len(d["facts"])), ("Оценки", len(d["detections"])),
                ("Узлы доказательств", len(d["evidence"]))]
        yield "Наблюдения · порядок отображения по ID", "Запись|Время события|Источник / часы|Событие|Сущности", (
            (e["id"], e.get("time"), e["source"] + " / " + e.get("clock", "UNKNOWN"),
             e["type"] + " " + e.get("description", ""), e["entities"]) for e in d["events"])
        yield "Сущности", "ID|Тип|Значение|Область", (
            (e["id"], e["type"], e["value"], e["namespace"] + " / " + e["scope"]) for e in d["entities"])
        yield "Идентичность · вывод", "Запись|Сущность|Статус|Основания|Исключены", (
            (r["event"], r["entity"], r["status"], r["support"], r["excluded"]) for r in g["resolutions"])
        for status, label in (("OBSERVED", "Установленные связи"), ("HYPOTHESIS", "Предполагаемые связи"),
                              ("UNCERTAIN", "Неопределённый порядок")):
            yield label, "От|К|Отношение|Основание", (
                (r["left"], r["right"], r["type"], r["basis"]) for r in g["relations"] if r["status"] == status)
        yield "Контекст · утверждения источников", "ID|Событие|Признак|Источник|Доверие|Отозвано", (
            (x["id"], x["event"], x["kind"], x["source"], x["trust"], x.get("revoked", False)) for x in d["facts"])
        yield "Оценки методов", "ID / метод|Сигнал|Оценка и смысл|Аномальность|Отказ / ограничения", (
            (x["id"]+" / "+x["detector_id"]+" "+x["detector_version"], x["signal"],
             str(x.get("score","—"))+" "+x.get("score_semantics",""), x.get("anomaly"),
             [x.get("abstention_reason","—"), *x.get("limitations",[])]) for x in d["detections"])
        if g["imports"]:
            yield "Импорт vNext", "Контракт|Объект|Проверка|Отказ", (
                (x["version"], x["id"], x["status"], encode(x["abstention"]) if x["abstention"] else None) for x in g["imports"])
        yield "Свидетельства · происхождение", "ID|Зависит от", g["dependencies"].items()
        yield "MITRE ATT&CK · предположения", "Техника|Название|Основание|Ограничение", (
            (x["technique_id"], x["technique_name"], x["correlation"], x["limitation"]) for x in g["attack"])
        yield "Отсутствующие источники", "Источник", ((x,) for x in d["missing"])
    if mode != "external":
        yield "Конкурирующие гипотезы", "Гипотеза|За|Против|Что уточнить", (
            (h["description"]+" · "+s["events"][0], h["support"], h["contradictions"], h["missing"])
            for s in g["sequences"] for h in s["hypotheses"])
        yield "История рассмотрения", "Ревизия|Время|Автор и роль|Переход|Причина и основания", (
            (h["revision"]+1, h["time"], [h["actor"], h["role"]] if mode=="internal" else h["role"],
             h["previous"]+" → "+h["action"], [h["reason"], *h["refs"]] if mode=="internal" else "Скрыто")
            for h in c["history"])
    yield "Ручная проверка", "Задача|Причина|Данные|Ожидаемый результат", (
        (r["purpose"], r["reason"], r["data"], r["expected"]) for r in c["recommendations"])
    yield "Ограничения", "Условия интерпретации", ((x,) for x in c["limitations"])
    yield "Происхождение", "Схема|Алгоритм|Первичные данные|SHA-256 карточки", [
        (c["schema_version"], c["algorithm"], g["verification"], c["digest"] if mode=="internal" else "Скрыто")]


def explain(card: Row, mode: str = "internal") -> Row:
    validate_incident(card)
    check(mode in ("internal", "reduced", "external"), "unknown mode")
    tables = []
    for title, headers, rows in sections(card, mode):
        sample = list(islice(rows, 41))
        tables.append(dict(title=title, columns=headers.split("|"), truncated=len(sample)>40,
                           rows=[[clean(v) for v in row] for row in sample[:40]]))
    return dict(title=card["title"], case=card["incident_id"] if mode!="external" else "Скрыто",
                revision=card["revision"], summary=card["summary"], mode=mode,
                period=clean(card["observation_time_range"]) if mode=="internal" else "Скрыто",
                labels=["Кандидат", "Рассмотрение · "+card["review_status"], "Серьёзность · "+card["severity"],
                        "Приоритет · "+card["priority"]], tables=tables,
                note=("Часть сведений скрыта. " if mode!="internal" else "") +
                "До 40 строк на раздел. Многоточие обозначает сокращение. Полные данные в исходном JSON.")


def diagram(table: Row) -> str:
    rows = table["rows"][:5]
    if not rows:
        return ""
    lines = []
    for i, (left, right, kind, _) in enumerate(rows):
        y = 22 + 39*i
        lines.append(f'<path d="M170 {y}h315" stroke="#69869b"/>'
                     f'<rect x="215" y="{y-15}" width="224" height="30" fill="#e1f3f0"/>'
                     f'<text x="85" y="{y+5}">{escape(left[:15])}</text>'
                     f'<text x="327" y="{y+5}">{escape(kind)} →</text>'
                     f'<text x="570" y="{y+5}">{escape(right[:15])}</text>')
    return f'<svg role="img" aria-label="Первые связи, ID сокращены" viewBox="0 0 655 {39*len(rows)+5}" width="655" text-anchor="middle" fill="#143d51">'+"".join(lines)+"</svg>"


def render(view: Row, fmt: str) -> str:
    html = fmt == "html"
    check(html or fmt == "md", "unsupported format")
    def safe(s):
        return escape(s) if html else re.sub(r"([^\w\sА-Яа-я])", lambda m: "&#"+str(ord(m[0]))+";", s)
    title = safe(view["title"]+" · "+view["case"])
    labels = [safe(x) for x in view["labels"]]
    info = safe(f'Ревизия {view["revision"]} · {view["period"]} · {view["mode"]}')
    summary = safe(view["summary"]+" "+view["note"])
    if html:
        out = ['<!doctype html><html lang="ru"><meta charset="utf-8">',
               """<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">""",
               '<meta name="viewport" content="width=device-width,initial-scale=1">',
               f'<title>{title}</title><style>{STYLE}</style><main><header><small>ФИЛИН / АНАЛИЗ СОБЫТИЙ</small><h1>{title}</h1>',
               "".join(f"<b>{l}</b>" for l in labels), f"<p>{info}</p><p>{summary}</p></header>"]
    else:
        out = ["# "+title, " · ".join(labels), info, summary, ""]
    for t in view["tables"]:
        name = t["title"]
        css = "assumption" if "гипотез" in name or "Предполага" in name else "unknown" if name.startswith(("Не","Отс","Огр")) else ""
        out.append(f'<section class="{css}"><h2>{name}</h2>' if html else "## "+name+"\n")
        if html and name=="Установленные связи":
            out.append(diagram(t))
        if t["rows"]:
            if html:
                out.append("<table><thead>")
            for i, row in enumerate([t["columns"], *t["rows"]]):
                tag = "td" if i else "th"
                if html:
                    out.append("<tr>"+"".join(f"<{tag}>{safe(x)}</{tag}>" for x in row)+"</tr>")
                    if not i:
                        out.append("</thead><tbody>")
                else:
                    out.append("| "+" | ".join(map(safe,row))+" |")
                    if not i:
                        out.append("|---"*len(row)+"|")
            if html:
                out.append("</tbody></table>")
        else:
            out.append("Нет сведений")
        if t["truncated"]:
            out.append("\nПоказаны первые 40 строк.")
        out.append("</section>" if html else "")
    if html:
        out.append("</main></html>")
    return "\n".join(out).rstrip("\n")


def export(card: Row, fmt: str, mode: str = "internal") -> str:
    view = explain(card, mode)
    if fmt == "json":
        return encode(card if mode == "internal" else view)
    return render(view, fmt)
