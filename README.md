# ParkTrack API Server

Backend для ParkTrack: авторизация, пользователи, партнеры, камеры, зоны парковки, источники данных, наблюдения занятости, прогнозы и маршруты. API написан под админ-панель/лейбелер и следует контрактам `/api/v1`.

## Что есть в backend

- Auth: регистрация, логин, logout, текущая сессия, восстановление пароля через reset-link.
- Users: список пользователей, профиль, смена пароля, создание и админское редактирование.
- Partners: партнеры, сотрудники партнера и права доступа внутри партнера.
- Cameras: список, карта, создание/редактирование, snapshot камеры.
- Zones: парковочные зоны, геометрия на кадре и на карте, фильтры по типу, статусу, доступности и платности.
- Sources: подключенные источники данных.
- Occupancy: наблюдения занятости парковочных зон.
- Forecasts: прогнозные точки по занятости/доступности.
- Routing: сохраненные маршруты и поиск маршрута.
- Admin: агрегированные админские представления для мониторинга.
- System: health-check и версия API.

## Журнал HTTP-запросов

API пишет в stderr одну JSON-строку по завершении каждого запроса, включая выдачу файлов и ответы с ошибками. При ручном запуске передавайте Uvicorn флаг `--no-access-log`, как в Dockerfile. Иначе Uvicorn дополнительно выведет исходный URL с параметрами запроса.

Сервер создаёт новый `request_id` и возвращает его в заголовке `X-Request-ID`. Сохраните этот заголовок на стороне детектора, чтобы найти запрос в логах. Для POST /api/v1/detections можно также искать по корректному `attempt_id`.

В записи есть время UTC, метод, шаблон маршрута, статус и длительность в миллисекундах. Обычные ответы имеют уровень INFO, отказы 4xx и внутренние предупреждения — WARNING, ошибки 5xx — ERROR. При исключениях смотрите `exceptions` с типами, местами вызова и SQLSTATE при наличии. Для 422 смотрите `validation_errors` (первые 20 нарушений) и `validation_error_count`. Например, если в успешной попытке нет общего времени детекции, часть записи выглядит так

```json
{"status":422,"error_code":"VALIDATION_ERROR","validation_errors":[{"loc":["body"],"type":"value_error","reason":"timings_ms.detection_total is required for results"}]}
```

Журнал не копирует тела запросов и ответов, заголовки авторизации, значения полей валидации, SQL и произвольный текст исключений. В `annotate()` передавайте только заранее заданные причины и проверенные идентификаторы. Ограничьте доступ к журналу, поскольку он содержит внутренние детали реализации.

## Основные маршруты

Все бизнес-ручки доступны под базовым префиксом:

```text
http://localhost:8000/api/v1
```

Ключевые группы:

```text
GET    /api/v1/health
GET    /api/v1/version

/api/v1/auth
/api/v1/users
/api/v1/partners
/api/v1/cameras
/api/v1/zones
/api/v1/sources
/api/v1/occupancy
/api/v1/forecasts
/api/v1/routing
/api/v1/admin
```

FastAPI также отдает интерактивную документацию:

```text
http://localhost:8000/docs
http://localhost:8000/openapi.json
```

## Стек

- Python 3.10
- FastAPI
- SQLAlchemy 2
- PostgreSQL
- Pydantic
- Uvicorn
- Docker Compose
- SQL migrations через `migrate/migrate`
- Staircase-проверка миграций через `seqwall`

## Окружение

Скопируйте пример окружения:

```powershell
cd C:\phyproject\api-server
Copy-Item example.env .env
```

Основные переменные:

```text
POSTGRES_DB=cars_db
POSTGRES_USER=user
POSTGRES_PASSWORD=Passw0rd
POSTGRES_PORT=5252
POSTGRES_TEST_DB=cars_test_db

DATABASE_HOST_URL=postgresql://user:Passw0rd@postgres:5432
DATABASE_URL=postgresql://user:Passw0rd@postgres:5432/cars_db?sslmode=disable
```

Внутри Docker Compose backend ходит в Postgres по host `postgres:5432`. Если запускаете `uvicorn` локально на Windows, используйте host-порт из compose:

```powershell
$env:DATABASE_URL = "postgresql://user:Passw0rd@localhost:5252/cars_db?sslmode=disable"
```

Переменные восстановления пароля:

```text
PASSWORD_RESET_LOGIN_URL=http://localhost:5173/#/password-reset
PASSWORD_RESET_TTL_MINUTES=30
PASSWORD_RESET_RETURN_TOKEN=0

SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USERNAME=parktrack@example.com
SMTP_PASSWORD=secret
SMTP_FROM_EMAIL=parktrack@example.com
SMTP_FROM_NAME=ParkTrack
SMTP_USE_TLS=1
SMTP_USE_SSL=0
```

`PASSWORD_RESET_LOGIN_URL` должен указывать на страницу frontend, куда пользователь попадает из письма. В production `PASSWORD_RESET_RETURN_TOKEN=0`, чтобы reset-token не возвращался в JSON-ответе API.

Не коммитьте реальные `.env`, SMTP-креды и локальные данные из `data/`.

## Локальный запуск

Типичный dev-сценарий: база и миграции в Docker, API локально через `uvicorn`.

```powershell
cd C:\phyproject\api-server

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

Copy-Item example.env .env
docker compose up -d postgres
docker compose up migrate

$env:DATABASE_URL = "postgresql://user:Passw0rd@localhost:5252/cars_db?sslmode=disable"
uvicorn src.main:app --host 0.0.0.0 --port 8000 --no-access-log
```

После запуска проверьте:

```powershell
Invoke-RestMethod http://localhost:8000/api/v1/health
Invoke-RestMethod http://localhost:8000/api/v1/version
```

Ожидаемо:

```json
{ "status": "healthy", "database": "connected" }
```

## Запуск через Docker Compose

Можно поднять весь backend-стек:

```powershell
cd C:\phyproject\api-server
Copy-Item example.env .env
docker compose up --build app
```

Текущий `docker-compose.yml` не публикует порт `app` наружу. Для локальной разработки проще запускать API через `uvicorn`, либо добавить в `app` секцию `ports`, если нужно открыть контейнерный API с хоста.

## Миграции

SQL-миграции лежат в `migrations/`. Для staircase-проверки также используется каталог `migrations/up/`.

Применить все миграции:

```powershell
docker compose up migrate
```

Применить до конкретной версии:

```env
MIGRATION_VERSION=7
```

После этого снова запустите:

```powershell
docker compose up migrate
```

Мигратор пересоздает test DB, прогоняет staircase test и затем применяет target migration к основной базе.

## Smoke-проход

Минимальная проверка после изменений:

1. Поднять Postgres:

```powershell
docker compose up -d postgres
```

2. Прогнать миграции:

```powershell
docker compose up migrate
```

3. Запустить API:

```powershell
$env:DATABASE_URL = "postgresql://user:Passw0rd@localhost:5252/cars_db?sslmode=disable"
uvicorn src.main:app --host 0.0.0.0 --port 8000 --no-access-log
```

4. Проверить health/version:

```powershell
Invoke-RestMethod http://localhost:8000/api/v1/health
Invoke-RestMethod http://localhost:8000/api/v1/version
```

5. Открыть Swagger:

```text
http://localhost:8000/docs
```

6. Проверить auth flow:

```powershell
$body = @{
  email = "test@example.com"
  password = "password123"
  full_name = "Test User"
  phone = "+79991234567"
} | ConvertTo-Json

Invoke-RestMethod `
  -Uri http://localhost:8000/api/v1/auth/register `
  -Method Post `
  -ContentType "application/json" `
  -Body $body
```

## Связь с frontend

Админ-панель в `labeler` должна смотреть на backend через:

```env
VITE_API_BASE_URL=http://localhost:8000/api/v1
```

Для production/staging это значение задается на этапе сборки frontend. Backend ожидает `Authorization: Bearer <token>` на защищенных ручках.

## Подключение к базе

Для DataGrip или другого клиента при дефолтном `example.env`:

```text
Host: localhost
Port: 5252
Database: cars_db
User: user
Password: Passw0rd
```

## Данные и git

В репозиторий не должны попадать:

```text
.env
.venv/
data/
__pycache__/
```

Миграции, схемы, роутеры и документацию коммитим обычным образом. Для README подойдет коммит:

```text
docs: expand api server readme
```

## Протокол детектора

Миграция 000022 расширяет `detection_runs`. Сначала примените миграцию и обновите API.
Перед переключением камеры остановите выдачу заданий старому детектору и дождитесь доставки его outbox через старые маршруты. Не отправляйте старую попытку повторно через новый протокол. Для единого обхода камер запускайте один процесс API с планировщиком. Курсор хранится в памяти и не резервирует камеру.

Все три запроса используют `Authorization: Bearer <API_TOKEN>`. Тела POST и PATCH передаются в `application/json` (до 256 КиБ). Схемы доступны в FastAPI по пути `/docs`, раздел Detector.

1. `GET /api/v1/cameras/next` возвращает камеру, калибровку, `config_version` и все активные зоны. Ответ 204 означает, что доступных камер нет. При 409 `CAMERA_TASK_TOO_LARGE` следующий запрос переходит к следующей камере.
2. `POST /api/v1/detections` сохраняет одну попытку. Сгенерируйте UUID один раз на попытку и передайте его вместе с версией конфигурации из задания. Первый ответ имеет статус 201, повтор с тем же результатом получает 200 и тот же идентификатор, например `{"detection_run_id":184729}`. При конфликте сервер вернёт 409 с `detail.error_code=ATTEMPT_CONFLICT`. Несовпадение конфигурации сохраняется в истории с `config_changed=true` без изменения занятости.
3. При `snapshots_status=pending` детектор самостоятельно загружает файлы в S3. После подтверждения POST отправьте `PATCH /api/v1/detections/184729` с результатом загрузки. Успех или точный повтор возвращает 204. При `not_available` PATCH пропускается.

Пример PATCH при общей ошибке подготовки файлов:

```json
{
  "snapshots_status": "failed",
  "snapshots_error_code": "ARTIFACT_SPOOL_FULL",
  "snapshots_error_message": "Spool is full",
  "metadata": {"snapshots": {}},
  "artifact_errors": {},
  "timings_ms": {}
}
```

При таймауте, 429 или 5xx повторяйте неизменённое тело. Для записи ссылок задайте одинаковые у API и детектора `SNAPSHOT_S3_BUCKET`, `SNAPSHOT_S3_PREFIX`, `SNAPSHOT_PUBLIC_BASE_URL` (HTTPS в production). Ключи расшифровки нужны для прежних PTSNAP01. Время в запросах должно содержать часовой пояс. Допустимое опережение задаётся `DETECTION_MAX_FUTURE_SECONDS` (300 по умолчанию).

Для просмотра неудачных попыток без наблюдений используйте `GET /api/v1/admin/analytics/detections` либо историю камеры с `group_by=frame`. В режиме `observation` выдаются только реальные замеры. Метрики камер доступны на `GET /metrics` с сервисным токеном. Состояние камер читается из PostgreSQL, счётчики ошибок самого API ведутся с момента старта процесса.
