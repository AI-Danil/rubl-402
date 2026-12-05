# Пример продавца

Два инструмента: `ping` (бесплатный) и `company_check` (платный, принимает `inn: string`,
возвращает вымышленную справку о компании). Цены лежат в `prices.json`, рядом с сервером.

## Запуск

1. Продавец (порт 9000):

   ```sh
   uv run python examples/demo_seller/server.py
   ```

2. Шлюз перед ним. Настройки берутся из переменных окружения; токены кладите в файл
   `.env` (он в `.gitignore`), а не в командную строку: она видна в списке процессов.

   ```sh
   cp .env.example .env        # заполните YOOKASSA_MCP_TOKEN, SELLER_NAME и остальное
   # в .env: UPSTREAM_URL=http://127.0.0.1:9000/mcp
   #         PRICES_PATH=examples/demo_seller/prices.json
   #         RUBL402_TOPUP_MODE=invoice   # если магазин требует чек
   uv run --env-file .env rubl402 serve
   ```

3. Откройте `http://127.0.0.1:8000/`, получите ключ покупателя и подключите агента
   строкой для Claude Code, Codex или OpenCode.

Если продавцу нужен токен, задайте `DEMO_SELLER_TOKEN` в окружении продавца и
`UPSTREAM_TOKEN` в `.env` шлюза.
