"use strict";

const $ = selector => document.querySelector(selector);
const main = $("#content");
const endpoint = "/api/studies";
const decisions = {
  POSITIVE: "Положительный", NEGATIVE: "Отрицательный", ABSTAIN: "Отказ от решения",
  NOT_APPLICABLE: "Метод неприменим", UNAVAILABLE_TELEMETRY: "Нет телеметрии",
  PROCESSING_ERROR: "Ошибка обработки",
};
const statuses = {
  NEW: "Новое", UNDER_REVIEW: "На рассмотрении", NEEDS_INFORMATION: "Нужны сведения",
  CONFIRMED: "Подтверждено аналитиком", DISMISSED: "Отклонено", RESOLVED: "Разрешено",
  CLOSED: "Закрыто", REOPENED: "Открыто повторно",
};
const risks = { LOW: "Низкий", MEDIUM: "Средний", HIGH: "Высокий", UNKNOWN: "Не оценён" };
const stages = { preview: "До анализа", running: "Обработка", ready: "Готово", failed: "Ошибка" };
const applicability = { APPLICABLE: "Метод применим", NOT_APPLICABLE: "Метод неприменим", UNKNOWN: "Применимость неизвестна" };
const kinds = { conn: "Соединения", http: "HTTP", dns: "DNS" };
const groupsRu = {
  temporal_v1: "Интервалы между событиями", authentication_v1: "Аутентификация",
  http_behavior_v1: "HTTP-запросы и ответы", dns_v1: "DNS-запросы и ответы",
  legacy_network_v2: "Сетевые признаки прежней модели", network_context_v1: "Контекст соединений",
  interaction_graph_v1: "Взаимодействия узлов",
};
const featureStates = {
  AVAILABLE: "Доступно", INSUFFICIENT_DATA: "Недостаточно данных", UNAVAILABLE_TELEMETRY: "Нет телеметрии",
  UNSUPPORTED: "Не поддерживается", INVALID_INPUT: "Ошибка данных",
};
const labels = { ...decisions, ...statuses, ...risks, ...stages, ...featureStates };
const count = n => n == null ? "—" : n.toLocaleString("ru-RU");
const analyzed = (s, n) => s.status === "ready" || s.duration_ms != null ? count(n) : "—";
const size = n => n < 1024 ? count(n) + " Б" : n < 1048576 ? count(Math.ceil(n / 1024)) + " КиБ" :
  (n / 1048576).toLocaleString("ru-RU", { maximumFractionDigits: 2 }) + " МиБ";
const time = iso => iso ? new Date(iso).toLocaleString("ru-RU", {
  timeZone: "UTC", dateStyle: "short", timeStyle: "medium",
}) : "—";
const interval = (a, b) => a === b ? eventTime(a) : eventTime(a) + " — " + eventTime(b);
function eventTime(iso) {
  if (!iso) return "—";
  const fraction = iso.match(/\.(\d+)Z$/)?.[1].replace(/0+$/, "");
  return time(iso) + (fraction ? "," + fraction : "");
}
const listText = items => items.length ? items.join(", ") : "Нет сведений";
const source = value => Object.hasOwn(kinds, value) ? value + ".log" : "Тип не определён";
const key = value => encodeURIComponent(value);
const drafts = new Map(); // Только в памяти вкладки, отдельно для каждой карточки.
let view;
let pollTimer;
let notice = "";

function el(name, cls, ...children) {
  const node = document.createElement(name);
  if (cls) node.className = cls;
  for (const child of children) {
    if (child != null) node.append(child);
  }
  return node;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#" + name);
  svg.append(use);
  return svg;
}

function link(href, text, cls, symbol) {
  const a = el("a", cls, symbol && icon(symbol), text);
  a.href = href;
  return a;
}

function button(text, cls, handler) {
  const b = el("button", cls, text);
  b.type = handler ? "button" : "submit";
  if (handler) b.addEventListener("click", handler);
  return b;
}

function badge(code) {
  return el("span", "badge " + code, Object.hasOwn(labels, code) ? labels[code] : "Неизвестно");
}

const hint = text => el("p", "hint", text);
const message = (text, tone = "") => {
  const box = el("div", "message " + tone, text);
  box.setAttribute("role", tone === "error" ? "alert" : "status");
  return box;
};
const sheet = (title, ...children) => el("section", "sheet", el("h2", "", title), ...children);
const template = name => $("#" + name).content.cloneNode(true);
const empty = text => el("p", "empty", text);
const details = (summary, ...body) => el("details", "", el("summary", "", summary), ...body);
function expand(summary, createContent) {
  const section = details(summary);
  section.addEventListener("toggle", () => section.append(createContent()), { once: true });
  return section;
}
const codeText = text => el("code", "", text ?? "—");
const newStudy = () => link("#/new", "Новое исследование", "primary", "plus");
const startLink = () => link("#/", "Все исследования", "back", "back");

function facts(entries) {
  const dl = el("dl", "facts");
  for (const [label, value] of entries) {
    dl.append(el("dt", "", label), el("dd", "", value ?? "—"));
  }
  return dl;
}

function lines(items, fallback) {
  if (!items.length) return hint(fallback);
  return el("ul", "lines", ...Array.from(new Set(items), text => el("li", "", text)));
}

function table(columns, rows, caption) {
  const header = el("tr");
  for (const text of columns) {
    const th = el("th", "", text);
    th.scope = "col";
    header.append(th);
  }
  const body = el("tbody");
  for (const row of rows) {
    body.append(el("tr", "", ...row.map(value => el("td", "", value ?? "—"))));
  }
  const grid = el("table", "", el("thead", "", header), body);
  grid.setAttribute("aria-label", caption);
  return el("div", "grid", grid);
}

async function api(url, options = {}) {
  const { headers, ...other } = options;
  let response;
  try {
    response = await fetch(url, {
      cache: "no-store", headers: { "X-Filin": "1", ...headers }, ...other,
    });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new Error("Нет связи с приложением. Проверьте локальный сервер и повторите запрос.");
  }
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const error = new Error(typeof data?.detail === "string" ? data.detail :
      "Не удалось получить данные. Обновите страницу и повторите запрос.");
    error.status = response.status;
    throw error;
  }
  return data;
}

function studies(list, signal) {
  const heading = el("div", "row", el("h1", "", "Исследования"));
  if (!list.length) {
    main.replaceChildren(heading, template("empty"));
    return;
  }
  heading.append(newStudy());
  const rows = list.map(s => [
    link("#/" + key(s.id), s.name, "name"), time(s.created_at), badge(s.status),
    count(s.source_count), count(s.event_count), analyzed(s, s.signal_count), analyzed(s, s.positive_count), analyzed(s, s.case_count),
  ]);
  main.replaceChildren(heading, table(
    ["Исследование", "Создано, UTC", "Состояние", "Источники", "События", "Сигналы", "Положительные", "Дела"],
    rows, "Сохранённые исследования",
  ));
  // При фоновой обработке не сбрасываем фокус и прокрутку таблицы.
  const running = list.map((s, i) => [s.id, main.querySelector("tbody").rows[i]])
    .filter((_, i) => list[i].status === "running");
  if (!running.length) return;
  async function refresh() {
    try {
      const current = new Map((await api(endpoint, { signal })).map(s => [s.id, s]));
      if (signal.aborted) return;
      for (const [id, row] of running) {
        const s = current.get(id);
        if (!s) continue;
        row.cells[2].replaceChildren(badge(s.status));
        row.cells[5].textContent = analyzed(s, s.signal_count);
        row.cells[6].textContent = analyzed(s, s.positive_count);
        row.cells[7].textContent = analyzed(s, s.case_count);
      }
      if (running.some(([id]) => current.get(id)?.status === "running")) pollTimer = setTimeout(refresh, 3000);
    } catch (error) {
      if (!signal.aborted) main.append(message(error.message, "error"), button("Обновить список", "secondary", () => render()));
    }
  }
  pollTimer = setTimeout(refresh, 3000);
}

function importStudy(signal) {
  main.replaceChildren(startLink(), el("h1", "", "Новое исследование"), template("import"));
  const form = $("#upload");
  const files = $("#files");
  const drop = $(".drop");
  const feedback = $(".feedback");
  const name = $("#name");

  function selection() {
    const items = Array.from(files.files);
    const total = items.reduce((sum, item) => sum + item.size, 0);
    const error = items.length > 12 ? "Выберите до 12 файлов." :
      items.some(f => f.size > 32 * 1048576) ? "Есть файл больше 32 МиБ. Выберите файлы меньшего размера." :
      total > 64 * 1048576 ? "Общий размер превышает 64 МиБ. Уменьшите набор." : "";
    files.setCustomValidity(error);
    $("#selection").replaceChildren(...items.map(file =>
      el("div", "file row", el("span", "", file.name), el("span", "hint", size(file.size)))));
    feedback.replaceChildren();
    if (error) feedback.append(message(error, "error"));
  }
  files.addEventListener("change", selection);
  drop.addEventListener("dragover", () => drop.classList.add("drag"));
  for (const event of ["drop", "dragleave"]) {
    drop.addEventListener(event, () => drop.classList.remove("drag"));
  }
  name.oninput = () => name.setCustomValidity("");
  form.onsubmit = async event => {
    event.preventDefault();
    if (!name.value.trim()) {
      name.setCustomValidity("Укажите название исследования.");
      name.reportValidity();
      return;
    }
    const body = new FormData(form);
    body.set("shared", String($("#shared").checked));
    body.set("name", name.value.trim());
    for (const field of form.elements) field.disabled = true;
    feedback.replaceChildren(message("Проверяем формат, строки и временные границы…"));
    try {
      const result = await api(endpoint, { method: "POST", body });
      if (signal.aborted) return;
      notice = result.duplicate ? "Такой набор уже загружен. Открыто сохранённое исследование." : "";
      location.hash = "#/" + key(result.id);
    } catch (error) {
      feedback.replaceChildren(message(error.message, "error"));
      for (const field of form.elements) field.disabled = false;
    }
  };
}

function overview(s, root, path, signal) {
  const block = el("div", "stack");
  const status = el("div", "feedback");
  if (s.error) status.append(message(s.error, "error"));
  const actions = el("div", "actions");
  if (s.event_count && s.status !== "running") {
    const run = button(s.status === "preview" ? "Начать анализ" : "Повторить анализ", "primary", async () => {
      run.disabled = true;
      status.replaceChildren(message("Передаём исследование на анализ…"));
      try {
        await api(path + "/analyze", { method: "POST" });
        if (!signal.aborted) render();
      } catch (error) {
        run.disabled = false;
        status.replaceChildren(message(error.message, "error"));
      }
    });
    actions.append(run);
  } else if (!s.event_count) {
    status.append(message("Нет принятых записей. Исправьте ошибки в журналах и загрузите файлы заново.", "warning"));
  }
  if (s.status !== "running") actions.append(link("#/new", "Другие файлы", "secondary"));
  block.append(status, actions);
  const metrics = [
    ["События", s.event_count], ["Отклонено строк", s.rejected], ["Окна", s.window_count],
    ["Все решения", s.signal_count], ["Положительные", s.positive_count], ["Дела", s.case_count],
  ];
  const stats = el("dl", "metrics");
  for (const [i, [label, value]] of metrics.entries()) {
    stats.append(el("div", "", el("dt", "", label), el("dd", "", i < 2 ? count(value) : analyzed(s, value))));
  }
  const period = el("div", "row", el("h2", "", "Сводка"), el("span", "muted", s.start ? interval(s.start, s.end) + " UTC" : "Время неизвестно"));
  const distribution = el("div", "distribution");
  for (const [kind, title] of Object.entries(kinds)) {
    const records = s.sources.filter(item => item.kind === kind);
    const value = s.counts[kind] ?? 0;
    const bar = el("meter");
    bar.max = Math.max(1, s.event_count);
    bar.value = value;
    bar.setAttribute("aria-label", title);
    const text = !records.length ? "Нет источника" : records.some(r => r.rejected) ? "Есть отклонения" :
      !value ? "Нет событий" : "Есть события";
    distribution.append(el("div", "", el("span", "", title), bar, el("strong", "", records.length ? count(value) : "—"),
      el("span", "hint", text)));
  }
  const properties = [
    ["Сопоставление журналов", s.shared ? "Аналитик указал один захват и общие часы" :
      s.source_count === 1 ? "Один файл" : "Файлы обрабатываются раздельно"],
    ["Неопределённые связи", analyzed(s, s.uncertain_links)],
  ];
  if (s.duration_ms != null) properties.push(["Обработка", count(s.duration_ms) + " мс"]);
  block.append(el("section", "sheet", period, stats, el("div", "summary", distribution, facts(properties))));
  if (s.limitations.length) block.append(sheet("Ограничения", lines(s.limitations)));
  block.append(sheet("Журналы Zeek", table(
    ["Источник", "Тип", "Формат", "Объём", "Принято", "Отклонено", "Период, UTC"],
    s.sources.map(file => [
      details(file.name, facts([
        ["Идентификатор", codeText(file.id)], ["SHA-256", codeText(file.sha256)],
        ["Импорт, UTC", time(file.imported_at)], ["Преобразование", file.transform],
      ])),
      source(file.kind), file.format === "unknown" ? "Не распознан" : file.format, size(file.size),
      count(file.accepted), file.rejected ? el("strong", "warn", count(file.rejected)) : "0", interval(file.start, file.end),
    ]), "Проверка журналов"
  ), hint("Отсутствие отклонённых строк не подтверждает полноту захвата.")));
  const diagnostics = s.sources.flatMap(file => file.diagnostics.map(d => [file.name, d.line, d.reason]));
  if (diagnostics.length) block.append(sheet("Диагностика импорта",
    s.rejected > diagnostics.length ? hint("Показаны первые ошибки каждого файла. Всего отклонено строк " + count(s.rejected) + ".") : null,
    table(["Файл", "Строка", "Причина"], diagnostics, "Диагностика")));
  if (s.status === "ready") {
    block.append(el("div", "actions", link(root + "/signals", "Открыть сигналы", "secondary"),
      link(root + "/cases", "Перейти к делам", "secondary")));
  }
  return block;
}

function select(name, values, placeholder, current) {
  const field = el("select");
  field.name = name;
  field.id = name;
  if (placeholder) field.append(new Option(placeholder, ""));
  for (const [value, title] of Object.entries(values)) field.append(new Option(title, value));
  if (Object.hasOwn(values, current)) field.value = current;
  return field;
}

function filterBar(section, params, href) {
  const form = el("form", "filters");
  const add = (name, title, values, all = "Все") =>
    form.append(el("label", "", title, select(name, values, all, params.get(name))));
  if (section !== "cases") add("kind", "Источник", kinds);
  if (section === "events") {
    const field = el("input");
    field.name = "q";
    field.type = "search";
    field.value = params.get("q") || "";
    field.maxLength = 150;
    field.placeholder = "Введите запрос";
    form.append(el("label", "search", "Поиск по событиям", field));
  } else if (section === "signals") {
    add("decision", "Решение", decisions);
  } else {
    add("status", "Рассмотрение", statuses);
    add("risk", "Риск", risks);
    add("sort", "Сортировка", { time: "По времени", risk: "По риску" }, null);
  }
  form.append(button("Применить", "secondary"));
  if (params.size) form.append(link(href, "Сбросить", "quiet"));
  form.onsubmit = event => {
    event.preventDefault();
    const search = new URLSearchParams();
    for (const [name, value] of new FormData(form)) if (value.trim()) search.set(name, value.trim());
    location.hash = search.size ? href + "?" + search : href;
  };
  return form;
}

function eventTable(items, root) {
  return table(
    ["Время, UTC", "Журнал", "Откуда", "Куда", "Событие", "Исходная запись"],
    items.map(e => [
      eventTime(e.ts), source(e.kind), codeText(e.src), codeText(e.dst), e.summary || "—",
      link(root + "/events/" + key(e.id), e.source_name + ", строка " + e.line),
    ]), "События"
  );
}

function eventLinks(ids, root, events = []) {
  if (!ids.length) return hint("Нет связанных записей");
  const index = new Map(events.map(item => [item.id, item]));
  const links = el("div", "event-links");
  ids.forEach(id => {
    const event = index.get(id);
    const text = event ? event.source_name + ", строка " + event.line : "Запись " + id.slice(0, 10);
    const a = link(root + "/events/" + key(id), text);
    a.title = id;
    links.append(a);
  });
  return links;
}

function signalTable(items, root, events) {
  const columns = ["Метод и источники", "Решение", "Основание и применимость", "События"];
  if (!events) columns.push("Окно, UTC", "Дело");
  return table(columns, items.map(item => {
    const row = [
      el("div", "", item.method, hint(listText(item.kinds.map(source)))), badge(item.decision),
      el("div", "", item.reason, item.decision !== "NOT_APPLICABLE" ? hint(applicability[item.applicability]) : null),
      item.event_ids.length ? expand("Записи (" + count(item.event_ids.length) + ")", () => eventLinks(item.event_ids, root, events)) : "—",
    ];
    if (!events) row.push(
      link(root + "/windows/" + key(item.window_id), interval(item.start, item.end)),
      item.case_id ? link(root + "/cases/" + key(item.case_id), "Открыть дело") : "—"
    );
    return row;
  }), "Решения методов анализа");
}

function caseTable(items, root) {
  return table(
    ["Дело", "Рассмотрение", "Риск", "Период, UTC", "Затронутые сущности", "Изменено, UTC"],
    items.map(c => [
      link(root + "/cases/" + key(c.id), c.title, "name"), badge(c.status), badge(c.risk),
      interval(c.start, c.end), listText(c.entities), time(c.updated_at),
    ]), "Дела"
  );
}

function listing(section, page, root, params, study) {
  const href = root + "/" + section;
  const block = el("div", "stack", filterBar(section, params, href));
  const noItems = { events: "Нет событий", signals: "Нет решений", cases: "Нет дел" };
  const tables = { events: eventTable, signals: signalTable, cases: caseTable };
  if (section === "signals") block.append(hint("Положительный сигнал требует проверки. Решения одного окна ведут в общее дело. Отказ и отключённая модель не подтверждают сигнал."));
  if (!page.items.length) {
    if (section !== "events" && study.status === "preview") {
      block.append(empty("Анализ ещё не запущен. Проверьте данные в обзоре."), link(root, "Перейти к обзору"));
    } else {
      block.append(empty(params.size ? "По заданным условиям ничего не найдено." : noItems[section]));
    }
    return block;
  }
  block.append(tables[section](page.items, root));
  const pages = Math.ceil(page.total / page.page_size);
  const pagination = el("nav", "actions", el("span", "hint", "Всего " + count(page.total)));
  pagination.setAttribute("aria-label", "Постраничный просмотр");
  function pageLink(n, title) {
    const search = new URLSearchParams(params);
    search.set("page", n);
    return link(href + "?" + search, title, "secondary");
  }
  if (page.page > 1) pagination.append(pageLink(page.page - 1, "Назад"));
  if (pages > 1) pagination.append(el("span", "", page.page + " из " + pages));
  if (page.page < pages) pagination.append(pageLink(page.page + 1, "Далее"));
  block.append(pagination);
  return block;
}

function eventDetail(event) {
  const fields = Object.entries(event.fields).map(([field, value]) => [
    codeText(field), value === null ? hint("Значение отсутствует") :
      codeText(typeof value === "string" ? value : JSON.stringify(value)),
  ]);
  return el("div", "stack",
    el("div", "row", el("h2", "", "Исходная запись"), el("span", "muted", eventTime(event.ts) + " UTC")),
    el("div", "split",
      sheet("Поля события", el("p", "", event.summary), table(["Поле", "Значение"], fields, "Поля записи")),
      sheet("Происхождение", facts([
        ["Журнал", source(event.kind)], ["Файл", event.source_name], ["Строка", event.line],
        ["Смещение записи (от 0)", event.offset], ["Смещение в байтах", event.byte_offset],
        ["Сенсор", event.sensor], ["UID", codeText(event.uid)], ["Событие", codeText(event.id)],
        ["Источник", codeText(event.source_id)], ["Исходная запись", codeText(event.source_record_id)],
        ["SHA-256 файла", codeText(event.sha256)],
      ]))
    ),
    sheet("Строка журнала", el("pre", "", event.raw))
  );
}

function evidence(data, root) {
  return sheet("Свидетельства",
    el("h3", "", "Поддерживающие"),
    data.supporting.length ? eventLinks(data.supporting, root, data.events) : hint("Поддерживающих записей нет"),
    el("h3", "", "Противоречащие"),
    data.contradicting.length ? eventLinks(data.contradicting, root, data.events) : hint("Противоречащих записей не указано")
  );
}

function reconstruction(data, root) {
  const section = sheet("Реконструкция активности", lines(data.reconstruction, "Восстановленных групп нет."));
  if (!data.links?.length) return section;
  section.append(expand("Сопоставление записей (" + count(data.links.length) + ")", () => {
    const index = new Map(data.events.map(item => [item.id, item]));
    const record = id => {
      const event = index.get(id);
      if (!event) return "Связь не установлена";
      return link(root + "/events/" + key(id), event.source_name + ", строка " + event.line);
    };
    const rows = data.links.map(item => {
      const session = data.sessions[item.event_id];
      let group = "—";
      if (session?.status === "HYPOTHESIS") group = details("Гипотеза " + session.group.slice(0, 8), codeText(session.group));
      else if (session?.status === "UNKNOWN") group = "Не установлена";
      return [record(item.event_id), record(item.connection_id), group];
    });
    return table(["Запись", "Соединение", "Группа HTTP"], rows, "Связи записей с соединениями");
  }));
  return section;
}

function interactions(data) {
  const types = { ip: "IP-адрес", domain: "Домен", service: "Сервис", url: "Адрес запроса", observation: "Наблюдение" };
  const relations = {
    CONNECTED_TO: "Соединение", ACCESSED_SERVICE: "Обращение к сервису", OBSERVED_IN: "Входит в наблюдение",
    QUERIED: "Запрос DNS", REQUESTED: "Запрос HTTP",
  };
  const { nodes, edges } = data.graph;
  const events = new Map(data.events.map(item => [item.id, item]));
  const addresses = new Map();
  for (const record of data.normalized) {
    const event = events.get(record.provenance.source_record_id);
    if (!event) continue;
    for (const ref of record.entity_refs) {
      if (ref.entity_type === "ip" && ["source", "destination"].includes(ref.role)) {
        addresses.set(ref.entity_id, ref.role === "source" ? event.src : event.dst);
      }
    }
  }
  const names = new Map(nodes.map((n, i) => {
    const type = n.entity_type || n.node_type;
    return [n.node_id, (types[type] || type) + " №" + (i + 1)];
  }));
  const label = id => addresses.get(id) || names.get(id) || id;
  return sheet("Граф взаимодействий",
    hint("Номера узлов действуют в пределах этого окна. Количество отражает число наблюдений связи."),
    expand("Узлы (" + count(nodes.length) + ")", () => table(["Узел", "IP-адрес", "Идентификатор"],
      nodes.map(n => [names.get(n.node_id), addresses.get(n.node_id), codeText(n.node_id)]), "Узлы")),
    expand("Связи (" + count(edges.length) + ")", () => table(["Откуда", "Куда", "Тип", "Количество", "Начало, UTC", "Конец, UTC"],
      edges.map(e => [label(e.source), label(e.target), relations[e.edge_type] || e.edge_type,
        count(e.count), eventTime(e.first_seen), eventTime(e.last_seen)]), "Связи"))
  );
}

function windowDetail(data, root) {
  const groups = data.features.groups.map(group => {
    const missing = new Map(group.missing_data.map(entry => [entry.feature_name, entry]));
    const rows = group.ordered_feature_names.map(name => {
      const field = missing.get(name);
      return [codeText(name), group.values[name], field ? (featureStates[field.status] || field.status) + ". " + field.reason : "—"];
    });
    return details((groupsRu[group.group_id] || group.group_id) + " — " + (featureStates[group.status] || group.status),
      codeText(group.group_id),
      table(["Признак", "Значение", "Ограничение"], rows, "Признаки окна"));
  });
  const linkedCase = data.signals.find(item => item.case_id);
  return el("div", "stack",
    el("div", "row", el("h2", "", "Окно наблюдения"), el("span", "muted", interval(data.start, data.end) + " UTC")),
    el("div", "row", codeText(data.id), linkedCase ? link(root + "/cases/" + key(linkedCase.case_id), "Открыть дело") : null),
    sheet("Решения", signalTable(data.signals, root, data.events)),
    el("div", "pair", reconstruction(data, root), evidence(data, root)),
    sheet("Ограничения", lines(data.limitations, "Дополнительные ограничения не указаны.")),
    sheet("Связанные события", eventLinks(data.event_ids, root, data.events)),
    sheet("Признаки", ...(groups.length ? groups : [hint("Признаки недоступны")])),
    interactions(data)
  );
}

function caseDetail(data, root, path, signal) {
  const panel = el("div", "stack");
  const feedback = el("div", "feedback");
  const review = el("form", "stack");
  const noteForm = el("form", "stack");
  const note = el("textarea");
  note.id = "note";
  note.rows = 4;
  note.maxLength = 4000;
  note.required = true;
  const draft = drafts.get(path);
  note.value = draft?.text ?? "";
  const editing = draft?.id;
  const save = button("Сохранить заметку", "primary");
  const cancel = button("Отменить правку", "quiet", () => {
    drafts.delete(path);
    panel.replaceWith(caseDetail(data, root, path, signal));
    $("#note").focus();
  });
  const actions = el("div", "actions", save, editing ? cancel : null);
  noteForm.append(el("label", "", editing ? "Редактирование заметки" : "Новая заметка", note), actions);
  const notes = el("div", "notes");
  for (const item of data.notes) {
    const edit = button("Редактировать", "text", () => {
      if (note.value && !window.confirm("Заменить текущий черновик текстом этой заметки?")) return;
      drafts.set(path, { id: item.id, text: item.text, version: data.version });
      panel.replaceWith(caseDetail(data, root, path, signal));
      $("#note").focus();
    });
    notes.append(el("article", "", el("p", "note", item.text), el("div", "row", hint(time(item.updated_at) + " UTC"), edit)));
  }
  note.oninput = () => {
    note.setCustomValidity("");
    if (note.value || editing) drafts.set(path, { id: editing, text: note.value, version: data.version });
    else drafts.delete(path);
  };
  if (draft && draft.version !== data.version) {
    feedback.append(message("Дело обновлено. Сверьте черновик с последней версией заметок перед сохранением.", "warning"));
  }

  async function submit(change) {
    const buttons = panel.querySelectorAll("textarea,button,select");
    for (const control of buttons) control.disabled = true;
    feedback.replaceChildren(message("Сохраняем изменения…"));
    try {
      const updated = await api(path, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ version: data.version, ...change }),
      });
      if (signal.aborted) return;
      if (change.text) drafts.delete(path);
      else if (drafts.has(path)) drafts.get(path).version = updated.version;
      const next = caseDetail(updated, root, path, signal);
      next.querySelector(".feedback").prepend(message(change.status ? "Статус изменён." : "Заметка сохранена.", "success"));
      panel.replaceWith(next);
      next.querySelector(change.status ? ".review" : "#note").focus({ preventScroll: true });
    } catch (error) {
      for (const control of buttons) control.disabled = false;
      feedback.replaceChildren(message(error.message, "error"));
      if (error.status === 409) {
        feedback.append(button("Обновить карточку", "secondary", () => render()));
        if (note.value) feedback.append(hint("При обновлении карточки черновик останется в этой вкладке."));
      }
    }
  }

  if (data.transitions.length) {
    const allowed = Object.fromEntries(data.transitions.map(id => [id, statuses[id]]));
    const status = select("status", allowed, "Выберите статус");
    status.required = true;
    review.append(el("label", "", "Новый статус", status), button("Изменить статус", "secondary"));
    review.onsubmit = event => {
      event.preventDefault();
      submit({ status: status.value });
    };
  }
  noteForm.onsubmit = event => {
    event.preventDefault();
    if (!note.value.trim()) {
      note.setCustomValidity("Введите текст заметки.");
      note.reportValidity();
      return;
    }
    submit({ text: note.value.trim(), note_id: editing });
  };

  const statusHeading = el("div", "row review", el("h2", "", "Рассмотрение"), badge(data.status));
  statusHeading.tabIndex = -1;
  const narrative = el("div", "stack",
    el("section", "sheet",
      el("div", "row", el("h2", "", data.title), el("span", "", "Риск ", badge(data.risk))),
      el("p", "", data.risk_reason),
      facts([
        ["Период, UTC", interval(data.start, data.end)], ["Сущности", listText(data.entities)],
        ["Сервисы", listText(data.services)], ["Источники", listText([...new Set(data.events.map(e => e.source_name))])],
        ["Пропуски в окне", data.missing.length ? listText(data.missing.map(source)) : "Все три типа представлены"],
      ]),
      details("Сведения о деле", facts([
        ["Дело", codeText(data.id)], ["Исследование", codeText(data.study_id)],
        ["Создано, UTC", time(data.created_at)], ["Изменено, UTC", time(data.updated_at)],
        ["Версия", data.version], ["Алгоритм", codeText(data.algorithm)],
      ])),
      link(root + "/windows/" + key(data.window_id), "Открыть окно наблюдения")
    ),
    sheet("Решения детекторов", signalTable(data.signals, root, data.events)),
  );
  const side = el("aside", "stack",
    el("section", "sheet stack", statusHeading, hint("Сигнал указывает на кандидата. Подтверждение даёт аналитик."), review, feedback),
    sheet("Заметки", noteForm, notes)
  );
  const history = data.history.slice().reverse().map(item => {
    const text = item.action === "Изменён статус" ?
      item.text.split(" → ").map(id => statuses[id] || id).join(" → ") : item.text;
    return [item.version, time(item.at), item.action, el("span", "note", text)];
  });
  panel.append(el("div", "split", narrative, side),
    el("div", "pair", evidence(data, root), reconstruction(data)),
    sheet("Ограничения", lines(data.limitations, "Дополнительных ограничений не указано.")),
    sheet("Хронология событий", eventTable(data.events, root)),
    sheet("История изменений", table(["Версия", "Время, UTC", "Действие", "Содержание"], history, "Изменения дела")));
  return panel;
}

function trackProcessing(block, path, signal, inOverview) {
  async function poll() {
    try {
      const current = await api(path, { signal });
      if (signal.aborted) return;
      if (current.status === "running") {
        block.textContent = current.stage;
        pollTimer = setTimeout(poll, 1200);
      } else if (inOverview) {
        render();
      } else {
        block.replaceChildren(current.error || current.stage, button("Обновить данные", "secondary", () => render()));
      }
    } catch (error) {
      if (!signal.aborted) block.replaceChildren(error.message, button("Повторить запрос", "secondary", poll));
    }
  }
  pollTimer = setTimeout(poll, 1100);
}

async function studyPage(parts, params, signal) {
  const [id, section = "", record] = parts;
  const root = "#/" + id;
  const path = endpoint + "/" + id;
  const data = await api(path, { signal });
  if (signal.aborted) return;
  const header = el("div", "row", el("h1", "", data.name), badge(data.status));
  const tabs = el("nav", "tabs");
  tabs.setAttribute("aria-label", "Исследование");
  const sections = [
    ["", "Обзор", null], ["events", "События", data.event_count],
    ["signals", "Сигналы", data.signal_count], ["cases", "Дела", data.case_count],
  ];
  for (const [slug, title, total] of sections) {
    const tab = link(slug ? root + "/" + slug : root, title, "", slug || "overview");
    if (total != null) tab.append(el("span", "total", slug === "events" ? count(total) : analyzed(data, total)));
    if (slug === (section === "windows" ? "signals" : section)) tab.setAttribute("aria-current", "page");
    tabs.append(tab);
  }
  document.title = data.name + " — Филин";
  main.replaceChildren(startLink(), header, tabs);
  if (notice) {
    main.append(message(notice));
    notice = "";
  }
  if (data.status === "running") {
    const stage = message(data.stage);
    main.append(stage);
    trackProcessing(stage, path, signal, !section);
  }
  if (!section) {
    main.append(overview(data, root, path, signal));
    return;
  }
  if (record) {
    const url = path + "/" + section + "/" + record;
    const fallback = root + "/" + (section === "windows" ? "signals" : section);
    const previous = history.state?.previous;
    const from = previous?.startsWith(root + "/") ? previous : fallback;
    main.append(link(from, "Назад", "back", "back"));
    const detail = await api(url, { signal });
    if (signal.aborted) return;
    if (section === "cases") main.append(caseDetail(detail, root, url, signal));
    if (section === "events") main.append(eventDetail(detail));
    if (section === "windows") main.append(windowDetail(detail, root));
  } else {
    const page = await api(path + "/" + section + "?" + params, { signal });
    if (!signal.aborted) main.append(listing(section, page, root, params, data));
  }
}

async function render() {
  clearTimeout(pollTimer);
  view?.abort();
  view = new AbortController();
  const { signal } = view;
  const [route, query] = (location.hash || "#/").slice(1).split("?");
  main.setAttribute("aria-busy", "true");
  main.replaceChildren(hint("Загружаем данные…"));
  try {
    if (route === "/") {
      document.title = "Исследования — Филин";
      const all = await api(endpoint, { signal });
      if (!signal.aborted) studies(all, signal);
    } else if (route === "/new") {
      document.title = "Новое исследование — Филин";
      importStudy(signal);
    } else if (/^\/[\w-]+(?:\/(?:events|cases|signals)|\/(?:cases|events|windows)\/[\w-]+)?$/.test(route)) {
      await studyPage(route.slice(1).split("/"), new URLSearchParams(query), signal);
    } else {
      throw new Error("Страница не найдена.");
    }
  } catch (error) {
    if (!signal.aborted) {
      main.replaceChildren(startLink(), message(error.message, "error"), button("Повторить запрос", "secondary", () => render()));
    }
  } finally {
    if (!signal.aborted) {
      main.setAttribute("aria-busy", "false");
      main.focus({ preventScroll: true });
      window.scrollTo(0, 0);
    }
  }
}

$("#help").onclick = () => $("#guide").showModal();
$(".skip").onclick = event => { event.preventDefault(); main.focus(); };
main.addEventListener("click", event => {
  const a = event.target.closest("a");
  if (!a || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey || event.button) return;
  if (/^#\/[\w-]+\/(?:events|cases|windows)\/[\w-]+$/.test(a.hash) && !a.classList.contains("back")) {
    event.preventDefault();
    history.pushState({ previous: location.hash }, "", a.hash);
    render();
  }
});
window.addEventListener("hashchange", render);
render();
