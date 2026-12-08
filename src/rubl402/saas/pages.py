"""Серверный HTML режима сервиса. Любое значение, не написанное нами, проходит esc()."""

from html import escape as _escape

from rubl402.demo.probe import (
    MSG_CONNECT,
    MSG_FORBIDDEN,
    MSG_NOT_MCP,
    MSG_TOO_LARGE,
    MSG_URL,
)
from rubl402.money import rub_text, to_value
from rubl402.receipts import KEYS_PATH

CSS = """
@font-face{font-family:Medeo;src:url("/static/fonts/MedeoSansVariable.woff2") format("woff2");font-weight:100 900;font-display:swap}
@font-face{font-family:MedeoMono;src:url("/static/fonts/MedeoMonoVariable.woff2") format("woff2");font-weight:100 900;font-display:swap}
:root{color-scheme:light dark;--paper:#f6f5f0;--card:#fffefa;--ink:#191c20;--muted:#53595f;--line:#d7d7ce;--accent:#ad3e13;--positive:#175a3c;--warn:#994019}
@media(prefers-color-scheme:dark){:root{--paper:#181a1c;--card:#212426;--ink:#f5f4ef;--muted:#b4b8b8;--line:#414647;--accent:#ff9b73;--positive:#8bddad;--warn:#ffb28b}}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.45 Medeo,system-ui,sans-serif}main{max-width:62rem;margin:auto;padding:1.5rem clamp(1rem,4vw,3rem) 4rem}
header{display:flex;justify-content:space-between;align-items:center;gap:1rem;flex-wrap:wrap;padding:.5rem 0 1rem;border-bottom:1px solid var(--line)}.brand{font-weight:750;letter-spacing:-.035em;font-size:1.3rem;color:var(--ink);text-decoration:none}.mark{color:var(--accent)}
h1,h2,p{margin:0}h1{font-size:clamp(1.6rem,3.6vw,2.6rem);line-height:1.1;letter-spacing:-.04em;max-width:46rem;padding-top:2rem}h2{font-size:1.18rem;letter-spacing:-.02em}.lead{color:var(--muted);margin-top:.7rem;max-width:44rem}
a{color:var(--accent)}button,.btn{font:inherit;color:var(--ink);background:transparent;border:1px solid var(--ink);padding:.55rem .95rem;min-height:2.75rem;border-radius:0;cursor:pointer;text-decoration:none;display:inline-block}button:focus-visible,.btn:focus-visible,input:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
.primary{background:var(--accent);border-color:var(--accent);color:var(--paper);font-weight:600}.quiet{border-color:var(--line);color:var(--muted)}.actions{display:flex;gap:.6rem;flex-wrap:wrap;align-items:center;margin-top:1.5rem}
section.block{background:var(--card);border:1px solid var(--line);padding:1.1rem 1.25rem;margin-top:1.5rem;min-width:0}section.block>h2{border-bottom:1px solid var(--line);padding-bottom:.7rem;margin-bottom:.8rem}
form{display:grid;gap:.7rem;max-width:36rem}label{font-size:.85rem;color:var(--muted)}input[type=text],input[type=email],input[type=password]{font:inherit;color:var(--ink);background:var(--paper);border:1px solid var(--ink);border-radius:0;padding:.6rem .7rem;min-height:2.75rem;width:100%}
.note{color:var(--muted);font-size:.85rem}.ok{color:var(--positive)}.error{color:var(--warn);font-weight:650}.banner{border-left:4px solid var(--accent);background:var(--card);padding:.8rem 1rem;margin-top:1rem}
.test{border:2px solid var(--accent);padding:.8rem 1rem;font-size:1.1rem;font-weight:700;color:var(--accent);margin:.2rem 0 .8rem}
table{border-collapse:collapse;width:100%;font-size:.9rem}th,td{text-align:left;vertical-align:top;padding:.5rem .2rem;overflow-wrap:anywhere}th{font-size:.76rem;font-weight:500;color:var(--muted)}td{border-top:1px solid var(--line)}
td input[type=text]{width:9rem}.mono,code,pre,time{font-family:MedeoMono,monospace;font-variant-numeric:tabular-nums}pre{margin:0 0 .8rem;padding:.8rem;background:var(--paper);border:1px solid var(--line);font-size:.8rem;white-space:pre-wrap;overflow-wrap:anywhere}
.metric{font:650 1.8rem/1.2 MedeoMono,monospace;letter-spacing:-.04em}.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(14rem,1fr));gap:1rem}ul.events{list-style:none;margin:0;padding:0}ul.events li{padding:.5rem 0;border-top:1px solid var(--line);overflow-wrap:anywhere;font-size:.9rem}
.radio{display:flex;gap:.6rem;align-items:flex-start;font-size:1rem;color:var(--ink)}.radio input{margin-top:.35rem}
"""

NOTICES = {
    "server": "Сервер и прайс сохранены.",
    "payment": "Способ оплаты сохранён.",
    "paid": "Тестовый счёт оплачен.",
    "revoked": "Ключ отозван.",
}

ERRORS = {
    "form": "Не удалось разобрать запрос. Обновите страницу и попробуйте ещё раз.",
    "credentials": "Неверная почта или пароль.",
    "signup": (
        "Не удалось зарегистрироваться. Проверьте почту и пароль (не короче "
        "10 знаков). Если почта уже зарегистрирована, войдите."
    ),
    "price": (
        "Цена каждого инструмента — сумма в рублях больше нуля и не больше "
        "5000 ₽, например 15 или 15,50."
    ),
    "name": "Название продавца: до 60 знаков, без управляющих символов.",
    "token": "Токен: от 8 до 512 знаков без пробелов.",
    "need_token": "Для способа «ЮKassa» укажите токен MCP ЮKassa.",
    "prodamus_url": (
        "Адрес платёжной страницы Продамуса: https://название.payform.ru/ "
        "без порта, пути и параметров."
    ),
    "prodamus_key": "Секретный ключ Продамуса: от 12 до 512 знаков без пробелов.",
    "need_secret": "Для способа «Продамус» укажите секретный ключ платёжной страницы.",
    "mode": "Неизвестный способ оплаты.",
    "not_configured": "Сначала проверьте сервер и сохраните прайс.",
    "no_gateway": "Шлюз сейчас не запускается. Проверьте настройки сервера и оплаты.",
    "no_such_key": "Ключ не найден.",
    "no_such_invoice": "Счёт не найден или уже оплачен.",
    "tools": "У сервера нет допустимых инструментов или их больше 100.",
    "again": "Слишком часто. Подождите минуту.",
    "busy": "Идёт другая проверка, повторите через несколько секунд.",
    # тексты отказов проверки адреса фиксированы в demo/probe.py
    "probe_url": MSG_URL,
    "probe_forbidden": MSG_FORBIDDEN,
    "probe_connect": MSG_CONNECT,
    "probe_not_mcp": MSG_NOT_MCP,
    "probe_large": MSG_TOO_LARGE,
}


def esc(value: object) -> str:
    return _escape(str(value), quote=True)


def layout(title: str, body: str, *, csrf: str = "") -> str:
    nav = ""
    if csrf:
        nav = (
            '<form method="post" action="/logout" style="display:block">'
            f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
            '<button class="quiet" type="submit">Выйти</button></form>'
        )
    return (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{esc(title)}</title><style>{CSS}</style></head><body><main>"
        '<header><a class="brand" href="/">Рубль<span class="mark">-402</span></a>'
        f"{nav}</header>{body}</main></body></html>"
    )


def message(error: str | None = None, notice: str | None = None) -> str:
    if error:
        return f'<p class="banner error" role="alert">{esc(ERRORS[error])}</p>'
    if notice:
        return f'<p class="banner ok" role="status">{esc(NOTICES[notice])}</p>'
    return ""


def index() -> str:
    return layout(
        "Рубль-402: платные MCP-серверы для ИИ-агентов",
        "<h1>Ваш MCP-сервер начинает брать рубли с ИИ-агентов: укажите адрес, "
        "получите прайс и адрес шлюза.</h1>"
        '<p class="lead">Агент без баланса получает отказ и ссылку на оплату, человек '
        "платит по ней, дальше вызовы списываются с баланса. Платёжного провайдера "
        "вы выбираете сами в кабинете.</p>"
        '<div class="actions"><a class="btn primary" href="/signup">Зарегистрироваться</a>'
        '<a class="btn" href="/login">Войти</a></div>',
    )


def auth_form(kind: str, error: str | None = None) -> str:
    signup = kind == "signup"
    title = "Регистрация" if signup else "Вход"
    other = (
        '<p class="note">Уже есть кабинет? <a href="/login">Войти</a></p>'
        if signup
        else '<p class="note">Нет кабинета? <a href="/signup">Зарегистрироваться</a></p>'
    )
    hint = (
        '<p class="note">Пароль не короче 10 знаков. Подтверждения почты нет: '
        "почта нужна только как логин.</p>"
        if signup
        else ""
    )
    autocomplete = "new-password" if signup else "current-password"
    return layout(
        f"Рубль-402: {title.lower()}",
        f"<h1>{title}</h1>{message(error)}"
        f'<section class="block"><form method="post" action="/{kind}">'
        '<label for="email">Почта</label>'
        '<input id="email" name="email" type="email" maxlength="254" required autocomplete="username">'
        '<label for="password">Пароль</label>'
        f'<input id="password" name="password" type="password" maxlength="200" required autocomplete="{autocomplete}">'
        f'{hint}<div class="actions"><button class="primary" type="submit">{title if not signup else "Зарегистрироваться"}</button></div>'
        f"</form>{other}</section>",
    )


def _hidden(csrf: str, **fields: str) -> str:
    items = {"csrf": csrf, **fields}
    return "".join(
        f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">'
        for k, v in items.items()
    )


def _price_rows(rows: list[tuple[str, str]]) -> str:
    return "".join(
        f'<tr><td class="mono">{esc(name)}</td>'
        f'<td><input type="text" name="{esc("p:" + name)}" value="{esc(value)}" '
        'inputmode="decimal" maxlength="14" aria-label="Цена, ₽"></td></tr>'
        for name, value in rows
    )


def price_value(kopecks: int) -> str:
    return to_value(kopecks).replace(".", ",")


def cabinet(view: dict) -> str:
    csrf = view["csrf"]
    gw = view["gateway"]
    body = [
        f'<h1>Кабинет</h1><p class="lead">{esc(view["email"])}</p>',
        message(view.get("error"), view.get("notice")),
    ]
    # 1. Сервер
    token_state = (
        "токен сервера сохранён"
        if view["has_upstream_token"]
        else "токен сервера не задан"
    )
    saved = (
        f'<p class="note">Сохранён сервер: <code>{esc(gw.upstream_url)}</code>, {token_state}.</p>'
        if gw.upstream_url
        else '<p class="note">Сервер ещё не указан.</p>'
    )
    server = [
        '<section class="block" id="server"><h2>1. Сервер</h2>',
        saved,
        '<form method="post" action="/cabinet/server/check">',
        _hidden(csrf),
        (
            '<label for="url">Адрес MCP-сервера (Streamable HTTP)</label>'
            f'<input id="url" name="url" type="text" maxlength="300" spellcheck="false" value="{esc(view["form_url"])}">'
            '<label for="token">Токен доступа к вашему серверу, если он нужен</label>'
            '<input id="token" name="token" type="password" maxlength="512" autocomplete="off">'
            '<label for="name">Название продавца для счетов</label>'
            f'<input id="name" name="name" type="text" maxlength="60" value="{esc(view["form_name"])}">'
            '<p class="note">Адреса внутренней сети запрещены. Токен показывается только при вводе и после сохранения не возвращается.</p>'
            '<div class="actions"><button class="primary" type="submit">Проверить и предложить прайс</button></div></form>'
        ),
    ]
    if view["prices"]:
        server += [
            '<h2 style="margin-top:1.5rem">Прайс</h2>',
            '<form method="post" action="/cabinet/server/save" style="max-width:none">',
            _hidden(
                csrf,
                url=view["price_url"],
                name=view["form_name"],
            ),
            "<table><thead><tr><th>Инструмент</th><th>Цена за вызов, ₽</th></tr></thead><tbody>",
            _price_rows(view["prices"]),
            "</tbody></table>",
            (
                '<label for="token2">Токен вашего сервера (введите снова, если он нужен; пусто — оставить сохранённый для этого же адреса)</label>'
                '<input id="token2" name="token" type="password" maxlength="512" autocomplete="off">'
                '<div class="actions"><button class="primary" type="submit">Сохранить</button></div></form>'
            ),
        ]
    server.append("</section>")
    body += server
    # 2. Оплата
    mode = gw.mode
    saved_at = (
        f"токен сохранён {esc(gw.yookassa_token_saved_at[:10])}"
        if gw.yookassa_token_saved_at
        else "токен не сохранён"
    )
    prodamus_saved = (
        f"ключ сохранён {esc(gw.prodamus_saved_at[:10])}"
        if gw.prodamus_saved_at
        else "ключ не сохранён"
    )
    banner = {
        "test": '<p class="test">ТЕСТОВЫЙ РЕЖИМ: платежи ненастоящие, деньги не списываются.</p>',
        "yookassa": '<p class="note">Включён режим ЮKassa: пополнения идут настоящими счетами вашего магазина.</p>',
        "prodamus": '<p class="note">Включён Продамус: покупатель платит на вашей платёжной странице.</p>',
    }[mode]

    def radio(value: str, text: str) -> str:
        checked = " checked" if mode == value else ""
        return (
            f'<label class="radio"><input type="radio" name="mode" value="{value}"{checked}>'
            f"<span>{text}</span></label>"
        )

    notify = (
        '<p class="note">Адрес для уведомлений: вставьте его в настройках платёжной '
        f'страницы Продамуса, в поле «URL адреса для уведомлений».</p><pre id="prodamus-notify-url">{esc(view["prodamus_notify_url"])}</pre>'
        if mode == "prodamus"
        else ""
    )
    body.append(
        '<section class="block" id="payment"><h2>2. Оплата</h2>'
        + banner
        + '<form method="post" action="/cabinet/payment">'
        + _hidden(csrf)
        + radio("test", "Тестовый режим: встроенная заглушка, платежи ненастоящие.")
        + radio("yookassa", "ЮKassa: настоящие счета через MCP ЮKassa вашего магазина.")
        + radio("prodamus", "Продамус: платёжная страница на payform.ru.")
        + '<label for="ytoken">Токен MCP ЮKassa</label>'
        '<input id="ytoken" name="ytoken" type="password" maxlength="512" autocomplete="off">'
        f'<p class="note">{saved_at}. Сам токен не показывается и не возвращается. Пустое поле оставляет сохранённый токен.</p>'
        '<label for="pform">Адрес платёжной страницы Продамуса</label>'
        f'<input id="pform" name="pform" type="text" maxlength="200" spellcheck="false" placeholder="https://название.payform.ru/" value="{esc(gw.prodamus_form_url)}">'
        '<label for="psecret">Секретный ключ платёжной страницы Продамуса</label>'
        '<input id="psecret" name="psecret" type="password" maxlength="512" autocomplete="off">'
        f'<p class="note">{prodamus_saved}. Сам ключ не показывается и не возвращается. Пустое поле оставляет сохранённый ключ.</p>'
        '<div class="actions"><button class="primary" type="submit">Сохранить способ оплаты</button></div></form>'
        + notify
        + "</section>"
    )
    # 3. Адрес шлюза
    body.append(_gateway_block(view))
    # 4. Сводка
    body.append(_summary_block(view))
    return layout("Рубль-402: кабинет", "".join(body), csrf=csrf)


def _gateway_block(view: dict) -> str:
    csrf = view["csrf"]
    out = ['<section class="block" id="gateway"><h2>3. Адрес шлюза</h2>']
    if not view["ready"]:
        out.append(
            '<p class="note">Адрес появится после проверки сервера и сохранения прайса.</p></section>'
        )
        return "".join(out)
    out.append(
        f'<p>Адрес для агента: <code id="gateway-url">{esc(view["gateway_url"])}</code></p>'
    )
    snippets = view["snippets"]
    out.append(
        '<h2 style="margin-top:1rem">Настройка агента</h2>'
        f'<p class="note">Claude Code</p><pre>{esc(snippets["claude_code"])}</pre>'
        f'<p class="note">Codex, файл ~/.codex/config.toml</p><pre>{esc(snippets["codex"])}</pre>'
    )
    if view.get("new_key"):
        out.append(
            '<p class="banner ok" role="status">Ключ показан один раз: сохраните его сейчас, '
            "потом он нигде не виден.</p>"
            f'<pre id="new-key">{esc(view["new_key"])}</pre>'
        )
    out.append(
        '<h2 style="margin-top:1rem">Ключи покупателей</h2>'
        '<form method="post" action="/cabinet/keys/new">'
        + _hidden(csrf)
        + '<div class="actions"><button class="primary" type="submit">Выпустить ключ</button></div></form>'
    )
    if view["keys"]:
        out.append(
            "<table><thead><tr><th>Счёт</th><th>Баланс</th><th>Состояние</th><th></th></tr></thead><tbody>"
        )
        for key in view["keys"]:
            action = (
                ""
                if key["revoked"]
                else '<form method="post" action="/cabinet/keys/revoke" style="display:block">'
                + _hidden(csrf, account=str(key["id"]))
                + '<button class="quiet" type="submit">Отозвать</button></form>'
            )
            out.append(
                f"<tr><td>№ {esc(key['id'])}</td><td>{esc(rub_text(key['balance']))}</td>"
                f"<td>{'отозван' if key['revoked'] else 'действует'}</td><td>{action}</td></tr>"
            )
        out.append("</tbody></table>")
    else:
        out.append('<p class="note">Ключей пока нет.</p>')
    out.append("</section>")
    return "".join(out)


def _summary_block(view: dict) -> str:
    out = ['<section class="block" id="summary"><h2>4. Сводка</h2>']
    if not view["ready"]:
        out.append(
            '<p class="note">Данные появятся, когда шлюз заработает.</p></section>'
        )
        return "".join(out)
    csrf = view["csrf"]
    out.append(
        '<div class="cols"><div><p class="note">Выручка за всё время</p>'
        f'<p class="metric" id="revenue-total" data-kopecks="{esc(view["revenue_total"])}">{esc(rub_text(view["revenue_total"]))}</p></div>'
        '<div><p class="note">Выручка сегодня, UTC</p>'
        f'<p class="metric" id="revenue-today" data-kopecks="{esc(view["revenue_today"])}">{esc(rub_text(view["revenue_today"]))}</p></div></div>'
        '<h2 style="margin-top:1.2rem">Счета в ожидании</h2>'
    )
    if view["pending"]:
        out.append(
            "<table><thead><tr><th>Счёт</th><th>Сумма</th><th></th></tr></thead><tbody>"
        )
        for row in view["pending"]:
            button = (
                '<form method="post" action="/cabinet/pay" style="display:block">'
                + _hidden(csrf, payment=str(row["row_id"]))
                + '<button class="primary" type="submit">Оплатить (тест)</button></form>'
                if view["test_mode"]
                else ""
            )
            if row.get("paid"):
                button = "оплачен, зачислится при следующем вызове покупателя"
            out.append(
                f"<tr><td>№ {esc(row['row_id'])}, покупатель № {esc(row['account_id'])}</td>"
                f'<td data-kopecks="{esc(row["amount"])}">{esc(rub_text(row["amount"]))}</td><td>{button}</td></tr>'
            )
        out.append("</tbody></table>")
    else:
        out.append('<p class="note">Счетов в ожидании нет.</p>')
    out.append('<h2 style="margin-top:1.2rem">Последние события</h2>')
    if view["events"]:
        out.append('<ul class="events">')
        for event in view["events"]:
            out.append(
                f"<li><time>{esc(event['created_at'][:19])}</time> {esc(event['text'])}</li>"
            )
        out.append("</ul>")
    else:
        out.append('<p class="note">Событий пока нет.</p>')
    out.append(_receipts_part(view.get("receipts"), view.get("gateway_tag", "")))
    out.append("</section>")
    return "".join(out)


def _receipts_part(receipts: dict | None, gateway_tag: str = "") -> str:
    if not receipts:
        return ""
    out = [
        '<h2 style="margin-top:1.2rem">Квитанции</h2>',
        (
            '<p class="note">Каждое списание подтверждено квитанцией с тремя подписями: '
            "Ed25519, постквантовой ML-DSA-65 и по алгоритму ГОСТ 34.10-2012. "
            f'Всего выдано: <span id="receipts-count">{esc(receipts["count"])}</span>. '
            f'Открытые ключи для проверки: <a href="{esc(KEYS_PATH)}">{esc(KEYS_PATH)}</a>.</p>'
        ),
    ]
    if gateway_tag:
        # в теле квитанции продавца отличает только эта метка: по ней продавец и
        # покупатель сверяют, что квитанция выдана именно этим шлюзом
        out.append(
            f'<p class="note">Метка вашего шлюза в квитанциях: <code>{esc(gateway_tag)}</code></p>'
        )
    if receipts["items"]:
        out.append(
            '<table id="receipts"><thead><tr><th>№</th><th>Инструмент</th>'
            "<th>Сумма</th><th>Подписи</th></tr></thead><tbody>"
        )
        for item in receipts["items"][:10]:
            verdict = "сходятся" if item["ok"] else "НЕ сходятся"
            out.append(
                f"<tr><td>{esc(item['seq'])}</td><td>{esc(item['tool'])}</td>"
                f'<td data-kopecks="{esc(item["amount_kopecks"])}">{esc(rub_text(item["amount_kopecks"]))}</td>'
                f"<td>{verdict}</td></tr>"
            )
        out.append("</tbody></table>")
    else:
        out.append('<p class="note">Квитанций пока нет.</p>')
    anchor = receipts["anchor"]
    if anchor:
        out.append(
            f'<p class="note">Журнал до квитанции № {esc(anchor["seq"])} заверен '
            f"отметкой времени в {esc(anchor['calendar'])}.</p>"
        )
    return "".join(out)
