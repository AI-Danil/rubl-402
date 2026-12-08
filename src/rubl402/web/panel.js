"use strict";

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

function updateRows(id, rows, draw) {
    document.getElementById(id).replaceChildren(...rows.map(draw));
    document.getElementById("no-" + id).hidden = rows.length > 0;
}

function timeText(iso) {
    return new Date(iso).toLocaleTimeString("ru-RU", {hour12: false});
}

function renderPanel(data) {
    document.getElementById("revenue").textContent = rubText(data.revenue_today);
    updateRows("calls", data.mcp_calls, call => {
        const row = document.createElement("tr");
        const operation = element("td", call.tool, "mono");
        operation.append(element("small", [call.actor, ...call.args].join(" · "), "details"));
        row.append(element("td", timeText(call.created_at), "mono"), operation,
            element("td", call.ok ? "Успех" : "Ошибка", call.ok ? "ok" : "error"));
        return row;
    });
    updateRows("accounts", data.accounts, account => {
        const row = document.createElement("tr");
        row.append(element("td", "№ " + account.id), element("td", rubText(account.balance), "mono"),
            element("td", rubText(account.debt), account.debt ? "mono debt" : "mono"));
        return row;
    });
    updateRows("events", data.events, event => {
        const item = document.createElement("li");
        const time = element("time", timeText(event.created_at));
        time.dateTime = event.created_at;
        item.append(time, element("strong", event.kind), element("p", event.text));
        return item;
    });
    renderReceipts(data.receipts);
}

function renderReceipts(receipts) {
    document.getElementById("receipts-box").hidden = !receipts;
    if (!receipts) return;
    document.getElementById("receipts-count").textContent = "Всего " + receipts.count;
    updateRows("receipts", receipts.items, item => {
        const row = document.createElement("tr");
        const tool = element("td", item.tool, "mono");
        tool.append(element("small", "отпечаток " + item.hash + "…", "details"));
        row.append(element("td", String(item.seq), "mono"), tool,
            element("td", rubText(item.amount_kopecks), "mono"),
            element("td", item.ok ? "Сходятся" : "Не сходятся", item.ok ? "ok" : "error"));
        return row;
    });
    const anchor = receipts.anchor;
    document.getElementById("receipts-anchor").textContent = anchor
        ? "Журнал до квитанции № " + anchor.seq + " заверен отметкой времени в " + anchor.calendar + "."
        : "Журнал не заверен во внешнем календаре: настройка RECEIPT_ANCHOR_URLS не задана.";
}

async function refresh() {
    const state = document.getElementById("state");
    try {
        const response = await fetch("/panel/data.json", {cache: "no-store"});
        if (response.status === 401) {
            state.textContent = "нужен вход";
            state.dataset.state = "error";
            return;
        }
        if (!response.ok) throw new Error("Данные недоступны");
        renderPanel(await response.json());
        state.textContent = "Обновлено " + timeText(new Date());
        state.dataset.state = "ok";
    } catch {
        state.textContent = "нет связи";
        state.dataset.state = "error";
    }
    window.setTimeout(refresh, 2000);
}

if (typeof document !== "undefined") refresh();
