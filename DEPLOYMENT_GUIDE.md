# Запуск і розгортання

> **Нічого з розділу «Production» ще не виконувалось.** Злиття в `main` може автоматично запустити деплой на Railway, якщо там увімкнено автодеплой. Новий код навмисно **не стартує** на старій схемі бази, тому порядок кроків важливий.

## Локальний запуск

Потрібні Python 3.11+ і PostgreSQL (`docker compose -f docker-compose.dev.yml up -d db`) — докладно в `dev/README.md`.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env.dev            # заповніть; файл ігнорується Git
set -a; . ./.env.dev; set +a
flask --app app catalog seed-taxonomy --apply      # категорії та розмірні сітки; товарів не створює
flask --app app admin create-owner <логін>         # пароль від 12 символів
flask --app app run --port 5000
```

Вітрина: http://127.0.0.1:5000, адмінка: http://127.0.0.1:5000/admin/login. У порожній базі каталог порожній: демо-товарів немає.

Тести (база має бути локальною, її назва — закінчуватися на `_test`):

```bash
export TEST_DATABASE_URL=postgresql://USER:PASS@127.0.0.1:5432/clever_test
python -m pytest tests
```

## Змінні середовища

| Змінна | Обов'язкова | Призначення |
|---|---|---|
| `SECRET_KEY` | так | Нове випадкове значення: `python -c "import secrets;print(secrets.token_hex(32))"`. Без неї застосунок не стартує |
| `DATABASE_URL` | так | PostgreSQL |
| `APP_ENV` | ні | За замовчуванням `production` |
| `LIQPAY_PUBLIC_KEY`, `LIQPAY_PRIVATE_KEY` | для карток | Без них онлайн-оплата вимкнена, лишається накладений платіж |
| `LIQPAY_ALLOW_SANDBOX` | лише для тесту | На production **не задавати** |
| `LIQPAY_RESERVE_MINUTES` | ні | Час резерву, 60 хвилин |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | для сповіщень | Потрібні **обидві**. Запасного chat id в коді більше немає |
| `TRUSTED_PROXY_HOPS` | рекомендовано | Кількість проксі перед застосунком (перевірити на Railway). Потрібна для правильних IP, лімітів та `https` у посиланнях |
| `RATELIMIT_DEFAULT` | ні | Загальний ліміт |
| `SERPAPI_API_KEY`, `GOOGLE_CSE_API_KEY`, `GOOGLE_CSE_CX` | ні | Пошук фото в адмінці |
| `ADMIN_PASSWORD_HASH` | **не читається** | Можна видалити після переходу |

## До production

1. Відкликати токен Telegram-бота і створити новий `SECRET_KEY` (див. `FULL_PROJECT_AUDIT.md`, розділ 4).
2. Розгорнути гілку в **окремому** середовищі Railway з копією бази й тестовими ключами LiqPay.
3. Пройти оплату в sandbox: успіх, відмова, покинута оплата, повернення, пізній callback.
4. Перевірити на справжніх телефонах (iPhone/Safari, Android/Chrome) та у Firefox.
5. Звірити залишки: старий залишок не переноситься у варіанти автоматично.
   Доки в товару немає варіантів, замовлення списують його загальний залишок (`product.stock`): продати більше, ніж є разом, неможливо. Скільки штук кожного розміру, старі дані не містять, тому для товарів із кількома розмірами варіанти треба заповнити до запуску.

## Production (лише після письмового дозволу)

```bash
# 1. копія і перевірка, що вона читається
pg_dump -Fc -f backup.dump "$DATABASE_URL" && pg_restore -l backup.dump > /dev/null
# 2. міграція ДО перемикання на новий код
CLEVER_SKIP_STARTUP_TASKS=1 flask --app app db upgrade
# 3. категорії: спершу без запису
flask --app app catalog seed-taxonomy
flask --app app catalog seed-taxonomy --apply
# 4. перший адміністратор: без нього в адмінку не увійде ніхто
flask --app app admin create-owner <логін>
# 5. лише тепер — злиття PR і деплой
```

6. Додати на Railway регулярні завдання: `flask --app app payments release-expired` щоп'ять хвилин і `flask --app app payments reconcile` щогодини. Без них неоплачені замовлення тримають товар.
7. Перевірити `/api/health`, вхід в адмінку, каталог, одне замовлення з накладеним платежем і скасувати його.

## Відкат

- **Код:** повернути попередній реліз Railway. Старий код ігнорує нові таблиці й колонки, тож база лишається оновленою.
- **Схема:** `CLEVER_SKIP_STARTUP_TASKS=1 flask --app app db downgrade base`. Дані в нових таблицях (варіанти, залишки, бренди, фото, журнали, адміністратори) буде **втрачено**.
- **Повністю:** `pg_restore --clean --if-exists -d "$DATABASE_URL" backup.dump`. Замовлення після створення копії буде втрачено.
