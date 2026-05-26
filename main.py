#!/usr/bin/env python3
"""
TimeTracker Bot — Railway standalone version
Long polling, direct Redis, CodeWords API for Composio
"""
import asyncio, json, logging, math, os, re
from datetime import datetime, timezone, date as _date

import httpx
import redis.asyncio as aioredis

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger(__name__)

# ─── Config ─────────────────────────────────────────────────────────────────
TOKEN    = os.environ["TELEGRAM_BOT_TOKEN"]
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")
CW_KEY  = os.environ.get("CODEWORDS_API_KEY", "")
CW_URI  = os.environ.get("CODEWORDS_RUNTIME_URI", "https://runtime.codewords.ai")
NS      = os.environ.get("BOT_NS", "tt")   # Redis namespace prefix

ADMIN_IDS   = set(map(int, os.environ.get("ADMIN_IDS", "742587575,64408195").split(",")))
SQM_IDS     = set(map(int, os.environ.get("SQM_IDS", "904273869,5955218562,742587575").split(",")))
DRIVER_IDS  = set(map(int, os.environ.get("DRIVER_IDS", "748721414,742587575").split(",")))
SQM_ONLY_IDS = {904273869, 5955218562}

TG = f"https://api.telegram.org/bot{TOKEN}"

# ─── Telegram helpers ────────────────────────────────────────────────────────
async def tg(method: str, data: dict) -> dict:
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{TG}/{method}", json=data)
        return r.json()

async def send(chat_id: int, text: str, kb=None):
    p: dict = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if kb:
        p["reply_markup"] = kb
    await tg("sendMessage", p)

def loc_kb(prompt: str) -> dict:
    return {"keyboard": [[{"text": prompt, "request_location": True}]],
            "resize_keyboard": True, "one_time_keyboard": True}

def main_kb() -> dict:
    return {"keyboard": [
        [{"text": "🟢 Начать смену"}, {"text": "🔴 Завершить смену"}],
        [{"text": "📦 Склад: начать"}, {"text": "📦 Склад: завершить"}],
        [{"text": "💰 Зарплата"}, {"text": "👤 Мой кабинет"}],
        [{"text": "📊 Премии/Штрафы"}, {"text": "↩️ Отменить"}],
        [{"text": "📅 Моё расписание"}],
    ], "resize_keyboard": True}

def sqm_kb(tg_id: int) -> dict:
    base = [[{"text": "📦 Склад: начать"}, {"text": "📦 Склад: завершить"}]]
    if tg_id not in SQM_ONLY_IDS:
        base = [[{"text": "🟢 Начать смену"}, {"text": "🔴 Завершить смену"}]] + base
    base += [
        [{"text": "🏕 Монтаж шатров"}, {"text": "🏠 Монтаж полов"}],
        [{"text": "💰 Зарплата"}, {"text": "👤 Мой кабинет"}],
        [{"text": "📊 Премии/Штрафы"}, {"text": "↩️ Отменить"}],
        [{"text": "📅 Моё расписание"}],
    ]
    if tg_id in DRIVER_IDS:
        base.append([{"text": "🚗 Водитель: начать"}, {"text": "🚗 Водитель: завершить"}])
    if tg_id in ADMIN_IDS:
        base.append([{"text": "🛠 Сотрудники"}, {"text": "🛠 Начислить"}, {"text": "🛠 Уволить"}])
        base.append([{"text": "📢 Рассылка"}, {"text": "📋 Отчёт"}, {"text": "⚙️ Изм. ставку"}, {"text": "💳 Аванс"}, {"text": "📅 Расписание"}])
    return {"keyboard": base, "resize_keyboard": True}

def admin_kb() -> dict:
    return {"keyboard": [
        [{"text": "🟢 Начать смену"}, {"text": "🔴 Завершить смену"}],
        [{"text": "📦 Склад: начать"}, {"text": "📦 Склад: завершить"}],
        [{"text": "💰 Зарплата"}, {"text": "👤 Мой кабинет"}],
        [{"text": "📊 Премии/Штрафы"}, {"text": "↩️ Отменить"}],
        [{"text": "📅 Моё расписание"}],
        [{"text": "🛠 Сотрудники"}, {"text": "🛠 Начислить"}, {"text": "🛠 Уволить"}],
        [{"text": "📢 Рассылка"}, {"text": "📋 Отчёт"}, {"text": "⚙️ Изм. ставку"}, {"text": "💳 Аванс"}, {"text": "📅 Расписание"}],
    ], "resize_keyboard": True}

def get_kb(tg_id: int) -> dict:
    if tg_id in SQM_IDS or tg_id in DRIVER_IDS:
        return sqm_kb(tg_id)
    if tg_id in ADMIN_IDS:
        return admin_kb()
    return main_kb()

def agree_kb() -> dict:
    return {"keyboard": [[{"text": "✅ Согласен"}, {"text": "❌ Не согласен"}]],
            "resize_keyboard": True, "one_time_keyboard": True}

# ─── Redis helpers ───────────────────────────────────────────────────────────
_redis_pool = None

async def get_redis() -> aioredis.Redis:
    global _redis_pool
    if _redis_pool is None:
        _redis_pool = await aioredis.from_url(REDIS_URL, decode_responses=True)
    return _redis_pool

def k(*parts) -> str:
    return f"{NS}:" + ":".join(str(p) for p in parts)

async def rget(r, *parts):
    raw = await r.get(k(*parts))
    return json.loads(raw) if raw else None

async def rset(r, *parts_and_val):
    *parts, val = parts_and_val
    await r.set(k(*parts), json.dumps(val, ensure_ascii=False))

async def rdel(r, *parts):
    await r.delete(k(*parts))

async def sadd_(r, *parts_and_val):
    *parts, val = parts_and_val
    await r.sadd(k(*parts), val)

async def smembers_(r, *parts) -> list:
    m = await r.smembers(k(*parts))
    return [x if isinstance(x, str) else x.decode() for x in m]

async def srem_(r, *parts_and_val):
    *parts, val = parts_and_val
    await r.srem(k(*parts), val)

# Typed accessors
async def get_emp(r, tid):      return await rget(r, "employee", tid)
async def save_emp(r, tid, d):
    await rset(r, "employee", tid, d)
    await sadd_(r, "employees_index", str(tid))

async def get_session(r, tid):  return await rget(r, "session", tid)
async def save_session(r, tid, d):
    if d is None: await rdel(r, "session", tid)
    else: await rset(r, "session", tid, d)

async def get_shifts(r, tid):   return await rget(r, "shifts", tid) or []
async def save_shifts(r, tid, v): await rset(r, "shifts", tid, v)

async def get_bonuses(r, tid):  return await rget(r, "bonuses", tid) or []
async def save_bonuses(r, tid, v): await rset(r, "bonuses", tid, v)

async def get_sqm(r, tid):      return await rget(r, "sqm_jobs", tid) or []
async def save_sqm(r, tid, v):  await rset(r, "sqm_jobs", tid, v)

async def get_driver(r, tid):   return await rget(r, "driver_shifts", tid) or []
async def save_driver(r, tid, v): await rset(r, "driver_shifts", tid, v)

async def get_advances(r, tid): return await rget(r, "advances", tid) or []
async def save_advances(r, tid, v): await rset(r, "advances", tid, v)

async def get_schedule(r, tid): return await rget(r, "schedule", tid) or []
async def save_schedule(r, tid, v): await rset(r, "schedule", tid, v)

async def get_all_ids(r) -> list:
    return await smembers_(r, "employees_index")

# ─── Salary calculation ──────────────────────────────────────────────────────
async def calc_salary(r, tid: int, month: int = None, year: int = None) -> dict:
    now = datetime.now(timezone.utc)
    m, y = (month or now.month), (year or now.year)
    emp = await get_emp(r, tid)
    if not emp:
        return {}
    def in_period(iso): 
        d = datetime.fromisoformat(iso)
        return d.month == m and d.year == y
    shifts    = [s for s in await get_shifts(r, tid) if in_period(s.get("start_time",""))]
    wshifts   = [s for s in shifts if s.get("type") == "warehouse"]
    rshifts   = [s for s in shifts if s.get("type") != "warehouse"]
    sqm_jobs  = [j for j in await get_sqm(r, tid)    if in_period(j.get("date",""))]
    drv       = [d for d in await get_driver(r, tid) if in_period(d.get("date",""))]
    bns       = [b for b in await get_bonuses(r, tid) if in_period(b.get("date",""))]
    advs      = [a for a in await get_advances(r, tid) if in_period(a.get("date",""))]
    reg_hours  = sum(s.get("hours", 0) for s in rshifts)
    wh_hours   = sum(s.get("hours", 0) for s in wshifts)
    base       = round(reg_hours * emp.get("hourly_rate", 0), 2)
    warehouse  = round(wh_hours * emp.get("warehouse_rate", emp.get("hourly_rate", 0)), 2)
    sqm_earn   = round(sum(j.get("earned", 0) for j in sqm_jobs), 2)
    drv_earn   = round(sum(d.get("earned", 0) for d in drv), 2)
    bonus_s    = sum(b.get("amount", 0) for b in bns if b.get("type") == "bonus")
    penalty_s  = sum(b.get("amount", 0) for b in bns if b.get("type") == "penalty")
    adv_s      = round(sum(a.get("amount", 0) for a in advs), 2)
    total      = round(base + warehouse + sqm_earn + drv_earn + bonus_s - penalty_s - adv_s, 2)
    return {"hours": round(reg_hours, 2), "warehouse_hours": round(wh_hours, 2),
            "base_salary": base, "warehouse_earn": warehouse,
            "sqm_earn": sqm_earn, "driver_earn": drv_earn,
            "bonuses": bonus_s, "penalties": penalty_s, "advances": adv_s,
            "total": total, "shifts_count": len(rshifts),
            "month": m, "year": y, "employee": emp.get("name",""), "hourly_rate": emp.get("hourly_rate",0)}

# ─── Policies ───────────────────────────────────────────────────────────────
POLICIES = (
    "📑 <b>ПРАВИЛА ВНУТРЕННЕГО ТРУДОВОГО РАСПОРЯДКА</b>\n"
    "─────────────────────────────\n\n"
    "<b>I. РАБОЧЕЕ ВРЕМЯ И ДИСЦИПЛИНА</b>\n"
    "1.1. Соблюдать установленный график работы.\n"
    "1.2. Начало и окончание смены фиксируется исключительно через данный бот.\n"
    "1.3. Выполнять распоряжения непосредственного руководителя.\n\n"
    "<b>II. МАТЕРИАЛЬНАЯ ОТВЕТСТВЕННОСТЬ</b>\n"
    "2.1. Нести полную материальную ответственность за вверенное имущество.\n"
    "2.2. О любых поломках незамедлительно уведомить руководителя.\n"
    "2.3. Ущерб по вине сотрудника подлежит возмещению.\n\n"
    "<b>III. ВНЕШНИЙ ВИД И ПОВЕДЕНИЕ</b>\n"
    "3.1. Поддерживать опрятный внешний вид.\n"
    "3.2. Соблюдать деловую этику.\n\n"
    "<b>IV. БЕЗОПАСНОСТЬ И ОХРАНА ТРУДА</b>\n"
    "4.1. Соблюдать правила техники безопасности.\n"
    "4.2. Содержать рабочее место в чистоте.\n"
    "4.3. Категорически запрещается находиться на рабочем месте в состоянии "
    "алкогольного, наркотического или иного токсического опьянения.\n\n"
    "<b>V. КОНФИДЕНЦИАЛЬНОСТЬ</b>\n"
    "5.1. Не разглашать коммерческую тайну и внутреннюю информацию компании.\n\n"
    "<b>VI. УЧЁТ РАБОЧЕГО ВРЕМЕНИ</b>\n"
    "6.1. При начале и окончании смены отправлять геолокацию для подтверждения присутствия.\n"
    "6.2. Заработная плата рассчитывается на основании фактически отработанных часов.\n"
    "6.3. Отключение таймера рабочей смены должно производиться строго на рабочем месте. "
    "Нарушение влечёт наложение штрафа.\n\n"
    "<b>VII. ПРЕМИИ И ВЗЫСКАНИЯ</b>\n"
    "7.1. За добросовестное выполнение обязанностей могут быть назначены премии.\n"
    "7.2. За нарушение настоящих правил могут быть применены дисциплинарные взыскания.\n\n"
    "─────────────────────────────\n"
    "Подтвердите ознакомление с правилами:"
)

# ─── Registration flow ───────────────────────────────────────────────────────
async def handle_registration(chat_id: int, tid: int, text: str, session: dict, r) -> bool:
    state = session.get("state", "")
    if state == "awaiting_name":
        if len(text) < 3:
            await send(chat_id, "❌ Введите полное ФИО (минимум 3 символа):")
            return True
        await save_session(r, tid, {"state": "awaiting_rate", "name": text})
        await send(chat_id, f"✅ <b>{text}</b>\n\nВведите <b>основную почасовую ставку</b> (руб/час):")
        return True
    if state == "awaiting_rate":
        try:
            rate = float(text.replace(",", "."))
            if rate <= 0: raise ValueError
        except ValueError:
            await send(chat_id, "❌ Введите корректное число:")
            return True
        await save_session(r, tid, {"state": "awaiting_warehouse_rate", "name": session["name"], "rate": rate})
        await send(chat_id, f"✅ Основная ставка: <b>{rate} руб/час</b>\n\nВведите <b>складскую ставку</b> (руб/час):")
        return True
    if state == "awaiting_warehouse_rate":
        try:
            wrate = float(text.replace(",", "."))
            if wrate <= 0: raise ValueError
        except ValueError:
            await send(chat_id, "❌ Введите корректное число:")
            return True
        await save_session(r, tid, {"state": "awaiting_agreement",
                                     "name": session["name"],
                                     "rate": session["rate"],
                                     "warehouse_rate": wrate})
        await send(chat_id, POLICIES, agree_kb())
        return True
    if state == "awaiting_agreement":
        if "Согласен" in text:
            emp = {"name": session["name"], "hourly_rate": session["rate"],
                   "warehouse_rate": session.get("warehouse_rate", session["rate"]),
                   "registered_at": datetime.now(timezone.utc).isoformat(),
                   "tg_id": tid, "policies_accepted": True,
                   "policies_accepted_at": datetime.now(timezone.utc).isoformat()}
            await save_emp(r, tid, emp)
            await save_session(r, tid, None)
            await send(chat_id,
                f"🎉 <b>Регистрация завершена!</b>\n\n"
                f"👤 {emp['name']}\n"
                f"💵 Ставка: {emp['hourly_rate']} руб/час\n"
                f"📦 Склад: {emp['warehouse_rate']} руб/час\n\n"
                f"Используйте кнопки ниже для работы.", get_kb(tid))
        elif "Не согласен" in text:
            await save_session(r, tid, None)
            await send(chat_id, "❌ Вы отклонили правила. Регистрация отменена.\n\nДля повторной попытки отправьте /start")
        else:
            await send(chat_id, "Нажмите <b>✅ Согласен</b> или <b>❌ Не согласен</b>", agree_kb())
        return True
    return False

# ─── Location handling ───────────────────────────────────────────────────────
async def handle_location(chat_id: int, tid: int, loc: dict, session: dict, emp: dict, r) -> bool:
    lat, lon = loc["latitude"], loc["longitude"]
    now = datetime.now(timezone.utc).isoformat()
    state = session.get("state", "")

    if state == "awaiting_start_location":
        await save_session(r, tid, {"state": "on_shift", "start_time": now, "start_lat": lat, "start_lon": lon})
        await send(chat_id,
            f"✅ <b>Смена начата!</b>\n"
            f"📍 {lat:.5f}, {lon:.5f}\n"
            f"🕒 {datetime.fromisoformat(now).strftime('%H:%M %d.%m.%Y')}\n\n"
            f"Хорошего рабочего дня!", get_kb(tid))
        return True

    if state == "awaiting_end_location":
        start_dt = datetime.fromisoformat(session["start_time"])
        end_dt = datetime.fromisoformat(now)
        hours = round((end_dt - start_dt).total_seconds() / 3600, 2)
        earned = round(hours * emp.get("hourly_rate", 0), 2)
        shifts = await get_shifts(r, tid)
        shifts.append({"start_time": session["start_time"], "end_time": now,
                        "start_lat": session["start_lat"], "start_lon": session["start_lon"],
                        "end_lat": lat, "end_lon": lon, "hours": hours, "earned": earned})
        await save_shifts(r, tid, shifts)
        await save_session(r, tid, None)
        await send(chat_id,
            f"🛑 <b>Смена завершена!</b>\n\n🕒 {hours} ч\n💰 {earned} руб", get_kb(tid))
        return True

    if state == "awaiting_warehouse_start_loc":
        await save_session(r, tid, {"state": "on_warehouse_shift", "start_time": now, "start_lat": lat, "start_lon": lon})
        await send(chat_id, f"📦 <b>Складская смена начата!</b>\n📍 {lat:.5f}, {lon:.5f}", get_kb(tid))
        return True

    if state == "awaiting_warehouse_end_loc":
        start_dt = datetime.fromisoformat(session["start_time"])
        end_dt = datetime.fromisoformat(now)
        hours = round((end_dt - start_dt).total_seconds() / 3600, 2)
        wrate = emp.get("warehouse_rate", emp.get("hourly_rate", 0))
        earned = round(hours * wrate, 2)
        shifts = await get_shifts(r, tid)
        shifts.append({"start_time": session["start_time"], "end_time": now,
                        "start_lat": session["start_lat"], "start_lon": session["start_lon"],
                        "end_lat": lat, "end_lon": lon, "hours": hours, "earned": earned, "type": "warehouse"})
        await save_shifts(r, tid, shifts)
        await save_session(r, tid, None)
        await send(chat_id, f"📦 <b>Складская смена завершена!</b>\n🕒 {hours} ч | 💰 {earned} руб", get_kb(tid))
        return True
    return False

# ─── Commands ────────────────────────────────────────────────────────────────
async def cmd_salary(chat_id: int, tid: int, r):
    now = datetime.now(timezone.utc)
    sal = await calc_salary(r, tid)
    if not sal:
        await send(chat_id, "❌ Профиль не найден.")
        return
    parts = [
        f"💰 <b>Зарплата за {now.strftime('%B %Y')}</b>\n",
        f"🕒 Часы: <b>{sal['hours']} ч</b> ({sal['shifts_count']} смен)",
        f"💲 Ставка: {sal['hourly_rate']} руб/час",
        f"💲 Базовая: <b>{sal['base_salary']} руб</b>",
    ]
    if sal.get("warehouse_earn", 0) > 0:
        parts.append(f"📦 Склад: <b>{sal['warehouse_earn']} руб</b>")
    if sal.get("sqm_earn", 0) > 0:
        parts.append(f"📐 Монтаж (м²): <b>{sal['sqm_earn']} руб</b>")
    if sal.get("driver_earn", 0) > 0:
        parts.append(f"🚗 Водитель: <b>{sal['driver_earn']} руб</b>")
    if sal.get("bonuses", 0) > 0:
        parts.append(f"🎁 Премии: <b>+{sal['bonuses']} руб</b>")
    if sal.get("penalties", 0) > 0:
        parts.append(f"⚠️ Штрафы: <b>-{sal['penalties']} руб</b>")
    if sal.get("advances", 0) > 0:
        parts.append(f"💳 Аванс: <b>-{sal['advances']} руб</b>")
    parts.append(f"\n💰 <b>Итого: {sal['total']} руб</b>")
    await send(chat_id, "\n".join(parts), get_kb(tid))

async def cmd_profile(chat_id: int, tid: int, session, r):
    emp = await get_emp(r, tid)
    if not emp:
        await send(chat_id, "❌ Профиль не найден.")
        return
    shifts = await get_shifts(r, tid)
    recent = list(reversed(shifts[-5:]))
    status = "🟢 На смене" if (session and session.get("state") == "on_shift") else "⚪ Не на смене"
    lines = ""
    for s in recent:
        st = datetime.fromisoformat(s["start_time"]).strftime("%d.%m %H:%M")
        lines += f"  • {st} — {s.get('hours',0)} ч — {s.get('earned',0)} руб\n"
    if not lines:
        lines = "  Нет смен\n"
    await send(chat_id,
        f"👤 <b>Личный кабинет</b>\n\n"
        f"📋 ФИО: <b>{emp['name']}</b>\n"
        f"💵 Ставка: {emp.get('hourly_rate',0)} руб/ч\n"
        f"📦 Склад: {emp.get('warehouse_rate',0)} руб/ч\n"
        f"📊 Статус: {status}\n"
        f"🕒 Всего смен: {len(shifts)}\n\n"
        f"📅 <b>Последние смены:</b>\n{lines}", get_kb(tid))

async def cmd_bonuses_view(chat_id: int, tid: int, r):
    bns = await get_bonuses(r, tid)
    if not bns:
        await send(chat_id, "📊 У вас пока нет премий и штрафов.", get_kb(tid))
        return
    lines = ""
    for b in reversed(bns[-10:]):
        icon = "🎁" if b.get("type") == "bonus" else "⚠️"
        sign = "+" if b.get("type") == "bonus" else "-"
        dt = datetime.fromisoformat(b["date"]).strftime("%d.%m.%Y")
        lines += f"  {icon} {dt}: <b>{sign}{b['amount']} руб</b> — {b['reason']}\n"
    await send(chat_id, f"📊 <b>Премии и штрафы</b>\n\n{lines}", get_kb(tid))

async def cmd_undo(chat_id: int, tid: int, session, r):
    if session:
        state = session.get("state", "")
        if state in ("on_shift", "on_warehouse_shift", "on_driver_shift"):
            label = {"on_shift": "основная смена", "on_warehouse_shift": "складская смена", "on_driver_shift": "водительская смена"}[state]
            await save_session(r, tid, None)
            await send(chat_id, f"↩️ <b>Отменено:</b> {label} сброшена", get_kb(tid))
            return
        if state.startswith("awaiting_") or state.startswith("sqm_") or state.startswith("admin_"):
            await save_session(r, tid, None)
            await send(chat_id, "↩️ <b>Отменено:</b> текущая операция отменена", get_kb(tid))
            return
    candidates = []
    shifts = await get_shifts(r, tid)
    if shifts:
        last = shifts[-1]
        dt = last.get("end_time") or last.get("start_time", "")
        stype = "Склад" if last.get("type") == "warehouse" else "Смена"
        candidates.append((dt, "shift", f"{stype}: {last.get('hours',0)} ч, {last.get('earned',0)} руб"))
    sqm_jobs = await get_sqm(r, tid)
    if sqm_jobs:
        last = sqm_jobs[-1]
        label = "Шатры" if last.get("type") == "tent" else "Полы"
        candidates.append((last.get("date",""), "sqm", f"Монтаж {label}: {last.get('volume_sqm',0)} м², {last.get('earned',0)} руб"))
    drv = await get_driver(r, tid)
    if drv:
        last = drv[-1]
        candidates.append((last.get("date",""), "driver", f"Водитель: {last.get('hours',0)} ч, {last.get('earned',0)} руб"))
    if not candidates:
        await send(chat_id, "❌ Нет действий для отмены.", get_kb(tid))
        return
    candidates.sort(key=lambda x: x[0], reverse=True)
    ltype, ldesc = candidates[0][1], candidates[0][2]
    if ltype == "shift":
        shifts.pop(); await save_shifts(r, tid, shifts)
    elif ltype == "sqm":
        sqm_jobs.pop(); await save_sqm(r, tid, sqm_jobs)
    elif ltype == "driver":
        drv.pop(); await save_driver(r, tid, drv)
    await send(chat_id, f"↩️ <b>Отменено:</b>\n{ldesc}", get_kb(tid))

async def cmd_schedule(chat_id: int, tid: int, r):
    sched = await get_schedule(r, tid)
    today = datetime.now(timezone.utc).date()
    upcoming = [s for s in sched if datetime.fromisoformat(s["date"]).date() >= today]
    upcoming.sort(key=lambda x: x["date"])
    if not upcoming:
        await send(chat_id, "📅 <b>Назначенных смен нет.</b>\nРасписание пустое.", get_kb(tid))
        return
    lines = "📅 <b>Моё расписание</b>\n\n"
    for s in upcoming[:10]:
        dt = datetime.fromisoformat(s["date"]).strftime("%d.%m.%Y")
        lines += f"🕒 <b>{dt}</b> — {s.get('time','-')}\n"
    await send(chat_id, lines, get_kb(tid))

# ─── SQM flow ────────────────────────────────────────────────────────────────
async def handle_sqm_and_driver(chat_id: int, tid: int, text: str, session, r) -> bool:
    if tid not in SQM_IDS and tid not in DRIVER_IDS:
        return False
    # Start buttons
    if "Монтаж шатров" in text and not (session and session.get("state","").startswith(("sqm_","awaiting_driver","on_driver"))):
        await save_session(r, tid, {"state": "sqm_rate", "work_type": "tent"})
        await send(chat_id, "🏕 <b>Монтаж шатров</b>\n\nВведите <b>ставку за м²</b> (руб):")
        return True
    if "Монтаж полов" in text and not (session and session.get("state","").startswith(("sqm_","awaiting_driver","on_driver"))):
        await save_session(r, tid, {"state": "sqm_rate", "work_type": "floor"})
        await send(chat_id, "🏠 <b>Монтаж полов</b>\n\nВведите <b>ставку за м²</b> (руб):")
        return True
    if "Водитель: начать" in text and tid in DRIVER_IDS and not (session and session.get("state","").startswith(("sqm_","awaiting_driver","on_driver"))):
        await save_session(r, tid, {"state": "awaiting_driver_rate"})
        await send(chat_id, "🚗 <b>Водитель</b>\n\nВведите <b>ставку водителя</b> (руб/час):")
        return True
    if "Водитель: завершить" in text and tid in DRIVER_IDS:
        if not session or session.get("state") != "on_driver_shift":
            await send(chat_id, "⚠️ Нет открытой водительской смены.", get_kb(tid))
            return True
        now_dt = datetime.now(timezone.utc)
        start_dt = datetime.fromisoformat(session["start_time"])
        raw_h = (now_dt - start_dt).total_seconds() / 3600
        rounded_h = max(1, math.ceil(raw_h))
        d_rate = session["driver_rate"]
        earned = round(rounded_h * d_rate, 2)
        drv = await get_driver(r, tid)
        drv.append({"start_time": session["start_time"], "end_time": now_dt.isoformat(),
                     "raw_hours": round(raw_h, 2), "hours": rounded_h, "rate": d_rate,
                     "earned": earned, "date": now_dt.isoformat()})
        await save_driver(r, tid, drv)
        await save_session(r, tid, None)
        await send(chat_id,
            f"🚗 <b>Водительская смена завершена!</b>\n\n"
            f"🕒 Факт: {round(raw_h,2)} ч → Округлено: <b>{rounded_h} ч</b> (мин. 1ч)\n"
            f"💵 {d_rate} руб/ч\n💰 <b>{earned} руб</b>", get_kb(tid))
        return True
    # Multi-step session states
    if not session:
        return False
    state = session.get("state", "")
    if state not in ("sqm_rate","sqm_volume","awaiting_driver_rate","on_driver_shift"):
        return False
    if state == "awaiting_driver_rate":
        try:
            d_rate = float(text.replace(",",".")); assert d_rate > 0
        except:
            await send(chat_id, "❌ Введите корректное число:")
            return True
        await save_session(r, tid, {"state": "on_driver_shift",
                                     "start_time": datetime.now(timezone.utc).isoformat(),
                                     "driver_rate": d_rate})
        await send(chat_id,
            f"🚗 <b>Водительская смена начата!</b>\n💵 Ставка: {d_rate} руб/ч\n\n"
            f"Нажмите «🚗 Водитель: завершить» когда закончите.", get_kb(tid))
        return True
    if state == "sqm_rate":
        try:
            rate = float(text.replace(",",".")); assert rate > 0
        except:
            await send(chat_id, "❌ Введите корректное число:")
            return True
        await save_session(r, tid, {**session, "state": "sqm_volume", "sqm_rate": rate})
        await send(chat_id, f"✅ Ставка: <b>{rate} руб/м²</b>\n\nВведите <b>объём работы</b> (м²):")
        return True
    if state == "sqm_volume":
        try:
            volume = float(text.replace(",",".")); assert volume > 0
        except:
            await send(chat_id, "❌ Введите корректное число:")
            return True
        rate = session["sqm_rate"]
        wtype = session["work_type"]
        earned = round(rate * volume, 2)
        label = "Монтаж шатров" if wtype == "tent" else "Монтаж полов"
        icon = "🏕" if wtype == "tent" else "🏠"
        jobs = await get_sqm(r, tid)
        jobs.append({"type": wtype, "rate_per_sqm": rate, "volume_sqm": volume,
                      "earned": earned, "date": datetime.now(timezone.utc).isoformat()})
        await save_sqm(r, tid, jobs)
        await save_session(r, tid, None)
        await send(chat_id,
            f"{icon} <b>{label} — записано!</b>\n\n"
            f"📐 Объём: <b>{volume} м²</b>\n💵 {rate} руб/м²\n💰 <b>{earned} руб</b>", get_kb(tid))
        return True
    return False

# ─── Admin flow ──────────────────────────────────────────────────────────────
async def handle_admin(chat_id: int, tid: int, text: str, session, r) -> bool:
    if tid not in ADMIN_IDS:
        return False
    state = session.get("state","") if session else ""

    # Сотрудники
    if "Сотрудники" in text and not state.startswith("admin_"):
        ids = await get_all_ids(r)
        if not ids:
            await send(chat_id, "🛠 <b>Нет зарегистрированных сотрудников.</b>", admin_kb())
            return True
        lines = "🛠 <b>Список сотрудников</b>\n\n"
        for eid in ids:
            emp = await get_emp(r, int(eid))
            if not emp: continue
            ses = await get_session(r, int(eid))
            st = "🟢" if (ses and ses.get("state") == "on_shift") else "⚪"
            sal = await calc_salary(r, int(eid))
            lines += f"{st} <b>{emp['name']}</b> (ID: {eid})\n    {emp.get('hourly_rate',0)} руб/ч · 💰 {sal.get('total',0)} руб\n\n"
        await send(chat_id, lines, admin_kb())
        return True

    # Начислить
    if "Начислить" in text and not state.startswith("admin_"):
        ids = await get_all_ids(r)
        btns = [[{"text": f"{(await get_emp(r, int(eid)) or {}).get('name','?')} (ID: {eid})"}] for eid in ids if await get_emp(r, int(eid))]
        btns.append([{"text": "❌ Отмена"}])
        await save_session(r, tid, {"state": "admin_pick_emp"})
        await send(chat_id, "🛠 <b>Выберите сотрудника:</b>", {"keyboard": btns, "resize_keyboard": True, "one_time_keyboard": True})
        return True

    # Уволить
    if "Уволить" in text and not state.startswith("admin_"):
        ids = await get_all_ids(r)
        btns = [[{"text": f"{(await get_emp(r, int(eid)) or {}).get('name','?')} (ID: {eid})"}] for eid in ids if await get_emp(r, int(eid))]
        btns.append([{"text": "❌ Отмена"}])
        await save_session(r, tid, {"state": "admin_fire_pick"})
        await send(chat_id, "🛠 <b>Выберите сотрудника для увольнения:</b>", {"keyboard": btns, "resize_keyboard": True, "one_time_keyboard": True})
        return True

    # Рассылка
    if "Рассылка" in text and not state.startswith("admin_"):
        cnt = len(await get_all_ids(r))
        await save_session(r, tid, {"state": "admin_broadcast"})
        await send(chat_id, f"📢 <b>Рассылка всем сотрудникам</b> ({cnt} чел.)\n\nВведите текст сообщения:",
                   {"keyboard": [[{"text": "❌ Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True})
        return True

    # Отчёт
    if "Отчёт" in text and not state.startswith("admin_"):
        now = datetime.now(timezone.utc)
        ids = await get_all_ids(r)
        total_p = 0
        lines = f"📋 <b>Ведомость за {now.strftime('%B %Y')}</b>\n{'─'*28}\n"
        for eid in ids:
            emp = await get_emp(r, int(eid))
            if not emp: continue
            sal = await calc_salary(r, int(eid))
            total_p += sal.get("total", 0)
            lines += f"• <b>{emp['name']}</b>\n   {sal.get('hours',0)}ч × {emp.get('hourly_rate',0)}р = {sal.get('base_salary',0)}р → <b>{sal.get('total',0)} руб</b>\n"
        lines += f"{'─'*28}\n💳 <b>ИТОГО К ВЫПЛАТЕ: {round(total_p,2)} руб</b>"
        await send(chat_id, lines, admin_kb())
        return True

    # Изм. ставку
    if "Изм. ставку" in text and not state.startswith("admin_"):
        ids = await get_all_ids(r)
        btns = [[{"text": f"{(await get_emp(r, int(eid)) or {}).get('name','?')} (ID: {eid})"}] for eid in ids if await get_emp(r, int(eid))]
        btns.append([{"text": "❌ Отмена"}])
        await save_session(r, tid, {"state": "admin_edit_rate_pick"})
        await send(chat_id, "⚙️ <b>Изменить ставку</b>\n\nВыберите сотрудника:", {"keyboard": btns, "resize_keyboard": True, "one_time_keyboard": True})
        return True

    # Аванс
    if "Аванс" in text and not state.startswith("admin_"):
        ids = await get_all_ids(r)
        btns = [[{"text": f"{(await get_emp(r, int(eid)) or {}).get('name','?')} (ID: {eid})"}] for eid in ids if await get_emp(r, int(eid))]
        btns.append([{"text": "❌ Отмена"}])
        await save_session(r, tid, {"state": "admin_advance_pick"})
        await send(chat_id, "💳 <b>Выдача аванса</b>\n\nВыберите сотрудника:", {"keyboard": btns, "resize_keyboard": True, "one_time_keyboard": True})
        return True

    # Расписание (admin assign)
    if "Расписание" in text and not state.startswith("admin_"):
        ids = await get_all_ids(r)
        btns = [[{"text": f"{(await get_emp(r, int(eid)) or {}).get('name','?')} (ID: {eid})"}] for eid in ids if await get_emp(r, int(eid))]
        btns.append([{"text": "❌ Отмена"}])
        await save_session(r, tid, {"state": "admin_sched_pick"})
        await send(chat_id, "📅 <b>Назначить смену</b>\n\nВыберите сотрудника:", {"keyboard": btns, "resize_keyboard": True, "one_time_keyboard": True})
        return True

    # Multi-step admin states
    if not state.startswith("admin_"):
        return False

    if "Отмена" in text:
        await save_session(r, tid, None)
        await send(chat_id, "Отменено.", admin_kb())
        return True

    # Broadcast
    if state == "admin_broadcast":
        ids = await get_all_ids(r)
        sent, failed = 0, 0
        for eid in ids:
            if int(eid) == tid: continue
            try:
                await send(int(eid), f"📢 <b>Сообщение от руководства:</b>\n\n{text}", get_kb(int(eid)))
                sent += 1
            except: failed += 1
        await save_session(r, tid, None)
        status = f"✅ Отправлено: {sent}"
        if failed: status += f"\n❌ Не доставлено: {failed}"
        await send(chat_id, f"📢 <b>Рассылка завершена</b>\n\n{status}", admin_kb())
        return True

    # Pick employee flows
    m = re.search(r"ID:\s*(\d+)", text)
    if state in ("admin_pick_emp", "admin_fire_pick", "admin_edit_rate_pick", "admin_advance_pick", "admin_sched_pick"):
        if not m:
            await send(chat_id, "Выберите из списка.")
            return True
        target_id = int(m.group(1))
        emp = await get_emp(r, target_id)
        if not emp:
            await send(chat_id, "Не найден.", admin_kb())
            return True
        if state == "admin_pick_emp":
            await save_session(r, tid, {"state": "admin_pick_type", "tid": target_id, "tname": emp["name"]})
            await send(chat_id, f"Сотрудник: <b>{emp['name']}</b>\nВыберите тип:",
                       {"keyboard": [[{"text": "🎁 Премия"}], [{"text": "⚠️ Штраф"}], [{"text": "❌ Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True})
        elif state == "admin_fire_pick":
            await save_session(r, tid, {"state": "admin_fire_confirm", "tid": target_id, "tname": emp["name"]})
            await send(chat_id, f"⚠️ Уволить <b>{emp['name']}</b>?",
                       {"keyboard": [[{"text": "✅ Да, уволить"}], [{"text": "❌ Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True})
        elif state == "admin_edit_rate_pick":
            await save_session(r, tid, {"state": "admin_edit_rate_type", "tid": target_id, "tname": emp["name"], "emp": emp})
            await send(chat_id, f"⚙️ <b>{emp['name']}</b>\nТекущие ставки: {emp.get('hourly_rate',0)} руб/ч | Склад: {emp.get('warehouse_rate',0)} руб/ч\n\nЧто изменить?",
                       {"keyboard": [[{"text": "💵 Почасовую"}], [{"text": "📦 Складскую"}], [{"text": "❌ Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True})
        elif state == "admin_advance_pick":
            advs = await get_advances(r, target_id)
            total_adv = sum(a.get("amount",0) for a in advs)
            await save_session(r, tid, {"state": "admin_advance_amount", "tid": target_id, "tname": emp["name"]})
            await send(chat_id, f"💳 <b>{emp['name']}</b>\nВсего авансов: {total_adv} руб\n\nВведите <b>сумму аванса</b> (руб):")
        elif state == "admin_sched_pick":
            await save_session(r, tid, {"state": "admin_sched_date", "tid": target_id, "tname": emp["name"]})
            await send(chat_id, f"📅 <b>{emp['name']}</b>\n\nВведите <b>дату смены</b> (ДД.ММ.ГГГГ):\nНапример: <code>16.06.2026</code>")
        return True

    if state == "admin_pick_type":
        bt = "bonus" if "Премия" in text else "penalty" if "Штраф" in text else None
        if not bt:
            await send(chat_id, "Выберите Премия или Штраф.")
            return True
        await save_session(r, tid, {**session, "state": "admin_amount", "bt": bt})
        await send(chat_id, f"Введите <b>сумму</b> ({'премии' if bt=='bonus' else 'штрафа'}) в рублях:")
        return True

    if state == "admin_amount":
        try:
            amt = float(text.replace(",",".")); assert amt > 0
        except:
            await send(chat_id, "❌ Введите корректное число:")
            return True
        await save_session(r, tid, {**session, "state": "admin_reason", "amt": amt})
        await send(chat_id, "Введите <b>причину</b>:")
        return True

    if state == "admin_reason":
        target_id, bt, amt = session["tid"], session["bt"], session["amt"]
        tname = session["tname"]
        bns = await get_bonuses(r, target_id)
        entry = {"amount": amt, "reason": text, "type": bt, "date": datetime.now(timezone.utc).isoformat()}
        bns.append(entry)
        await save_bonuses(r, target_id, bns)
        await save_session(r, tid, None)
        label = "Премия" if bt == "bonus" else "Штраф"
        icon = "🎁" if bt == "bonus" else "⚠️"
        await send(chat_id, f"✅ <b>{label} начислен(а)!</b>\n\n👤 {tname}\n💰 {amt} руб\n📝 {text}", admin_kb())
        try:
            await send(target_id, f"{icon} <b>Новое начисление: {label}</b>\n\n💰 Сумма: <b>{amt} руб</b>\n📝 Причина: {text}", get_kb(target_id))
        except: pass
        return True

    if state == "admin_fire_confirm":
        if "Да, уволить" in text:
            target_id, tname = session["tid"], session["tname"]
            await r.srem(k("employees_index"), str(target_id))
            await rdel(r, "employee", target_id)
            await rdel(r, "session", target_id)
            await save_session(r, tid, None)
            await send(chat_id, f"✅ <b>{tname}</b> уволен и удалён из системы.", admin_kb())
            try:
                await send(target_id, "❌ Ваш аккаунт был деактивирован. Обратитесь к руководителю.")
            except: pass
        return True

    if state == "admin_edit_rate_type":
        field = "hourly_rate" if "Почасовую" in text else "warehouse_rate" if "Складскую" in text else None
        if not field:
            await send(chat_id, "Выберите тип ставки.")
            return True
        label = "почасовую" if field == "hourly_rate" else "складскую"
        await save_session(r, tid, {**session, "state": "admin_edit_rate_value", "field": field, "label": label})
        await send(chat_id, f"Введите новую <b>{label} ставку</b> (руб/час):")
        return True

    if state == "admin_edit_rate_value":
        try:
            new_rate = float(text.replace(",",".")); assert new_rate >= 0
        except:
            await send(chat_id, "❌ Введите корректное число:")
            return True
        target_id, field, label = session["tid"], session["field"], session["label"]
        tname = session["tname"]
        emp = await get_emp(r, target_id)
        if emp:
            old = emp.get(field, 0)
            emp[field] = new_rate
            await save_emp(r, target_id, emp)
        await save_session(r, tid, None)
        await send(chat_id, f"✅ <b>{tname}</b>\n{label} ставка: {old} → <b>{new_rate} руб/ч</b>", admin_kb())
        try:
            await send(target_id, f"⚙️ Ваша <b>{label} ставка</b> изменена:\n{old} → <b>{new_rate} руб/ч</b>", get_kb(target_id))
        except: pass
        return True

    if state == "admin_advance_amount":
        try:
            amt = float(text.replace(",",".")); assert amt > 0
        except:
            await send(chat_id, "❌ Введите корректное число:")
            return True
        target_id, tname = session["tid"], session["tname"]
        advs = await get_advances(r, target_id)
        advs.append({"amount": amt, "date": datetime.now(timezone.utc).isoformat()})
        await save_advances(r, target_id, advs)
        await save_session(r, tid, None)
        await send(chat_id, f"✅ <b>Аванс выдан</b>\n\n👤 {tname}\n💳 {amt} руб", admin_kb())
        try:
            await send(target_id, f"💳 <b>Вам выдан аванс: {amt} руб</b>\nСумма будет вычтена из вашей зарплаты.", get_kb(target_id))
        except: pass
        return True

    if state == "admin_sched_date":
        m2 = re.match(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text.strip())
        if not m2:
            await send(chat_id, "❌ Формат: ДД.ММ.ГГГГ")
            return True
        try:
            d, mo, y = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
            _date(y, mo, d)
            date_iso = f"{y:04d}-{mo:02d}-{d:02d}"
        except:
            await send(chat_id, "❌ Неверная дата.")
            return True
        await save_session(r, tid, {**session, "state": "admin_sched_time", "date": date_iso})
        await send(chat_id, f"✅ {text.strip()}\n\nВведите <b>время</b> или описание:\n<code>09:00-18:00</code>")
        return True

    if state == "admin_sched_time":
        target_id, tname, date_iso = session["tid"], session["tname"], session["date"]
        sched = await get_schedule(r, target_id)
        sched.append({"date": date_iso, "time": text.strip(), "assigned_at": datetime.now(timezone.utc).isoformat()})
        await save_schedule(r, target_id, sched)
        await save_session(r, tid, None)
        dt_nice = datetime.fromisoformat(date_iso).strftime("%d.%m.%Y")
        await send(chat_id, f"✅ <b>Смена назначена</b>\n\n👤 {tname}\n📅 {dt_nice}\n🕒 {text.strip()}", admin_kb())
        try:
            await send(target_id, f"📅 <b>Новая смена!</b>\n📅 <b>{dt_nice}</b> — {text.strip()}\n\nНажмите «📅 Моё расписание» чтобы увидеть все смены.", get_kb(target_id))
        except: pass
        return True

    return False

# ─── Main dispatcher ─────────────────────────────────────────────────────────
async def handle_update(update: dict, r):
    msg = update.get("message")
    if not msg: return
    chat_id = msg["chat"]["id"]
    tid     = msg["from"]["id"]
    text    = (msg.get("text") or "").strip()
    loc     = msg.get("location")

    session = await get_session(r, tid)
    emp     = await get_emp(r, tid)

    # Admin multi-step running
    if session and session.get("state","").startswith("admin_") and tid in ADMIN_IDS:
        if await handle_admin(chat_id, tid, text, session, r):
            return

    # /start or not registered
    if text == "/start" or (not emp and not session):
        await save_session(r, tid, {"state": "awaiting_name"})
        await send(chat_id, "👋 <b>Добро пожаловать!</b>\n\nДля регистрации введите ваше <b>ФИО</b>:")
        return

    # Registration steps
    if session and session.get("state","") in ("awaiting_name","awaiting_rate","awaiting_warehouse_rate","awaiting_agreement"):
        if await handle_registration(chat_id, tid, text, session, r):
            return

    # Not registered guard
    if not emp:
        await save_session(r, tid, {"state": "awaiting_name"})
        await send(chat_id, "Вы не зарегистрированы. Введите ваше <b>ФИО</b>:")
        return

    # Geolocation
    if loc and session:
        if await handle_location(chat_id, tid, loc, session, emp, r):
            return

    # Admin commands
    if tid in ADMIN_IDS:
        if await handle_admin(chat_id, tid, text, session, r):
            return

    # SQM / Driver
    if (tid in SQM_IDS or tid in DRIVER_IDS):
        if await handle_sqm_and_driver(chat_id, tid, text, session, r):
            return

    # Shift commands
    if "Начать смену" in text:
        if session and session.get("state") == "on_shift":
            await send(chat_id, "⚠️ У вас уже открыта смена! Сначала завершите её.")
        else:
            await save_session(r, tid, {"state": "awaiting_start_location"})
            await send(chat_id, "📍 Отправьте вашу <b>геолокацию</b> для начала смены:", loc_kb("📍 Отправить геолокацию"))
        return
    if "Завершить смену" in text:
        if not session or session.get("state") != "on_shift":
            await send(chat_id, "⚠️ Нет открытой смены. Сначала начните смену.", get_kb(tid))
        else:
            await save_session(r, tid, {**session, "state": "awaiting_end_location"})
            await send(chat_id, "📍 Отправьте вашу <b>геолокацию</b> для завершения смены:", loc_kb("📍 Отправить геолокацию"))
        return
    if "Склад: начать" in text:
        if session and session.get("state") == "on_warehouse_shift":
            await send(chat_id, "⚠️ Складская смена уже открыта!")
        else:
            await save_session(r, tid, {"state": "awaiting_warehouse_start_loc"})
            await send(chat_id, "📍 Отправьте <b>геолокацию</b> для начала складской смены:", loc_kb("📍 Отправить геолокацию"))
        return
    if "Склад: завершить" in text:
        if not session or session.get("state") != "on_warehouse_shift":
            await send(chat_id, "⚠️ Нет открытой складской смены.", get_kb(tid))
        else:
            await save_session(r, tid, {**session, "state": "awaiting_warehouse_end_loc"})
            await send(chat_id, "📍 Отправьте <b>геолокацию</b> для завершения складской смены:", loc_kb("📍 Отправить геолокацию"))
        return

    # Other menu commands
    if "Зарплата" in text:       await cmd_salary(chat_id, tid, r); return
    if "Мой кабинет" in text:    await cmd_profile(chat_id, tid, session, r); return
    if "Премии" in text or "Штрафы" in text: await cmd_bonuses_view(chat_id, tid, r); return
    if "Отменить" in text:       await cmd_undo(chat_id, tid, session, r); return
    if "Моё расписание" in text: await cmd_schedule(chat_id, tid, r); return

    await send(chat_id, "Используйте кнопки ниже ⬇️", get_kb(tid))

# ─── Long polling loop ───────────────────────────────────────────────────────
async def main():
    log.info("Starting TimeTracker Bot (long polling)...")
    r = await get_redis()
    offset = 0
    async with httpx.AsyncClient(timeout=45) as c:
        log.info("Bot is running. Polling for updates...")
        while True:
            try:
                resp = await c.post(f"{TG}/getUpdates", json={
                    "timeout": 30,
                    "offset": offset,
                    "allowed_updates": ["message", "callback_query"]
                })
                updates = resp.json().get("result", [])
                for upd in updates:
                    offset = upd["update_id"] + 1
                    asyncio.create_task(handle_update(upd, r))
            except httpx.ReadTimeout:
                pass  # Normal for long polling
            except Exception as e:
                log.error(f"Polling error: {e}")
                await asyncio.sleep(5)

if __name__ == "__main__":
    asyncio.run(main())
