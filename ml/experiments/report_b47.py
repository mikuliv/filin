"""Сборка отчёта из сохранённых результатов B4–B7 без подбора моделей."""
import hashlib
import sys
from collections import defaultdict
from collections import Counter
from html import escape

import numpy as np

from ml.experiments import evaluate_b47 as e, campaign_b47 as c, audit_b47 as a
from ml.experiments.shortcut_b47 import contrasts
from ml.experiments.normal_http_b import b

ROOT, PUBLIC = c.ROOT, e.PUBLIC
REPORT = PUBLIC.with_name("filin-detection-robustness-b47.md")
CHART = PUBLIC.with_name("detection-b47.svg")
METHOD = ["Большинство","Filin","Логит B1","Лес B1","Логит","Лес","Логит","Лес","Медианы","Логит"]
VERSION = ["—","vNext","139","139","139","139","v1","v1","v1","5"]
DECISIONS = ["N/A","N/A","REJECTED","REJECTED","REJECTED","INSUFFICIENT_EVIDENCE",
             "REQUIRES_REVISION","REJECTED","REJECTED","REJECTED"]


def compact(data):
    # Keep predictions, enough to reconstruct metrics, avoid archiving repeated curve data.
    return {k:v for k,v in data.items() if k not in ("by_run","curve","bins")}


def collect():
    trial = b.read(ROOT/"trial.json")
    data = b.read(ROOT/"evaluation.json")
    old = b.read(ROOT/"development.json")
    inventory = list(a.inventory(old))
    for r in inventory:
        r["missing_count"] = len(r.pop("missing"))
    for mode, levels in trial["shifts"].items():
        for key in levels:
            levels[key] = compact(levels[key])
    for key in trial["transfer"]:
        trial["transfer"][key] = [compact(v) for v in trial["transfer"][key]]
    trial["ablation"] = {k:compact(v) for k,v in trial["ablation"].items()}
    targets = {r["session"]:r["y"] for r in old}
    truth = [targets[k] for k in trial["validation_ids"]]
    records = []
    for phase in c.PHASES:
        for item in c.plan(phase):
            root = ROOT/item["id"]
            cluster = b.read(root/"complete.json")
            folder = root/cluster["attempt"]
            meta = b.read(folder/"metadata.json")
            stat = b.read(root/("time-"+cluster["attempt"]+".json"))
            records.append(dict(id=item["id"], target=meta["target"]["instance_id"],
                                revision=meta["revision"], info=meta["info"], plan=item,
                                files=b.canonical_digest(cluster["files"]), **stat))
    count = sum(sum(len(paths) for paths,_,_ in c.tasks(cell, r["plan"]["env"]))
                for r in records for cell in r["plan"]["cells"])
    data.update(validation_truth=truth, trial=trial, inventory=inventory, clusters=records,
                previous_neighbors=b.read(ROOT/"neighbors.json"), dns=b.read(ROOT/"dns.json"),
                shortcuts=b.read(ROOT/"shortcut.json"), lock=b.read(c.LOCK),
                opened=b.read(ROOT/"opened.json"), decisions=dict(zip(e.IDS,DECISIONS)),
                seconds=c.elapsed(), bytes=c.usage(), requests=count,
                interruptions=[b.read(p) for p in ROOT.glob("*-*/time-*.json") if b.read(p)["status"]!="complete"])
    return data


def verify(data):
    trial = data["trial"]
    # Original PowerShell snapshot ended with CRLF after an LF-formatted JSON body.
    original = c.PROTOCOL.read_text("utf8").removesuffix("\n").encode() + b"\r\n"
    if data["lock"] != b.read(c.LOCK) or data["lock"]["protocol"] != hashlib.sha256(original).hexdigest():
        raise ValueError("protocol")
    freeze = b.read(c.LOCK.with_name("detection-b47-freeze.json"))
    freeze["code"]["evaluate_b47.py"] = data["lock"]["code"]["evaluate_b47.py"]
    if freeze != data["lock"]:
        raise ValueError("model freeze changed")
    sessions = data["inventory"]+data["holdout_rows"]
    grouped = defaultdict(set)
    for r in data["inventory"]:
        grouped[r["group"]].add(r["split"])
    if any(len(splits)>1 for splits in grouped.values()):
        raise ValueError("cross-split group")
    for field in ("training","calibration"):
        keys = ("train","training") if field=="training" else ("calibration",)
        if [r["pcap"] for r in data["inventory"] if r["split"] in keys] != data["lock"][field]:
            raise ValueError("training references")
    if set(grouped) & {r["group"] for r in data["holdout_rows"]}:
        raise ValueError("holdout overlap")
    for k in ("pcap","session"):
        if len({r[k] for r in sessions}) != len(sessions):
            raise ValueError("duplicate "+k)
    plan = [r for phase in c.PHASES for r in c.plan(phase)]
    if [r["plan"] for r in data["clusters"]] != plan or len({r["target"] for r in data["clusters"]}) != len(plan):
        raise ValueError("cluster assignment")
    val = {r["session"]:r["y"] for r in data["inventory"] if r["split"] in ("dev","validation")}
    if (data["validation_truth"] != [val[k] for k in trial["validation_ids"]]
            or len(set(trial["validation_ids"])) != len(val)):
        raise ValueError("validation labels")
    if len(data["holdout_rows"]) != 144 or len(val) != 34 or data["audit"]["overlaps"]:
        raise ValueError("sample size or overlap")
    expected = [(item["id"],cell) for item in c.plan("holdout") for cell in item["cells"]]
    if [(r["group"],r["cell"]) for r in data["holdout_rows"]] != expected:
        raise ValueError("holdout schedule")
    for stage,y in [(trial["validation"],data["validation_truth"]),(data["holdout"],[0]*144)]:
        for key in e.IDS:
            row = stage[key]
            stats = e.metrics(y,row["scores"],row["decisions"],key not in ("C0","C1","C8"))
            if not all(b.compare(row[k],v) for k,v in stats.items()):
                raise ValueError("metric "+key)
    for k,row in data["holdout"].items():
        if k not in ("C0","C1","C8") and [int(x>=.5) for x in row["scores"]] != row["decisions"]:
            raise ValueError("threshold")
        for i in range(4):
            observed = sum(d==1 for r,d in zip(data["holdout_rows"],row["decisions"]) if r["config"]==i)
            if data["factors"][k]["by_env"][i]!=observed:
                raise ValueError("environment")
        if not b.compare(contrasts(data["holdout_rows"],row["decisions"]),data["factors"][k]["pairs"]):
            raise ValueError("contrast "+k)


def fmt(v):
    if v is None:
        return "N/A"
    return f"{v:.3f}" if isinstance(v,float) else str(v)


def table(headers, rows):
    return "\n".join("| "+" | ".join(map(fmt,row))+" |" for row in
                     [headers.split(),["---"]*len(headers.split()),*rows])


def charts(data):
    t = data["trial"]
    val = t["validation"]
    h = data["holdout"]
    rows = data["holdout_rows"]
    def fpr(name, cond):
        return float(np.mean([int(d==1) for r,d in zip(rows,h[name]["decisions"]) if cond(r)]))
    def bars(names, vals):
        return list(zip(names,vals))
    panels = [
        ("Распределение доли разных путей · B7",bars(["0–0,2","0,2–0,4","0,4–0,6","0,6–0,8","0,8–1"],
         np.histogram([r["values"]["resource_share"] for r in rows],bins=5,range=(0,1))[0]/len(rows))),
        ("C2 · FPR по длине и паузе · B7",
         [(f"{n} × {d} мс",fpr("C2",lambda r:r["cell"][1:3]==[n,d])) for n in (4,12) for d in (10,90)]),
        ("FPR по режиму соединений · B7",[(k+(" общее" if u else " новое"),fpr(k,
          lambda r:r["cell"][1] in (4,12) and r["cell"][3]==u)) for k in ("C2","C3","C6") for u in (False,True)]),
        ("C2 · уверенность ложных тревог · B7",
         bars(["0,5–0,6","0,6–0,7","0,7–0,8","0,8–0,9","0,9–1"],
              np.histogram(data["factors"]["C2"]["confident"],bins=5,range=(.5,1))[0]/max(1,h["C2"]["fp"]))),
        ("Macro-F1 · валидация",[(k,val[k]["f1"]) for k in ("C2","C3","C4","C5","C6","C7","C8","C9")]),
        ("C6 · матрица решений / 34",[(k.upper()+" · "+str(val["C6"][k]),val["C6"][k]/34)
                                       for k in ("tn","fp","fn","tp")]),
        ("C6 · Macro-F1 без группы",[(k,t["ablation"][k]["f1"]) for k in
                                      ("all","no_relative","no_robust","no_behavior","no_context")]),
        ("C6 · риск при покрытии · валидация",[(f'{q["threshold"]:.2f} / {q["coverage"]:.2f}',q["risk"])
                                                for q in val["C6"]["curve"]]),
        ("C6 · Macro-F1 при случайной потере",[(str(i)+"%",t["shifts"]["random"][str(i)]["f1"]) for i in e.LOSS]),
        ("FPR по конфигурациям · B7",[(k+" · "+str(i),v/36) for k in ("C2","C6")
                                      for i,v in enumerate(data["factors"][k]["by_env"])])]
    out = ['<svg xmlns="http://www.w3.org/2000/svg" width="1160" height="1530" viewBox="0 0 1160 1530">',
           '<rect width="100%" height="100%" fill="#f3f6fa"/>',
           '<g font-family="Arial,sans-serif" fill="#152e48" font-size="16">',
           '<text x="32" y="40" font-weight="bold" font-size="23">Филин · B4–B7 / Доли на шкале от 0 до 1</text>',
           '<text x="32" y="69">Валидация — 34 окна, 3 запуска. Контроль B7 — 144 окна, 12 запусков. Риск — порог / покрытие.</text>']
    for i,(title,items) in enumerate(panels):
        out.append(f'<g transform="translate({24+i%2*570} {90+i//2*286})"><rect width="542" height="270" rx="9" fill="white"/>')
        out.append(f'<text x="18" y="31" font-size="18" font-weight="bold">{escape(title)}</text>')
        for j,(name,value) in enumerate(items):
            y = 60+j*26
            color = "#bc5429" if i in (1,2,3,7,9) else "#137572"
            out.append(f'<text x="18" y="{y}">{escape(name)}</text>')
            if value is not None:
                out.append(f'<rect x="154" y="{y-13}" width="292" height="13" fill="#eef2f6"/>')
                out.append(f'<rect x="154" y="{y-13}" width="{value*292:.3f}" height="13" fill="{color}"/>')
            out.append(f'<text x="463" y="{y}">{fmt(value)}</text>')
        out.append('</g>')
    return "\n".join(out+["</g></svg>"])+"\n"

def report(data):
    t = data["trial"]
    val,h = t["validation"],data["holdout"]
    factors = data["factors"]
    audit = data["audit"]
    rows = data["inventory"]
    clusters = data["clusters"]
    pilot = clusters[0]
    neighbors = [r for r in data["previous_neighbors"] if r["rms"]<.1]
    near_same = sum(r["same_family"] for r in neighbors)
    signatures = data["shortcuts"]
    families = {cell[0] for cluster in clusters for cell in cluster["plan"]["cells"]}
    def reasons(origin):
        return Counter(code for r in rows if r["source"]==origin and
                       (origin!="B1" or r["split"]=="test") for code in r["refusal"]["reasons"])
    def line(key):
        v,w = val[key],h[key]
        i=int(key[1:])
        return [key,METHOD[i],VERSION[i],["116","—","20","20"][i] if i<4 else ("104" if i==8 else "116"),
                *[v[k] for k in ("f1","recall","precision","fpr","coverage","risk","brier")],
                w["fp"],w["fpr"],w["coverage"],w["risk"],data["decisions"][key]]
    def comparison():
        return table("Код Метод Вход Обучение F1 Recall Precision FPR Coverage Risk Brier FP_B7 FPR_B7 Cov_B7 Risk_B7 Решение",
                     [line(k) for k in e.IDS])
    def delta(k):
        v=data["diffs"][k]
        return f'{v["mean"]:+.3f} [{v["ci"][0]:+.3f}, {v["ci"][1]:+.3f}]'
    def primary(k,name):
        pair=factors[k]["pairs"][name]
        return f'{pair["mean"]:+.3f}, ДИ [{pair["ci"][0]:+.3f}, {pair["ci"][1]:+.3f}], p_Bonf = {pair["adjusted"]:.3f}'
    def effect(k,field):
        return factors[k]["pairs"][field]["mean"]
    def support(k,field):
        pair=factors[k]["pairs"][field]
        if (abs(pair["mean"]) if field=="reuse" else pair["mean"])>=.2 and pair["adjusted"]<.05:
            return "есть поддержка"
        return "поддержка не установлена"
    def mistakes(key,truth):
        return ", ".join(name.split("/")[-1] for name,y,d in zip(t["validation_ids"],data["validation_truth"],
                          val[key]["decisions"]) if y==truth and d==1-y) or "нет"
    def degradation():
        return table("Потери Режим Удалено F1 Recall FPR Уверенность Флаг Покрытие_фильтра Риск",
          [[str(i)+"%",mode,q["lost"],q["f1"],q["recall"],q["fpr"],q["confidence"],q["flag"],
            q["filtered"]["coverage"],q["filtered"]["risk"]]
           for mode,levels in t["shifts"].items() for i,q in sorted(levels.items(),key=lambda z:int(z[0]))])
    def groups():
        return table("Группа F1 Recall FP FN",[[k,q["f1"],q["recall"],q["fp"],q["fn"]]
            for k,q in t["ablation"].items()])
    def counts():
        return table("Метод TP FP TN FN Отказ Пропуски_всего FP_B7 TN_B7 Отказ_B7",
            [[k,*[val[k][n] for n in ("tp","fp","tn","fn","abstain","missed_all")],
              h[k]["fp"],h[k]["tn"],h[k]["abstain"]] for k in e.IDS])
    def decisions():
        return table("Метод E0 E1 E2 E3 Новые/12 FP/1000 FP/запуск p95_мс",
            [[k,*factors[k]["by_env"],sum(factors[k]["novel"]),h[k]["false_per_1000"],
              h[k]["fp_per_run"],t["timings"][k]["ms"][1] if k in t["timings"] else None] for k in e.IDS])
    def calibration():
        return table("C6 Brier ECE NLL",[[k,q["brier"],q["ece"],q["nll"]] for k,q in
                     {"исходный":val["C6"],**t["uncertainty"]["calibration"]}.items()])
    def policies():
        return table("Фильтр Покрытие Риск Отказ Верных_отклонено",
           [[k,q["coverage"],q["risk"],q["abstain"],q["correct_rejected"]]
            for k,q in t["uncertainty"]["policies"].items() if k!="confidence_plus_confidence"])
    def factors_table():
        return table("Метод 4→12 10→90_мс Повтор Взаимодействие Смены_длина Смены_повтор",
             [[k,*[effect(k,f) for f in ("length","pause","reuse","length_reuse")],
               factors[k]["pairs"]["length"]["flips"],factors[k]["pairs"]["reuse"]["flips"]] for k in e.IDS])
    def observed():
        return table("Показатель Граница Окон_≤ FP_≤ Окон_выше FP_выше",[
          [k,v["cut"],*[q[h] for q in v["groups"] for h in ("n","alarms")]]
          for k,v in factors["C2"]["associations"].items()])
    def abstain():
        return table("Опыт Малая_разница Конфликт Мало_данных Далёкий_прототип",
                     [[k,*[reasons(k)[r] for r in ("low_hypothesis_margin","detector_disagreement",
                       "insufficient_telemetry","excessive_prototype_distance")]] for k in ("B1","B2","B3")])
    v = val["C6"]
    loss = t["shifts"]["random"]
    def reliability():
        return table("Интервал N Средняя_оценка Частота",[
            [f"{i/5:.1f}–{(i+1)/5:.1f}",n,score,observed] for i,n,score,observed in v["bins"]])
    return f"""# Устойчивость обнаружения в «Филине». Опыты B4–B7

## 1. Задача и вывод

Статус PARTIAL. Проверяли, переносится ли решение при изменении длины серии,
темпа, числа клиентских потоков и способа открытия соединений. Расширение
обучения снизило частоту ложных тревог C4 относительно C2 на контрольных
нормальных сеансах. Для оценки полноты на новых условиях нужны новые
положительные примеры. К независимой проверке кандидаты не допущены.
На B7 C2 и C3 дали {h["C2"]["fp"]} и {h["C3"]["fp"]} ложных тревог.
C4 и C5 дали {h["C4"]["fp"]} и {h["C5"]["fp"]}. Столько же дал
тривиальный C0. Штатный C1 отказался в {h["C1"]["abstain"]} случаях,
все {h["C1"]["fp"]} принятых решения оказались ошибочными.

B4 и B7 — PARTIAL. B5 и B6 — PASS_WITH_LIMITATIONS. Независимость
между сетями, переносимость и готовность к внешней проверке — NOT_PROVEN.
Автоматизация и воспроизводимость локальных вычислений — PASS_WITH_LIMITATIONS.

[Протокол](detection-b47-protocol.json) · [Фиксация моделей](detection-b47-lock.json) ·
[Прогнозы и агрегаты](detection-b47-results.json) · [Графики](detection-b47.svg)

## 2. Предыдущие опыты и отказы

Проверены 64 окна B1 по журналам, событиям, PCAP и пакетам признаков.
Прогнозы B2 и B3 повторены на 72 окнах, 504 запросах и шести запусках.
Модель B1 поднимала тревогу в 36 и 31 окне, лес в 25 и 22. При потере
половины событий B1 результат 0,486 относится к отдельному способу
искажения с утратой исходных сетевых признаков. Сравнение с B6 непрямое.

На контроле B1 из 24 решений были отклонены все. Исторический индикатор
тревоги равен единице только при решении 1. Поэтому десять нормальных
случаев оказались отрицательными по сигнализации и 14 положительных
пропущены. Полусумма 20/34 и нуля даёт 0,294. Для классификации при
нулевом покрытии Macro-F1 и условный риск не определены.

Причины пересекаются. B1 содержит два контрольных запуска, B2 и B3 по три.
Порог разрыва гипотез равен 0,12, расстояния до прототипа 0,42.
Слабое разделение гипотез и конфликт лидеров встречаются вместе.
Отдельное решение о неизвестном классе по отказу не выводим.
В inventory сохранены оценки, выбранные гипотезы, сигналы отказа,
доступные группы и источники каждого окна. История и доверенные роли
недоступны. Они не заменены метками сценария.

{abstain()}

## 3. Гипотезы

Условия и границы поддержки определены заранее в протоколе. H1 и H2
проверены на 12 кластерах. Остальные сопоставления поисковые.

- H1. Длина, C2. {primary("C2","length")}. Вывод — {support("C2","length")}.
- H2. Повторное соединение, C3. {primary("C3","reuse")}. Вывод — {support("C3","reuse")}.
- H3. Разность FPR C4 и C2 равна {delta("C4-C2")}. Вместе с расширением менялась частота классов.
- H4. C6 относительно C4 даёт {delta("C6-C4")}. Изменение полноты на валидации {v["recall"]-val["C4"]["recall"]:+.3f} выходит за допустимую потерю.
- H5. Не проверена. Доверенных пар ролей нет.
- H6. C2 допустил {h["C2"]["confident_errors"]} ошибок с уверенностью от 0,9 на B7. Высокая оценка не гарантирует верность.
- H7. При случайной потере 50% доля сигналов недостаточности выросла на {loss["50"]["flag"]-loss["0"]["flag"]:.3f}. Это чувствительность к ухудшению входа.
- H8. Разница Macro-F1 C7 и C6 равна {val["C7"]["f1"]-v["f1"]:+.3f}. Промежуточный результат на одной валидации.
- H9. Конфигурация распознаётся со сбалансированной точностью {signatures["environment"]["balanced"]:.3f}. Возможность смещения подтверждена, его причинный вклад неизвестен.
- H10. Подходящих размеченных пар с идентичными событиями нет. Близость разрешённых и подозрительных действий даёт основание для следующего опыта.

## 4. Среда

Один хост Windows, Docker {pilot["info"]["engine"]}, Python {pilot["info"]["python"]},
scikit-learn {pilot["info"]["sklearn"]}, NumPy {pilot["info"]["numpy"]}. Контейнеры
внутреннего моста с отдельными ограничениями памяти и CPU. Сбор по одному
запуску. В каждой конфигурации один IP клиента и один HTTP-сервис. E0 — один
клиент, E1 — два параллельных клиента в одном контейнере. E2 и E3 повторяют
их с параллельным опросом. Новых сетей предприятий и независимых реализаций
генератора нет. Идентификаторы образов, версии и ревизии записаны в clusters.

Основные источники — conn.log и http.log Zeek. В истории есть также журнал
аутентификации. Старый tcpdump захватывал TCP на eth0, встроенный DNS Docker
не учитывался, нормализатор не разбирал dns.log. В отдельном опыте два
A-запроса filin.test по UDP к локальному ответчику дали
{data["dns"]["values"]["query_count"]:.0f} события, {len(data["dns"]["values"])} признаков,
статус {data["dns"]["status"]}. При отсутствии источника получен
{data["dns"]["missing"]}. Этот контроль исключён из данных моделей.

## 5. Корпус

{len(clusters)*12} новых сеансов с отдельными захватами, {data["requests"]} запросов,
{len(families)} профилей GET, {len(clusters)} запусков с пересозданием цели.
Пилот — 12 окон, обучение — 96, валидация и калибровка по 24,
поздний контроль — 144. Профили включают опрос, чтение, повтор,
восстановление после 404 и смешанные маршруты. Это варианты поведения
одного HTTP-клиента. Передача файлов, независимые пользователи,
резервное копирование и массовые обновления не моделировались.
Пилот занял {pilot["seconds"]:.1f} с. План ограничен точностью кластерной оценки.
Даже ноль проблемных запусков из 12 допускает долю 22,1% по односторонней
95%-й биномиальной границе при независимости запусков.

## 6. Независимость

Всего {audit["n"]} окон с историей, {audit["groups"]} групп,
{audit["raw"]} различных исходных записей, {audit["vectors"]} различных исходных
векторов. Совпадений PCAP, идентификаторов сессий, пакетов и исходных записей
нет. Пересечений интервалов событий — {len(audit["overlaps"])}. Сессии вложены
в запуски. Общая машина, сервис и реализация генератора сохраняют зависимость.

Для B1 заново рассчитан RMS по 139 позициям после обучающей импутации
и стандартизации. Ниже 0,1 оказались {len(neighbors)} из 24 контрольных окон.
В {near_same} случаях совпал сценарий. Остальные пары относятся к похожим
опросам и поиску сервисов, включая разрешённое сканирование. Проекция
теряет различия намерений и порядка. Общие шаблоны правдоподобно объясняют
близость. Доказательств копирования записей нет. Все соседи указаны в previous_neighbors.

## 7. Дизайн

Внутри запуска перемешаны восемь комбинаций 4 или 12 операций, 10 или 90 мс
паузы после предыдущего ответа и двух режимов TCP.
Ещё четыре профиля дают паузы 5, 20, 45, 120 или 200 мс. Фоновый поток
добавляет три обращения. Управляли числом операций основного потока.
Длительность, частота и число ошибок измерены. Профили факторной части
обучения меняются по блокам. В контроле каждый из трёх профилей встречается
во всех четырёх средах. Кандидаты, параметры и пороги зафиксированы до
генерации B7. [Исходная фиксация](detection-b47-freeze.json) хранит
состояние f500917. После сбора до записи маркера открытия в 9e113c4
исправлено построение пути к complete.json. Изменился только хеш
evaluate_b47.py в файле фиксации. Повтор допускает только сверку того же
снимка. При повторном обучении совпали численные параметры и прогнозы.
Для всех 300 закрытых окон повторно вычислены признаки. Дополнительно
Zeek повторно разобрал пилотный захват в контейнере без сети.
Полную матрицу Docker с созданием подозрительного трафика не запускали.

## 8. Зависимость от условий наблюдения

На 96 окнах восьми обучающих запусков старый логит дал
{signatures["logit"]["alarms"]} тревог, лес {signatures["forest"]["alarms"]},
сокращённая модель {signatures["short"]["alarms"]}. В насыщенных группах
разница решений нечувствительна к сдвигу оценок. На одних HTTP-признаках
точность распознавания конфигурации составила {signatures["environment_http"]["balanced"]:.3f}.
В трёх группах B1 удалось предсказать семейство генератора с точностью
{signatures["generator"]["balanced"]:.3f} и наличие аутентификации по сети и времени
с точностью {signatures["auth_source"]["balanced"]:.3f}. Все показатели сбалансированы.
Генератор связан с семейством действия. Адреса и идентификаторы не входят в обучение.

По 48 пар на фактор, 12 кластеров B7. Взаимодействие — разность эффектов
длины при общем и новом соединении. Для C1 учитывается наличие тревоги.

{factors_table()}

Наблюдаемые срезы C2 на 144 окнах тех же запусков. Граница — медиана либо
меньшее бинарное значение. Время в мс, частота в запросах/с. Ошибки и
разнообразие ресурсов связаны с маршрутом. Причинный вывод по срезам невозможен.

{observed()}

## 9. Признаки behavior_b47_v1

H4 относится к относительным, робастным и последовательным показателям.
Для структуры взаимодействия проверяется применимость к H5 без подстановки
ролей. Пусть n — число HTTP-запросов, m — число потоков, a — число попыток
аутентификации. Доли безразмерны. При нулевом знаменателе, недостатке
событий или недоступном источнике результат отсутствует. Заполнение
медианой и стандартизация выполняются только по обучению. Для неизмеряемых
столбцов применяется нулевая константа после учёта отсутствия.

| Группа | Идентификатор | Определение и минимум |
|---|---|---|
| relative | per_flow | n/m, запросов на поток, n и m от 1 |
| relative | resource_share | Мощность множества путей / n, n от 1 |
| relative | error_share | Число HTTP-ответов от 400 / n, n от 1 |
| relative | rate | (n−1) / размах времени запросов в секундах, n от 2 |
| robust | gap_median | Медиана интервалов HTTP, при отсутствии HTTP по потокам, мс, от 2 событий |
| robust | gap_mad_ratio | Медиана абсолютных отклонений интервалов от медианы / медиана, от 3 интервалов |
| robust | byte_mad_ratio | Аналогично по байтам потоков, m от 3 |
| behavior | adjacent_repeat | Доля совпадений соседних путей среди n−1 переходов, n от 2 |
| behavior | concentration | Сумма квадратов частот путей после деления частот на n, n от 1 |
| behavior | half_overlap | Размер пересечения множеств путей половин / размер объединения, n от 4, лишний элемент справа |
| context | service_share | Различные цели-сервисы / m, m от 1, полное связывание |
| context | flow_failure | Доля неуспешных соединений по action.outcome, m от 1 |
| context | account_share | Различные учётные записи / a, a от 1 |

Сортировка событий и медианы требуют O(N log N), проходы и множества
O(N) памяти и в среднем O(N) времени после упорядочивания. На коротких
сериях доли скачкообразны. Два одинаковых пути не означают одинаковой
цели пользователя. Потоков может быть больше, чем HTTP-сеансов.
В тестах проверены ручные эталоны, повторы, короткие и пустые ряды,
недопустимые числа, утечка меток и будущего. Межоконная история выключена.

## 10. Сравнение

Обучение использует 20 окон B1 и 96 новых, всего 10 запусков.
C2 и C3 загружены из исходных файлов по SHA-256. C4–C7 обучены
с теми же семействами алгоритмов, что и C2–C3. Логит с L2, лес из
100 деревьев глубины до четырёх, seed 42. C8 сравнивает среднее абсолютное
отклонение от покоординатных медиан с 95-м процентилем по нормальной
части обучения. C9 использует error_share, gap_mad_ratio, adjacent_repeat,
service_share, flow_failure. Порог классификации 0,5. Отказ C1 сохранён.

## 11. Результаты

Первые семь метрик относятся к валидации из 34 окон трёх запусков,
включая шесть положительных из одного запуска B1. Затем приведён B7,
144 нормальных сеанса 12 запусков. Количество независимых сетей неизвестно.
F1 — Macro-F1. Риск условный. Brier на одноклассовом контроле не приводится.
Для C1 полнота учитывает все положительные, FPR все нормальные.
Классификационные метрики при отказах приведены отдельно в JSON.

{comparison()}

Матрицы считают принятые решения. Пропуски включают отказ на положительных.

{counts()}

![Графики опытов](detection-b47.svg)

## 12. Статистика и вклад групп

Для подтверждающих сравнений использованы все перестановки знака разности
внутри 12 запусков и поправка Бонферрони на два теста. Предполагается
симметрия разностей при нулевой гипотезе. Интервалы — процентили 2000
групповых ресэмплирований с seed 4711. Общий хост и малая выборка
ограничивают их применимость. В частности, вырожденный интервал при
одинаковых исходах не означает отсутствия неопределённости вне стенда.

Поисковые разности FPR на B7 с условными интервалами 95% для C5−C3
равны {delta("C5-C3")}, для C7−C5 {delta("C7-C5")}, для C7−C6 {delta("C7-C6")}.
Двухклассовое превосходство по одному положительному запуску не проверяется.

Абляции на тех же трёх валидационных запусках. original_logit и original_forest
обучены на 20 исходных окнах с новыми признаками. trimmed исключает из
исходного пространства поля с именами счётчиков, длительности, интервалов,
объёма и интенсивности. Это приближённая проверка, зависимости могут сохраниться.

{groups()}

Наиболее заметна потеря при исключении структурного контекста.
Устранение последовательных характеристик не изменило F1. Высокое
качество расширенного леса на прежних признаках не позволяет приписать
улучшение нормализации.

## 13. Ложные тревоги

Валидационные ложные тревоги C6 — {mistakes("C6",0)}.
Повторные штатные отказы аутентификации похожи на подозрительные попытки.
В B7 E0–E3 по 36 окон и три запуска. Два новых маршрута дают суммарно
12 окон. Единица времени между захватами произвольна, поэтому тревоги в час
не оцениваются. p95 измерен на 34 одиночных вызовах без построения признаков.
C1 использует уже сохранённое решение, время его чтения исключено.

{decisions()}

## 14. Пропуски

Пропуски C6 — {mistakes("C6",1)}. У C4 — {mistakes("C4",1)}.
Регулярность и повторяемость характерны также для разрешённого опроса.
Неизвестны намерения и санкционированность. Нулевые пропуски на B7
неинформативны из-за отсутствия положительного класса.

## 15. Неопределённость

Калибровка C6 выполнена на отдельных 34 окнах трёх запусков.
Оценка на валидации, 34 окна из трёх других запусков. ECE использует
пять равных диапазонов. В JSON bins содержат число наблюдений, среднюю
оценку и долю положительных. AURC пересчитывается по границам равных оценок.

{calibration()}

Эмпирическая калибровка C6 до преобразований на тех же трёх запусках.
Пустые диапазоны опущены.

{reliability()}

{policies()}

Порог уверенности 0,8. Новизна — превышение 95-го процентиля нормы
стандартизованного вектора обучающих данных. Конфликт — расхождение
C6 и C7. Недостаточность — менее четырёх событий. Отдельная проверка
качества отмечает отсутствующие потоки, менее трёх запросов, повторы
исходной записи, совпавшие временные отметки либо более половины
недоступных значений. Отсутствие доверенной роли постоянно.
Фильтры применены по отдельности и вместе с порогом уверенности.
Conformal-гарантии не заявляются из-за зависимости и сдвига распределений.

## 16. Деградация

Копии тех же 34 окон, три запуска. Удаляется округлённая доля событий
без возвращения либо непрерывный фрагмент. Один seed на режим, результаты
могут быть немонотонны. Отдельно удалён источник либо целый блок
признаков. Удаление блока явно отмечено в диагностическом фильтре.
Число потерь известно только контроллеру. Полнота, F1 и FPR указаны до
фильтра, последние два столбца после отказа по качеству.

{degradation()}

## 17. Переносимость

Вложенные проверки C6 ограничены обучающей частью. При исключении
семейства теста все связанные запуски удаляются из обучения целиком.
При исключении http.client из обучения получено
{next(r["fp"] for r in t["transfer"]["generator"] if r["name"]=="http.client")} ложных
тревог на 96 окнах восьми запусков. Поочерёдное исключение конфигураций
даёт {", ".join(str(r["fp"]) for r in t["transfer"]["config"] if r["name"] in ("0","1","2","3"))}
ложных тревог на 24 окнах каждой среды, по два запуска.
Для ряда исторических семейств после исключения связанных групп исчезают
положительные примеры. Такие срезы помечены unavailable. Поздний B7
проверяет только нормальный класс. Межсетевой и межсенсорный перенос не измерен.

## 18. Отрицательные результаты

Все три калибратора ухудшили Brier C6. Новые признаки не обеспечили
преимущества над расширенным исходным пространством. Отказ по качеству
может удалять правильные решения. Кандидаты с недостаточной полнотой
или превышением FPR не проходят допуск. C5 требует новых положительных
данных, в том числе из других сред. Ранее отклонённые модели сохраняют статус.

## 19. Ограничения и воспроизводимость

Захват в holdout-03 не получил подтверждения полноты. Запуск повторён до открытия.
Сумма времени попыток {data["seconds"]:.1f} с без подготовки окружения,
объём локального каталога при сборке {data["bytes"]} байт.
Память Python по отсчётам в конце запусков до {max(r["rss"] for r in clusters)/2**20:.1f} МиБ.
Обучение набора с загрузкой старых моделей {t["train_seconds"]:.3f} с,
RSS процесса оценки {t["rss"]/2**20:.1f} МиБ. Пиковое потребление Docker
не измерялось. Число технически прерванных попыток {len(data["interruptions"])}.
Их окна не учитывались, соответствующий кластер повторялся целиком.
Завершённые запуски исключаются из повторного сбора по контрольным суммам.

Из корня проекта требуется Python с зависимостями B1. Команды для новой
кампании применимы в отдельном рабочем каталоге без локальных данных B4,
с исходными образами, журналами и моделями B1–B3. Для новой фиксации
используйте отдельную копию с актуальным кодом без старого lock.
Хеш протокола при локальном replay зависит от исходных окончаний строк
(LF внутри, CRLF в конце). Для проверки опубликованных данных verify
восстанавливает эти байты в памяти. Не заменять
опубликованные результаты. Независимые запуски не обязаны давать те же PCAP.
Повтор обработки от журналов проверяет связи событий и заново строит признаки.
Контрольный набор закрыт процедурно, без внешнего хранителя.

```text
python -m ml.experiments.audit_b47 history
python -m ml.experiments.campaign_b47 plan all
python -m ml.experiments.campaign_b47 preflight main
python -m ml.experiments.campaign_b47 run pilot
python -m ml.experiments.campaign_b47 run main
python -m ml.experiments.campaign_b47 status all
python -m ml.experiments.campaign_b47 resume main
python -m ml.experiments.dns_b47
python -m ml.experiments.audit_b47 main
python -m ml.experiments.shortcut_b47
python -m ml.experiments.evaluate_b47 freeze
```

После локального коммита фиксации моделей выполняются следующие шаги.

```text
python -m ml.experiments.campaign_b47 run holdout
python -m ml.experiments.campaign_b47 resume holdout
python -m ml.experiments.evaluate_b47 open
python -m ml.experiments.campaign_b47 verify all
python -m ml.experiments.campaign_b47 replay all
python -m ml.experiments.evaluate_b47 replay
python -m ml.experiments.report_b47 build
python -m ml.experiments.report_b47 verify
python -m ml.experiments.report_b47 render
```

Для чистого клона доступны проверка агрегатов verify и построение отчёта
render последнего модуля. Локальные бинарные модели и захваты не публикуются.

## 20. Заключение

Результаты поддерживают расширение штатной активности как способ уменьшить
ложные тревоги на том же стенде. Проверить распознавание при смене среды
можно после получения независимо размеченных положительных сеансов,
сбалансированных по темпу, режиму соединений и источнику. Следует
заранее разделить генераторы и окружения, повторить оценку на новых
запусках с доверенным контекстом и удержать слепую выборку закрытой.
"""


def main():
    mode, = sys.argv[1:]
    if mode not in ("build","render","verify"):
        raise SystemExit("use build, render or verify")
    data = collect() if mode=="build" else b.read(PUBLIC)
    verify(data)
    if mode=="build":
        b.save(PUBLIC,data)
    if mode!="verify":
        REPORT.write_text(report(data),encoding="utf8",newline="\n")
        CHART.write_text(charts(data),encoding="utf8",newline="\n")
    else:
        if REPORT.read_text("utf8") != report(data) or CHART.read_text("utf8") != charts(data):
            raise ValueError("report mismatch")
    print("B4-B7",mode,"OK")


if __name__ == "__main__":
    main()
