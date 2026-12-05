# Пробы — результаты

Код проб лежит в `~/agent-skills-ru-payments/probes/`, в этот проект не попадает. Здесь только ответы.

| Проба | Вопрос | Состояние |
|---|---|---|
| 1 | Схемы и формы ответов 7 инструментов MCP ЮKassa | ждёт токена тестового магазина |
| 2 | Публикация низкоуровневого `Server` по Streamable HTTP, чтение `Authorization` | выполнена 16 ноября 2026 |
| 3 | Надёжность вызова функций у моделей-кандидатов | ждёт ключа модели |
| 4 | Клиент покупателя на российской или китайской модели | ждёт ключа модели |
| 5 | Возврат по тестовому платежу виден через `get_refunds_list` | ждёт токена тестового магазина |

## Проба 2 — выполнена

Проверено на установленном пакете `mcp` 2.3.0 (`httpx2` 2.16.2, Python 3.13) чтением исходников и пробным запуском: настоящий MCP-клиент с ключом в заголовке проходит через промежуточный сервер к серверу за ним.

**Публикация.** У низкоуровневого `Server` есть метод `streamable_http_app(...)`. Он возвращает готовое приложение `Starlette` с маршрутом `/mcp` и собственным lifespan, который запускает менеджер сессий. Свою обёртку писать не нужно.

```python
from mcp.server import Server, ServerRequestContext

server = Server("rubl402", on_list_tools=on_list_tools, on_call_tool=on_call_tool)
app = server.streamable_http_app(
    transport_security=security,
    custom_starlette_routes=[Route("/", index), Route("/keys", create_key, methods=["POST"]),
                             Mount("/static", app=StaticFiles(directory=WEB_DIR))],
)
app.add_middleware(BearerAuthMiddleware, ledger=ledger)
```

Свои маршруты добавляются через `custom_starlette_routes`. Свой lifespan (фоновый Ревизор, опрос Telegram) оборачивает штатный, а не заменяет его.

Обработчики: `on_list_tools(ctx, params: PaginatedRequestParams | None) -> ListToolsResult`, `on_call_tool(ctx, params: CallToolRequestParams) -> CallToolResult`. Поля в snake_case: `Tool(name, description, input_schema)`, `CallToolResult(content, is_error, structured_content)`.

**Как обработчик узнаёт покупателя.** В `ctx.request` лежит Starlette `Request` именно этого HTTP-сообщения (на stdio — `None`). Чистая ASGI-middleware проверяет заголовок `Authorization` в каждом сообщении и кладёт счёт в состояние запроса, обработчик читает его оттуда:

```python
scope.setdefault("state", {})["account_id"] = account_id            # в middleware
account_id = ctx.request.scope.get("state", {}).get("account_id")   # в обработчике
```

Contextvar не годится: в режиме с сессиями обработчики работают в задачах менеджера сессий, а не в задаче HTTP-запроса. `ctx.transport.headers` есть только у `Context`, которого `ServerRunner` в 2.3.0 не создаёт.

Заголовок проверяется в каждом сообщении, поэтому украденный идентификатор сессии без ключа бесполезен. Чтобы чужой действующий ключ не продолжил открытую сессию, middleware привязывает сессию к ключу:

```python
scope["user"] = AuthenticatedUser(AccessToken(token=key_hash, client_id=str(account_id), scopes=[]))
```

**Разрешённые хосты.** `TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=[...], allowed_origins=[...])` передаётся в `streamable_http_app(transport_security=...)`. Шаблон с любым портом: `"host:*"`. Если переданы свои настройки, автоматические значения для localhost не добавляются — `127.0.0.1:*`, `localhost:*`, `[::1]:*` перечисляются явно вместе с `public_host` и `public_host:*`. Проверено тестом: Host `gw.example.ru` проходит, `evil.example` отвергнут.

**Попутные факты о клиенте `mcp` 2.3.0.**

- `streamable_http_client(url=..., http_client=httpx2.AsyncClient(headers=...))`, затем `ClientSession(read, write)`, `initialize()`, `list_tools()`, `call_tool()`.
- Сетевые сбои приходят как `ExceptionGroup` с листьями `httpx2.HTTPError`, `OSError`, `TimeoutError`; ошибки протокола — как `MCPError`. Внутри группы может лежать `CancelledError` — его глотать нельзя.
- Текст исключения инструмента сервер клиенту не отдаёт: приходит «Error executing tool X».
- `tools/list` клиента идёт отдельным запросом и расходует вызов из лимита частоты.
- `httpx2` пишет адрес каждого запроса в логгер `httpx2` на уровне INFO. В адресе Bot API Telegram стоит токен — логгеры `httpx2` и `httpcore` надо поднять до WARNING.
- `httpx2` нужно объявить в зависимостях проекта явно: `mcp` тянет его сам, но код импортирует его напрямую.

## Пробы 1, 3, 4, 5

Не выполнялись. Что записать в пробе 1 — перечислено в задаче 0 плана.
