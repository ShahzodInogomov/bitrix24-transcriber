"""Аналитический модуль — учится на накопленных звонках.

Формат отчёта:
  - Общая статистика
  - Разбивка по менеджерам (конверсия, оценки, S/W)
  - Топ-паттерны успеха / провала
  - SWOT-анализ отдела
  - Конкретные правила для AI-аналитика

CLI:
  python analytics.py report [--days 30] [--out /path/report.md]
  python analytics.py show
  python analytics.py apply
  python analytics.py versions
  python analytics.py rollback <version>
  python analytics.py milestone           # запуск только если кратный 50 звонкам
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv(Path(__file__).parent / ".env")

sys.path.insert(0, str(Path(__file__).parent))
import db as _db
from main import SUMMARY_SYSTEM_PROMPT, WEBHOOK, LLM_API_KEY, LLM_BASE_URL, LLM_MODEL

llm = OpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL) if LLM_API_KEY else None
REPORTS_DIR = Path(__file__).parent / "reports"
REPORTS_DIR.mkdir(exist_ok=True)

PORTAL_BASE = WEBHOOK.split("/rest/")[0].rstrip("/") if WEBHOOK else ""


def crm_link(entity_type: str, entity_id) -> str:
    if not PORTAL_BASE or not entity_id:
        return ""
    et = (entity_type or "").lower()
    if et not in ("deal", "lead", "contact", "company"):
        return ""
    return f"{PORTAL_BASE}/crm/{et}/details/{entity_id}/"


WON_HINTS = ("WON", "SUCCESS", "CONVERTED")
LOST_HINTS = ("LOSE", "LOST", "FAIL", "APOLOGY", "JUNK", "BAD")


def classify_stage(stage_id: str) -> str:
    if not stage_id:
        return "unknown"
    s = stage_id.upper()
    if any(h in s for h in WON_HINTS):
        return "WON"
    if any(h in s for h in LOST_HINTS):
        return "LOST"
    return "IN_PROGRESS"


# Регекс для статуса/результата звонка в саммари (разные форматы промпта)
import re as _re
_STATUS_RES = [
    _re.compile(r"Результат\s+звонка[^:\n]*:\s*([^\n]+)", _re.IGNORECASE),
    _re.compile(r"Статус\s+сделки[^:\n]*:\s*([^\n]+)", _re.IGNORECASE),
]


def classify_from_summary(summary: str) -> str:
    """Fallback-классификация по тексту саммари. Используется когда сделки в Битриксе
    ещё нет/не закрыта. Парсим строку «Результат звонка» или «Статус сделки»."""
    if not summary:
        return "unknown"
    raw = ""
    for rx in _STATUS_RES:
        m = rx.search(summary)
        if m:
            raw = m.group(1)
            break
    if not raw:
        return "unknown"
    s = raw.lower().strip(" .*_-—")
    # порядок важен: «не квалифицирован»/«не состоялся» матчится раньше «квалифицирован»
    if "не квалифиц" in s or "не состоя" in s:
        return "LOST"
    if "отказ" in s:
        return "LOST"
    if "перенос" in s or "в работ" in s:
        return "IN_PROGRESS"
    # Положительные исходы из нового промпта: встреча, КП, счёт + старые
    if any(k in s for k in ("квалифиц", "успех", "договори", "встреч", "счёт", "счет", "кп", " кп")):
        return "WON"
    return "unknown"


_user_cache: dict[int, str] = {}


def fetch_manager_name(user_id: int) -> str:
    if not user_id:
        return "Неизвестный"
    if user_id in _user_cache:
        return _user_cache[user_id]
    try:
        r = requests.get(f"{WEBHOOK}user.get", params={"ID": user_id}, timeout=15)
        data = (r.json().get("result") or [{}])[0]
        name = " ".join(filter(None, [data.get("NAME"), data.get("LAST_NAME")])) or f"user#{user_id}"
    except Exception:
        name = f"user#{user_id}"
    _user_cache[user_id] = name
    return name


def fetch_deal_outcome(entity_type: str, entity_id: int) -> dict:
    if not entity_id:
        return {"stage": "unknown", "stage_id": "", "amount": 0}
    entity_type = (entity_type or "").upper()
    try:
        if entity_type == "DEAL":
            r = requests.get(f"{WEBHOOK}crm.deal.get", params={"id": entity_id}, timeout=15)
            d = r.json().get("result") or {}
            return {
                "stage": classify_stage(d.get("STAGE_ID", "")),
                "stage_id": d.get("STAGE_ID", ""),
                "amount": float(d.get("OPPORTUNITY") or 0),
            }
        if entity_type == "LEAD":
            r = requests.get(f"{WEBHOOK}crm.lead.get", params={"id": entity_id}, timeout=15)
            d = r.json().get("result") or {}
            return {
                "stage": classify_stage(d.get("STATUS_ID", "")),
                "stage_id": d.get("STATUS_ID", ""),
                "amount": float(d.get("OPPORTUNITY") or 0),
            }
        if entity_type == "CONTACT":
            r = requests.get(
                f"{WEBHOOK}crm.deal.list",
                params={
                    "filter[CONTACT_ID]": entity_id,
                    "order[DATE_CREATE]": "DESC",
                    "select[]": ["ID", "STAGE_ID", "OPPORTUNITY"],
                },
                timeout=15,
            )
            deals = r.json().get("result") or []
            if not deals:
                return {"stage": "unknown", "stage_id": "no_deal", "amount": 0}
            d = deals[0]
            return {
                "stage": classify_stage(d.get("STAGE_ID", "")),
                "stage_id": d.get("STAGE_ID", ""),
                "amount": float(d.get("OPPORTUNITY") or 0),
            }
    except Exception as e:
        return {"stage": "unknown", "stage_id": f"err:{e}", "amount": 0}
    return {"stage": "unknown", "stage_id": "", "amount": 0}


def compress_summary(summary: str, max_chars: int = 700) -> str:
    if not summary:
        return ""
    parts = []
    for marker, take_chars in [("🎯", 200), ("❓ 4. ВОЗРАЖЕНИЯ", 250), ("⭐", 600)]:
        i = summary.find(marker)
        if i < 0:
            continue
        next_i = len(summary)
        for nm in ("🎯", "💬", "📦", "❓", "🏁", "⭐"):
            j = summary.find(nm, i + 2)
            if j > i and j < next_i:
                next_i = j
        parts.append(summary[i:next_i].strip()[:take_chars])
    return "\n".join(parts)[:max_chars]


def collect_dataset(days: int) -> list[dict]:
    date_from = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    calls = _db.fetch_calls(date_from=date_from, limit=5000)
    print(f"[analytics] получено {len(calls)} звонков из БД за {days} дней")

    dataset = []
    for c in calls:
        outcome = fetch_deal_outcome(c["crm_entity_type"], c["crm_entity_id"])
        stage = outcome["stage"]
        stage_source = "deal" if stage != "unknown" else None
        # Fallback: классификация по контексту саммари если сделки нет/не закрыта
        if stage == "unknown":
            fallback = classify_from_summary(c["summary"] or "")
            if fallback != "unknown":
                stage = fallback
                stage_source = "summary"
        manager = fetch_manager_name(c["portal_user_id"])
        dataset.append({
            "call_id": c["call_id"],
            "date": c["call_date"],
            "duration": c["duration"],
            "rating": c["rating_overall"] or 0,
            "manager": manager,
            "manager_id": c["portal_user_id"],
            "compressed": compress_summary(c["summary"]),
            "stage": stage,
            "stage_id": outcome["stage_id"],
            "stage_source": stage_source or "none",
            "amount": outcome["amount"],
            "crm_url": crm_link(c["crm_entity_type"], c["crm_entity_id"]),
        })
    return dataset


def per_manager_stats(dataset: list[dict]) -> list[dict]:
    by_mgr: dict[str, dict] = {}
    for d in dataset:
        m = d["manager"]
        agg = by_mgr.setdefault(m, {
            "manager": m, "total": 0, "won": 0, "lost": 0, "inprog": 0,
            "rating_sum": 0, "rating_count": 0, "amount_won": 0.0,
        })
        agg["total"] += 1
        if d["rating"]:
            agg["rating_sum"] += d["rating"]
            agg["rating_count"] += 1
        if d["stage"] == "WON":
            agg["won"] += 1
            agg["amount_won"] += d["amount"]
        elif d["stage"] == "LOST":
            agg["lost"] += 1
        else:
            agg["inprog"] += 1
    out = []
    for agg in by_mgr.values():
        closed = agg["won"] + agg["lost"]
        agg["conversion"] = round(100 * agg["won"] / closed, 1) if closed else 0
        agg["avg_rating"] = round(agg["rating_sum"] / agg["rating_count"], 2) if agg["rating_count"] else 0
        out.append(agg)
    out.sort(key=lambda x: x["total"], reverse=True)
    return out


# ============================================================
# Memory seeds — канарейки для проверки "помнит ли модель историю отчётов".
# Каждый weekly-отчёт получает уникальный seed-код. На следующем запуске
# модели даём прошлые отчёты как контекст и просим вернуть все seed-коды.
# Сравниваем с registry, выводим verdict в начало нового отчёта.
# ============================================================

SEEDS_FILE = REPORTS_DIR / "_seeds.json"
HISTORY_LIMIT = 4  # сколько прошлых отчётов подмешиваем в контекст

_SEED_ADJECTIVES = [
    "зеленый", "фиолетовый", "оранжевый", "золотой", "серебряный",
    "пятнистый", "стеклянный", "огненный", "ледяной", "бархатный",
    "лимонный", "малиновый", "бирюзовый", "коралловый", "медный",
    "сахарный", "хрустальный", "пыльный", "звёздный", "дымчатый",
]
_SEED_NOUNS = [
    "кролик", "космонавт", "пингвин", "осьминог", "дракон",
    "велосипед", "телескоп", "ананас", "арбуз", "айсберг",
    "паровоз", "торнадо", "вулкан", "маяк", "компас",
    "барабан", "вертолёт", "мандарин", "сундук", "фонарь",
]


def _new_seed_phrase(used: set[str]) -> str:
    """Уникальная пара прил.+сущ., которой ещё не было в истории."""
    import random as _r
    for _ in range(300):
        phrase = f"{_r.choice(_SEED_ADJECTIVES)} {_r.choice(_SEED_NOUNS)}"
        if phrase not in used:
            return phrase
    return f"{_r.choice(_SEED_ADJECTIVES)} {_r.choice(_SEED_NOUNS)}-{_r.randint(1000, 9999)}"


def _load_seeds() -> list[dict]:
    if not SEEDS_FILE.exists():
        return []
    try:
        return json.loads(SEEDS_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[seeds] load error: {e}")
        return []


def _save_seeds(seeds: list[dict]) -> None:
    SEEDS_FILE.write_text(json.dumps(seeds, ensure_ascii=False, indent=2), encoding="utf-8")


def _list_past_report_files() -> list[Path]:
    """Md-файлы прошлых отчётов в reports/, новейшие первыми. preview_ и служебные _ — исключаем."""
    if not REPORTS_DIR.exists():
        return []
    files = sorted(
        (p for p in REPORTS_DIR.glob("*.md")
         if not p.name.startswith("_") and not p.name.startswith("preview_")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return files


def _extract_top_summary(report_text: str, max_chars: int = 1500) -> str:
    """Берём только верхние/выводные секции — общая статистика, паттерны, SWOT, выводы."""
    keep_prefixes = ("# 📞", "## 📊", "## 🎯", "## ❌", "## 🚨", "## 📈", "## ✨")
    lines = report_text.splitlines()
    out: list[str] = []
    in_keep = False
    for ln in lines:
        is_section = ln.startswith("## ") or ln.startswith("# ")
        if is_section:
            in_keep = any(ln.startswith(p) for p in keep_prefixes)
        if in_keep:
            out.append(ln)
        if sum(len(x) for x in out) > max_chars:
            break
    return "\n".join(out).strip()[:max_chars]


def load_history_context(limit: int = HISTORY_LIMIT) -> str:
    """Сжатые саммари последних N отчётов — для подмешивания в основной промпт DeepSeek."""
    files = _list_past_report_files()[:limit]
    if not files:
        return ""
    blocks = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
        except Exception:
            continue
        compact = _extract_top_summary(text)
        if compact:
            blocks.append(f"### Отчёт {f.name}\n{compact}")
    if not blocks:
        return ""
    return "\n\n---\n\n".join(blocks)


def check_memory() -> str:
    """Память-канарейка: даём модели прошлые отчёты, просим найти все memory-seed.
    Возвращаем verdict-блок (markdown) для вставки в начало нового отчёта."""
    seeds = _load_seeds()
    if not seeds:
        return ""

    files = _list_past_report_files()[:HISTORY_LIMIT]
    if not files or not llm:
        return ""

    history_blocks = []
    for f in files:
        try:
            history_blocks.append(f"=== {f.name} ===\n{f.read_text(encoding='utf-8')}")
        except Exception:
            continue
    history_text = "\n\n".join(history_blocks)[-30000:]  # хард-лимит контекста

    prompt = (
        "Тебе даны прошлые отчёты в качестве истории. В каждом отчёте может быть скрытый "
        "блок с пометкой memory-seed-NNN и фразой в кавычках. Найди ВСЕ такие блоки и "
        "верни СТРОГО JSON-список:\n"
        '[{"code": "memory-seed-001", "phrase": "зеленый кролик"}, ...]\n'
        "Без комментариев, без markdown-кода. Если ничего не нашёл — верни []."
    )
    try:
        resp = llm.chat.completions.create(
            model=LLM_MODEL,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": history_text},
            ],
            max_tokens=1500,
            timeout=120,
        )
        raw = (resp.choices[0].message.content or "[]").strip()
    except Exception as e:
        return f"⚠️ **Memory check:** не удалось проверить ({e})\n\n"

    clean = raw
    if clean.startswith("```"):
        clean = clean.strip("`").strip()
        if clean.lower().startswith("json"):
            clean = clean[4:].strip()
    try:
        found = json.loads(clean)
        if not isinstance(found, list):
            raise ValueError("not a list")
    except Exception as e:
        return f"⚠️ **Memory check:** модель вернула не JSON ({e}). Сырой ответ: {raw[:200]}\n\n"

    found_codes = {
        (item.get("code") or "").strip(): (item.get("phrase") or "").strip()
        for item in found if isinstance(item, dict)
    }
    expected = {s["code"]: s["phrase"] for s in seeds}

    matched, missing, wrong = [], [], []
    for code, phrase in expected.items():
        if code not in found_codes:
            missing.append(code)
        elif found_codes[code].lower() == phrase.lower():
            matched.append(code)
        else:
            wrong.append((code, phrase, found_codes[code]))

    total = len(expected)
    ok = len(matched)
    emoji = "✅" if (ok == total and not wrong) else ("⚠️" if ok > 0 else "❌")
    lines = [
        f"> {emoji} **Memory check:** модель нашла **{ok}/{total}** seed-кодов в истории отчётов.",
    ]
    if missing:
        lines.append(f"> - 🕳️ **Потеряны:** {', '.join(missing)}")
    if wrong:
        for code, exp, got in wrong:
            lines.append(f"> - 🐛 **Искажён** {code}: ожидалось «{exp}», получено «{got}»")
    lines.append("")
    return "\n".join(lines) + "\n"


def plant_seed(report_path: Path) -> dict:
    """Генерим новый seed, дописываем блок в конец отчёта, обновляем registry."""
    seeds = _load_seeds()
    used = {s.get("phrase", "") for s in seeds}
    phrase = _new_seed_phrase(used)
    next_n = len(seeds) + 1
    code = f"memory-seed-{next_n:03d}"
    record = {
        "code": code,
        "phrase": phrase,
        "planted_at": datetime.now(timezone.utc).isoformat(),
        "report_file": report_path.name,
    }
    block = (
        "\n\n---\n\n"
        f"<!-- {code}: {phrase} -->\n"
        f"📌 **{code}**: «{phrase}»  \n"
        "_Канарейка памяти — не удалять. По ней проверяется, что модель помнит историю отчётов._\n"
    )
    try:
        existing = report_path.read_text(encoding="utf-8").rstrip()
        report_path.write_text(existing + block, encoding="utf-8")
    except Exception as e:
        print(f"[seeds] не смог дописать seed в {report_path}: {e}")
        return {}

    seeds.append(record)
    _save_seeds(seeds)
    print(f"[seeds] посажен {code}: «{phrase}» → {report_path.name}")
    return record


ANALYSIS_PROMPT_RICH = """Ты ведущий эксперт по B2B-продажам и тренер отделов продаж.
Тебе дан набор данных по звонкам отдела продаж компании Aiva Group с результатами сделок
и разбивкой по менеджерам.

ВАЖНО про историю: если в данных есть поле `previous_reports_summary` — это сжатые
саммари последних 1-4 отчётов. Используй их чтобы сравнивать ТЕКУЩУЮ неделю с прошлыми
(динамика менеджеров: кто рос, кто падает, какие паттерны повторяются). Не копируй
их дословно — это фоновый контекст, а не данные текущей недели.

Сформируй ПОДРОБНЫЙ отчёт в формате Markdown по следующей структуре:

# 📞 Отчёт по звонкам отдела продаж
[период]

## 📊 Общая статистика
Сводка: всего звонков, WON/LOST/в работе, конверсия, выручка от выигранных, средняя оценка.

## 👥 Разбивка по менеджерам
Для КАЖДОГО менеджера (топ-10 по количеству звонков):
### {имя}
- 📊 Статистика: WON/LOST/в работе, конверсия %, средняя оценка
- 💪 Сильные стороны (что делает хорошо — с конкретными цитатами или моментами из звонков)
- 🚨 Конкретные ошибки в звонках (что делал не так — с цитатами/примерами):
  — [ошибка 1] — цитата или описание момента
  — [ошибка 2] — цитата или описание момента
  — [ошибка 3]
- ⚠️ Слабые стороны / повторяющиеся паттерны (что мешает закрывать):
  — [паттерн 1] (примеры: «не задаёт квалифицирующих вопросов», «прыгает в цену без выявления потребности», «не закрывает на следующий шаг», «соглашается на отговорку», «много обещает, мало уточняет»)
  — [паттерн 2]
- 💡 Конкретные рекомендации (3-5 пунктов, императив):
  — [что делать]
  — [что перестать делать]

Жёстко по делу, без вежливости. Цель — чтобы менеджер вырос. Используй цитаты из транскриптов как доказательство.

## 🎯 Топ паттерны успеха (что общее в WON)
3-7 конкретных пунктов с долей встречаемости (% в WON vs % в LOST), с цитатами.

## ❌ Топ паттерны провала (что общее в LOST)
3-7 конкретных пунктов с цитатами.

## 🚨 Главные типовые ошибки менеджеров (по отделу в целом)
Какие ошибки повторяются чаще всего у разных менеджеров:
1. [Ошибка] — кто делает, частота, пример-цитата из звонка
2. [Ошибка] — кто делает, частота, пример-цитата
3. ... (5-10 пунктов)

## 📈 SWOT отдела продаж
- **Strengths**: внутренние сильные стороны команды
- **Weaknesses**: внутренние слабости
- **Opportunities**: возможности (что можно усилить)
- **Threats**: угрозы (что может убить продажи)

## ✨ Главные выводы
3-5 ключевых выводов одним блоком — что предпринять в первую очередь.

## 🧠 Правила для AI-аналитика
ПРАВИЛА:
✓ [конкретное правило 1]
✓ [конкретное правило 2]
...

ВАЖНО:
— Используй ТОЛЬКО данные из звонков. Не выдумывай факты.
— Будь конкретен: цифры, цитаты, формулировки.
— Никаких общих мест ("будь вежлив") — только специфичные действия.
— Правила в финальном блоке будут автоматически добавлены в инструкцию AI."""


def build_calls_appendix(lost: list[dict], won: list[dict]) -> str:
    """Сборка приложения «🔗 Ссылки на звонки» в конец отчёта — детерминистично, без LLM."""
    def fmt_call(d: dict) -> str:
        url = d.get("crm_url") or ""
        rating = d.get("rating") or 0
        dur = d.get("duration") or 0
        date = (d.get("date") or "")[:16].replace("T", " ")
        bits = [date, f"{dur}с", f"★{rating}" if rating else ""]
        head = " · ".join(b for b in bits if b)
        return f"  - [{head}]({url})" if url else f"  - {head}"

    sections = []
    by_mgr_lost: dict[str, list[dict]] = {}
    for d in lost:
        by_mgr_lost.setdefault(d["manager"], []).append(d)
    if by_mgr_lost:
        block = ["## 🔗 Проблемные звонки (LOST) — ссылки по менеджерам", ""]
        for mgr, calls in sorted(by_mgr_lost.items(), key=lambda x: -len(x[1])):
            block.append(f"### {mgr} ({len(calls)})")
            for c in sorted(calls, key=lambda x: x.get("rating") or 99)[:20]:
                block.append(fmt_call(c))
            block.append("")
        sections.append("\n".join(block))

    by_mgr_won: dict[str, list[dict]] = {}
    for d in won:
        by_mgr_won.setdefault(d["manager"], []).append(d)
    if by_mgr_won:
        block = ["## ✅ Успешные звонки (WON) — ссылки по менеджерам", ""]
        for mgr, calls in sorted(by_mgr_won.items(), key=lambda x: -len(x[1])):
            block.append(f"### {mgr} ({len(calls)})")
            for c in sorted(calls, key=lambda x: -(x.get("amount") or 0))[:20]:
                block.append(fmt_call(c))
            block.append("")
        sections.append("\n".join(block))

    return "\n".join(sections).strip()


def run_analysis(days: int = 30, out_path: Path | None = None, auto_apply: bool = True) -> dict:
    if not llm:
        return {"error": "LLM_API_KEY не задан"}

    dataset = collect_dataset(days)
    if not dataset:
        return {"error": "Звонков в БД за период нет"}

    won = [d for d in dataset if d["stage"] == "WON"]
    lost = [d for d in dataset if d["stage"] == "LOST"]
    in_prog = [d for d in dataset if d["stage"] == "IN_PROGRESS"]
    unknown = [d for d in dataset if d["stage"] == "unknown"]

    print(f"[analytics] WON={len(won)} LOST={len(lost)} IN_PROGRESS={len(in_prog)} unknown={len(unknown)}")

    if len(won) + len(lost) < 5:
        return {
            "error": f"Слишком мало закрытых сделок: WON={len(won)}, LOST={len(lost)}. "
                     f"Нужно минимум 5 закрытых. Пусть сервис поработает дольше."
        }

    # Проверка памяти — даём модели прошлые отчёты, ищем все memory-seed коды
    print(f"[analytics] проверяю память по seed-кодам в прошлых отчётах...")
    memory_verdict = check_memory()
    if memory_verdict:
        print(f"[analytics] memory verdict: {memory_verdict.splitlines()[0][:120]}")

    # Сжатые саммари прошлых отчётов — подмешаем в основной промпт
    history_context = load_history_context()
    if history_context:
        print(f"[analytics] подмешиваю историю прошлых отчётов ({len(history_context)} симв.)")

    mgr_stats = per_manager_stats(dataset)
    total_amount_won = sum(d["amount"] for d in won)
    avg_rating = round(sum(d["rating"] for d in dataset if d["rating"]) / max(1, len([d for d in dataset if d["rating"]])), 2)

    user_payload = {
        "period": {
            "from": min(d["date"] for d in dataset),
            "to": max(d["date"] for d in dataset),
            "days": days,
        },
        "totals": {
            "calls": len(dataset),
            "won": len(won),
            "lost": len(lost),
            "in_progress": len(in_prog),
            "unknown": len(unknown),
            "avg_rating": avg_rating,
            "total_revenue_won": total_amount_won,
        },
        "managers": mgr_stats[:15],
        "won_samples": [{"manager": d["manager"], "summary": d["compressed"], "rating": d["rating"], "amount": d["amount"], "crm_url": d["crm_url"]} for d in won[:60]],
        "lost_samples": [{"manager": d["manager"], "summary": d["compressed"], "rating": d["rating"], "crm_url": d["crm_url"]} for d in lost[:60]],
    }
    if history_context:
        user_payload["previous_reports_summary"] = history_context

    user_msg = json.dumps(user_payload, ensure_ascii=False, indent=1)

    print(f"[analytics] отправляю в DeepSeek (~{len(user_msg)//4} токенов)...")
    resp = llm.chat.completions.create(
        model=LLM_MODEL,
        messages=[
            {"role": "system", "content": ANALYSIS_PROMPT_RICH},
            {"role": "user", "content": user_msg},
        ],
        max_tokens=8000,
        timeout=300,
    )
    text = resp.choices[0].message.content or ""

    appendix = build_calls_appendix(lost, won)
    if appendix:
        text = text.rstrip() + "\n\n" + appendix

    rules = ""
    if "ПРАВИЛА:" in text:
        rules = text.split("ПРАВИЛА:", 1)[1].strip()

    date_from_str = min((d["date"] for d in dataset), default="")
    date_to_str = max((d["date"] for d in dataset), default="")
    report_id = _db.save_report(
        date_from=date_from_str,
        date_to=date_to_str,
        total_calls=len(dataset),
        won_calls=len(won),
        lost_calls=len(lost),
        report_text=text,
        proposed_rules=rules,
    )

    # Автоприменение правил (если есть что применять)
    apply_result = {}
    if auto_apply and rules.strip():
        print(f"[analytics] автоприменяю новые правила...")
        apply_result = apply_latest_report()
        if "applied_version" in apply_result and apply_result.get("added", 0):
            print(f"[analytics] +{apply_result['added']} новых правил → версия v{apply_result['applied_version']} (всего {apply_result.get('total', 0)})")
        elif apply_result.get("note") == "no_new_rules":
            print(f"[analytics] новых правил нет, версия v{apply_result['applied_version']} остаётся активной")

    # Шапка отчёта: memory check + evolution rules
    evolution_block = build_rules_evolution()
    header_parts = []
    if memory_verdict:
        header_parts.append(memory_verdict)
    if evolution_block:
        header_parts.append(evolution_block)
    if header_parts:
        text = "\n".join(header_parts) + "\n---\n\n" + text

    if out_path is None:
        ts = datetime.now().strftime("%Y%m%d_%H%M")
        out_path = REPORTS_DIR / f"report_{ts}_id{report_id}.md"
    out_path.write_text(text, encoding="utf-8")

    seed_record = plant_seed(out_path)
    if seed_record:
        text = out_path.read_text(encoding="utf-8")

    return {
        "report_id": report_id,
        "won": len(won),
        "lost": len(lost),
        "total": len(dataset),
        "report": text,
        "rules": rules,
        "file": str(out_path),
        "memory_check": memory_verdict.strip() if memory_verdict else None,
        "seed": seed_record or None,
        "apply": apply_result or None,
    }


def _merge_rules(old: str, new: str) -> tuple[str, int, int]:
    """Аккумуляция: добавляем НОВЫЕ строки к старым, дубли отсекаем.
    Возвращает (merged, added_count, total_count)."""
    old = old or ""
    new = new or ""
    old_lines = [l for l in old.splitlines() if l.strip()]
    old_set = {l.strip().lower() for l in old_lines}
    merged = list(old_lines)
    added = 0
    for line in new.splitlines():
        s = line.strip()
        if s and s.lower() not in old_set:
            merged.append(line)
            old_set.add(s.lower())
            added += 1
    return "\n".join(merged), added, len(merged)


def apply_latest_report() -> dict:
    report = _db.get_latest_report()
    if not report:
        return {"error": "Нет отчётов в БД"}
    if not (report["proposed_rules"] or "").strip():
        return {"error": "В последнем отчёте нет блока ПРАВИЛА"}

    version, static_part, old_dynamic = _db.get_active_prompt()
    if not static_part:
        static_part = SUMMARY_SYSTEM_PROMPT

    merged, added, total = _merge_rules(old_dynamic, report["proposed_rules"])
    if added == 0:
        # Ничего нового — не плодим версию впустую
        return {"applied_version": version, "from_report": report["id"], "added": 0, "total": total, "note": "no_new_rules"}

    new_version = _db.create_prompt_version(
        static_part=static_part,
        dynamic_rules=merged,
        note=f"+{added} rules from report #{report['id']} (total {total})",
    )
    _db.activate_prompt_version(new_version)
    _db.mark_report_applied(report["id"], new_version)
    return {"applied_version": new_version, "from_report": report["id"], "added": added, "total": total}


def build_rules_evolution(limit: int = 5) -> str:
    """Markdown-секция: история версий правил, прирост по каждой неделе."""
    versions = _db.list_prompt_versions(limit + 1)
    if not versions:
        return ""
    active = next((v for v in versions if v["is_active"]), versions[0])
    active_count = len([l for l in (active["dynamic_rules"] or "").splitlines() if l.strip()])

    lines = ["## 📚 Эволюция правил (обучение системы)", ""]
    lines.append(
        f"**Сейчас активно:** v{active['version']} — **{active_count} правил накоплено**."
    )
    lines.append("")
    lines.append("**История применений:**")

    show = sorted(versions, key=lambda v: -v["version"])[:limit]
    for i, v in enumerate(show):
        date = (v["created_at"] or "")[:10]
        rules_count = len([l for l in (v["dynamic_rules"] or "").splitlines() if l.strip()])
        # diff vs предыдущая версия (следующая в списке)
        prev = show[i + 1] if i + 1 < len(show) else None
        if prev:
            prev_set = {l.strip().lower() for l in (prev["dynamic_rules"] or "").splitlines() if l.strip()}
            cur_set = {l.strip().lower() for l in (v["dynamic_rules"] or "").splitlines() if l.strip()}
            added = len(cur_set - prev_set)
            removed = len(prev_set - cur_set)
            delta = f"**+{added}**" + (f" −{removed}" if removed else "")
        else:
            delta = f"_базовая_ ({rules_count})"
        star = " ⭐" if v["is_active"] else ""
        note = (v["note"] or "")[:80]
        lines.append(f"- **v{v['version']}**{star} ({date}) — {rules_count} правил, прирост: {delta}. _{note}_")

    if active_count == 0:
        lines.append("")
        lines.append("> ⚠️ Динамических правил пока нет. Появятся после первого weekly-отчёта.")

    return "\n".join(lines) + "\n"


def check_milestone(every: int = 50) -> dict:
    """Проверяет — достигли ли N-го юбилея звонков. Если да — генерит отчёт.
    Помечает в файле .last_milestone последний обработанный счёт."""
    state = Path(__file__).parent / ".last_milestone"
    last = int(state.read_text().strip()) if state.exists() else 0
    total = len(_db.fetch_calls(limit=100000))
    next_milestone = (total // every) * every
    if next_milestone <= last:
        return {"action": "skip", "total": total, "last_milestone": last, "next": next_milestone}
    print(f"[milestone] {total} звонков, юбилей {next_milestone} (предыдущий был {last})")
    result = run_analysis(days=90)
    if "error" in result:
        print(f"[milestone] не удалось: {result['error']}")
        return {"action": "skip_error", "reason": result["error"]}
    state.write_text(str(next_milestone))
    result["action"] = "report"
    result["milestone"] = next_milestone
    return result


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)

    p_rep = sub.add_parser("report", help="запустить анализ")
    p_rep.add_argument("--days", type=int, default=30)
    p_rep.add_argument("--out", type=str, help="путь для md-файла")
    p_rep.add_argument("--no-apply", action="store_true", help="не применять автоматически правила (по умолчанию — применяются)")

    sub.add_parser("show", help="последний отчёт")
    sub.add_parser("apply", help="применить правила")
    sub.add_parser("versions", help="версии промпта")

    p_rb = sub.add_parser("rollback")
    p_rb.add_argument("version", type=int)

    p_ms = sub.add_parser("milestone", help="запуск если кратно 50 звонкам")
    p_ms.add_argument("--every", type=int, default=50)

    args = p.parse_args()

    if args.cmd == "report":
        out = Path(args.out) if args.out else None
        r = run_analysis(args.days, out, auto_apply=not args.no_apply)
        if "error" in r:
            print(f"❌ {r['error']}")
            sys.exit(1)
        print(f"\n✅ Отчёт #{r['report_id']} сохранён в {r['file']}")
        print(f"WON: {r['won']}, LOST: {r['lost']}, всего: {r['total']}")
        if r.get("apply"):
            ap = r["apply"]
            if ap.get("added"):
                print(f"📚 Правила обновлены: +{ap['added']} → v{ap['applied_version']} (всего {ap['total']})")
            elif ap.get("note") == "no_new_rules":
                print(f"📚 Новых правил не появилось, активна v{ap['applied_version']}")
        print("\n=== ПРЕВЬЮ ===\n")
        print(r["report"][:2000])
        print(f"\n... (полный отчёт в {r['file']})\n")

    elif args.cmd == "show":
        report = _db.get_latest_report()
        if not report:
            print("Нет отчётов")
            return
        print(f"Отчёт #{report['id']} от {report['created_at']}")
        print(f"WON: {report['won_calls']}, LOST: {report['lost_calls']}")
        print(f"Применён: версия {report['applied_as_version']}" if report['applied_as_version'] else "НЕ применён")
        print("\n" + report["report_text"])

    elif args.cmd == "apply":
        r = apply_latest_report()
        if "error" in r:
            print(f"❌ {r['error']}")
            sys.exit(1)
        print(f"✅ Применил как версию #{r['applied_version']}")

    elif args.cmd == "versions":
        for v in _db.list_prompt_versions():
            star = " ★" if v["is_active"] else ""
            print(f"v{v['version']}{star}  {v['created_at']}  {v['note']}")

    elif args.cmd == "rollback":
        _db.activate_prompt_version(args.version)
        print(f"✅ v{args.version} активирована")

    elif args.cmd == "milestone":
        r = check_milestone(args.every)
        print(json.dumps({k: v for k, v in r.items() if k != "report"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
