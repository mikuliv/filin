"""Пересчитываемая сводка B8–B12. Никакого подбора по результатам."""
import sys
from collections import Counter
from html import escape

import numpy as np

from ml.experiments import campaign_b812 as c, metrics_b812 as m, corpus_b812 as data
from ml.experiments.campaign_b812 import b, ROOT, DOC, LOCK

PUBLIC = DOC/"b812-results.json"
REPORT = DOC/"filin-generalization-reliability-b812.md"
FIG = DOC/"b812-summary.svg"
METHODS = ["D0","D1","C5-R","C6-R","C9-R","D2","D3","D4","D5","D6","P2","P3","P4","P5","P6","P7"]
RANK = ["R1","margin","entropy","R2","R3","R4","R12","R13","meta"]


def pack():
    trial = b.read(ROOT/"trial.json")
    test = b.read(ROOT/"final.json")
    rows = data.load(c.PHASES)
    if data.check(rows)!=sum(c.SPEC["groups"].values()):
        raise ValueError("group mismatch")
    raw = {v["raw"] for v in rows}
    previous = b.read(DOC/"detection-b47-results.json")
    prior = previous["inventory"]+previous["holdout_rows"]
    docker = data.docker_test()
    if {v["pcap"] for v in prior}&{v["raw"] for v in docker}:
        raise ValueError("historical PCAP")
    audit = {}
    for key in ("B1","B2","B3","B7"):
        selection = [v for v in prior if (v.get("source","B7")==key and (key!="B1" or v["split"]=="test"))]
        audit[key] = dict(n=len(selection),abstain=sum(v["native"][1]==-1 for v in selection),
                          reasons=dict(Counter(reason for v in selection for reason in
                                               v.get("reasons",v.get("refusal",{}).get("reasons",[])))))
    records = []
    for phase in c.PHASES:
        for item in c.plan(phase):
            stat = c.verify(item)
            v = b.read(ROOT/item["id"]/"vectors.json")
            records.append(dict(phase=phase,group=item["index"],env=item["env"],gen=item["gen"],
                                seed=item["seed"],seconds=stat["seconds"],cpu=stat["cpu"],rss=stat["rss"],
                                extraction=v["seconds"],digest=b.canonical_digest(stat["files"]),
                                start=v["rows"][0]["start"],end=v["rows"][-1]["end"]))
    for key in ("validation","internal"):
        trial[key] = {k:v for k,v in trial[key].items() if k in ("metrics","rank","calibrated","conformal")}
    # Per-window evidence stays local. Store compact decisions and reproducible group references.
    test["states"] = [[int(v["deviation"]),int(v["abstained"]),int(v["out_of_distribution"]),
                       int(v["conflict"]),v["reason"]] for v in test["states"]]
    conflicts = {}
    for row in rows:
        if row["phase"]!="internal":
            continue
        key = tuple(row["v"][k] for k in ("flow_failure","service_share","byte_mad_ratio"))
        conflicts.setdefault(key,set()).add(row["y"])
    status = {k:"INSUFFICIENT_EVIDENCE" if k.startswith("P") else "REJECTED" for k in METHODS}
    return dict(schema_version="filin_b812_results_v1",holdout=test,trial=trial,lock=b.read(LOCK),
                opened=b.read(ROOT/"opened.json"),status=status,history=audit,
                diagnostic=b.read(ROOT/"diagnostic.json"),oof=b.read(ROOT/"oof.json"),
                groups=records,raw_count=len(raw),projections=sum(len(v)==2 for v in conflicts.values()),
                stress=b.read(ROOT/"degradation.json"),bytes=c.resource(0),
                docker=[b.read(p) for p in sorted(ROOT.glob("docker/*/time*.json"))])


def verify(d):
    lock = b.read(LOCK)
    initial = b.read(DOC/"b812-lock-v1.json")
    initial["code"]["study_b812.py"] = lock["code"]["study_b812.py"]
    if initial!=lock or d["lock"]!=lock or c.code()!=lock["code"]:
        raise ValueError("freeze")
    if lock["design"]!=b.canonical_digest([c.SPEC,c.AMEND]):
        raise ValueError("design")
    h = d["holdout"]
    if len(set(h["raw"]))!=960 or len(set(h["groups"]))!=48 or len(d["groups"])!=158:
        raise ValueError("holdout membership")
    if set(h["groups"])!={v["group"] for v in d["groups"] if v["phase"]=="holdout"}:
        raise ValueError("group")
    runs = []
    for f in d["oof"]["folds"]:
        if set(f["fit"]) & set(f["test"]):
            raise ValueError("leak")
        runs.extend(f["test"])
    if len(runs)!=len(set(runs)) or set(runs)&set(h["groups"]):
        raise ValueError("OOF")
    for k in METHODS:
        p,dec = h["predictions"][k]
        q = m.metric(h["y"],p,dec,k not in ("D0","D1","D5"))
        if any(not b.compare(v,h["metrics"][k][name]) for name,v in q.items()):
            raise ValueError("metric "+k)
    err = np.array(h["predictions"]["D3"][1])!=h["y"]
    for k in RANK:
        scores = np.array(h["scores"][k])
        q = m.error_metrics(err,scores,k in ("R1","R12","R13","meta"))
        if not all(b.compare(v,h["rank"][k][name]) for name,v in q.items()):
            raise ValueError("rank "+k)
    if any(v=="ELIGIBLE_FOR_INDEPENDENT_VALIDATION" for v in d["status"].values()):
        raise ValueError("no independent positive source")


def fmt(x):
    if x is None:
        return "N/A"
    return f"{x:.3f}" if isinstance(x,float) else str(x)


def table(header,rows):
    return "\n".join("| "+" | ".join(fmt(v).replace("|","&#124;") for v in row)+" |" for row in
                     [header.split(),["---"]*len(header.split()),*rows])


def avg(d,mode,key,level=0):
    return float(np.mean([r[key] for r in d["stress"][mode] if r["level"]==level]))


def domains(h,k):
    values = []
    for mask in (np.array(h["gen"])!=2,np.array(h["gen"])==2):
        p,dec = h["predictions"][k]
        values.append(m.metric(np.array(h["y"])[mask],np.array(p)[mask],np.array(dec)[mask],False))
    return values


def hypotheses(d):
    h = d["holdout"]
    pred = h["predictions"]
    q,z = h["metrics"],h["rank"]
    def delta(k):
        a,bx = domains(h,k)
        return bx["f1"]-a["f1"]
    origin = d["trial"]["origin"]["gen"]
    err = np.array(pred["D3"][1])!=h["y"]
    conflict = np.array(pred["D3"][1])!=pred["D2"][1]
    result = [q["D3"]["fpr"]-q["D6"]["fpr"],d["diagnostic"]["C5-R"]["f1"],origin["full"],
              abs(delta("D3")),delta("D2")-delta("C5-R"),
              z["R12"]["auroc"]-z["R1"]["auroc"],z["R13"]["auroc"]-z["R1"]["auroc"],
              float(err[conflict].mean()-err[~conflict].mean()),
              z["R1"]["rank_risk"][4]-z["meta"]["rank_risk"][4],
              (q["D3"]["tp"]-q["P7"]["tp"])/q["D3"]["positive"],q["D4"]["f1"]-q["D2"]["f1"],d["projections"]]
    intervals = dict(h["intervals"],G3=origin["group_ci"])
    limits = [-.05,.90,.65,.05,.05,.02,.02,.05,.02,.05,-.02,None]
    for i,(v,limit) in enumerate(zip(result,limits),1):
        key = f"G{i}"
        ci = intervals.get(key)
        status = "Недостаточно данных"
        if ci:
            lo,hi = ci
            if i in (1,2):
                status = "Поддержана" if hi<=limit else "Отклонена" if lo>limit else status
            else:
                status = "Поддержана" if lo>=limit else "Отклонена" if hi<limit else status
            if i==1 and intervals["recall"][0]<-.05:
                status = "Отклонена" if intervals["recall"][1]<-.05 else "Недостаточно данных"
            if i==10 and intervals["extra_fp"][1]>.05:
                status = "Отклонена" if intervals["extra_fp"][0]>.05 else "Недостаточно данных"
            if i==11 and d["trial"]["timing"]["D4"]["ms"][0]>=d["trial"]["timing"]["D2"]["ms"][0]:
                status = "Отклонена"
        if i==12:
            status = "Неполная проекция"
        yield [key,c.AMEND["hypotheses"][i-1][1],v," … ".join(map(fmt,ci)) if ci else "N/A",status]


def figure(d):
    h = d["holdout"]
    q,z = h["metrics"],h["rank"]
    err = np.array(h["predictions"]["D3"][1])!=h["y"]
    p = np.array(h["predictions"]["D3"][0])
    conf = np.maximum(p,1-p)[err]
    panels = [
        ("Распределение по группам · 158",[(k,v/158) for k,v in c.SPEC["groups"].items()]),
        ("Macro-F1 · B12",[(k,q[k]["f1"]) for k in METHODS[2:9]]),
        ("D3 · решения / 960",[(k.upper()+" "+str(q["D3"][k]),q["D3"][k]/960) for k in ("tp","tn","fp","fn")]),
        ("D3 · F1 по режимам",[(k,v["D3"]["f1"]) for k,v in h["grouped"]["env"].items()]),
        ("F1 по генераторам",[(k+" · "+g,v[k]["f1"]) for k in ("D2","D3") for g,v in h["grouped"]["gen"].items()]),
        ("D3 · уверенность ошибок",[(f"{.5+i*.1:.1f}–{.6+i*.1:.1f}",v/len(conf)) for i,v in enumerate(np.histogram(conf,5,(.5,1))[0])]),
        ("Ошибка · AURC",[(k,z[k]["aurc"]) for k in ("R1","R2","R3","R4","R12","R13","meta")]),
        ("Риск при 80% · B12",[(k,z[k]["rank_risk"][4]) for k in ("R1","R2","R3","R4","R12","R13","meta")]),
        ("F1 · случайная потеря",[(str(v)+"%",avg(d,"random","f1",v)) for v in (0,10,20,30,40,50,60,70)]),
        ("F1 · состав телеметрии",[(f"T{i+1}",avg(d,k,"f1")) for i,k in enumerate(data.MASKS)])]
    svg=['<svg xmlns="http://www.w3.org/2000/svg" width="1040" height="1780" viewBox="0 0 1040 1780">',
         '<rect width="100%" height="100%" fill="#f3f6fa"/><g fill="#18354b" font-family="Arial,sans-serif" font-size="16">',
         '<text x="30" y="34" font-size="22">Филин · B8–B12 · синтетические данные</text>',
         '<text x="30" y="62">Контроль — 960 окон / 48 групп. Потери и источники — 240 окон / 12 групп. Доли от 0 до 1.</text>']
    for i,(title,points) in enumerate(panels):
        svg.append(f'<g transform="translate({20+505*(i%2)} {84+270*(i//2)})"><rect width="490" height="256" rx="8" fill="white"/><text x="18" y="28" font-weight="bold">{escape(title)}</text>')
        for j,(name,v) in enumerate(points):
            y=56+j*25
            svg.append(f'<text x="15" y="{y}">{name}</text><rect x="125" y="{y-13}" width="280" height="13" fill="#ecf1f3"/><rect x="125" y="{y-13}" width="{280*v:.3f}" height="13" fill="#127676"/><text x="420" y="{y}">{fmt(v)}</text>')
        svg.append('</g>')
    for i,title in enumerate(["Покрытие → риск (0–1)","Оценка ошибки → частота (0–1)"]):
        svg.append(f'<g transform="translate({20+505*i} 1440)"><rect width="490" height="320" rx="8" fill="white"/><text x="18" y="30">{title}</text><path d="M50 55V265H455" fill="none" stroke="#718493"/>')
        if i:
            svg.append('<path d="M50 265L455 55" stroke="#718493" stroke-dasharray="4,4"/>')
        for k,color in [("R1","#ca5519"),("meta","#09696d")]:
            pts = [(a,bx) for _,n,a,bx in z[k]["bins"]] if i else list(zip(m.COVER,z[k]["rank_risk"]))
            points = " ".join(f"{50+405*x:.2f},{265-210*y:.2f}" for x,y in pts)
            svg.append(f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="3"/>')
            for x,y in pts:
                svg.append(f'<circle cx="{50+405*x:.2f}" cy="{265-210*y:.2f}" r="3" fill="{color}"/>')
        svg.append('<text x="30" y="265">0</text><text x="30" y="62">1</text><text x="455" y="282">1</text><text x="72" y="301" fill="#ca5519">Уверенность</text><text x="230" y="301" fill="#09696d">Модель ошибки</text></g>')
    return "\n".join(svg+["</g></svg>"])+"\n"
def report(d):
    h,t = d["holdout"],d["trial"]
    q,z = h["metrics"],h["rank"]
    records = d["groups"]
    phases = [(k,n*20,n,n*10,n*10) for k,n in c.SPEC["groups"].items()]
    def rate(k):
        a,bx = domains(h,k)
        return [k,a["f1"],bx["f1"],bx["fpr"]-a["fpr"],bx["recall"]-a["recall"]]
    def results(keys,fields):
        return [[k,*[q[k][f] for f in fields.split()]] for k in keys]
    def ppv(k,ratio):
        v=q[k]
        return m.fraction(v["recall"]*ratio,v["recall"]*ratio+v["fpr"]*(1-ratio))
    def metric_table():
        fields = "f1 recall precision fpr mcc pr coverage risk brier"
        return table("Метод "+fields,results(METHODS,fields))
    def risk_table():
        return table("Метод AUROC AP AURC R80 R90 ECE Brier",[[k,z[k]["auroc"],z[k]["ap"],z[k]["aurc"],
                      *z[k]["rank_risk"][4:6],z[k].get("ece"),z[k].get("brier")] for k in RANK])
    def policy_table():
        fields = "tp tn fp fn abstain accepted errors coverage risk recall recall_accepted"
        return table("Политика "+fields,results(["D1","D3",*METHODS[10:]],fields))
    def stress_table():
        return table("Потери F1_случ F1_блок Уверенность Риск Оценка Флаг Покрытие",
              [[v,avg(d,"random","f1",v),avg(d,"block","f1",v),
                *[avg(d,"random",k,v) for k in ("confidence","risk","estimated","flag","coverage")]]
               for v in (0,5,10,20,30,40,50,60,70)])
    def source_table():
        return table("Маска Источники Доступность F1_D3 F1_D4 Оценка_ошибки Покрытие_P6 мс",
           [[f"T{i+1}","+".join(("N","H","D","A")[int(j)] for j in mode),
             *[avg(d,mode,k) for k in ("available","f1","compact","estimated","coverage","ms")]]
            for i,mode in enumerate(data.MASKS)])
    def conformal():
        return table("Набор Покрытие Размер Пустой Оба Норма Подозрение",[
            [k,*[v["all"][f] for f in ("coverage","size","empty","ambiguous")],
             *[g["coverage"] for g in v["by_class"]]] for k,v in h["conformal"].items()])
    costs = t["timing"]
    def diagnostic():
        return table("Метод Macro-F1 Recall FPR Уверенные_ошибки FP_Docker",
            [[k,*[v[f] for f in ("f1","recall","fpr","confident_errors")],t["docker"][k]["fp"]]
             for k,v in d["diagnostic"].items()])
    def drift():
        return table("Признак KS Изменение_пропусков Медиана_train Медиана_B12",[
            [k,v["ks"],v["missing"],*v["medians"]] for k,v in h["shift"]["columns"].items()])
    def thresholds():
        return table("Метод C_цель80 R_цель80 C_риск10 R_риск10",[
            [k,*v["operating"][4],*v["operating"][-1]] for k,v in z.items()])
    def times():
        return table("Метод p50_мс p95_мс p99_мс Байт Окон/с",
                     [[k,*v["ms"],v["bytes"],v["per_second"]] for k,v in costs.items()])
    return f"""# Обобщение и достоверность решений «Филина». B8–B12

## 1. Аннотация

Статус PARTIAL. Изучены новые синтетические данные обоих классов и отдельная
проверка штатного HTTP в Docker. Основной вопрос — можно ли ранжировать ошибки
лучше, чем по уверенности классификатора, при одинаковой доле принятых решений.
На внутреннем контроле при 80% покрытия риск по уверенности равен
{z["R1"]["rank_risk"][4]:.3f}, по оценщику ошибок {z["meta"]["rank_risk"][4]:.3f}.
Внешнее обобщение и допуск к независимой валидации не установлены.

[Дизайн](b812-design.json) · [Поправка до пилота](b812-design-v1.1.json) ·
[Исходная фиксация](b812-lock-v1.json) · [Фиксация открытия](b812-lock.json) ·
[Данные расчёта](b812-results.json) · [Графики](b812-summary.svg)

## 2. Задача

Проверяем сохранение обнаружения при увеличении разнообразия штатных окон,
перенос между режимами наблюдения, качество оценки риска ошибки и возможность
сохранить сигнал при неопределённом классе. Никакие решения не меняют работу
эксплуатационных компонентов. Новые методы применимы лишь к данному опыту.

## 3. Историческая точка отсчёта

Аудит [B1–B3](filin-detection-intelligence-b.md) и [B4–B7](filin-detection-robustness-b47.md)
подтвердил 436 окон, 5614 записей и 2740 новых запросов в B4–B7. Все шесть
положительных окон прежней валидации происходят из одного запуска. В B7 были
только нормальные наблюдения. Поэтому отсутствие тревог у C5 и C0 не позволяет
сравнить их полноту. Исторические результаты и статусы сохранены.

Оригинального файла C5 в материалах B4–B7 не было. Один раз восстановлен
набор по исходному коду, трансформациям и 116 обучающим окнам с проверкой
отпечатков параметров и прогнозов валидации. Суффикс R обозначает
восстановленные экземпляры. В симуляции нет исходных 51 признака Zeek,
срабатывает историческая импутация. Это одновременно смена поведения и входа.

Диагностика до B12 — 240 окон, 12 групп с 120 примерами каждого класса.
Отдельный последний столбец — 12 нормальных PCAP трёх новых запусков.

{diagnostic()}

## 4. Исследования и границы сопоставимости

| Первоисточник | Вопрос и данные | Связь с экспериментом |
|---|---|---|
| Cantone, Marrocco, Bria, 2024. [On the Cross-Dataset Generalization of Machine Learning for Network Intrusion Detection](https://arxiv.org/abs/2402.10974) | Четыре классификатора на CIC и LycoS из разных сетей | Перенос между наборами важнее результата внутри одного. Здесь меняется только симулятор |
| Engelen, Rimmer, Joosen, 2021. [Troubleshooting an Intrusion Detection Dataset](https://intrusion-detection.distrinet-research.be/WTMC2021/) | Проверка CICIDS2017, извлечения потоков и разметки | Мотивирует аудит исходных записей. Скрытое состояние симулятора не проверяет достоверность разметки реальной сети |
| Arp и др., 2020, препринт. [Dos and Don'ts of Machine Learning in Computer Security](https://arxiv.org/abs/2010.09470) | Методологические ошибки исследований ИБ | Фиксация разбиений и отделение групп уменьшают утечку, не устраняя смещение источника |
| Geirhos и др., 2020. [Shortcut Learning in Deep Neural Networks](https://arxiv.org/abs/2004.07780) | Зависимость распознавания от побочных закономерностей | Проверяем предсказуемость происхождения для табличных данных. Самостоятельная причинность не доказана |
| Gulrajani, Lopez-Paz, 2020, препринт. [In Search of Lost Domain Generalization](https://arxiv.org/abs/2007.01434) | Сравнение на нескольких визуальных доменах DomainBed | Разделяем выбор модели и контроль. Набор доменов здесь существенно уже |
| Hendrycks, Gimpel, 2016, препринт. [A Baseline for Detecting Misclassified and Out-of-Distribution Examples](https://arxiv.org/abs/1610.02136) | Максимальная оценка класса в нейросетях на изображениях и тексте | Для леса используем тот же ориентир, без интерпретации как гарантии |
| Guo и др., 2017. [On Calibration of Modern Neural Networks](https://proceedings.mlr.press/v70/guo17a.html) | Калибровка моделей компьютерного зрения и текста | Сравниваем эмпирические частоты и оценки леса, не переносим свойства температурной шкалы |
| Geifman, El-Yaniv, 2017. [Selective Classification for Deep Neural Networks](https://arxiv.org/abs/1705.08500) | Отказ и контроль риска на изображениях | Заимствована постановка риск–покрытие. Гарантия при смене среды отсутствует |
| Tibshirani и др., 2019. [Conformal Prediction Under Covariate Shift](https://arxiv.org/abs/1904.06019) | Взвешенные предсказательные множества при известном отношении плотностей | Здесь отношения плотностей неизвестны и меняется условное распределение, оцениваем только эмпирическое покрытие |

## 5. Гипотезы

Условия и численные границы зафиксированы до пилота. G1 и G9 основные.
Для G1 вторая граница — разность полноты {q["D3"]["recall"]-q["D6"]["recall"]:+.3f},
ДИ {h["intervals"]["recall"]}. Для G10 дополнительная доля ложных сигналов
{q["D3"]["fpr"]-q["P7"]["fpr"]:.3f}, ДИ {h["intervals"]["extra_fp"]}.
G2 относится к диагностике, G3 к обучению. G12 проверена лишь по трём
компонентам T1, совпадение не доказывает тождество телеметрии.

{table("Гипотеза Критерий Оценка ДИ Решение",list(hypotheses(d)))}

## 6. Математические определения

Ошибка E равна индикатору расхождения бинарного решения и истинного класса.
Оценщик аппроксимирует P(E=1|z). Вероятностный смысл проверяется эмпирически.
Покрытие — принятые / все. Условный риск — ошибки / принятые,
при нуле принятых он не определён. Recall учитывает все положительные
окна, FPR все нормальные. В матрице отказ выделен отдельно. Accuracy
означает правильные решения / все окна. Macro-F1 и MCC для неполного
покрытия не приводятся. PR-AUC рассчитана трапециями по кривой
precision–recall, AP отдельно. AURC — сумма рисков на правой границе
каждого блока совпадающих оценок с весом доли блока. В фиксированной точке
покрытия берётся ожидаемое число ошибок внутри граничной связки.

## 7. Конвейер

Адаптер campaign_b812 использует ограничения, функции захвата и контракты
B4. Результаты групп записываются атомарно, завершённые группы сверяются
по хешам. Файл pause останавливает сбор между группами. При обычном
прерывании незакрытая попытка сохраняется, а группа начинается заново.
После аварийного завершения с оставшимся каталогом active требуется проверка
PID владельца. Автоматического удаления чужих ресурсов нет.
Исходная фиксация 1c8fb8b предшествует генерации B12. В 87c30bf до записи
маркера открытия исправлена единственная ошибка построения пути к манифестам.
В фиксации изменён только хеш study_b812.py. Первое открытие закрепляет
снимок всех групп. Повтор допускает сверку тех же прогнозов.

## 8. Происхождение данных

Два канала данных. Основной — собственная модель записей с размеченным
скрытым состоянием и вымышленными адресами. Network, HTTP, DNS и Auth
порождаются из одной записи. Их порядок не является доказательством
межисточниковой причинности. DNS в симуляции использует только filin.test.
Проверенные ранее два реальных локальных DNS-ответа не добавлялись к новым
окнам. В отдельной серии Docker доступны только Network и HTTP из Zeek.
Внешние базы не загружались. Правила проекта применяются к собственному коду.
Первичная телеметрия, бинарные модели и журналы остаются локальными.

## 9. Формирование корпуса

{table("Область Окна Группы Норма Подозрение",phases+[["Docker",12,3,12,0]])}

В каждой группе симуляции по десять окон каждого класса. Случайные
параметры нагрузки и фона общие внутри группы. Число событий и темп
задаются шестью режимами. Два семейства меняют частоту ошибок запросов
и отказов входа. Для двух изученных и одного нового варианта используются
экспоненциальные, логнормальные и пакетные интервалы. В контроле дополнительно
увеличен уровень штатных ошибок. Это три режима одной реализации.
Отдельный http.client выполняет навигацию, повторы, синхронизацию и смешанный
профиль. Все Docker-запуски на одном хосте. Классы не смешиваются с Docker
при обучении. Нет новых операционных положительных примеров.

## 10. Независимость

Проверены {d["raw_count"]} неповторяющихся исходных окон и ссылок,
границы времени, принадлежность к фазе и отсутствие общих групп.
Адресный диапазон синтеза привязан к группе и исключён из матрицы.
Время симуляции условное. Производные деградации всегда остаются
внутри internal. Захваты Docker отличаются от исторических PCAP.
Смена режима генерации не создаёт независимый источник событий.
## 11. Обобщение

На 960 окнах 48 обучающих групп (по 480 каждого класса) D2 проверен с
исключением целых групп. Обычный и стратифицированный варианты могут
совпадать из-за точного баланса меток. В качестве единственного источника
обоих классов доступен симулятор. Leave-one-source-out — NOT_ESTIMABLE.

{table("Разбиение Macro-F1 Число_частей",[[k,v["metrics"]["f1"],len(v["folds"])] for k,v in t["transfer"].items()])}

В B12 по 480 окон и 24 группы на каждый из двух доменов. Слева объединённые
изученные схемы, справа новая. Доли классов одинаковы.
В каждом из шести режимов по 160 окон из восьми групп.

{table("Метод F1_изученные F1_новый ΔFPR ΔRecall",[rate(k) for k in ("C5-R","D2","D3","D4","D6")])}

{table("Режим F1_D3 FPR_D3 Recall_D3",[[k,*[v["D3"][f] for f in ("f1","fpr","recall")]] for k,v in h["grouped"]["env"].items()])}

## 12. Сдвиг распределений

По обучению и контролю, 96 групп, 1920 окон поровну обоих классов.
KS характеризует одно измерение, групповой классификатор происхождения
проверяет совместную различимость. Изменение доли положительных
{h["shift"]["prevalence"]:.3f}. Сбалансированная точность распознавания фазы
{h["shift"]["origin"]["full"]:.3f} при ориентире 0,5. Это изменение входов
и схемы синтеза. Доказательств производственного дрейфа нет.

{drift()}

На обучении 48 групп. Ориентир случайного равномерного решения и константы
для сбалансированной точности равен обратному числу категорий.

{table("Цель Ориентир Все Компактные Отношения Разброс Поведение Контекст",[[k,*[v[j] for j in ("chance","full","compact","relative","robust","behavior","context")]] for k,v in t["origin"].items()])}

## 13. Достоверность

D3 — базовый лес. Для каждой из шести частей GroupKFold заново обучены
лес, линейная модель, импутация, шкала и ближайший сосед. Получено
{d["oof"]["errors"]} ошибок на 960 внешних прогнозах из {d["oof"]["groups"]} групп.
Значения R1 — минимум p и 1−p, R2 — евклидово расстояние до ближайшего
обучающего вектора, R3 — максимум флага недостаточности и доли пропусков,
R4 — модуль разности оценок D2 и D3. Логит ошибки meta использует четыре
входа. R12 и R13 добавляют к уверенности только новизну либо качество.
Разрыв и энтропия монотонно повторяют уверенность для двух классов.
Нет независимых фактов для R5 и R6. Состояние свидетельств представлено
числом исходных записей без утверждения независимости.

B12 — 960 окон, 48 групп, по 480 обоих классов. Частота ошибок D3
{z["R1"]["base"]:.3f}. Оценка калибровки использует десять равных
интервалов. ECE взвешивает модуль отклонения по числу наблюдений.
Для R1 Brier описывает наивную вероятностную интерпретацию.
Меньшие AURC, R80 и R90 предпочтительны.

{risk_table()}

## 14. Селективное обнаружение

P0 соответствует D1, P1 — D3. P2 и P3 применяют калибровочные квантили
уверенности и новизны. P4 проверяет достаточность, P5 — конфликт,
P6 — логит ошибки. P7 сохраняет сигнал D3, отказываясь от конкретизации
при конфликте, недостаточности или высоком риске. Таблица отражает
конкретизацию. При отказе P7 сохранила {q["D3"]["tp"]-q["P7"]["tp"]}
верных сигналов вместе с {q["D3"]["fp"]-q["P7"]["fp"]} ложными.
Специального неизвестного класса в разметке нет. Отклонение от нормы
не является доказательством инцидента. Отдельная координата новизны
не снимает и не создаёт обвинение автоматически.

{policy_table()}

Фактические покрытие C и риск R на B12 для ранее установленных порогов.
Последняя пара столбцов использует максимальное покрытие при эмпирическом
риске до 10% на калибровке. На контроле этот предел не гарантирован.

{thresholds()}

Покрытие множеств рассчитано отдельно. По 24 калибровочным группам
взяты максимумы 1−p истинного класса внутри группы и порядковая статистика
с индексом ceil(0,9·25). Из-за смены режима генерации обменность не
установлена. Формальная гарантия и conformal risk control — NOT_ESTIMABLE.
Эмпирическая доля включения метки относится к окнам контроля.

{conformal()}

## 15. Сравнение детекторов

D0 всегда выбирает норму, D1 — действующий Filin. C5-R использует 139
позиций, C6-R — 13, C9-R — 5. D2 и D3 используют 13 показателей B6 плюс
доли отрицательных DNS-ответов и отказов Auth. D4 повторяет пять признаков
C9 на новых данных. D5 использует среднее абсолютное отклонение от медиан
нормальной группы после масштабирования с порогом 95-го процентиля.
D6 обучен на всех положительных и только норме режима 0. Поэтому G1
смешивает эффект разнообразия с количеством и изменением баланса.
Для P2–P7 ранговые показатели и Brier относятся к исходному D3 до отказа.

{metric_table()}

Для константы D0 интегрирование трапециями по двум крайним точкам
даёт оптимистичную площадь. AP константы равна {q["D0"]["ap"]:.3f}.
У D3 AP равна {q["D3"]["ap"]:.3f}. Калибровка Платта изменила Brier
с {q["D3"]["brier"]:.3f} до {h["calibrated"]["brier"]:.3f}.

![Сводка распределений, ошибок и риска](b812-summary.svg)

## 16. Статистика

2000 повторов стратифицированного парного bootstrap по целым группам,
97,5% для каждой из двух первичных гипотез с поправкой Бонферрони.
Остальные интервалы 95% поисковые. Для G3 пересчитана средняя доля
верных решений по группам без повторного обучения классификатора.
Для G2 нулевое обнаружение во всех 12 диагностических группах даёт
одностороннюю верхнюю 95%-ю границу {1-.05**(1/12):.3f} на вероятность
хотя бы одного обнаружения в новой группе при независимости и стабильности.
Для нулевых тревог в 48 группах аналогичная граница {1-.05**(1/48):.3f}.
Она не относится к независимым предприятиям.

Сценарная оценка PPV = TPR·π / (TPR·π + FPR·(1−π)) при неизменных
условных частотах B12. Доли π смоделированы. Это не статистика организации.

{table("Метод 0,1% 1% 5% 10%",[[k,*[ppv(k,f) for f in (.001,.01,.05,.1)]] for k in ("D2","D3","D4","D5")])}

## 17. Ошибки, отказы и деградация

D1 отклонил {q["D1"]["abstain"]} окон B12. Причины пересекаются.
Расхождение лидеров — {h["native_reasons"].get("detector_disagreement",0)},
малый разрыв — {h["native_reasons"].get("low_hypothesis_margin",0)},
дистанция за порогом — {h["native_reasons"].get("excessive_prototype_distance",0)}.
В B7 все четыре принятых решения ошибочны. Низкое покрытие само по себе
не доказывает чрезмерной строгости политики. Прежние сигналы и локальные
оценки доступны в артефактах B4–B7. На синтетических окнах в локальном
vectors.json сохранены оценки, причины и три ведущие гипотезы.

{table("Опыт N Отказ Конфликт Разрыв",[[k,v["n"],v["abstain"],v["reasons"].get("detector_disagreement",0),v["reasons"].get("low_hypothesis_margin",0)] for k,v in d["history"].items()])}

Internal — 240 окон, 12 групп с 120 примерами каждого класса. Положительные
уровни потерь повторены с тремя seed. Таблица показывает средние.
Потеря случайных событий меняет соотношения и пропуски одновременно.
Флаг показывает наблюдаемую недостаточность, а не знание истинной потери.
Колебания между уровнями не исправлялись. N — Network, H — HTTP,
D — DNS, A — Auth. Это маскирование источников у фиксированных моделей.

{stress_table()}

{source_table()}

Дополнительные нарушения на тех же окнах. clock означает исключение
временных характеристик, reverse — смену порядка доставки, не времени событий.

{table("Изменение F1_D3 Флаг Покрытие",[[k,*[avg(d,k,f) for f in ("f1","flag","coverage")]] for k in ("partial","duplicate","reverse","short","clock","relative","robust","context","behavior")])}

## 18. Отрицательные результаты

Расширение нормальной части уменьшило FPR, но потеря полноты превысила
границу. Расхождение связано с ростом ошибок, однако объединение факторов
не дало требуемого выигрыша при одинаковом покрытии. R3 оказался константой
на полном входе. У компактного метода хуже Macro-F1. Фильтры и пороги после
открытия не менялись. Восстановленные модели имеют отдельный статус опыта,
исторический допуск не пересматривается.

{table("Кандидат Решение",list(d["status"].items()))}

## 19. Ограничения и стоимость

Общий объём локальных файлов при сборке {d["bytes"]} байт.
Суммарное время генерации синтетических записей {sum(a["seconds"] for a in records):.2f} с,
их извлечения и расчёта штатных гипотез {sum(a["extraction"] for a in records):.2f} с,
трёх запусков Docker {sum(a["seconds"] for a in d["docker"]):.2f} с.
Это суммы измеренных участков, без ожидания, тестов и построения отчёта.
Пилот — {sum(a["seconds"] for a in records[:2]):.3f} с на генерацию 40 окон,
{sum(a["cpu"] for a in records[:2]):.3f} с CPU. RSS Python при оценке
{t["memory"]/2**20:.1f} МиБ. Пиковая память всех контейнеров не измерялась.
Время моделей измерено на 60 одиночных вызовах. meta включает вычисление
базовых прогнозов и расстояний. Размер указан для сериализованного
компонента, без зависимостей.

{times()}

Для воспроизведения опубликованной части из корня проекта доступны
`python -m ml.experiments.report_b812 verify` и
`python -m ml.experiments.report_b812 render`. Для полного локального повтора
требуются исходные каталоги B4, B8 и зафиксированные файлы весов.
В чистом каталоге новую серию следует отделить от опубликованной фиксации.
Повторная обработка существующей серии не требует новой фиксации.

## 20. Заключение

Известные методы групповой проверки, ранжирования и отказа адаптированы к
контрактам проекта. Самостоятельно проверены гипотезы о пользе сигналов
новизны и конфликта. Подтверждена связь конфликта с ошибками внутри симулятора.
Новый алгоритм с доказанным преимуществом не получен. Для публикации
перспективны отрицательный результат при одинаковом покрытии и анализ
расхождения между сигнализацией и классификацией при пропусках источников.
Следующая проверка требует двух независимых источников обоих классов,
разделения по средам и повторения при контролируемой доле положительных.
Будущая слепая выборка и этап C остаются закрытыми.
"""


def main():
    mode, = sys.argv[1:]
    if mode not in ("build","render","verify"):
        raise ValueError(mode)
    d = pack() if mode=="build" else b.read(PUBLIC)
    verify(d)
    if mode=="build":
        b.save(PUBLIC,d)
        d=b.read(PUBLIC)
    for path,text in ((REPORT,report(d)),(FIG,figure(d))):
        if mode=="verify":
            if path.read_text("utf8")!=text:
                raise ValueError(path.name)
        else:
            path.write_text(text,encoding="utf8",newline="\n")
    print(mode,"OK")


if __name__=="__main__":
    main()
