"""
Bitrix24 → calltext.ru транскрипт → запись полного текста в карточку.

Два режима работы:
  1. Вебхук: POST /<token>/calltext — Битрикс присылает событие на конец звонка
  2. Автополлинг: фоновый поток каждые POLL_INTERVAL секунд опрашивает
     voximplant.statistic.get и обрабатывает новые звонки сам

Flow обработки одного звонка:
  1. voximplant.statistic.get → CALL_RECORD_URL, CRM_ENTITY_ID, CRM_ACTIVITY_ID
  2. Скачиваем mp3
  3. Загружаем в calltext.ru → ждём транскрипт
  4. telephony.call.attachTranscription — пишется только в карточку транскрипции
"""

import json
import os
import threading
from contextlib import asynccontextmanager
from time import sleep
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

import fastapi
from fastapi.responses import JSONResponse
import requests
from fastapi import FastAPI
from dotenv import load_dotenv
from openai import OpenAI

import db as _db

load_dotenv(Path(__file__).parent / ".env")


def _require(name: str) -> str:
    v = os.getenv(name)
    if not v:
        raise RuntimeError(
            f"Переменная окружения {name} не задана. Создай .env (см. .env.example)."
        )
    return v


WEBHOOK = _require("BITRIX_WEBHOOK")
SECRET_TOKEN = _require("SECRET_TOKEN")

# Транскрайбер: "calltext" (внешний платный) или "aiva" (локальный сервер коллеги)
TRANSCRIBER = os.getenv("TRANSCRIBER", "calltext").lower()
CALLTEXT_TOKEN = os.getenv("CALLTEXT_TOKEN", "")
CALLTEXT_CATEGORY = os.getenv("CALLTEXT_CATEGORY", "")
AIVA_TRANSCRIBER_URL = os.getenv("AIVA_TRANSCRIBER_URL", "http://192.168.16.123:7001").rstrip("/")
# Минимальная пауза между обращениями к локальному серверу (защита от перегруза)
AIVA_REQUEST_DELAY_SEC = float(os.getenv("AIVA_REQUEST_DELAY_SEC", "3"))

LLM_API_KEY = os.getenv("LLM_API_KEY")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.cerebras.ai/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "zai-glm-4.7")
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "2500"))

POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "30"))
POLL_LOOKBACK_MIN = int(os.getenv("POLL_LOOKBACK_MIN", "60"))
# Фильтры по длительности (оба 0 = без ограничений):
#   MIN_CALL_DURATION_SEC — пропускаем звонки КОРОЧЕ этого (нет содержания)
#   MAX_CALL_DURATION_SEC — пропускаем звонки ДЛИННЕЕ этого
MIN_CALL_DURATION_SEC = int(os.getenv("MIN_CALL_DURATION_SEC", "0"))
MAX_CALL_DURATION_SEC = int(os.getenv("MAX_CALL_DURATION_SEC", "0"))
STATE_FILE = Path(os.getenv("STATE_FILE", str(Path(__file__).parent / "processed_calls.json")))
PORT = int(os.getenv("PORT", "8000"))

# Фильтр по PORTAL_NUMBER (телефонии). Пусто = обрабатывать все звонки.
ALLOWED_PORTAL_NUMBERS = {
    n.strip() for n in os.getenv("ALLOWED_PORTAL_NUMBERS", "").split(",") if n.strip()
}

llm_client = OpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL) if LLM_API_KEY else None

SUMMARY_SYSTEM_PROMPT = """Ты — аналитик звонков отдела продаж Aiva Group. На вход — транскрибация телефонного разговора менеджера с клиентом.

ПРАВИЛА:
— Если это повторный звонок с тем же клиентом — фиксируй ТОЛЬКО новую информацию и что менеджер сделал/упустил в этом конкретном звонке. Не повторяй то, что уже известно с прошлых звонков.
— Только факты, без пересказа, без цитат.
— Если факт узнали — пиши коротко. Если не узнали — ПРОПУСКАЙ строку (не пиши «не узнал» по каждому пункту).
— Одну мысль не повторяй дважды. Если упущение уже в чек-листе, не дублируй его в «что упустил» и в «итог».
— «Что упустил» и «что узнал, но не использовал» — отдельными блоками в конце, максимум 3 пункта в каждом, только самое важное.

ФОРМАТ:

📋 ЭТАП 1 — Приветствие и квалификация
• Имя клиента:
• Должность:
• Знает про CRM:
• Чем занимается компания:
• Кто их клиенты:

📋 ЭТАП 2 — Интервью (знакомство с бизнесом)
• Бизнес-процессы (как работают изнутри):
• Каналы клиентов (звонки / сообщения / заявки — что узнал по каждому):
• Как фиксируют клиентов и заявки:
• Как контролируют качество без CRM:

📋 ЭТАП 3 — Решение болей (РБ/РП)
• Боли клиента, которые менеджер выявил:
• Инструменты Битрикс24, которые предложил под боли:
• Ключевые фразы менеджера (отметить ✅ использованные):
□ «Вы бы как хотели?»
□ «Сколько человек будет пользоваться?»
□ «Кому какие права/доступы?»
□ «Кому презентацию — вам или команде?»
• Продавал решение или CRM как продукт:

📋 ЭТАП 4 — Счёт
• Сказал про счёт:
• Сумма / условия:

🎯 ИТОГ
• Результат: (встреча / КП / счёт / отказ / перенос / пробный доступ)
• Следующий шаг (что и когда):
• Оценка менеджера: __/5

❌ ЧТО УПУСТИЛ (макс. 3 пункта, только конкретное)
—
—
—

⚠️ ЧТО УЗНАЛ, НО НЕ ИСПОЛЬЗОВАЛ (макс. 3 пункта — важно для руководителя)
—
—
—"""

# Инициализируем БД и убеждаемся что есть активная версия промпта
_db.init_db(SUMMARY_SYSTEM_PROMPT)


def build_system_prompt() -> tuple[int, str]:
    """Склеивает активный промпт = STATIC + DYNAMIC правила из БД.
    Возвращает (version, full_prompt)."""
    version, static_part, dynamic_rules = _db.get_active_prompt()
    if not static_part:
        return 0, SUMMARY_SYSTEM_PROMPT
    if dynamic_rules.strip():
        full = static_part + "\n\n=== ДИНАМИЧЕСКИЕ ПРАВИЛА (выучены на наших сделках) ===\n" + dynamic_rules.strip()
    else:
        full = static_part
    return version, full


_state_lock = threading.Lock()
_poll_stop = threading.Event()


class CalltextCircuitBreaker:
    """Не даёт долбить calltext.ru когда он лежит."""
    THRESHOLD = 3            # 3 ошибки подряд → размыкаем
    COOLDOWN_SEC = 5 * 60    # пауза 5 минут перед следующей попыткой

    def __init__(self):
        self._lock = threading.Lock()
        self._failures = 0
        self._paused_until = 0.0

    def is_open(self) -> bool:
        with self._lock:
            import time as _t
            return self._paused_until > _t.time()

    def seconds_left(self) -> int:
        import time as _t
        return max(0, int(self._paused_until - _t.time()))

    def record_failure(self):
        with self._lock:
            import time as _t
            self._failures += 1
            if self._failures >= self.THRESHOLD:
                self._paused_until = _t.time() + self.COOLDOWN_SEC
                print(f"[circuit] calltext.ru размыкаю на {self.COOLDOWN_SEC // 60} мин ({self._failures} подряд ошибок)")
                self._failures = 0

    def record_success(self):
        with self._lock:
            if self._failures or self._paused_until:
                print("[circuit] calltext.ru ожил, замыкаю")
            self._failures = 0
            self._paused_until = 0.0


calltext_breaker = CalltextCircuitBreaker()


def load_processed() -> set:
    if not STATE_FILE.exists():
        return set()
    try:
        return set(json.loads(STATE_FILE.read_text()))
    except Exception as e:
        print(f"[state] load error: {e}")
        return set()


def save_processed(processed: set) -> None:
    try:
        STATE_FILE.write_text(json.dumps(sorted(processed)))
    except Exception as e:
        print(f"[state] save error: {e}")


def mark_processed(call_id: str) -> None:
    with _state_lock:
        processed = load_processed()
        processed.add(call_id)
        save_processed(processed)


def is_processed(call_id: str) -> bool:
    with _state_lock:
        return call_id in load_processed()


_aiva_lock = threading.Lock()
_aiva_last_request = 0.0


def _transcribe_via_calltext(call_id: str, audio_bytes: bytes, meta: dict) -> list | None:
    """Возвращает список сегментов в формате calltext: {time, channel, text}."""
    headers_ct = {"Authorization": CALLTEXT_TOKEN}
    payload = {"category": CALLTEXT_CATEGORY, "params": str(meta)}
    files = [("file", (f"{call_id}.mp3", audio_bytes, "audio/mp3"))]

    upload_response = None
    for attempt in range(1, 6):
        try:
            r = requests.post(
                "https://calltext.ru/api/upload/",
                headers=headers_ct, data=payload, files=files, timeout=120,
            )
            if r.status_code >= 500:
                raise RuntimeError(f"HTTP {r.status_code}")
            upload_response = r.json()
            print(f"[{call_id}] calltext upload OK, slug={upload_response.get('slug')}")
            calltext_breaker.record_success()
            break
        except Exception as e:
            print(f"[{call_id}] calltext upload {attempt}/5: {e}")
            calltext_breaker.record_failure()
            if calltext_breaker.is_open():
                return None
            sleep(10)
    if upload_response is None:
        return None
    slug = upload_response["slug"]

    print(f"[{call_id}] calltext ждём транскрипт slug={slug}")
    sleep(10)
    for attempt in range(1, 61):
        try:
            tr = requests.get(
                f"https://calltext.ru/api/texts?category={CALLTEXT_CATEGORY}&cslug={slug}",
                headers=headers_ct, timeout=30,
            ).json()
            if tr:
                print(f"[{call_id}] calltext транскрипт готов (попытка {attempt})")
                return tr[0].get("raw", [])
        except Exception as e:
            print(f"[{call_id}] calltext poll {attempt}/60: {e}")
        sleep(10)
    return None


def _transcribe_via_aiva(call_id: str, audio_bytes: bytes) -> list | None:
    """Локальный сервер коллеги. Возвращает сегменты в формате calltext."""
    global _aiva_last_request
    with _aiva_lock:
        # пауза между обращениями
        now = __import__("time").time()
        wait = AIVA_REQUEST_DELAY_SEC - (now - _aiva_last_request)
        if wait > 0:
            sleep(wait)

        try:
            r = requests.post(
                f"{AIVA_TRANSCRIBER_URL}/api/transcribe",
                files=[("file", (f"{call_id}.mp3", audio_bytes, "audio/mp3"))],
                timeout=60,
            )
            _aiva_last_request = __import__("time").time()
            if r.status_code != 202:
                print(f"[{call_id}] aiva submit HTTP {r.status_code}: {r.text[:200]}")
                return None
            job_id = r.json().get("job_id")
            print(f"[{call_id}] aiva job_id={job_id}")
        except Exception as e:
            print(f"[{call_id}] aiva submit error: {e}")
            return None

    # poll вне мутекса — GPU параллелит, можем не блокировать других
    for attempt in range(1, 121):
        sleep(5)
        try:
            r = requests.get(f"{AIVA_TRANSCRIBER_URL}/api/jobs/{job_id}", timeout=30)
            if r.status_code != 200:
                print(f"[{call_id}] aiva poll {attempt}: HTTP {r.status_code}")
                continue
            j = r.json()
            status = j.get("status")
            if status == "done":
                segs = j.get("segments", [])
                print(f"[{call_id}] aiva готово ({len(segs)} сегментов, {j.get('duration')}с)")
                return _aiva_segments_to_calltext(segs)
            if status in ("queued", "processing"):
                continue
            print(f"[{call_id}] aiva неизвестный статус: {status}")
            return None
        except Exception as e:
            print(f"[{call_id}] aiva poll {attempt} error: {e}")
    print(f"[{call_id}] aiva таймаут polling")
    return None


def _aiva_segments_to_calltext(segs: list) -> list:
    """Приводим формат локального сервера к формату calltext (для остального кода)."""
    out = []
    for s in segs:
        start = int(s.get("start", 0))
        h, rem = divmod(start, 3600)
        m, sec = divmod(rem, 60)
        # Оператор → channel "2" (=User=Менеджер в attachTranscription); Клиент → "1"
        ch = "2" if s.get("speaker") == "Оператор" else "1"
        out.append({
            "time": f"{h:02d}:{m:02d}:{sec:02d}",
            "channel": ch,
            "text": s.get("text", ""),
        })
    return out


def transcript_to_text(transcript: list) -> str:
    lines = []
    for item in transcript:
        side = "Менеджер" if item.get("channel") == "2" else "Клиент"
        text = item.get("text", "").strip()
        if text:
            lines.append(f"{side}: {text}")
    return "\n".join(lines)


_RATING_RE = __import__("re").compile(
    r"(?:Общая\s+)?оценка(?:\s+менеджера)?\s*:?\s*\*{0,2}\s*([\d.,]+)\s*\*{0,2}\s*/\s*\*{0,2}\s*5",
    __import__("re").IGNORECASE,
)


def _parse_overall_rating(summary: str) -> int | None:
    m = _RATING_RE.search(summary or "")
    if not m:
        return None
    try:
        # округляем до целого (2.6 → 3) для удобства аналитики
        return round(float(m.group(1).replace(",", ".")))
    except ValueError:
        return None


def generate_summary(transcript_text: str) -> tuple[str | None, int]:
    """Возвращает (summary, prompt_version)."""
    if not llm_client or not transcript_text.strip():
        return None, 0
    version, system_prompt = build_system_prompt()
    last_err = None
    for attempt in range(1, 6):
        try:
            response = llm_client.chat.completions.create(
                model=LLM_MODEL,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": transcript_text},
                ],
                max_tokens=LLM_MAX_TOKENS,
                timeout=60,
            )
            content = response.choices[0].message.content
            finish_reason = getattr(response.choices[0], "finish_reason", None)
            if finish_reason == "length":
                print(f"[llm] ⚠️ Ответ обрезан по лимиту токенов (max_tokens={LLM_MAX_TOKENS}). Подними LLM_MAX_TOKENS в .env.")
            if content:
                # Считаем количество накопленных динамических правил для штампа
                _, _, dyn = _db.get_active_prompt()
                rules_n = len([l for l in (dyn or "").splitlines() if l.strip()])
                warn = " ⚠️ (ответ обрезан)" if finish_reason == "length" else ""
                stamp = f"\n\n— — —\n✓ Промпт v{version} (накоплено правил: {rules_n}){warn}"
                content = content.strip() + stamp
            return content, version
        except Exception as e:
            last_err = e
            msg = str(e)
            is_429 = "429" in msg or "queue_exceeded" in msg or "rate" in msg.lower()
            print(f"[llm] Попытка {attempt}/5: {e}")
            if not is_429 and attempt >= 2:
                break
            sleep(min(5 * attempt, 30))
    print(f"[llm] Саммари не сгенерилось после ретраев: {last_err}")
    return None, version


def post_summary_to_activity(activity_id: str, summary: str) -> int:
    """Записывает саммари в DESCRIPTION звонка (видно в карточке звонка в таймлайне)."""
    if not activity_id:
        print("[activity] Нет activity_id, пропуск")
        return 0
    try:
        current = requests.get(
            f"{WEBHOOK}crm.activity.get", params={"id": activity_id}, timeout=30
        ).json().get("result") or {}
        existing_desc = (current.get("DESCRIPTION") or "").strip()
        marker = "🤖 AI-резюме звонка:"
        block = f"{marker}\n{summary}"
        if marker in existing_desc:
            new_desc = block
        elif existing_desc:
            new_desc = f"{block}\n\n— — —\n{existing_desc}"
        else:
            new_desc = block

        r = requests.post(
            f"{WEBHOOK}crm.activity.update",
            json={
                "id": activity_id,
                "fields": {"DESCRIPTION": new_desc, "DESCRIPTION_TYPE": 1},
            },
            timeout=30,
        )
        return r.status_code
    except Exception as e:
        print(f"[activity] Ошибка записи саммари: {e}")
        return 0


def process_call(call_id: str) -> dict:
    """Обработка одного звонка: скачиваем, транскрибим, пишем в карточку."""
    if is_processed(call_id):
        print(f"[{call_id}] Уже обработан, пропуск")
        return {"status": "already_processed"}

    call_info = requests.get(
        f"{WEBHOOK}voximplant.statistic.get?filter[CALL_ID]={call_id}", timeout=30
    ).json()
    try:
        result = call_info["result"][0]
        record_url = result["CALL_RECORD_URL"]
        user_id = result["PORTAL_USER_ID"]
        crm_id = result["CRM_ENTITY_ID"]
        crm_type = result.get("CRM_ENTITY_TYPE", "DEAL")
        activity_id = result.get("CRM_ACTIVITY_ID")
        failed_reason = result.get("CALL_FAILED_REASON", "")
    except (KeyError, IndexError) as e:
        print(f"[{call_id}] Ошибка разбора call info: {e}")
        return {"status": "error", "stage": "call_info_parse"}

    portal_number = result.get("PORTAL_NUMBER")
    if ALLOWED_PORTAL_NUMBERS and portal_number not in ALLOWED_PORTAL_NUMBERS:
        print(f"[{call_id}] Пропуск — телефония {portal_number} не в allowlist")
        mark_processed(call_id)
        return {"status": "skipped_telephony", "portal_number": portal_number}

    if failed_reason and failed_reason != "Success call":
        print(f"[{call_id}] Пропуск — {failed_reason}")
        mark_processed(call_id)
        return {"status": "skipped_failed_call"}

    duration_int = int(result.get("CALL_DURATION") or 0)
    if MIN_CALL_DURATION_SEC > 0 and duration_int < MIN_CALL_DURATION_SEC:
        print(f"[{call_id}] Пропуск — длительность {duration_int}с < {MIN_CALL_DURATION_SEC}с (фильтр MIN_CALL_DURATION_SEC)")
        mark_processed(call_id)
        return {"status": "skipped_too_short", "duration": duration_int}
    if MAX_CALL_DURATION_SEC > 0 and duration_int > MAX_CALL_DURATION_SEC:
        print(f"[{call_id}] Пропуск — длительность {duration_int}с > {MAX_CALL_DURATION_SEC}с (фильтр MAX_CALL_DURATION_SEC)")
        mark_processed(call_id)
        return {"status": "skipped_too_long", "duration": duration_int}

    if not record_url:
        print(f"[{call_id}] Нет записи")
        mark_processed(call_id)
        return {"status": "no_record"}

    audio_response = None
    for attempt in range(1, 4):
        try:
            audio_response = requests.get(record_url, timeout=60)
            print(f"[{call_id}] Аудио скачано, {len(audio_response.content)} байт")
            break
        except requests.exceptions.RequestException as e:
            print(f"[{call_id}] Попытка {attempt}/3: {e}")
            sleep(5)
    if audio_response is None:
        return {"status": "error", "stage": "audio_download"}

    if TRANSCRIBER == "aiva":
        transcript = _transcribe_via_aiva(call_id, audio_response.content)
    else:
        if calltext_breaker.is_open():
            print(f"[{call_id}] calltext.ru на паузе ещё {calltext_breaker.seconds_left()}с — пропускаю")
            return {"status": "calltext_circuit_open"}
        meta = {"call_id": call_id, "user_id": user_id, "crm_id": crm_id}
        transcript = _transcribe_via_calltext(call_id, audio_response.content, meta)
        if transcript is None and calltext_breaker.is_open():
            return {"status": "calltext_circuit_open"}

    if not transcript:
        return {"status": "error", "stage": "transcript_failed"}

    try:
        # transcript уже list сегментов
        _ = transcript[0]
    except (IndexError, KeyError) as e:
        return {"status": "error", "stage": f"transcript_parse: {e}"}

    tr_b = {"CALL_ID": call_id, "MESSAGES": []}
    for item in transcript:
        try:
            t = datetime.strptime(item["time"], "%H:%M:%S")
        except (ValueError, KeyError):
            t = datetime.strptime("00:00:00", "%H:%M:%S")
        start = t.hour * 3600 + t.minute * 60 + t.second
        tr_b["MESSAGES"].append({
            "SIDE": "User" if item.get("channel") == "2" else "Client",
            "START_TIME": start,
            "STOP_TIME": start + 1,
            "MESSAGE": item.get("text", ""),
        })

    attach = requests.post(
        f"{WEBHOOK}telephony.call.attachTranscription",
        data=json.dumps(tr_b),
        headers={"Content-Type": "application/json"},
        timeout=30,
    )
    print(f"[{call_id}] attachTranscription HTTP {attach.status_code}")

    summary_http = None
    transcript_text = transcript_to_text(transcript)
    summary, prompt_version = generate_summary(transcript_text)
    if summary:
        print(f"[{call_id}] Саммари сгенерировано ({len(summary)} симв, prompt v{prompt_version})")
        summary_http = post_summary_to_activity(activity_id, summary)
        print(f"[{call_id}] activity.update HTTP {summary_http}")

        # Сохраняем в БД для последующей аналитики
        try:
            _db.save_call(
                call_id=call_id,
                call_date=result.get("CALL_START_DATE", ""),
                duration=int(result.get("CALL_DURATION") or 0),
                portal_user_id=int(user_id or 0),
                portal_number=portal_number or "",
                crm_entity_type=crm_type or "",
                crm_entity_id=int(crm_id or 0),
                activity_id=int(activity_id or 0),
                summary=summary,
                rating_overall=_parse_overall_rating(summary),
                prompt_version=prompt_version,
                transcript_text=transcript_text,
            )
        except Exception as e:
            print(f"[{call_id}] db.save_call ошибка: {e}")

        mark_processed(call_id)
    else:
        print(f"[{call_id}] Саммари не сгенерировано — НЕ помечаю processed, попробуем снова")
        return {
            "status": "summary_failed",
            "crm_id": crm_id,
            "activity_id": activity_id,
            "transcript_http": attach.status_code,
        }

    return {
        "status": "ok",
        "crm_id": crm_id,
        "activity_id": activity_id,
        "transcript_http": attach.status_code,
        "summary_http": summary_http,
        "summary": summary,
    }


def _fetch_calls_for_filter(extra_filter: dict, since: str) -> list:
    """Получает все звонки по фильтру с пагинацией."""
    all_calls = []
    start = 0
    while True:
        params = {
            "filter[>=CALL_START_DATE]": since,
            "filter[CALL_FAILED_REASON]": "Success call",
            "order[CALL_START_DATE]": "DESC",
            "start": start,
            **extra_filter,
        }
        try:
            resp = requests.get(f"{WEBHOOK}voximplant.statistic.get", params=params, timeout=30)
            data = resp.json()
        except Exception as e:
            print(f"[poll] Ошибка запроса (start={start}): {e}")
            break
        page = data.get("result", [])
        all_calls.extend(page)
        if len(page) < 50:
            break
        start += 50
        if start > 2000:  # safety
            print(f"[poll] Слишком много страниц, остановился на start={start}")
            break
    return all_calls


def poll_recent_calls() -> None:
    """Запрашиваем свежие звонки за последние POLL_LOOKBACK_MIN минут."""
    if calltext_breaker.is_open():
        return
    since = (datetime.now(timezone.utc) - timedelta(minutes=POLL_LOOKBACK_MIN)).strftime("%Y-%m-%dT%H:%M:%S%z")

    if ALLOWED_PORTAL_NUMBERS:
        # Запрашиваем каждую разрешённую линию отдельно — Битрикс фильтрует на сервере
        calls = []
        for line in ALLOWED_PORTAL_NUMBERS:
            calls.extend(_fetch_calls_for_filter({"filter[PORTAL_NUMBER]": line}, since))
    else:
        calls = _fetch_calls_for_filter({}, since)

    if not calls:
        return

    new_calls = [c for c in calls if c.get("CALL_ID") and not is_processed(c["CALL_ID"]) and c.get("CALL_RECORD_URL")]
    if new_calls:
        print(f"[poll] Найдено {len(new_calls)} новых звонков (всего получено {len(calls)})")
    for call in new_calls:
        call_id = call["CALL_ID"]
        print(f"[poll] Обработка {call_id}")
        try:
            process_call(call_id)
        except Exception as e:
            print(f"[poll] Ошибка обработки {call_id}: {e}")


def polling_loop() -> None:
    print(f"[poll] Запущен фоновый поллер: каждые {POLL_INTERVAL}с, окно {POLL_LOOKBACK_MIN}мин")
    while not _poll_stop.is_set():
        try:
            poll_recent_calls()
        except Exception as e:
            print(f"[poll] Loop error: {e}")
        _poll_stop.wait(POLL_INTERVAL)
    print("[poll] Поллер остановлен")


@asynccontextmanager
async def lifespan(app: FastAPI):
    thread = threading.Thread(target=polling_loop, daemon=True, name="bitrix-poller")
    thread.start()
    yield
    _poll_stop.set()


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def root():
    processed_count = len(load_processed())
    return {
        "status": "ok",
        "message": "Calltext webhook + autopoller running",
        "processed_calls": processed_count,
        "poll_interval_sec": POLL_INTERVAL,
        "poll_lookback_min": POLL_LOOKBACK_MIN,
    }


@app.post("/{token}/calltext")
async def calltext_main(token: str, body: str = fastapi.Body()):
    if token != SECRET_TOKEN:
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    parsed_data = parse_qs(body)

    def get(key):
        val = parsed_data.get(key)
        return val[0] if val else None

    call_id = get("data[CALL_ID]")
    failed_reason = get("data[CALL_FAILED_REASON]")
    portal_number = get("data[PORTAL_NUMBER]")
    duration = get("data[CALL_DURATION]")

    print(f"[{call_id}] Вебхук: reason={failed_reason}, duration={duration}с, portal={portal_number}")

    if failed_reason != "Success call":
        print(f"[{call_id}] Пропуск — звонок не состоялся")
        return JSONResponse(status_code=418, content={"error": "Not a success call"})

    result = process_call(call_id)
    if result.get("status") == "ok":
        return result
    return JSONResponse(status_code=500 if "error" in result.get("status", "") else 200, content=result)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=PORT, reload=False)
