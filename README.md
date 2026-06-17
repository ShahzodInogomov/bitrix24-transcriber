# Bitrix24 Call Transcriber

Автоматическая транскрипция и AI-саммари звонков из Bitrix24.

**Как работает:**  
Bitrix24 присылает вебхук по окончании звонка → сервис скачивает запись → транскрибирует (calltext.ru или локальный Whisper) → LLM генерирует структурированное резюме → резюме записывается в активность звонка в CRM.

```
Bitrix24 webhook
     │
     ▼
mp3 download
     │
     ▼
ASR (calltext.ru / local Whisper)
     │
     ▼
LLM summary (Cerebras / DeepSeek)
     │
     ▼
crm.activity.update → Bitrix24
```

Плюс **фоновый поллер** — каждые N секунд сам опрашивает историю звонков и догоняет пропущенные.

---

## Возможности

- Два режима транскрипции: **calltext.ru** (облако) или **локальный Whisper-сервер** (приватно, бесплатно)
- Саммари по **4-этапной методике продаж** (квалификация → интервью → решение болей → счёт)
- **Self-improving промпты** — система накапливает правила из разобранных звонков в SQLite
- Автоматические отчёты (еженедельные / ежемесячные)
- Circuit breaker для calltext.ru — не долбит сервис при сбоях
- Фильтры: по телефонии, по длительности звонка
- Оценка менеджера от /5 парсится из саммари и хранится в БД

---

## Быстрый старт

### 1. Клонировать и установить зависимости

```bash
git clone https://github.com/YOUR_USERNAME/bitrix24-transcriber.git
cd bitrix24-transcriber

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Настроить окружение

```bash
cp .env.example .env
nano .env  # заполни свои ключи
```

Минимальный набор:

| Переменная | Описание |
|---|---|
| `BITRIX_WEBHOOK` | URL вебхука Bitrix24 (входящий, права crm.* + voximplant.*) |
| `SECRET_TOKEN` | Любая строка — часть URL приёма вебхуков |
| `TRANSCRIBER` | `calltext` или `aiva` |
| `LLM_API_KEY` | Ключ LLM-провайдера |

### 3. Запустить

```bash
source .venv/bin/activate
uvicorn main:app --host 0.0.0.0 --port 8000
```

### 4. Настроить вебхук в Bitrix24

В настройках телефонии Bitrix24 укажи URL обработчика:

```
https://your-server.com/<SECRET_TOKEN>/calltext
```

---

## Несколько инстансов (несколько порталов)

Просто запусти несколько копий с разными `.env`:

```bash
# Портал 1
PORT=8000 DB_PATH=./portal1.db .venv/bin/uvicorn main:app --port 8000

# Портал 2  
PORT=8001 DB_PATH=./portal2.db .venv/bin/uvicorn main:app --port 8001
```

Или через systemd — пример unit-файла в разделе [Деплой](#деплой).

---

## Деплой (systemd)

Создай `/etc/systemd/system/bitrix-transcriber.service` (или `~/.config/systemd/user/`):

```ini
[Unit]
Description=Bitrix24 Call Transcriber
After=network.target

[Service]
WorkingDirectory=/home/user/bitrix24-transcriber
EnvironmentFile=/home/user/bitrix24-transcriber/.env
ExecStart=/home/user/bitrix24-transcriber/.venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
systemctl --user enable --now bitrix-transcriber
```

---

## База данных

SQLite (`calls.db`) — три таблицы:

| Таблица | Содержимое |
|---|---|
| `calls` | Все обработанные звонки: транскрипт, саммари, оценка менеджера |
| `prompt_versions` | Версии промпта (статика + динамические правила) |
| `analytics_reports` | Авто-отчёты аналитика |

---

## Транскриберы

### calltext.ru

Облачный сервис. Хорошее качество для русского языка.

```env
TRANSCRIBER=calltext
CALLTEXT_TOKEN=Token your_token
CALLTEXT_CATEGORY=your_uuid
```

Регистрация: [calltext.ru](https://calltext.ru)

### Локальный Whisper (aiva)

Собственный сервер с Whisper — полностью приватно, бесплатно, нужен GPU.

```env
TRANSCRIBER=aiva
AIVA_TRANSCRIBER_URL=http://192.168.1.100:7001
```

Сервер должен поддерживать:
- `POST /api/transcribe` → `{"job_id": "..."}`  
- `GET /api/jobs/{job_id}` → `{"status": "done", "segments": [{"start": 0, "speaker": "Оператор", "text": "..."}]}`

---

## LLM провайдеры

| Провайдер | Скорость | Цена | Модель |
|---|---|---|---|
| [Cerebras](https://cerebras.ai) | ~1 сек | Бесплатно | `zai-glm-4.7` |
| [DeepSeek](https://deepseek.com) | ~3-5 сек | Платно | `deepseek-chat` |

---

## API

| Метод | URL | Описание |
|---|---|---|
| `GET` | `/` | Статус сервиса |
| `POST` | `/<SECRET_TOKEN>/calltext` | Приём вебхука от Bitrix24 |

---

## Стек

- **Python 3.10+**
- **FastAPI** + **uvicorn** — HTTP-сервер
- **SQLite** — хранение звонков и промптов
- **openai** — совместимый клиент для любого LLM-провайдера
- **python-dotenv** — конфигурация из `.env`

---

## Лицензия

MIT
