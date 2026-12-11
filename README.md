# Лабораторная работа №3. Docker и Kubernetes — EventPass

**EventPass** — сервис продажи билетов на мероприятия (концерты, митапы, стендапы).
Пользователь регистрируется, смотрит афишу, бронирует билеты, оплачивает и получает уведомления.
Оплата и отправка уведомлений симулируются.

Приложение состоит из 6 микросервисов на Python (FastAPI), PostgreSQL и RabbitMQ.
Каждый сервис упакован в Docker-образ. Вся система поднимается одной командой в Docker Compose
и разворачивается в Kubernetes (Minikube или Kubernetes из Docker Desktop).

| | |
|---|---|
| Сервисов | 6 (gateway + 5 бизнес-сервисов) + PostgreSQL + RabbitMQ |
| Размер образа | ≈ 50 МБ сжатый (≈ 220 МБ на диске), из них ≈ 178 МБ — общий базовый слой |
| Тесты | 10 e2e-тестов, проходят и в Compose, и в Kubernetes |
| Доступность при удалении пода | 100% (172 из 172 запросов), замена готова за 4,9 с |
| Нагрузка | 135 запросов/с, p95 = 456 мс, память сервиса 40–48 МиБ |

---

## 1. Описание проекта

Сценарий пользователя:

1. `POST /api/auth/register`, `POST /api/auth/login` → JWT-токен.
2. `GET /api/events` → афиша с количеством свободных мест.
3. `POST /api/bookings` → бронь. Места резервируются, проходит оплата, бронь подтверждается.
   Если оплата не прошла, места возвращаются.
4. `GET /api/notifications` → «Бронь #12 подтверждена…» (приходит асинхронно через RabbitMQ).
5. `POST /api/bookings/{id}/cancel` → возврат денег и мест.

Оплата: суммы больше 5000 MDL банк «отклоняет» (`PAYMENT_DECLINE_ABOVE`). Это нужно, чтобы показать
компенсирующую ветку саги.

## 2. Архитектура

```mermaid
flowchart TB
    browser([Браузер]) -->|"NodePort 30181 / port-forward 3080"| fe[frontend · nginx]
    fe -->|"/api, /docs"| gw
    client([Клиент: curl / Postman / тесты]) -->|"NodePort 30180 / port-forward"| gw

    subgraph k8s["Kubernetes, namespace eventpass"]
        gw["gateway ×2<br/>маршрутизация, проверка JWT,<br/>/api/status"]
        gw -->|REST| auth["auth-service ×1<br/>регистрация, JWT"]
        gw -->|REST| ev["event-service ×2<br/>афиша, места"]
        gw -->|REST| bk["booking-service ×2<br/>бронирование (сага)"]
        gw -->|REST| pay["payment-service ×1<br/>симулятор оплаты"]
        gw -->|REST| nt["notification-service ×1<br/>уведомления"]

        bk ==>|"HTTP /internal/…/reserve, /release"| ev
        bk ==>|"HTTP /internal/payments"| pay

        auth -. "user.registered" .-> mq{{"RabbitMQ<br/>exchange eventpass.events"}}
        bk -. "booking.confirmed / failed / cancelled" .-> mq
        mq -. "очередь notification-service" .-> nt

        subgraph pg["PostgreSQL (StatefulSet + PVC)"]
            db1[(auth)]; db2[(events)]; db3[(bookings)]; db4[(payments)]; db5[(notifications)]
        end
        auth --- db1
        ev --- db2
        bk --- db3
        pay --- db4
        nt --- db5

        cm[/"ConfigMap eventpass-config"/] -.-> gw & auth & ev & bk & pay & nt
        sec[/"Secret eventpass-secrets"/] -.-> gw & auth & ev & bk & pay & nt & pg & mq
    end
```

### Почему такие сервисы

| Сервис | Отвечает за | Данные | Почему отдельно |
|---|---|---|---|
| **gateway** | единая точка входа: маршрутизация, проверка JWT, request-id, `/api/status` | — | клиент знает один адрес; сервисы не торчат наружу |
| **auth-service** | регистрация, вход, выпуск JWT | `auth`: пользователи, хеши паролей | хеши паролей не видит никто, кроме него; остальные доверяют подписи токена |
| **event-service** | афиша, свободные места | `events` | самый читаемый сервис, масштабируется отдельно (×2) |
| **booking-service** | бронирование, координация саги | `bookings` | бизнес-процесс, который связывает места и оплату |
| **payment-service** | списание и возврат (симулятор) | `payments` | внешний провайдер в реальной системе; идемпотентен по `booking_id` |
| **notification-service** | уведомления из событий | `notifications` | побочный эффект, его никто не ждёт — асинхронно, через брокер |

**Database per service.** У каждого сервиса своя база и своя роль PostgreSQL, которая владеет только
этой базой (`k8s/infrastructure/postgres/init-databases.sh`). Сервер PostgreSQL один, чтобы
сэкономить память в Minikube, но в чужие таблицы сервис зайти не может. Переход на отдельные серверы
меняет только `DATABASE_HOST` в ConfigMap.

### Взаимодействие сервисов

- **Синхронно (HTTP)** — там, где клиенту нужен ответ сразу: «есть ли места», «прошла ли оплата».
  Сервисы обращаются друг к другу по DNS-имени Kubernetes Service (`http://payment-service:8000`),
  а не через `localhost`. Адреса задаются в ConfigMap.
- **Асинхронно (RabbitMQ, topic exchange)** — для побочных эффектов. booking-service публикует
  `booking.*`, notification-service читает из своей durable-очереди. Если notification-service лежит,
  события ждут в очереди (проверено в эксперименте 6).
- **`/internal/*`** (резерв мест, списание) через gateway недоступны (gateway маршрутизирует только
  `/api/*`) и требуют заголовок `X-Internal-Key`.

### Сага бронирования

```
POST /api/bookings
 ├─ 1. event-service   reserve   (UPDATE … SET available = available - n WHERE available >= n)
 │      409 → «мест нет», бронь не создаётся
 ├─ 2. bookings        INSERT status = pending
 ├─ 3. payment-service charge    (идемпотентно по booking_id)
 │      ├─ succeeded → status = confirmed
 │      └─ declined / сервис недоступен → event-service release (компенсация), status = failed
 └─ 4. RabbitMQ        booking.confirmed | booking.failed → notification-service
```

Резерв мест — один атомарный `UPDATE` с условием, поэтому продать больше мест, чем есть, нельзя
даже при параллельных запросах. После нагрузочного теста (681 подтверждённая бронь) проданные места
совпали с бронями на всех мероприятиях: 0 расхождений.

## 3. Используемые технологии

| Технология | Зачем | Альтернативы |
|---|---|---|
| Python 3.13 + FastAPI + uvicorn | async-сервисы, валидация (pydantic), OpenAPI `/docs` | Flask (синхронный), Go (меньше образ, но дольше писать) |
| asyncpg (без ORM) | быстрый драйвер PostgreSQL; SQL виден в коде, сервисы маленькие | SQLAlchemy — избыточно для 1–2 таблиц на сервис |
| PostgreSQL 17 | транзакции и атомарные `UPDATE` для мест, ограничения `CHECK`/`UNIQUE` | MongoDB — нет нужных гарантий для денег и мест |
| RabbitMQ 4.1 | durable-очереди, topic-маршрутизация, competing consumers | Kafka (тяжелее, нужен для потоков/реплея), Redis Pub/Sub (теряет сообщения) |
| httpx | async HTTP-клиент между сервисами | aiohttp |
| PyJWT (HS256) | токены доступа | RS256 + JWKS (лучше для внешних потребителей, сложнее) |
| Docker, multi-stage | образы | Buildpacks, Kaniko |
| Docker Compose | локальный запуск одной командой | — |
| Kubernetes + kustomize | оркестрация; kustomize встроен в `kubectl` (`apply -k`) | Helm — шаблоны для параметризации, избыточно здесь |
| Minikube / Docker Desktop Kubernetes | локальный кластер | kind, k3d |

## 4. Установка

Нужно: Docker Desktop (Linux containers) и PowerShell 7 (`pwsh`). Для Kubernetes — Minikube
(`winget install Kubernetes.minikube`) или Kubernetes, включённый в Docker Desktop
(Settings → Kubernetes). `kubectl` устанавливается вместе с Docker Desktop.

```powershell
cd lab3
./scripts/new-env.ps1        # один раз: .env со случайными паролями и ключами (не попадает в git)
```

## 5. Запуск

### Docker Compose

```powershell
docker compose up --build    # вся система одной командой → сайт http://localhost:3080, API http://localhost:8080
docker compose down          # остановить (данные в volume сохраняются; -v — удалить)
```

Наружу опубликованы только сайт (`127.0.0.1:3080`), gateway (`127.0.0.1:8080`, Swagger всего API на `/docs`) и веб-панель RabbitMQ (`127.0.0.1:15672`).
Порядок старта задаётся через `depends_on: condition: service_healthy` и HEALTHCHECK в образах.

### Kubernetes (Minikube)

```powershell
./scripts/deploy.ps1                       # minikube start → сборка образов внутри Minikube → Secret → kubectl apply -k
kubectl -n eventpass port-forward svc/gateway 8080:8000     # в отдельном окне → http://localhost:8080 (API, /docs)
kubectl -n eventpass port-forward svc/frontend 3080:80      # в отдельном окне → http://localhost:3080 (сайт)
```

Что делает `deploy.ps1` по шагам (то же самое можно выполнить вручную):

```powershell
minikube start --driver=docker --cpus=4 --memory=4096
& minikube docker-env --shell powershell | Invoke-Expression    # docker CLI → демон внутри Minikube
./scripts/build-images.ps1 -Target minikube                       # образы сразу в кластере, без docker push
kubectl apply -f k8s/namespace.yaml
kubectl -n eventpass create secret generic eventpass-secrets --from-env-file=.env
kubectl apply -k k8s/
kubectl -n eventpass get pods,services,deployments
```

> Манифесты применяются через `kubectl apply -k k8s/` (kustomize), а не `-f k8s/`: так ConfigMap
> со скриптом инициализации БД генерируется из того же файла, что использует Compose, а
> `secret.example.yaml` не попадает в кластер.

### Kubernetes (Docker Desktop)

```powershell
./scripts/deploy.ps1 -Target docker-desktop     # сайт http://localhost:30181, API http://localhost:30180 (NodePort)
```

Все измерения в этом README сделаны на Kubernetes из Docker Desktop (v1.36.1). Манифесты те же,
отличается только способ доставки образов и доступ к NodePort.

### Удаление

```powershell
kubectl delete namespace eventpass     # удаляет всё, включая PVC с данными
```

## 6. Configuration

Вся конфигурация передаётся через переменные окружения, в образах её нет.

**ConfigMap `eventpass-config`** ([k8s/configmaps/app-config.yaml](k8s/configmaps/app-config.yaml)) — общие несекретные параметры:

| Переменная | Значение | Назначение |
|---|---|---|
| `DATABASE_HOST`, `DATABASE_PORT` | `postgres`, `5432` | адрес PostgreSQL (имя Service) |
| `RABBITMQ_HOST`, `RABBITMQ_PORT` | `rabbitmq`, `5672` | адрес брокера |
| `*_SERVICE_URL` | `http://event-service:8000`, … | адреса сервисов для gateway и booking-service |
| `LOG_LEVEL` | `INFO` | уровень логов |
| `UPSTREAM_TIMEOUT_SECONDS` | `5` | таймаут вызовов между сервисами |
| `UPSTREAM_KEEPALIVE` | `false` | keep-alive между сервисами (см. эксперимент 2) |
| `ACCESS_TOKEN_TTL_SECONDS` | `3600` | время жизни JWT |
| `PAYMENT_DECLINE_ABOVE`, `PAYMENT_LATENCY_MS` | `5000`, `300` | поведение симулятора оплаты |
| `SEED_DEMO_DATA` | `true` | демо-мероприятия при первом старте |

Параметры конкретного сервиса (`DATABASE_NAME`, `DATABASE_USER`) заданы в его Deployment.

**Secret `eventpass-secrets`** создаётся из `.env`. В git лежат только
[.env.example](.env.example) и [k8s/secrets/secret.example.yaml](k8s/secrets/secret.example.yaml) с заглушками:

| Ключ | Кто получает |
|---|---|
| `POSTGRES_PASSWORD`, `*_DB_PASSWORD` | postgres; каждый сервис — **только свой** пароль (`secretKeyRef`) |
| `RABBITMQ_USER`, `RABBITMQ_PASSWORD` | rabbitmq, auth, booking, notification |
| `JWT_SECRET` | все сервисы (проверка токена), auth-service (подпись) |
| `INTERNAL_API_KEY` | event, booking, payment |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | auth-service (создаёт администратора при первом старте) |

Секреты подаются точечно через `secretKeyRef`, а не `envFrom` целиком: payment-service не знает
пароль базы auth (принцип наименьших привилегий).

## 7. API

Все запросы идут через gateway. 🔓 — без токена, остальные с заголовком `Authorization: Bearer <token>`.

| Метод и путь | Сервис | Описание |
|---|---|---|
| 🔓 `GET /api/status` | gateway | готовность всех сервисов (их `/ready`) и под, который ответил |
| 🔓 `POST /api/auth/register` | auth | `{email, password, full_name}` → 201 / 409 |
| 🔓 `POST /api/auth/login` | auth | `{email, password}` → `{access_token, expires_in, user}` |
| `GET /api/auth/me` | auth | текущий пользователь |
| 🔓 `GET /api/events?city=&q=&only_available=` | event | афиша |
| 🔓 `GET /api/events/{id}` | event | мероприятие |
| `POST /api/events` | event | создать (только admin) → 201 / 403 |
| `POST /api/bookings` | booking | `{event_id, quantity}` → бронь `confirmed` или `failed`; 409 — мест нет |
| `GET /api/bookings` | booking | мои брони (`?all=true` — все, для admin) |
| `GET /api/bookings/{id}` | booking | бронь (чужая → 404) |
| `POST /api/bookings/{id}/cancel` | booking | отмена с возвратом денег и мест |
| `GET /api/payments` | payment | мои платежи |
| `GET /api/notifications` | notification | мои уведомления |

У каждого сервиса есть `GET /health` (liveness), `GET /ready` (readiness) и `GET /docs` (Swagger).
В каждом ответе есть заголовки `X-Request-ID`, `X-Upstream-Service` и `X-Upstream-Pod` (под, который обработал запрос).

## 8. Примеры использования

```powershell
$api = 'http://localhost:30180'      # или http://localhost:8080 (Compose / port-forward)

Invoke-RestMethod "$api/api/events" | Format-Table id, title, price, available

Invoke-RestMethod -Method Post "$api/api/auth/register" -ContentType 'application/json' `
    -Body '{"email":"ann@mail.md","password":"secret-pass-1","full_name":"Ann"}'
$token = (Invoke-RestMethod -Method Post "$api/api/auth/login" -ContentType 'application/json' `
    -Body '{"email":"ann@mail.md","password":"secret-pass-1"}').access_token
$auth = @{ Authorization = "Bearer $token" }

Invoke-RestMethod -Method Post "$api/api/bookings" -Headers $auth -ContentType 'application/json' `
    -Body '{"event_id":2,"quantity":2}'          # status: confirmed
Invoke-RestMethod "$api/api/notifications" -Headers $auth
```

Ответ на бронь:

```json
{"id": 12, "event_title": "Symphony Under the Stars", "quantity": 2, "unit_price": 350,
 "total": 700, "status": "confirmed", "failure_reason": null, "payment_id": 9, "...": "..."}
```

Полная демонстрация для защиты по шагам: `./scripts/demo.ps1`. Скрипт показывает поды, сервисы,
deployments, ConfigMap и Secret, логи, запросы к API, масштабирование, удаление пода и отказ
payment-service.

## 9. Тестирование

```powershell
python -m venv .venv; .\.venv\Scripts\pip install httpx pytest
$env:EVENTPASS_URL = 'http://localhost:30180'      # по умолчанию http://localhost:8080 (Compose)
.\.venv\Scripts\python -m pytest tests/e2e -v
```

10 e2e-тестов ([tests/e2e/test_flow.py](tests/e2e/test_flow.py)) идут через gateway и проверяют:
готовность всех сервисов; публичную афишу; 401 без токена или с поддельным токеном; что `/internal/*`
не маршрутизируется; 409 на повторную регистрацию; успешную сагу (места списаны, платёж
`succeeded`, уведомления пришли через RabbitMQ); отказ оплаты с возвратом мест; отмену с возвратом
денег и мест; запрет овербукинга и чужих броней; 403 на создание мероприятия обычным пользователем.

Результат: **10 passed** в Docker Compose и **10 passed** в Kubernetes.

Дополнительно:
- `scripts/experiments.py` — эксперименты в кластере (раздел 10);
- `scripts/load.py` — нагрузка: N виртуальных пользователей смотрят афишу и бронируют.

## 10. Результаты экспериментов

Окружение: Windows 11, Docker Desktop 29.7, Kubernetes v1.36.1 (Docker Desktop), 12 логических CPU.
Сырые данные — [docs/experiments.json](docs/experiments.json).

### 10.1. Dockerfile: размер образа и кэширование слоёв

На примере booking-service. Варианты лежат в [docker/experiments/](docker/experiments/).

| Вариант | Сжатый | На диске | Пересборка после правки кода | Пользователь |
|---|---|---|---|---|
| A. `python:3.13`, один этап, `COPY . .` до `pip install` | — | **1,7 ГБ** | 15,6 с (pip заново) | root |
| B. `python:3.13-slim`, один этап, сначала requirements | 51 МБ | 225 МБ | 1,9 с | 10001 |
| **C. slim, multi-stage, venv без pip (итог)** | **51 МБ** | **225 МБ** | **1,9 с** | **10001** |
| D. то же на `python:3.13-alpine` | 30 МБ | 133 МБ | 2,1 с | 10001 |

- Больше всего дал базовый образ: полный `python:3.13` содержит компиляторы и заголовки, slim — нет (−87%).
- Порядок слоёв: requirements копируются раньше кода, поэтому правка кода не запускает `pip install` (15,6 → 1,9 с).
- Multi-stage в первой версии оказался на 17 МБ **больше** single-stage: в venv копировался собственный pip.
  После `venv --without-pip` + `pip --python /opt/venv/bin/python` размер сравнялся. Все зависимости здесь —
  готовые wheel-пакеты, компилировать нечего, поэтому multi-stage выигрывает не размером, а чистотой: в
  итоговом образе нет pip-кэша и файлов сборки, а builder можно расширить компиляторами без роста runtime-образа.
- Alpine меньше ещё на 40%, но не выбран: musl libc вместо glibc (у части пакетов нет musl-wheel —
  придётся компилировать), другой DNS-резолвер, и выигрыш небольшой. Базовый слой slim (178 МБ)
  **общий для всех 6 образов**: на узле он хранится один раз, а уникальная часть сервиса — 25–50 МБ.

Прочие оптимизации: `.dockerignore` в каждом сервисе; зависимости зафиксированы полностью
(`requirements.txt` генерируется из `requirements.in` скриптом `lock-requirements.ps1`, ставится с
`--no-deps`); `USER 10001`; ENTRYPOINT/CMD в exec-форме (uvicorn — PID 1 и получает SIGTERM);
HEALTHCHECK; в образе нет ни одного секрета; общая библиотека передаётся именованным build context
(`--build-context common=libs/common`), а не копированием кода в каждый сервис.

### 10.2. Балансировка и масштабирование

60 запросов `GET /api/events`. Столбец «ответил под» — значение заголовка `X-Upstream-Pod`:

| Конфигурация | Распределение по подам event-service |
|---|---|
| 2 реплики | 29 / 31 |
| `kubectl scale --replicas=3` (готово за 4,6 с) | 24 / 15 / 21 |
| 2 реплики, `UPSTREAM_KEEPALIVE=true` | **60 / 0** |

Kubernetes Service балансирует **TCP-соединения**, а не HTTP-запросы. Если gateway держит одно
keep-alive-соединение, все запросы уходят в тот под, который его принял, и масштабирование ничего
не даёт. Поэтому между сервисами keep-alive выключен (параметр в ConfigMap). Цена — новое соединение
на каждый запрос. Внутри кластера это доли миллисекунды. Полноценное решение — L7-балансировка
(service mesh: Istio/Linkerd) или клиентская балансировка.

### 10.3. Самовосстановление и обновление без простоя

Фоновая нагрузка `GET /api/bookings` (~20 запросов/с) во время операции:

| Операция | Время | Запросов | Ошибок | Доступность |
|---|---|---|---|---|
| `kubectl delete pod booking-service-…` | замена Ready через 4,9 с | 172 | 0 | **100%** |
| `kubectl rollout restart deployment/booking-service` | 9,8 с | 235 | 0 | **100%** |

Ошибок нет благодаря сочетанию трёх вещей: 2 реплики, `readinessProbe` (новый под получает трафик
только после `/ready`), `preStop: sleep 3` + graceful shutdown uvicorn (старый под успевает выйти из
Service до SIGTERM), `maxUnavailable: 0` при rolling update.

### 10.4. Отказ отдельных сервисов

| Что упало | Что произошло |
|---|---|
| payment-service (`--replicas=0`) | бронь → `201, status: failed, "payment-service is unavailable"`; места возвращены (297 → 297); афиша и остальные API работают; `/api/status` показывает `payment-service: ready=false` |
| notification-service (`--replicas=0`) | бронь подтверждена как обычно; событие лежит в очереди (`notification-service 1`); после возврата сервиса уведомление доставлено через 5,2 с |

Readiness gateway и booking-service **не зависит** от других сервисов: иначе падение payment-service
по цепочке сделало бы «неготовым» весь API.

### 10.5. Ресурсы

`scripts/load.py`: 20 пользователей, 30 с → **4068 запросов, 135,6 запросов/с, p50 = 89 мс, p95 = 456 мс**, 0 ошибок 5xx
(409 — мероприятия распроданы, это корректный ответ). Потребление во время нагрузки (`docker stats`):

| Под | CPU | Память | requests → limits в манифесте |
|---|---|---|---|
| gateway (×2) | 46% ядра | 40–42 МиБ | 50m / 64Mi → 500m / 192Mi |
| booking-service (×2) | 28–37% | 46–48 МиБ | 50m / 96Mi → 500m / 256Mi |
| event-service (×2) | 14–16% | 42–43 МиБ | 50m / 64Mi → 500m / 192Mi |
| payment / notification / auth | 0–11% | 42–45 МиБ | 50m / 64Mi → 500m / 192Mi |
| postgres | 18% | 126 МиБ | 100m / 128Mi → 1 / 512Mi |
| rabbitmq | 11% | 114 МиБ | 100m / 256Mi → 1 / 512Mi |

Как выбраны значения: **requests** — около потребления в простое (так планировщик честно учитывает
поды; весь стенд запрашивает ≈ 1 ГиБ и помещается в Minikube с 4 ГБ). **limits** по памяти — с запасом
×4 к пиковому (OOMKill только при утечке), по CPU — 0,5 ядра: на хешировании паролей (PBKDF2) и под
нагрузкой сервис упирается в лимит, но не отнимает CPU у соседей. Сервис с 46% ядра — первый
кандидат на масштабирование: для этого есть [k8s/extras/hpa-booking-service.yaml](k8s/extras/hpa-booking-service.yaml)
(HPA по CPU; нужен `minikube addons enable metrics-server`).

## 11. Выводы

1. Сервисы упакованы в небольшие образы (≈ 50 МБ сжатых) без секретов и root-пользователя. Главный
   эффект дали slim-базовый образ и правильный порядок слоёв. Multi-stage работает только если
   проверить, что именно копируется в итоговый образ.
2. Одна команда поднимает систему и в Compose, и в Kubernetes. Конфигурация (ConfigMap) и секреты
   (Secret из `.env`) отделены от образов, поэтому один и тот же образ работает в обоих окружениях.
3. Deployment + Service + probes дают самовосстановление и обновление без простоя: удаление пода и
   rolling restart прошли со 100% доступностью.
4. Горизонтальное масштабирование работает только при правильной балансировке. Service балансирует
   соединения, а не запросы, и keep-alive сводит масштабирование на нет (60/0).
5. Устойчивость к отказам закладывается в архитектуру: компенсация в саге, асинхронные события через
   durable-очередь, readiness без каскадных зависимостей.

**Что улучшить для продакшена:** outbox-паттерн (сейчас событие публикуется best effort после коммита),
отдельные серверы БД или managed PostgreSQL, Ingress + TLS вместо NodePort, NetworkPolicy (запретить
доступ к `/internal` всем, кроме booking-service), Sealed Secrets / External Secrets вместо секрета
из файла, метрики (Prometheus) и HPA.

Ответы на вопросы защиты — в [docs/defense.md](docs/defense.md).

---

## Структура

```
lab3/
├── README.md
├── docker-compose.yml            вся система одной командой
├── .env.example                  формат секретов (настоящий .env — в .gitignore)
├── libs/common/eventpass_common/ общий код: логи, health, БД, брокер, JWT, HTTP-клиент
├── services/
│   └── <service>/                gateway, auth, event, booking, payment, notification
│       ├── Dockerfile            multi-stage, non-root
│       ├── .dockerignore
│       ├── requirements.in       прямые зависимости
│       ├── requirements.txt      полный lock (scripts/lock-requirements.ps1)
│       └── app/main.py
├── docker/experiments/           варианты Dockerfile для сравнения (раздел 10.1)
├── k8s/
│   ├── kustomization.yaml        kubectl apply -k k8s/
│   ├── namespace.yaml
│   ├── configmaps/app-config.yaml
│   ├── secrets/secret.example.yaml
│   ├── infrastructure/           postgres, rabbitmq: StatefulSet + Service (+ init-databases.sh)
│   ├── deployments/              6 Deployment
│   ├── services/                 7 Service (gateway — NodePort 30180, frontend — NodePort 30181)
│   └── extras/                   HPA (опционально)
├── scripts/                      new-env, build-images, deploy, demo, experiments, load
├── tests/e2e/test_flow.py
└── docs/                         defense.md, experiments.json
```
