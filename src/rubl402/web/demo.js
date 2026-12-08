"use strict";

const WHO = {
    agent: "Агент", gateway: "Шлюз", cashier: "Кассир", human: "Человек",
    stub: "ЮKassa", auditor: "Ревизор", owner: "Владелец", system: "Стенд",
};
const STEP_PAUSE_MS = 140;
let currentRun = null;
let busy = false;

function rubText(kopecks) {
    const sign = kopecks < 0 ? "-" : "";
    const value = Math.abs(kopecks);
    const fraction = value % 100;
    const cents = fraction ? "," + String(fraction).padStart(2, "0") : "";
    return sign + Math.floor(value / 100) + cents + " ₽";
}

function element(tag, text, className) {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
}

function timeText(iso) {
    return new Date(iso).toLocaleTimeString("ru-RU", {hour12: false});
}

function updateRows(id, rows, draw) {
    document.getElementById(id).replaceChildren(...rows.map(draw));
    document.getElementById("no-" + id).hidden = rows.length > 0;
}

function renderOwner(data) {
    const panel = data.panel;
    document.getElementById("revenue").textContent = rubText(panel.revenue_today);
    updateRows("calls", panel.mcp_calls, call => {
        const row = document.createElement("tr");
        const operation = element("td", call.tool, "mono");
        operation.append(element("small", [call.actor, ...call.args].join(" · "), "details"));
        row.append(element("td", timeText(call.created_at), "mono"), operation,
            element("td", call.ok ? "Успех" : "Ошибка", call.ok ? "ok" : "error"));
        return row;
    });
    updateRows("pending", data.pending_invoices, invoice => {
        const row = document.createElement("tr");
        row.append(element("td", "№ " + invoice.id), element("td", rubText(invoice.amount), "mono"));
        return row;
    });
    updateRows("accounts", panel.accounts, account => {
        const row = document.createElement("tr");
        row.append(element("td", "№ " + account.id), element("td", rubText(account.balance), "mono"),
            element("td", rubText(account.debt), account.debt ? "mono debt" : "mono"));
        return row;
    });
    updateRows("events", panel.events, event => {
        const item = document.createElement("li");
        const time = element("time", timeText(event.created_at));
        time.dateTime = event.created_at;
        item.append(time, element("strong", event.kind), element("p", event.text));
        return item;
    });
    renderReceipts(panel.receipts);
}

const SIGNATURES = {
    "ed25519": "Ed25519",
    "ml-dsa-65": "ML-DSA-65",
    "gost-34.10-2012-256": "ГОСТ 34.10-2012",
};
// Итоги проверок живут вне разметки: список перерисовывается каждые три секунды.
const receiptChecks = new Map();

function verdictNode(check) {
    const line = element("p", "", "verdict");
    const lead = check.error ? check.error
        : check.tampered
            ? "Сумма подменена на " + rubText(check.amount_kopecks) + ": "
            : "Квитанция как в журнале: ";
    line.append(element("span", lead));
    for (const [name, good] of Object.entries(check.signatures || {})) {
        line.append(element("span", (SIGNATURES[name] || name) + (good ? " сходится" : " не сходится"),
            good ? "ok" : "error"));
    }
    return line;
}

async function checkReceipt(seq, tamper) {
    let check;
    try {
        check = await post("/demo/receipt/check", {seq, tamper});
    } catch (error) {
        check = {error: error.message};
    }
    receiptChecks.set(seq, check);
    refresh();
}

function renderReceipts(receipts) {
    const box = document.getElementById("receipts-box");
    box.hidden = !receipts;
    if (!receipts) return;
    document.getElementById("receipts-count").textContent = "Всего " + receipts.count;
    for (const seq of receiptChecks.keys()) {
        if (!receipts.items.some(item => item.seq === seq)) receiptChecks.delete(seq);
    }
    updateRows("receipts", receipts.items, item => {
        const row = document.createElement("li");
        const text = document.createElement("div");
        text.append(element("strong", "№ " + item.seq + " · " + item.tool + " · " + rubText(item.amount_kopecks)),
            element("p", "отпечаток " + item.hash + "… · " + (item.ok ? "подписи сходятся" : "подписи НЕ сходятся"),
                item.ok ? "mono" : "mono error"));
        const actions = element("div", "", "actions");
        const honest = element("button", "Проверить", "quiet");
        honest.type = "button";
        honest.addEventListener("click", () => checkReceipt(item.seq, false));
        const forged = element("button", "Подменить сумму", "quiet");
        forged.type = "button";
        forged.addEventListener("click", () => checkReceipt(item.seq, true));
        actions.append(honest, forged);
        row.append(text, actions);
        const check = receiptChecks.get(item.seq);
        if (check) row.append(verdictNode(check));
        return row;
    });
    const anchor = receipts.anchor;
    document.getElementById("receipts-anchor").textContent = anchor
        ? "Журнал до квитанции № " + anchor.seq + " заверен отметкой времени в " + anchor.calendar
            + " (" + new Date(anchor.created_at).toLocaleString("ru-RU") + "). Отметка попадает в блокчейн Биткоина за несколько часов."
        : "На стенде заверение журнала в блокчейне выключено: оно включается на своём сервере настройкой RECEIPT_ANCHOR_URLS.";
}

async function post(path, body) {
    const response = await fetch(path, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body),
    });
    let data = {};
    try { data = await response.json(); } catch { /* тело не JSON */ }
    if (response.status === 429) throw new Error("Слишком часто, подождите минуту");
    if (!response.ok) throw new Error(data.error || "Стенд не ответил");
    return data;
}

function setBusy(value) {
    busy = value;
    for (const button of document.querySelectorAll("[data-scenario], #pay, #reset")) {
        button.disabled = value;
    }
}

function drawStep(step) {
    const item = document.createElement("li");
    item.className = "step tone-" + (step.tone || "plain");
    const body = document.createElement("div");
    if (step.tool) {
        const call = element("code", step.tool);
        const line = document.createElement("div");
        line.className = "step-call";
        line.append(call);
        if (step.args) line.append(element("span", step.args, "args"));
        body.append(line);
    }
    if (step.text) body.append(element("p", step.text));
    item.append(element("span", WHO[step.who] || step.who, "who"), body);
    return item;
}

async function showSteps(steps) {
    const feed = document.getElementById("feed");
    const slow = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    for (const step of steps) {
        feed.append(drawStep(step));
        document.getElementById("no-feed").hidden = true;
        if (slow) await new Promise(resolve => window.setTimeout(resolve, STEP_PAUSE_MS));
    }
}

function say(text, failed) {
    const state = document.getElementById("state");
    state.textContent = text;
    state.style.color = failed ? "var(--warn)" : "";
}

async function finish(result) {
    await showSteps(result.steps);
    currentRun = result.state === "awaiting_payment" ? result.run : null;
    document.getElementById("payrow").hidden = currentRun === null;
    say(result.state === "failed" ? "Сценарий не прошёл" : result.state === "done" ? "Готово" : "Жду оплату человеком", result.state === "failed");
}

async function act(request) {
    if (busy) return;
    setBusy(true);
    say("Выполняется…");
    try {
        await finish(await request());
    } catch (error) {
        say(error.message, true);
    }
    setBusy(false);
    refresh();
}

function startScenario(name) {
    act(() => {
        document.getElementById("feed").replaceChildren();
        document.getElementById("no-feed").hidden = true;
        document.getElementById("payrow").hidden = true;
        return post("/demo/run", {scenario: name});
    });
}

async function reset() {
    if (busy) return;
    setBusy(true);
    say("Сброс…");
    try {
        await post("/demo/reset", {});
        currentRun = null;
        document.getElementById("feed").replaceChildren();
        document.getElementById("no-feed").hidden = false;
        document.getElementById("payrow").hidden = true;
        say("Стенд сброшен");
    } catch (error) {
        say(error.message, true);
    }
    setBusy(false);
    refresh();
}

function selectTab(name) {
    for (const id of ["agent", "owner", "connect"]) {
        const selected = id === name;
        const tab = document.getElementById("tab-" + id);
        tab.setAttribute("aria-selected", String(selected));
        tab.tabIndex = selected ? 0 : -1;
        document.getElementById("view-" + id).hidden = !selected;
    }
}

let probing = false;
let exampleUrl = "";

function probeSay(text, failed) {
    const state = document.getElementById("probe-state");
    state.textContent = text;
    state.style.color = failed ? "var(--warn)" : "";
}

function showPrices(result) {
    document.getElementById("probe-mode").textContent = "Кассир: " + result.cashier;
    document.getElementById("probe-rows").replaceChildren(...result.tools.map(tool => {
        const row = document.createElement("tr");
        const name = element("td", tool.name, "mono");
        if (tool.description) name.append(element("small", tool.description, "details"));
        const price = element("td", rubText(tool.price), "mono");
        price.append(element("span", tool.source, "src"));
        row.append(name, price);
        return row;
    }));
    const notes = [];
    if (result.skipped) notes.push("Пропущено инструментов с недопустимыми именами: " + result.skipped + ".");
    if (result.truncated) notes.push("Показаны первые инструменты каталога.");
    const note = document.getElementById("probe-note");
    note.textContent = notes.join(" ");
    note.hidden = notes.length === 0;
    document.getElementById("probe-commands").textContent = result.commands;
    document.getElementById("copy-state").textContent = "";
    document.getElementById("probe-result").hidden = false;
}

async function probe(event) {
    event.preventDefault();
    if (probing) return;
    probing = true;
    document.getElementById("probe-go").disabled = true;
    document.getElementById("probe-result").hidden = true;
    probeSay("Читаю каталог…");
    try {
        showPrices(await post("/demo/probe", {url: document.getElementById("probe-url").value.trim()}));
        probeSay("Готово");
    } catch (error) {
        probeSay(error.message, true);
    }
    probing = false;
    document.getElementById("probe-go").disabled = false;
}

async function copyCommands() {
    const state = document.getElementById("copy-state");
    try {
        await navigator.clipboard.writeText(document.getElementById("probe-commands").textContent);
        state.textContent = "Скопировано";
    } catch {
        state.textContent = "Выделите текст и скопируйте вручную";
    }
}

async function refresh() {
    try {
        const response = await fetch("/demo/data.json", {cache: "no-store"});
        if (!response.ok) throw new Error("нет данных");
        const data = await response.json();
        document.getElementById("mode-yookassa").textContent = "Провайдер: " + data.mode.yookassa;
        document.getElementById("mode-cashier").textContent = "Кассир: " + data.mode.cashier;
        if (data.example) exampleUrl = data.example;
        renderOwner(data);
    } catch {
        document.getElementById("mode-cashier").textContent = "Кассир: нет связи";
    }
}

if (typeof document !== "undefined") {
    for (const button of document.querySelectorAll("[data-scenario]")) {
        button.addEventListener("click", () => startScenario(button.dataset.scenario));
    }
    document.getElementById("pay").addEventListener("click", () => {
        if (currentRun) act(() => post("/demo/pay", {run: currentRun}));
    });
    document.getElementById("reset").addEventListener("click", reset);
    document.getElementById("tab-agent").addEventListener("click", () => selectTab("agent"));
    document.getElementById("tab-owner").addEventListener("click", () => selectTab("owner"));
    document.getElementById("tab-connect").addEventListener("click", () => selectTab("connect"));
    for (const button of document.querySelectorAll("[data-goto]")) {
        button.addEventListener("click", () => selectTab(button.dataset.goto));
    }
    document.getElementById("probe-form").addEventListener("submit", probe);
    document.getElementById("probe-example").addEventListener("click", () => {
        if (exampleUrl) document.getElementById("probe-url").value = exampleUrl;
    });
    document.getElementById("probe-copy").addEventListener("click", copyCommands);
    refresh();
    window.setInterval(() => { if (!busy) refresh(); }, 3000);
}
