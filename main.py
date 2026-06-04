# /// script
# requires-python = "==3.11.*"
# dependencies = [
#   "codewords-client==0.4.6",
#   "fastapi==0.116.1",
#   "httpx==0.28.1"
# ]
# [tool.env-checker]
# env_vars = [
#   "PORT=8000",
#   "LOGLEVEL=INFO",
#   "CODEWORDS_API_KEY",
#   "CODEWORDS_RUNTIME_URI",
#   "TIMETRACKER_BOT_TOKEN"
# ]
# ///

import os
import json
from datetime import datetime, timezone
import uuid
from typing import Literal, Optional

import httpx
from codewords_client import logger, run_service, redis_client
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

_TOKEN: str | None = None


def get_token() -> str:
    """Lazily read bot token; fail-fast on first real request."""
    global _TOKEN
    if _TOKEN is None:
        # Support both TIMETRACKER_BOT_TOKEN (preferred) and fallback
        _TOKEN = os.environ.get("TIMETRACKER_BOT_TOKEN") or os.environ["TELEGRAM_BOT_TOKEN"]
    return _TOKEN

# ─────────────────────────────────
# Telegram helpers
# ─────────────────────────────────
async def tg(method: str, data: dict) -> dict:
    """Call Telegram Bot API."""
    url = f"https://api.telegram.org/bot{get_token()}/{method}"
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(url, json=data)
        r.raise_for_status()
        return r.json()


async def send_msg(chat_id: int, text: str, reply_markup: dict | None = None):
    payload: dict = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    await tg("sendMessage", payload)


async def send_inline_msg(chat_id: int, text: str, inline_markup: dict) -> int:
    """Send message with inline keyboard. Returns message_id."""
    r = await tg("sendMessage", {
        "chat_id": chat_id, "text": text, "parse_mode": "HTML", "reply_markup": inline_markup
    })
    return r.get("result", {}).get("message_id", 0)


async def edit_inline_markup(chat_id: int, message_id: int, inline_markup: dict):
    """Edit inline keyboard of an existing message."""
    try:
        await tg("editMessageReplyMarkup", {
            "chat_id": chat_id,
            "message_id": message_id,
            "reply_markup": inline_markup
        })
    except Exception as e:
        logger.warning("Failed to edit inline markup", chat_id=chat_id, message_id=message_id, error=str(e))


def shift_request_kb(req_id: str, spots_taken: int, total_spots: int) -> dict:
    remaining = total_spots - spots_taken
    if remaining <= 0:
        btn = "\u2705 \u0412\u0441\u0435 \u043c\u0435\u0441\u0442\u0430 \u0437\u0430\u043d\u044f\u0442\u044b"
    else:
        btn = f"\u270b \u041e\u0442\u043a\u043b\u0438\u043a\u043d\u0443\u0442\u044c\u0441\u044f ({spots_taken}/{total_spots})"
    return {"inline_keyboard": [[{"text": btn, "callback_data": f"apply_shift:{req_id}"}]]}


def admin_confirm_kb(req_id: str, worker_id: int) -> dict:
    return {"inline_keyboard": [[
        {"text": "\u2705 \u041f\u0440\u0438\u043d\u044f\u0442\u044c", "callback_data": f"confirm:{req_id}:{worker_id}"},
        {"text": "\u274c \u041e\u0442\u043a\u043b\u043e\u043d\u0438\u0442\u044c", "callback_data": f"reject:{req_id}:{worker_id}"}
    ]]}


def main_menu_kb() -> dict:
    return {"keyboard": [
        [{"text": "\U0001f7e2 Начать смену"}, {"text": "\U0001f534 Завершить смену"}],
        [{"text": "\U0001f4e6 Склад: начать"}, {"text": "\U0001f4e6 Склад: завершить"}],
        [{"text": "\U0001f4b0 Зарплата"}, {"text": "\U0001f464 Мой кабинет"}],
        [{"text": "\U0001f4ca Премии/Штрафы"}, {"text": "\u21a9\ufe0f Отменить"}],
        [{"text": "\U0001f4c5 Моё расписание"}],
    ], "resize_keyboard": True}


def location_kb(prompt: str) -> dict:
    return {"keyboard": [
        [{"text": prompt, "request_location": True}],
    ], "resize_keyboard": True, "one_time_keyboard": True}


WORKPLACE_POLICIES = (
    "\U0001f4d1 <b>ПРАВИЛА ВНУТРЕННЕГО ТРУДОВОГО РАСПОРЯДКА</b>\n"
    "\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\n\n"
    "<b>I. РАБОЧЕЕ ВРЕМЯ И ДИСЦИПЛИНА</b>\n"
    "1.1. Сотрудник обязан соблюдать установленный график работы. Опоздания и неявки без уважительной причины являются нарушением трудовой дисциплины.\n"
    "1.2. Начало и окончание рабочей смены фиксируются исключительно через систему учёта (данный бот).\n"
    "1.3. Сотрудник обязан выполнять распоряжения непосредственного руководителя.\n\n"
    "<b>II. МАТЕРИАЛЬНАЯ ОТВЕТСТВЕННОСТЬ</b>\n"
    "2.1. Сотрудник несёт полную материальную ответственность за вверенное имущество, оборудование и инструменты.\n"
    "2.2. О любых поломках, неисправностях или повреждениях необходимо незамедлительно уведомить руководителя.\n"
    "2.3. Ущерб, причинённый по вине сотрудника, подлежит возмещению в установленном порядке.\n\n"
    "<b>III. ВНЕШНИЙ ВИД И ПОВЕДЕНИЕ</b>\n"
    "3.1. Сотрудник обязан поддерживать опрятный внешний вид, соответствующий стандартам компании.\n"
    "3.2. На рабочем месте соблюдать этику делового общения, вежливо относиться к коллегам и клиентам.\n\n"
    "<b>IV. БЕЗОПАСНОСТЬ И ОХРАНА ТРУДА</b>\n"
    "4.1. Соблюдать правила техники безопасности и охраны труда.\n"
    "4.2. Содержать рабочее место в чистоте и порядке.\n"
    "4.3. Использовать средства индивидуальной защиты (при необходимости).\n"
    "4.4. Категорически запрещается находиться на рабочем месте в состоянии алкогольного, наркотического или иного токсического опьянения. Нарушение данного пункта влечёт немедленное отстранение от работы и дисциплинарное взыскание вплоть до увольнения.\n\n"
    "<b>V. КОНФИДЕНЦИАЛЬНОСТЬ</b>\n"
    "5.1. Не разглашать коммерческую тайну и внутреннюю информацию компании третьим лицам.\n\n"
    "<b>VI. УЧ\u0401Т РАБОЧЕГО ВРЕМЕНИ</b>\n"
    "6.1. При начале и окончании смены отправлять геолокацию для подтверждения присутствия.\n"
    "6.2. Заработная плата рассчитывается на основании фактически отработанных часов.\n"
    "6.3. Отключение таймера рабочей смены должно производиться строго на рабочем месте в момент фактического окончания работы. Отключение таймера не вовремя или находясь вне рабочего места является нарушением трудовой дисциплины и влечёт наложение штрафа.\n\n"
    "<b>VII. ПРЕМИИ И ВЗЫСКАНИЯ</b>\n"
    "7.1. За добросовестное выполнение обязанностей могут быть назначены премии.\n"
    "7.2. За нарушение настоящих правил могут быть применены дисциплинарные взыскания и штрафы.\n\n"
    "\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\n"
    "Подтвердите ознакомление с правилами внутреннего трудового распорядка:"
)


def agreement_kb() -> dict:
    return {"keyboard": [
        [{"text": "\u2705 Согласен"}, {"text": "\u274c Не согласен"}],
    ], "resize_keyboard": True, "one_time_keyboard": True}


ADMIN_IDS = {742587575, 64408195}
SQM_IDS = {904273869, 5955218562, 742587575}
DRIVER_IDS = {748721414, 742587575}
SQM_ONLY_IDS = {904273869, 5955218562}


def is_admin(tg_id: int) -> bool:
    return tg_id in ADMIN_IDS


def is_sqm_worker(tg_id: int) -> bool:
    return tg_id in SQM_IDS


def admin_menu_kb() -> dict:
    return {"keyboard": [
        [{"text": "\U0001f7e2 Начать смену"}, {"text": "\U0001f534 Завершить смену"}],
        [{"text": "\U0001f4b0 Зарплата"}, {"text": "\U0001f464 Мой кабинет"}],
        [{"text": "\U0001f4ca Премии/Штрафы"}, {"text": "\u21a9\ufe0f Отменить"}],
        [{"text": "\U0001f4c5 Моё расписание"}],
        [{"text": "\U0001f6e0 Сотрудники"}, {"text": "\U0001f6e0 Начислить"}, {"text": "\U0001f6e0 Уволить"}],
        [{"text": "\U0001f4e8 Личное сообщение"}, {"text": "\U0001f465 Набор на смену"}],
    ], "resize_keyboard": True}


def is_driver(tg_id: int) -> bool:
    return tg_id in DRIVER_IDS


def sqm_menu_kb(tg_id: int) -> dict:
    if tg_id in SQM_ONLY_IDS:
        base = [
            [{"text": "\U0001f4e6 Склад: начать"}, {"text": "\U0001f4e6 Склад: завершить"}],
            [{"text": "\U0001f3d5 Монтаж шатров"}, {"text": "\U0001f3e0 Монтаж полов"}],
            [{"text": "\U0001f4b0 Зарплата"}, {"text": "\U0001f464 Мой кабинет"}],
            [{"text": "\U0001f4ca Премии/Штрафы"}, {"text": "\u21a9\ufe0f Отменить"}],
        [{"text": "\U0001f4c5 Моё расписание"}],
        ]
    else:
        base = [
            [{"text": "\U0001f7e2 Начать смену"}, {"text": "\U0001f534 Завершить смену"}],
            [{"text": "\U0001f4e6 Склад: начать"}, {"text": "\U0001f4e6 Склад: завершить"}],
            [{"text": "\U0001f4b0 Зарплата"}, {"text": "\U0001f464 Мой кабинет"}],
            [{"text": "\U0001f4ca Премии/Штрафы"}, {"text": "\u21a9\ufe0f Отменить"}],
        [{"text": "\U0001f4c5 Моё расписание"}],
            [{"text": "\U0001f3d5 Монтаж шатров"}, {"text": "\U0001f3e0 Монтаж полов"}],
        ]
    if is_driver(tg_id):
        base.append([{"text": "\U0001f697 Водитель: начать"}, {"text": "\U0001f697 Водитель: завершить"}])
    if is_admin(tg_id):
        base.append([{"text": "\U0001f6e0 Сотрудники"}, {"text": "\U0001f6e0 Начислить"}, {"text": "\U0001f6e0 Уволить"}])
        base.append([{"text": "\U0001f4e8 Личное сообщение"}, {"text": "\U0001f465 Набор на смену"}])
        base.append([{"text": "\U0001f4e2 Рассылка"}, {"text": "\U0001f4cb Отчёт"}, {"text": "\u2699\ufe0f Изм. ставку"}, {"text": "\U0001f4b3 Аванс"}, {"text": "\U0001f4c5 Расписание"}])
    return {"keyboard": base, "resize_keyboard": True}


def get_kb(tg_id: int) -> dict:
    if is_sqm_worker(tg_id) or is_driver(tg_id):
        return sqm_menu_kb(tg_id)
    if is_admin(tg_id):
        return admin_menu_kb()
    return main_menu_kb()


async def get_employee(redis, ns: str, tg_id: int) -> dict | None:
    raw = await redis.get(f"{ns}:employee:{tg_id}")
    return json.loads(raw) if raw else None


async def save_employee(redis, ns: str, tg_id: int, data: dict):
    await redis.set(f"{ns}:employee:{tg_id}", json.dumps(data, ensure_ascii=False))
    await redis.sadd(f"{ns}:employees_index", str(tg_id))


async def get_session(redis, ns: str, tg_id: int) -> dict | None:
    raw = await redis.get(f"{ns}:session:{tg_id}")
    return json.loads(raw) if raw else None


async def save_session(redis, ns: str, tg_id: int, data: dict | None):
    key = f"{ns}:session:{tg_id}"
    if data is None:
        await redis.delete(key)
    else:
        await redis.set(key, json.dumps(data, ensure_ascii=False))


async def get_shifts(redis, ns: str, tg_id: int) -> list:
    raw = await redis.get(f"{ns}:shifts:{tg_id}")
    return json.loads(raw) if raw else []


async def save_shifts(redis, ns: str, tg_id: int, shifts: list):
    await redis.set(f"{ns}:shifts:{tg_id}", json.dumps(shifts, ensure_ascii=False))


async def get_bonuses(redis, ns: str, tg_id: int) -> list:
    raw = await redis.get(f"{ns}:bonuses:{tg_id}")
    return json.loads(raw) if raw else []


async def save_bonuses(redis, ns: str, tg_id: int, bonuses: list):
    await redis.set(f"{ns}:bonuses:{tg_id}", json.dumps(bonuses, ensure_ascii=False))


import math


async def get_driver_shifts(redis, ns: str, tg_id: int) -> list:
    raw = await redis.get(f"{ns}:driver_shifts:{tg_id}")
    return json.loads(raw) if raw else []


async def save_driver_shifts(redis, ns: str, tg_id: int, shifts: list):
    await redis.set(f"{ns}:driver_shifts:{tg_id}", json.dumps(shifts, ensure_ascii=False))


async def get_schedule(redis, ns: str, tg_id: int) -> list:
    raw = await redis.get(f"{ns}:schedule:{tg_id}")
    return json.loads(raw) if raw else []


async def save_schedule(redis, ns: str, tg_id: int, schedule: list):
    await redis.set(f"{ns}:schedule:{tg_id}", json.dumps(schedule, ensure_ascii=False))


async def get_advances(redis, ns: str, tg_id: int) -> list:
    raw = await redis.get(f"{ns}:advances:{tg_id}")
    return json.loads(raw) if raw else []


async def save_advances(redis, ns: str, tg_id: int, advances: list):
    await redis.set(f"{ns}:advances:{tg_id}", json.dumps(advances, ensure_ascii=False))


async def get_sqm_jobs(redis, ns: str, tg_id: int) -> list:
    raw = await redis.get(f"{ns}:sqm_jobs:{tg_id}")
    return json.loads(raw) if raw else []


async def save_sqm_jobs(redis, ns: str, tg_id: int, jobs: list):
    await redis.set(f"{ns}:sqm_jobs:{tg_id}", json.dumps(jobs, ensure_ascii=False))


async def get_all_employee_ids(redis, ns: str) -> list[str]:
    members = await redis.smembers(f"{ns}:employees_index")
    return [m if isinstance(m, str) else m.decode() for m in members]


async def get_shift_request(redis, ns: str, req_id: str) -> dict | None:
    raw = await redis.get(f"{ns}:shift_req:{req_id}")
    return json.loads(raw) if raw else None


async def save_shift_request(redis, ns: str, req_id: str, data: dict | None):
    key = f"{ns}:shift_req:{req_id}"
    if data is None:
        await redis.delete(key)
    else:
        await redis.set(key, json.dumps(data, ensure_ascii=False), ex=86400 * 7)


# ─────────────────
# Bot logic
# ─────────────────────────────────────────────────
async def handle_registration(chat_id: int, tg_id: int, text: str, session: dict | None, redis, ns: str):
    """Handle the multi-step registration flow."""
    logger.info("STEPLOG START register")
    if session and session.get("state") == "awaiting_name":
        if len(text) < 3:
            await send_msg(chat_id, "\u274c Введите полное ФИО (минимум 3 символа):")
            return True
        await save_session(redis, ns, tg_id, {"state": "awaiting_rate", "name": text})
        await send_msg(chat_id, f"\u2705 <b>{text}</b>\n\nВведите вашу <b>почасовую ставку</b> (основная, руб/час):")
        return True

    if session and session.get("state") == "awaiting_rate":
        try:
            rate = float(text.replace(",", "."))
            if rate <= 0:
                raise ValueError("Rate must be positive")
        except ValueError:
            await send_msg(chat_id, "\u274c Введите корректное число (например, 500 или 1200.50):")
            return True
        await save_session(redis, ns, tg_id, {"state": "awaiting_warehouse_rate", "name": session["name"], "rate": rate})
        await send_msg(chat_id, f"\u2705 Основная ставка: <b>{rate} руб/час</b>\n\nТеперь введите <b>складскую ставку</b> (руб/час):")
        return True

    if session and session.get("state") == "awaiting_warehouse_rate":
        try:
            wrate = float(text.replace(",", "."))
            if wrate <= 0:
                raise ValueError("Rate must be positive")
        except ValueError:
            await send_msg(chat_id, "\u274c Введите корректное число:")
            return True
        await save_session(redis, ns, tg_id, {"state": "awaiting_agreement", "name": session["name"], "rate": session["rate"], "warehouse_rate": wrate})
        await send_msg(chat_id, WORKPLACE_POLICIES, agreement_kb())
        return True

    if session and session.get("state") == "awaiting_agreement":
        if "Согласен" in text:
            employee = {
                "name": session["name"],
                "hourly_rate": session["rate"],
                "warehouse_rate": session.get("warehouse_rate", session["rate"]),
                "registered_at": datetime.now(timezone.utc).isoformat(),
                "tg_id": tg_id,
                "policies_accepted": True,
                "policies_accepted_at": datetime.now(timezone.utc).isoformat(),
            }
            await save_employee(redis, ns, tg_id, employee)
            await save_session(redis, ns, tg_id, None)
            await send_msg(
                chat_id,
                f"\U0001f389 <b>Регистрация завершена!</b>\n\n"
                f"\U0001f464 {employee['name']}\n"
                f"\U0001f4b5 Ставка: {session['rate']} руб/час\n"
                f"\u2705 Правила приняты\n\n"
                f"Используйте кнопки ниже для работы.",
                get_kb(tg_id),
            )
            return True
        elif "Не согласен" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(
                chat_id,
                "\u274c Вы отклонили правила. Регистрация отменена.\n\n"
                "Для повторной попытки отправьте /start",
            )
            return True
        else:
            await send_msg(chat_id, "Нажмите <b>\u2705 Согласен</b> или <b>\u274c Не согласен</b>", agreement_kb())
            return True
    return False


async def handle_sqm_flow(chat_id: int, tg_id: int, text: str, session: dict | None, redis, ns: str) -> bool:
    """Handle per-m\u00b2 payment flow for tent and floor installation."""
    if not is_sqm_worker(tg_id) and not is_driver(tg_id):
        return False
    if "Монтаж шатров" in text and not (session and session.get("state", "").startswith("sqm_")):
        logger.info("STEPLOG START sqm_tent")
        await save_session(redis, ns, tg_id, {"state": "sqm_rate", "work_type": "tent"})
        await send_msg(chat_id, "\U0001f3d5 <b>Монтаж шатров</b>\n\nВведите <b>ставку за м\u00b2</b> (руб):")
        return True
    if "Монтаж полов" in text and not (session and session.get("state", "").startswith("sqm_")):
        logger.info("STEPLOG START sqm_floor")
        await save_session(redis, ns, tg_id, {"state": "sqm_rate", "work_type": "floor"})
        await send_msg(chat_id, "\U0001f3e0 <b>Монтаж полов</b>\n\nВведите <b>ставку за м\u00b2</b> (руб):")
        return True
    if not session or not (session.get("state", "").startswith("sqm_") or session.get("state", "").startswith("awaiting_driver") or session.get("state", "") == "on_driver_shift"):
        return False
    state = session["state"]
    if state == "awaiting_driver_rate":
        try:
            d_rate = float(text.replace(",", "."))
            if d_rate <= 0:
                raise ValueError
        except ValueError:
            await send_msg(chat_id, "\u274c Введите корректное число (например: 300):")
            return True
        await save_session(redis, ns, tg_id, {"state": "on_driver_shift", "start_time": datetime.now(timezone.utc).isoformat(), "driver_rate": d_rate})
        await send_msg(chat_id, f"\U0001f697 <b>Водительская смена начата!</b>\n\U0001f4b5 Ставка: {d_rate} руб/ч\n\nНажмите <b>\U0001f697 Водитель: завершить</b> когда закончите.", get_kb(tg_id))
        return True
    if state == "sqm_rate":
        try:
            rate = float(text.replace(",", "."))
            if rate <= 0:
                raise ValueError
        except ValueError:
            await send_msg(chat_id, "\u274c Введите корректное число (например: 70):")
            return True
        await save_session(redis, ns, tg_id, {**session, "state": "sqm_volume", "sqm_rate": rate})
        await send_msg(chat_id, f"\u2705 Ставка: <b>{rate} руб/м\u00b2</b>\n\nВведите <b>объём работы</b> (м\u00b2):")
        return True
    if state == "sqm_volume":
        try:
            volume = float(text.replace(",", "."))
            if volume <= 0:
                raise ValueError
        except ValueError:
            await send_msg(chat_id, "\u274c Введите корректное число (например: 25):")
            return True
        rate = session["sqm_rate"]
        work_type = session["work_type"]
        earned = round(rate * volume, 2)
        label = "Монтаж шатров" if work_type == "tent" else "Монтаж полов"
        icon = "\U0001f3d5" if work_type == "tent" else "\U0001f3e0"
        job = {"type": work_type, "rate_per_sqm": rate, "volume_sqm": volume, "earned": earned, "date": datetime.now(timezone.utc).isoformat()}
        jobs = await get_sqm_jobs(redis, ns, tg_id)
        jobs.append(job)
        await save_sqm_jobs(redis, ns, tg_id, jobs)
        await save_session(redis, ns, tg_id, None)
        await send_msg(chat_id, f"{icon} <b>{label} \u2014 записано!</b>\n\n\U0001f4d0 Объём: <b>{volume} м\u00b2</b>\n\U0001f4b5 Ставка: <b>{rate} руб/м\u00b2</b>\n\U0001f4b0 Заработано: <b>{earned} руб</b>", get_kb(tg_id))
        return True
    return False


async def handle_location(chat_id: int, tg_id: int, loc: dict, session: dict, emp: dict, redis, ns: str):
    """Handle geolocation messages for shift start/end."""
    logger.info("STEPLOG START geolocation")
    lat, lon = loc["latitude"], loc["longitude"]
    now = datetime.now(timezone.utc).isoformat()

    if session.get("state") == "awaiting_warehouse_start_loc":
        await save_session(redis, ns, tg_id, {
            "state": "on_warehouse_shift",
            "start_time": now, "start_lat": lat, "start_lon": lon,
        })
        await send_msg(chat_id, f"\U0001f4e6 <b>Складская смена начата!</b>\n\U0001f4cd {lat:.5f}, {lon:.5f}", get_kb(tg_id))
        return True

    if session.get("state") == "awaiting_warehouse_end_loc":
        start_time = datetime.fromisoformat(session["start_time"])
        end_time = datetime.fromisoformat(now)
        hours_rounded = round((end_time - start_time).total_seconds() / 3600, 2)
        wrate = emp.get("warehouse_rate", emp["hourly_rate"])
        earned = round(hours_rounded * wrate, 2)
        shift = {
            "start_time": session["start_time"], "end_time": now,
            "start_lat": session["start_lat"], "start_lon": session["start_lon"],
            "end_lat": lat, "end_lon": lon,
            "hours": hours_rounded, "earned": earned, "type": "warehouse",
        }
        shifts = await get_shifts(redis, ns, tg_id)
        shifts.append(shift)
        await save_shifts(redis, ns, tg_id, shifts)
        await save_session(redis, ns, tg_id, None)
        await send_msg(chat_id, f"\U0001f4e6 <b>Складская смена завершена!</b>\n\n\U0001f552 {hours_rounded} ч\n\U0001f4b0 {earned} руб ({wrate} руб/ч)", get_kb(tg_id))
        return True

    if session.get("state") == "awaiting_start_location":
        await save_session(redis, ns, tg_id, {
            "state": "on_shift",
            "start_time": now,
            "start_lat": lat,
            "start_lon": lon,
        })
        await send_msg(
            chat_id,
            f"\u2705 <b>Смена начата!</b>\n"
            f"\U0001f4cd Локация: {lat:.5f}, {lon:.5f}\n"
            f"\U0001f552 Время: {datetime.fromisoformat(now).strftime('%H:%M %d.%m.%Y')}\n\n"
            f"Хорошего рабочего дня! Нажмите \"\U0001f534 Завершить смену\" когда закончите.",
            get_kb(tg_id),
        )
        return True

    if session.get("state") == "awaiting_end_location":
        start_time = datetime.fromisoformat(session["start_time"])
        end_time = datetime.fromisoformat(now)
        hours_rounded = round((end_time - start_time).total_seconds() / 3600, 2)
        earned = round(hours_rounded * emp["hourly_rate"], 2)

        shift = {
            "start_time": session["start_time"], "end_time": now,
            "start_lat": session["start_lat"], "start_lon": session["start_lon"],
            "end_lat": lat, "end_lon": lon,
            "hours": hours_rounded, "earned": earned,
        }
        shifts = await get_shifts(redis, ns, tg_id)
        shifts.append(shift)
        await save_shifts(redis, ns, tg_id, shifts)
        await save_session(redis, ns, tg_id, None)

        await send_msg(
            chat_id,
            f"\U0001f6d1 <b>Смена завершена!</b>\n\n"
            f"\U0001f552 Отработано: <b>{hours_rounded} ч</b>\n"
            f"\U0001f4b0 Заработано: <b>{earned} руб</b>\n"
            f"\U0001f4cd Локация: {lat:.5f}, {lon:.5f}",
            get_kb(tg_id),
        )
        return True
    return False


async def handle_command(chat_id: int, tg_id: int, text: str, session: dict | None, emp: dict, redis, ns: str):
    """Handle menu button commands for registered employees."""
    if "Начать смену" in text:
        if session and session.get("state") == "on_shift":
            await send_msg(chat_id, "\u26a0\ufe0f У вас уже открыта смена! Сначала завершите текущую.")
            return True
        await save_session(redis, ns, tg_id, {"state": "awaiting_start_location"})
        await send_msg(chat_id, "\U0001f4cd Отправьте вашу <b>геолокацию</b> для начала смены:", location_kb("\U0001f4cd Отправить геолокацию"))
        return True

    if "Завершить смену" in text:
        if not session or session.get("state") != "on_shift":
            await send_msg(chat_id, "\u26a0\ufe0f У вас нет открытой смены. Сначала начните смену.", main_menu_kb())
            return True
        await save_session(redis, ns, tg_id, {**session, "state": "awaiting_end_location"})
        await send_msg(chat_id, "\U0001f4cd Отправьте вашу <b>геолокацию</b> для завершения смены:", location_kb("\U0001f4cd Отправить геолокацию"))
        return True

    if "Водитель: начать" in text and is_driver(tg_id):
        if session and session.get("state") == "on_driver_shift":
            await send_msg(chat_id, "\u26a0\ufe0f Водительская смена уже открыта!")
            return True
        await save_session(redis, ns, tg_id, {"state": "awaiting_driver_rate"})
        await send_msg(chat_id, "\U0001f697 <b>Водитель</b>\n\nВведите <b>ставку водителя</b> (руб/час):")
        return True

    if "Водитель: завершить" in text and is_driver(tg_id):
        if not session or session.get("state") != "on_driver_shift":
            await send_msg(chat_id, "\u26a0\ufe0f Нет открытой водительской смены.", get_kb(tg_id))
            return True
        now_dt = datetime.now(timezone.utc)
        start_dt = datetime.fromisoformat(session["start_time"])
        raw_h = (now_dt - start_dt).total_seconds() / 3600
        rounded_h = max(1, math.ceil(raw_h))
        d_rate = session["driver_rate"]
        earned = round(rounded_h * d_rate, 2)
        shift = {"start_time": session["start_time"], "end_time": now_dt.isoformat(), "raw_hours": round(raw_h, 2), "hours": rounded_h, "rate": d_rate, "earned": earned, "date": now_dt.isoformat()}
        d_shifts = await get_driver_shifts(redis, ns, tg_id)
        d_shifts.append(shift)
        await save_driver_shifts(redis, ns, tg_id, d_shifts)
        await save_session(redis, ns, tg_id, None)
        await send_msg(chat_id, f"\U0001f697 <b>Водительская смена завершена!</b>\n\n\U0001f552 Факт.: {round(raw_h, 2)} ч \u2192 Округлено: <b>{rounded_h} ч</b> (мин. 1ч)\n\U0001f4b5 {d_rate} руб/ч\n\U0001f4b0 <b>{earned} руб</b>", get_kb(tg_id))
        return True

    if "Склад: начать" in text:
        if session and session.get("state") == "on_warehouse_shift":
            await send_msg(chat_id, "\u26a0\ufe0f Складская смена уже открыта!")
            return True
        await save_session(redis, ns, tg_id, {"state": "awaiting_warehouse_start_loc"})
        await send_msg(chat_id, "\U0001f4e6 Отправьте <b>геолокацию</b> для начала складской смены:", location_kb("\U0001f4cd Отправить геолокацию"))
        return True

    if "Склад: завершить" in text:
        if not session or session.get("state") != "on_warehouse_shift":
            await send_msg(chat_id, "\u26a0\ufe0f Нет открытой складской смены.", get_kb(tg_id))
            return True
        await save_session(redis, ns, tg_id, {**session, "state": "awaiting_warehouse_end_loc"})
        await send_msg(chat_id, "\U0001f4e6 Отправьте <b>геолокацию</b> для завершения складской смены:", location_kb("\U0001f4cd Отправить геолокацию"))
        return True

    if "Моё расписание" in text:
        logger.info("STEPLOG START schedule")
        schedule = await get_schedule(redis, ns, tg_id)
        today = datetime.now(timezone.utc).date()
        upcoming = [s for s in schedule if datetime.fromisoformat(s["date"]).date() >= today]
        upcoming.sort(key=lambda x: x["date"])
        if not upcoming:
            await send_msg(chat_id, "\U0001f4c5 <b>Назначенных смен нет.</b>\nРасписание пусто.", get_kb(tg_id))
            return True
        lines = "\U0001f4c5 <b>Моё расписание</b>\n\n"
        for s in upcoming[:10]:
            dt = datetime.fromisoformat(s["date"]).strftime("%d.%m.%Y")
            time_str = s.get("time", "-")
            lines += f"\U0001f552 <b>{dt}</b> \u2014 {time_str}\n"
        await send_msg(chat_id, lines, get_kb(tg_id))
        return True

    if "Зарплата" in text:
        await cmd_salary(chat_id, tg_id, emp, redis, ns)
        return True

    if "Отменить" in text:
        await cmd_undo(chat_id, tg_id, redis, ns)
        return True

    if "Мой кабинет" in text:
        await cmd_profile(chat_id, tg_id, emp, session, redis, ns)
        return True

    if "Премии" in text or "Штрафы" in text:
        await cmd_bonuses(chat_id, tg_id, redis, ns)
        return True

    return False


async def cmd_salary(chat_id: int, tg_id: int, emp: dict, redis, ns: str):
    """Show salary calculation for the current month."""
    logger.info("STEPLOG START salary")
    shifts = await get_shifts(redis, ns, tg_id)
    bonuses = await get_bonuses(redis, ns, tg_id)
    now = datetime.now(timezone.utc)
    month_shifts = [s for s in shifts if datetime.fromisoformat(s["start_time"]).month == now.month and datetime.fromisoformat(s["start_time"]).year == now.year]
    total_hours = sum(s["hours"] for s in month_shifts)
    base_salary = round(total_hours * emp["hourly_rate"], 2)
    month_bonuses = [b for b in bonuses if datetime.fromisoformat(b["date"]).month == now.month and datetime.fromisoformat(b["date"]).year == now.year]
    total_bonuses = sum(b["amount"] for b in month_bonuses if b["type"] == "bonus")
    total_penalties = sum(b["amount"] for b in month_bonuses if b["type"] == "penalty")
    sqm_jobs = await get_sqm_jobs(redis, ns, tg_id)
    month_sqm = [j for j in sqm_jobs if datetime.fromisoformat(j["date"]).month == now.month and datetime.fromisoformat(j["date"]).year == now.year]
    sqm_total = round(sum(j["earned"] for j in month_sqm), 2)
    d_shifts_all = await get_driver_shifts(redis, ns, tg_id)
    month_drv = [d for d in d_shifts_all if datetime.fromisoformat(d["date"]).month == now.month and datetime.fromisoformat(d["date"]).year == now.year]
    driver_total = round(sum(d["earned"] for d in month_drv), 2)
    advances_all = await get_advances(redis, ns, tg_id)
    month_adv = round(sum(a["amount"] for a in advances_all if datetime.fromisoformat(a["date"]).month == now.month and datetime.fromisoformat(a["date"]).year == now.year), 2)
    total = round(base_salary + sqm_total + driver_total + total_bonuses - total_penalties - month_adv, 2)
    sqm_line = f"\U0001f4d0 Монтаж (м\u00b2): <b>{sqm_total} руб</b>\n" if sqm_total > 0 else ""
    drv_line = f"\U0001f697 Водитель: <b>{driver_total} руб</b>\n" if driver_total > 0 else ""
    adv_line = f"\U0001f4b3 Аванс: <b>-{month_adv} руб</b>\n" if month_adv > 0 else ""
    await send_msg(
        chat_id,
        f"\U0001f4b0 <b>Зарплата за {now.strftime('%B %Y')}</b>\n\n"
        f"\U0001f552 Часы: <b>{round(total_hours, 2)} ч</b>\n"
        f"\U0001f4b5 Ставка: {emp['hourly_rate']} руб/час\n"
        f"\U0001f4b2 Базовая: <b>{base_salary} руб</b>\n"
        f"{sqm_line}"
        f"{drv_line}"
        f"{adv_line}"
        f"\U0001f381 Премии: <b>+{total_bonuses} руб</b>\n"
        f"\u26a0\ufe0f Штрафы: <b>-{total_penalties} руб</b>\n"
        f"\n\U0001f4b0 <b>Итого: {total} руб</b>",
        get_kb(tg_id),
    )


async def cmd_profile(chat_id: int, tg_id: int, emp: dict, session: dict | None, redis, ns: str):
    """Show personal profile and recent shifts."""
    logger.info("STEPLOG START profile")
    shifts = await get_shifts(redis, ns, tg_id)
    recent = shifts[-5:] if shifts else []
    status = "\U0001f7e2 На смене" if (session and session.get("state") == "on_shift") else "\u26aa Не на смене"
    shifts_text = ""
    for s in reversed(recent):
        st = datetime.fromisoformat(s["start_time"]).strftime("%d.%m %H:%M")
        shifts_text += f"  \u2022 {st} \u2014 {s['hours']} ч \u2014 {s['earned']} руб\n"
    if not shifts_text:
        shifts_text = "  Нет смен\n"
    await send_msg(
        chat_id,
        f"\U0001f464 <b>Личный кабинет</b>\n\n"
        f"\U0001f4cb ФИО: <b>{emp['name']}</b>\n"
        f"\U0001f4b5 Ставка: {emp['hourly_rate']} руб/час\n"
        f"\U0001f4ca Статус: {status}\n"
        f"\U0001f552 Всего смен: {len(shifts)}\n\n"
        f"\U0001f4c5 <b>Последние смены:</b>\n{shifts_text}",
        get_kb(tg_id),
    )


async def cmd_undo(chat_id: int, tg_id: int, redis, ns: str):
    """Undo: cancel active session OR remove last recorded action."""
    logger.info("STEPLOG START undo")
    session = await get_session(redis, ns, tg_id)
    # 1. If there's any active session, cancel it
    if session:
        state = session.get("state", "")
        if state == "on_shift":
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "\u21a9\ufe0f <b>Отменено:</b> основная смена сброшена", get_kb(tg_id))
            return
        if state == "on_warehouse_shift":
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "\u21a9\ufe0f <b>Отменено:</b> складская смена сброшена", get_kb(tg_id))
            return
        if state == "on_driver_shift":
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "\u21a9\ufe0f <b>Отменено:</b> водительская смена сброшена", get_kb(tg_id))
            return
        if state.startswith("awaiting_") or state.startswith("sqm_") or state.startswith("admin_"):
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "\u21a9\ufe0f <b>Отменено:</b> текущая операция отменена", get_kb(tg_id))
            return
        # Any other session state
        await save_session(redis, ns, tg_id, None)
        await send_msg(chat_id, "\u21a9\ufe0f <b>Отменено:</b> сессия сброшена", get_kb(tg_id))
        return
    # 2. No active session — remove last recorded action
    candidates = []
    shifts = await get_shifts(redis, ns, tg_id)
    if shifts:
        last = shifts[-1]
        dt = last.get("end_time") or last.get("start_time", "")
        stype = "Склад" if last.get("type") == "warehouse" else "Смена"
        candidates.append((dt, "shift", f"{stype}: {last.get('hours', 0)} ч, {last.get('earned', 0)} руб"))
    sqm = await get_sqm_jobs(redis, ns, tg_id)
    if sqm:
        last = sqm[-1]
        label = "Шатры" if last.get("type") == "tent" else "Полы"
        candidates.append((last.get("date", ""), "sqm", f"Монтаж {label}: {last.get('volume_sqm', 0)} м\u00b2, {last.get('earned', 0)} руб"))
    d_shifts = await get_driver_shifts(redis, ns, tg_id)
    if d_shifts:
        last = d_shifts[-1]
        candidates.append((last.get("date", ""), "driver", f"Водитель: {last.get('hours', 0)} ч, {last.get('earned', 0)} руб"))
    if not candidates:
        await send_msg(chat_id, "\u274c Нет действий для отмены.", get_kb(tg_id))
        return
    candidates.sort(key=lambda x: x[0], reverse=True)
    latest_type = candidates[0][1]
    latest_desc = candidates[0][2]
    if latest_type == "shift":
        shifts.pop()
        await save_shifts(redis, ns, tg_id, shifts)
    elif latest_type == "sqm":
        sqm.pop()
        await save_sqm_jobs(redis, ns, tg_id, sqm)
    elif latest_type == "driver":
        d_shifts.pop()
        await save_driver_shifts(redis, ns, tg_id, d_shifts)
    await send_msg(chat_id, f"\u21a9\ufe0f <b>Отменено:</b>\n{latest_desc}", get_kb(tg_id))


async def cmd_bonuses(chat_id: int, tg_id: int, redis, ns: str):
    """Show bonuses and penalties list."""
    logger.info("STEPLOG START bonuses")
    bonuses = await get_bonuses(redis, ns, tg_id)
    if not bonuses:
        await send_msg(chat_id, "\U0001f4ca У вас пока нет премий и штрафов.", main_menu_kb())
        return
    lines = ""
    for b in reversed(bonuses[-10:]):
        icon = "\U0001f381" if b["type"] == "bonus" else "\u26a0\ufe0f"
        sign = "+" if b["type"] == "bonus" else "-"
        dt = datetime.fromisoformat(b["date"]).strftime("%d.%m.%Y")
        lines += f"  {icon} {dt}: <b>{sign}{b['amount']} руб</b> \u2014 {b['reason']}\n"
    await send_msg(chat_id, f"\U0001f4ca <b>Премии и штрафы</b>\n\n{lines}", main_menu_kb())


async def handle_admin_cmd(chat_id: int, tg_id: int, text: str, session: dict | None, redis, ns: str) -> bool:
    """Handle admin bot commands and multi-step flows."""
    import re
    if not is_admin(tg_id):
        return False

    if "Отчёт" in text and not (session and session.get("state", "").startswith("admin_")):
        logger.info("STEPLOG START admin_report")
        now = datetime.now(timezone.utc)
        ids = await get_all_employee_ids(redis, ns)
        if not ids:
            await send_msg(chat_id, "\U0001f4cb Нет сотрудников.", admin_menu_kb())
            return True
        total_payout = 0
        lines = f"\U0001f4cb <b>Ведомость за {now.strftime('%B %Y')}</b>\n"
        lines += "\u2500" * 28 + "\n"
        for eid in ids:
            emp = await get_employee(redis, ns, int(eid))
            if not emp:
                continue
            shifts = await get_shifts(redis, ns, int(eid))
            month_shifts = [s for s in shifts if datetime.fromisoformat(s["start_time"]).month == now.month and datetime.fromisoformat(s["start_time"]).year == now.year]
            total_h = sum(s["hours"] for s in month_shifts)
            base = round(total_h * emp["hourly_rate"], 2)
            sqm_j = await get_sqm_jobs(redis, ns, int(eid))
            month_sqm = [j for j in sqm_j if datetime.fromisoformat(j["date"]).month == now.month and datetime.fromisoformat(j["date"]).year == now.year]
            sqm_earn = round(sum(j["earned"] for j in month_sqm), 2)
            d_sh = await get_driver_shifts(redis, ns, int(eid))
            month_drv = [d for d in d_sh if datetime.fromisoformat(d["date"]).month == now.month and datetime.fromisoformat(d["date"]).year == now.year]
            drv_earn = round(sum(d["earned"] for d in month_drv), 2)
            bn = await get_bonuses(redis, ns, int(eid))
            month_bn = [b for b in bn if datetime.fromisoformat(b["date"]).month == now.month and datetime.fromisoformat(b["date"]).year == now.year]
            bonus_s = sum(b["amount"] for b in month_bn if b["type"] == "bonus")
            penalty_s = sum(b["amount"] for b in month_bn if b["type"] == "penalty")
            emp_adv = await get_advances(redis, ns, int(eid))
            month_adv_emp = round(sum(a["amount"] for a in emp_adv if datetime.fromisoformat(a["date"]).month == now.month and datetime.fromisoformat(a["date"]).year == now.year), 2)
            total_emp = round(base + sqm_earn + drv_earn + bonus_s - penalty_s - month_adv_emp, 2)
            total_payout += total_emp
            extras = []
            if sqm_earn > 0:
                extras.append(f"\U0001f4d0{sqm_earn}р")
            if drv_earn > 0:
                extras.append(f"\U0001f697{drv_earn}р")
            if bonus_s > 0:
                extras.append(f"\U0001f381+{bonus_s}р")
            if penalty_s > 0:
                extras.append(f"\u26a0\ufe0f-{penalty_s}р")
            if month_adv_emp > 0:
                extras.append(f"\U0001f4b3-{month_adv_emp}р")
            extra_str = "  " + " ".join(extras) if extras else ""
            lines += f"\u2022 <b>{emp['name']}</b>\n   {round(total_h, 1)}ч \u00d7 {emp['hourly_rate']}р = {base}р{extra_str}\n   \U0001f4b0 <b>{total_emp} руб</b>\n"
        lines += "\u2500" * 28 + "\n"
        lines += f"\U0001f4b3 <b>ИТОГО К ВЫПЛАТЕ: {total_payout} руб</b>"
        await send_msg(chat_id, lines, admin_menu_kb())
        return True

    if "Изм. ставку" in text and not (session and session.get("state", "").startswith("admin_")):
        logger.info("STEPLOG START admin_edit_rate")
        ids = await get_all_employee_ids(redis, ns)
        if not ids:
            await send_msg(chat_id, "\u2699\ufe0f Нет сотрудников.", admin_menu_kb())
            return True
        btns = []
        for eid in ids:
            emp = await get_employee(redis, ns, int(eid))
            if emp:
                btns.append([{"text": f"{emp['name']} (ID: {eid})"}])
        btns.append([{"text": "\u274c Отмена"}])
        await save_session(redis, ns, tg_id, {"state": "admin_edit_rate_pick"})
        await send_msg(chat_id, "\u2699\ufe0f <b>Изменить ставку</b>\n\nВыберите сотрудника:", {"keyboard": btns, "resize_keyboard": True, "one_time_keyboard": True})
        return True

    if session and session.get("state") == "admin_edit_rate_pick":
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        import re
        m = re.search(r"ID:\s*(\d+)", text)
        if not m:
            await send_msg(chat_id, "Выберите из списка.")
            return True
        tid = int(m.group(1))
        emp = await get_employee(redis, ns, tid)
        if not emp:
            await send_msg(chat_id, "Не найден.", admin_menu_kb())
            return True
        await save_session(redis, ns, tg_id, {"state": "admin_edit_rate_type", "tid": tid, "tname": emp["name"], "emp": emp})
        await send_msg(
            chat_id,
            f"\u2699\ufe0f <b>{emp['name']}</b>\n"
            f"\U0001f4b5 Текущая почасовая: {emp['hourly_rate']} руб/ч\n"
            f"\U0001f4e6 Склад: {emp.get('warehouse_rate', '—')} руб/ч\n\n"
            f"Что изменить?",
            {"keyboard": [[{"text": "\U0001f4b5 Почасовую"}, {"text": "\U0001f4e6 Складскую"}], [{"text": "\u274c Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True},
        )
        return True

    if session and session.get("state") == "admin_edit_rate_type":
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        field = "hourly_rate" if "Почасовую" in text else "warehouse_rate"
        label = "почасовую" if field == "hourly_rate" else "складскую"
        await save_session(redis, ns, tg_id, {**session, "state": "admin_edit_rate_value", "field": field, "label": label})
        await send_msg(chat_id, f"Введите новую <b>{label} ставку</b> (руб/ч):")
        return True

    if session and session.get("state") == "admin_edit_rate_value":
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        try:
            new_rate = float(text.replace(",", "."))
            if new_rate < 0:
                raise ValueError
        except ValueError:
            await send_msg(chat_id, "\u274c Введите корректное число:")
            return True
        tid = session["tid"]
        field = session["field"]
        label = session["label"]
        tname = session["tname"]
        emp = await get_employee(redis, ns, tid)
        if not emp:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "\u274c Сотрудник не найден.", admin_menu_kb())
            return True
        old_rate = emp.get(field, 0)
        emp[field] = new_rate
        await save_employee(redis, ns, tid, emp)
        await save_session(redis, ns, tg_id, None)
        await send_msg(chat_id, f"\u2705 <b>{tname}</b>\n{label} ставка: {old_rate} \u2192 <b>{new_rate} руб/ч</b>", admin_menu_kb())
        try:
            await send_msg(tid, f"\u2699\ufe0f Ваша <b>{label} ставка</b> изменена:\n{old_rate} \u2192 <b>{new_rate} руб/ч</b>", get_kb(tid))
        except Exception:
            pass
        return True

    # Admin: personal message to specific employee
    if "Личное сообщение" in text and not (session and session.get("state", "").startswith("admin_")):
        logger.info("STEPLOG START admin_personal_msg")
        emp_ids = await get_all_employee_ids(redis, ns)
        emp_ids = [eid for eid in emp_ids if int(eid) != tg_id]
        if not emp_ids:
            await send_msg(chat_id, "\U0001f4e8 Нет сотрудников.", admin_menu_kb())
            return True
        lines_list = []
        for eid in emp_ids:
            e = await get_employee(redis, ns, int(eid))
            if e:
                lines_list.append(f"\u2022 {e['name']}")
        await save_session(redis, ns, tg_id, {"state": "admin_personal_pick"})
        await send_msg(
            chat_id,
            f"\U0001f4e8 <b>Личное сообщение</b>\n\nВведите имя сотрудника:\n\n" + "\n".join(lines_list),
            {"keyboard": [[{"text": "\u274c Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True},
        )
        return True

    if session and session.get("state") == "admin_personal_pick":
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        emp_ids = await get_all_employee_ids(redis, ns)
        found_emp, found_id = None, None
        for eid in emp_ids:
            e = await get_employee(redis, ns, int(eid))
            if e and text.strip().lower() in e["name"].lower():
                found_emp, found_id = e, int(eid)
                break
        if not found_emp:
            await send_msg(chat_id, "\u274c Не найден. Введите другое имя:",
                           {"keyboard": [[{"text": "\u274c Отмена"}]], "resize_keyboard": True})
            return True
        await save_session(redis, ns, tg_id, {"state": "admin_personal_msg", "tid": found_id, "tname": found_emp["name"]})
        await send_msg(
            chat_id,
            f"\U0001f4e8 Для <b>{found_emp['name']}</b>\n\nВведите текст сообщения:",
            {"keyboard": [[{"text": "\u274c Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True},
        )
        return True

    if session and session.get("state") == "admin_personal_msg":
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        worker_id, worker_name = session["tid"], session["tname"]
        try:
            await send_msg(worker_id, f"\U0001f4e8 <b>Сообщение от руководства:</b>\n\n{text}")
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, f"\u2705 Отправлено <b>{worker_name}</b>", admin_menu_kb())
        except Exception as ex:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, f"\u274c Не удалось: {ex}", admin_menu_kb())
        return True

    # Admin: broadcast to all employees
    if "Рассылка" in text and not (session and session.get("state", "").startswith("admin_")):
        logger.info("STEPLOG START admin_broadcast")
        employee_count = len(await get_all_employee_ids(redis, ns))
        if employee_count == 0:
            await send_msg(chat_id, "\U0001f4e2 Нет сотрудников для рассылки.", admin_menu_kb())
            return True
        await save_session(redis, ns, tg_id, {"state": "admin_broadcast"})
        await send_msg(
            chat_id,
            f"\U0001f4e2 <b>Рассылка всем сотрудникам</b> ({employee_count} чел.)\n\nВведите текст сообщения:",
            {"keyboard": [[{"text": "\u274c Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True},
        )
        return True

    # Admin broadcast multi-step
    if session and session.get("state") == "admin_broadcast":
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        message_text = text
        ids = await get_all_employee_ids(redis, ns)
        sent, failed = 0, 0
        for eid in ids:
            if int(eid) == tg_id:
                continue  # don't send to self
            try:
                await send_msg(int(eid), f"\U0001f4e2 <b>Сообщение от руководства:</b>\n\n{message_text}")
                sent += 1
            except Exception:
                failed += 1
        await save_session(redis, ns, tg_id, None)
        status = f"\u2705 Отправлено: {sent}"
        if failed:
            status += f"\n\u274c Не доставлено: {failed}"
        await send_msg(chat_id, f"\U0001f4e2 <b>Рассылка завершена</b>\n\n{status}", admin_menu_kb())
        return True

    # Admin: shift request with inline buttons
    if "Набор на смену" in text and not (session and session.get("state", "").startswith("admin_")):
        logger.info("STEPLOG START admin_shift_request")
        emp_count = len(await get_all_employee_ids(redis, ns))
        if emp_count == 0:
            await send_msg(chat_id, "\U0001f465 Нет сотрудников.", admin_menu_kb())
            return True
        await save_session(redis, ns, tg_id, {"state": "admin_shift_req_desc"})
        await send_msg(
            chat_id,
            "\U0001f465 <b>Набор на смену</b>\n\nВведите описание:\nПример: <i>25.06, склад, 09:00-18:00</i>",
            {"keyboard": [[{"text": "\u274c Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True},
        )
        return True

    if session and session.get("state") == "admin_shift_req_desc":
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        await save_session(redis, ns, tg_id, {"state": "admin_shift_req_count", "desc": text})
        await send_msg(
            chat_id,
            f"\U0001f465 Смена: <b>{text}</b>\n\nСколько сотрудников нужно?",
            {"keyboard": [[{"text": "\u274c Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True},
        )
        return True

    if session and session.get("state") == "admin_shift_req_count":
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        try:
            count = int(text.strip())
            if count < 1 or count > 100:
                raise ValueError()
        except ValueError:
            await send_msg(chat_id, "\u274c Введите число 1-100:",
                           {"keyboard": [[{"text": "\u274c Отмена"}]], "resize_keyboard": True})
            return True
        desc = session["desc"]
        req_id = str(uuid.uuid4())[:8]
        req_data = {"req_id": req_id, "description": desc, "count": count,
                    "applicants": [], "confirmed": [], "message_ids": {}, "admin_id": tg_id}
        await save_shift_request(redis, ns, req_id, req_data)
        emp_ids = await get_all_employee_ids(redis, ns)
        sent = 0
        kb = shift_request_kb(req_id, 0, count)
        for eid in emp_ids:
            wid = int(eid)
            if wid == tg_id:
                continue
            try:
                mid = await send_inline_msg(
                    wid,
                    f"\U0001f465 <b>Требуются сотрудники!</b>\n\n\U0001f4cb {desc}\n\n\U0001f465 Мест: {count}\n\nНажмите кнопку чтобы откликнуться:",
                    kb
                )
                req_data["message_ids"][str(wid)] = mid
                sent += 1
            except Exception:
                pass
        await save_shift_request(redis, ns, req_id, req_data)
        await save_session(redis, ns, tg_id, None)
        await send_msg(
            chat_id,
            f"\u2705 <b>Набор опубликован!</b>\n\n\U0001f4cb {desc}\n\U0001f465 Мест: {count}\n\U0001f4e8 Отправлено: {sent} сотрудникам\n\U0001f194 ID: {req_id}",
            admin_menu_kb()
        )
        return True

    if "Расписание" in text and not (session and session.get("state", "").startswith("admin_")):
        logger.info("STEPLOG START admin_schedule")
        ids = await get_all_employee_ids(redis, ns)
        if not ids:
            await send_msg(chat_id, "\U0001f4c5 Нет сотрудников.", admin_menu_kb())
            return True
        btns = []
        for eid in ids:
            emp_s = await get_employee(redis, ns, int(eid))
            if emp_s:
                btns.append([{"text": f"{emp_s['name']} (ID: {eid})"}])
        btns.append([{"text": "\u274c Отмена"}])
        await save_session(redis, ns, tg_id, {"state": "admin_sched_pick"})
        await send_msg(chat_id, "\U0001f4c5 <b>Назначить смену</b>\n\nВыберите сотрудника:", {"keyboard": btns, "resize_keyboard": True, "one_time_keyboard": True})
        return True

    if session and session.get("state") == "admin_sched_pick":
        import re as _re
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        m2 = _re.search(r"ID:\s*(\d+)", text)
        if not m2:
            await send_msg(chat_id, "Выберите из списка.")
            return True
        tid = int(m2.group(1))
        emp2 = await get_employee(redis, ns, tid)
        if not emp2:
            await send_msg(chat_id, "Не найден.", admin_menu_kb())
            return True
        await save_session(redis, ns, tg_id, {"state": "admin_sched_date", "tid": tid, "tname": emp2["name"]})
        await send_msg(chat_id, f"\U0001f4c5 <b>{emp2['name']}</b>\n\nВведите <b>дату</b> (формат ДД.ММ.ГГГГ):\nНапример: <code>16.06.2026</code>")
        return True

    if session and session.get("state") == "admin_sched_date":
        import re as _re
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        m3 = _re.match(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text.strip())
        if not m3:
            await send_msg(chat_id, "\u274c Формат: ДД.ММ.ГГГГ")
            return True
        try:
            from datetime import date as _date
            d, mo, y = int(m3.group(1)), int(m3.group(2)), int(m3.group(3))
            _date(y, mo, d)
            date_iso = f"{y:04d}-{mo:02d}-{d:02d}"
        except ValueError:
            await send_msg(chat_id, "\u274c Неверная дата.")
            return True
        await save_session(redis, ns, tg_id, {**session, "state": "admin_sched_time", "date": date_iso})
        await send_msg(chat_id, f"\u2705 {text.strip()}\n\nВведите <b>время</b> или описание:\n<code>09:00-18:00</code> или любой текст")
        return True

    if session and session.get("state") == "admin_sched_time":
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        tid = session["tid"]; tname = session["tname"]; date_iso = session["date"]
        schedule = await get_schedule(redis, ns, tid)
        schedule.append({"date": date_iso, "time": text.strip(), "assigned_at": datetime.now(timezone.utc).isoformat()})
        await save_schedule(redis, ns, tid, schedule)
        await save_session(redis, ns, tg_id, None)
        dt_nice = datetime.fromisoformat(date_iso).strftime("%d.%m.%Y")
        await send_msg(chat_id, f"\u2705 <b>Смена назначена</b>\n\n\U0001f464 {tname}\n\U0001f4c5 {dt_nice}\n\U0001f552 {text.strip()}", admin_menu_kb())
        try:
            await send_msg(tid, f"\U0001f4c5 <b>Новая смена!</b>\n\U0001f4c5 <b>{dt_nice}</b> \u2014 {text.strip()}\n\nНажмите \u00ab\U0001f4c5 Моё расписание\u00bb.", get_kb(tid))
        except Exception:
            pass
        return True

    if "Аванс" in text and not (session and session.get("state", "").startswith("admin_")):
        logger.info("STEPLOG START admin_advance")
        ids = await get_all_employee_ids(redis, ns)
        if not ids:
            await send_msg(chat_id, "\U0001f4b3 Нет сотрудников.", admin_menu_kb())
            return True
        btns = []
        for eid in ids:
            emp = await get_employee(redis, ns, int(eid))
            if emp:
                btns.append([{"text": f"{emp['name']} (ID: {eid})"}])
        btns.append([{"text": "\u274c Отмена"}])
        await save_session(redis, ns, tg_id, {"state": "admin_advance_pick"})
        await send_msg(chat_id, "\U0001f4b3 <b>Выдача аванса</b>\n\nВыберите сотрудника:", {"keyboard": btns, "resize_keyboard": True, "one_time_keyboard": True})
        return True

    if session and session.get("state") == "admin_advance_pick":
        import re
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        m = re.search(r"ID:\s*(\d+)", text)
        if not m:
            await send_msg(chat_id, "Выберите из списка.")
            return True
        tid = int(m.group(1))
        emp = await get_employee(redis, ns, tid)
        if not emp:
            await send_msg(chat_id, "Не найден.", admin_menu_kb())
            return True
        advances = await get_advances(redis, ns, tid)
        total_adv = sum(a["amount"] for a in advances)
        await save_session(redis, ns, tg_id, {"state": "admin_advance_amount", "tid": tid, "tname": emp["name"]})
        await send_msg(chat_id, f"\U0001f4b3 <b>{emp['name']}</b>\nВсего авансов: {total_adv} руб\n\nВведите <b>сумму аванса</b> (руб):")
        return True

    if session and session.get("state") == "admin_advance_amount":
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True
        try:
            amount = float(text.replace(",", "."))
            if amount <= 0:
                raise ValueError
        except ValueError:
            await send_msg(chat_id, "\u274c Введите корректное число:")
            return True
        tid = session["tid"]
        tname = session["tname"]
        advances = await get_advances(redis, ns, tid)
        advances.append({"amount": amount, "date": datetime.now(timezone.utc).isoformat()})
        await save_advances(redis, ns, tid, advances)
        await save_session(redis, ns, tg_id, None)
        await send_msg(chat_id, f"\u2705 <b>Аванс выдан</b>\n\n\U0001f464 {tname}\n\U0001f4b3 {amount} руб (вычтется из зарплаты)", admin_menu_kb())
        try:
            await send_msg(tid, f"\U0001f4b3 <b>Вам выдан аванс: {amount} руб</b>\nСумма будет вычтена из вашей зарплаты.", get_kb(tid))
        except Exception:
            pass
        return True

    # Admin: list employees
    if "Сотрудники" in text and not (session and session.get("state", "").startswith("admin_")):
        logger.info("STEPLOG START admin_list")
        ids = await get_all_employee_ids(redis, ns)
        if not ids:
            await send_msg(chat_id, "\U0001f6e0 <b>Нет зарегистрированных сотрудников.</b>", admin_menu_kb())
            return True
        lines = ""
        for eid in ids:
            emp = await get_employee(redis, ns, int(eid))
            if not emp:
                continue
            ses = await get_session(redis, ns, int(eid))
            st = "\U0001f7e2" if (ses and ses.get("state") == "on_shift") else "\u26aa"
            shifts = await get_shifts(redis, ns, int(eid))
            th = sum(s["hours"] for s in shifts)
            eh = round(th * emp["hourly_rate"], 2)
            sj = await get_sqm_jobs(redis, ns, int(eid))
            es = round(sum(j["earned"] for j in sj), 2)
            bn = await get_bonuses(redis, ns, int(eid))
            bs = sum(b["amount"] for b in bn if b["type"] == "bonus")
            ps = sum(b["amount"] for b in bn if b["type"] == "penalty")
            tot = round(eh + es + bs - ps, 2)
            lines += f"{st} <b>{emp['name']}</b> (ID: {eid})\n    {emp['hourly_rate']} руб/ч \u00b7 {len(shifts)} смен \u00b7 {round(th, 1)} ч\n    \U0001f4b0 <b>Итого: {tot} руб</b>\n\n"
        await send_msg(chat_id, f"\U0001f6e0 <b>Список сотрудников</b>\n\n{lines}", admin_menu_kb())
        return True

    # Admin: start bonus/penalty flow
    if "Начислить" in text and not (session and session.get("state", "").startswith("admin_")):
        ids = await get_all_employee_ids(redis, ns)
        if not ids:
            await send_msg(chat_id, "Нет сотрудников.", admin_menu_kb())
            return True
        btns = []
        for eid in ids:
            emp = await get_employee(redis, ns, int(eid))
            if emp:
                btns.append([{"text": f"{emp['name']} (ID: {eid})"}])
        btns.append([{"text": "\u274c Отмена"}])
        await save_session(redis, ns, tg_id, {"state": "admin_pick_emp"})
        await send_msg(chat_id, "\U0001f6e0 <b>Выберите сотрудника:</b>", {"keyboard": btns, "resize_keyboard": True, "one_time_keyboard": True})
        return True

    # Admin: fire employee
    if "Уволить" in text and not (session and session.get("state", "").startswith("admin_")):
        ids = await get_all_employee_ids(redis, ns)
        if not ids:
            await send_msg(chat_id, "Нет сотрудников.", admin_menu_kb())
            return True
        btns = []
        for eid in ids:
            emp = await get_employee(redis, ns, int(eid))
            if emp:
                btns.append([{"text": f"{emp['name']} (ID: {eid})"}])
        btns.append([{"text": "\u274c Отмена"}])
        await save_session(redis, ns, tg_id, {"state": "admin_fire_pick"})
        await send_msg(chat_id, "\U0001f6e0 <b>Выберите сотрудника для увольнения:</b>", {"keyboard": btns, "resize_keyboard": True, "one_time_keyboard": True})
        return True

    # Multi-step admin flow
    if session and session.get("state", "").startswith("admin_"):
        state = session["state"]
        if "Отмена" in text:
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True

        if state == "admin_fire_pick":
            m = re.search(r"ID:\s*(\d+)", text)
            if not m:
                await send_msg(chat_id, "Выберите из списка.")
                return True
            tid = int(m.group(1))
            emp = await get_employee(redis, ns, tid)
            if not emp:
                await send_msg(chat_id, "Не найден.", admin_menu_kb())
                return True
            await save_session(redis, ns, tg_id, {"state": "admin_fire_confirm", "tid": tid, "tname": emp["name"]})
            await send_msg(chat_id, f"\u26a0\ufe0f Уволить <b>{emp['name']}</b>?\n\nЭто удалит сотрудника из системы.", {"keyboard": [[{"text": "\u2705 Да, уволить"}], [{"text": "\u274c Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True})
            return True

        if state == "admin_fire_confirm":
            if "Да" in text:
                tid = session["tid"]
                tname = session["tname"]
                await redis.srem(f"{ns}:employees_index", str(tid))
                await redis.delete(f"{ns}:employee:{tid}")
                await redis.delete(f"{ns}:session:{tid}")
                await save_session(redis, ns, tg_id, None)
                await send_msg(chat_id, f"\u2705 <b>{tname}</b> уволен и удалён из системы.", admin_menu_kb())
                try:
                    await send_msg(tid, "\u274c Ваш аккаунт был деактивирован. Обратитесь к руководителю.")
                except Exception:
                    logger.warning("Could not notify fired employee", tg_id=tid)
                return True
            await save_session(redis, ns, tg_id, None)
            await send_msg(chat_id, "Отменено.", admin_menu_kb())
            return True

        if state == "admin_pick_emp":
            m = re.search(r"ID:\s*(\d+)", text)
            if not m:
                await send_msg(chat_id, "Выберите из списка.")
                return True
            tid = int(m.group(1))
            emp = await get_employee(redis, ns, tid)
            if not emp:
                await send_msg(chat_id, "Не найден.", admin_menu_kb())
                return True
            await save_session(redis, ns, tg_id, {"state": "admin_pick_type", "tid": tid, "tname": emp["name"]})
            await send_msg(chat_id, f"Сотрудник: <b>{emp['name']}</b>\nВыберите тип:", {"keyboard": [[{"text": "\U0001f381 Премия"}], [{"text": "\u26a0\ufe0f Штраф"}], [{"text": "\u274c Отмена"}]], "resize_keyboard": True, "one_time_keyboard": True})
            return True

        if state == "admin_pick_type":
            bt = "bonus" if "Премия" in text else "penalty" if "Штраф" in text else None
            if not bt:
                await send_msg(chat_id, "Выберите: Премия или Штраф.")
                return True
            await save_session(redis, ns, tg_id, {**session, "state": "admin_amount", "bt": bt})
            await send_msg(chat_id, f"Введите <b>сумму</b> ({'премии' if bt == 'bonus' else 'штрафа'}) в рублях:")
            return True

        if state == "admin_amount":
            try:
                amt = float(text.replace(",", "."))
                if amt <= 0:
                    raise ValueError
            except ValueError:
                await send_msg(chat_id, "Введите корректное число (например: 500):")
                return True
            await save_session(redis, ns, tg_id, {**session, "state": "admin_reason", "amt": amt})
            await send_msg(chat_id, "Введите <b>причину</b>:")
            return True

        if state == "admin_reason":
            tid = session["tid"]
            bt = session["bt"]
            amt = session["amt"]
            tname = session["tname"]
            bonuses = await get_bonuses(redis, ns, tid)
            entry = {"amount": amt, "reason": text, "type": bt, "date": datetime.now(timezone.utc).isoformat()}
            bonuses.append(entry)
            await save_bonuses(redis, ns, tid, bonuses)
            await save_session(redis, ns, tg_id, None)
            label = "Премия" if bt == "bonus" else "Штраф"
            icon = "\U0001f381" if bt == "bonus" else "\u26a0\ufe0f"
            await send_msg(chat_id, f"\u2705 <b>{label} начислен(а)!</b>\n\n\U0001f464 {tname}\n\U0001f4b0 {amt} руб\n\U0001f4dd {text}", admin_menu_kb())
            try:
                await send_msg(tid, f"{icon} <b>Новое начисление: {label}</b>\n\n\U0001f4b0 Сумма: <b>{amt} руб</b>\n\U0001f4dd Причина: {text}", get_kb(tid))
            except Exception:
                logger.warning("Could not notify employee", tg_id=tid)
            return True

    return False


async def handle_callback_query(callback: dict):
    """Handle inline keyboard button presses."""
    cq_id = callback["id"]
    tg_id = callback["from"]["id"]
    cq_msg = callback.get("message", {})
    chat_id = cq_msg.get("chat", {}).get("id", tg_id)
    message_id = cq_msg.get("message_id", 0)
    data = callback.get("data", "")

    async with redis_client() as (redis, ns):
        emp = await get_employee(redis, ns, tg_id)

        if data.startswith("apply_shift:"):
            req_id = data.split(":", 1)[1]
            req = await get_shift_request(redis, ns, req_id)
            if not req:
                await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": "\u274c Заявка устарела."})
                return
            applicants = req.get("applicants", [])
            confirmed = req.get("confirmed", [])
            total = req["count"]
            worker_name = emp["name"] if emp else f"ID:{tg_id}"
            if tg_id in [a["id"] for a in applicants]:
                await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": "\u23f3 Вы уже откликнулись!"})
                return
            if len(confirmed) >= total:
                await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": "\u274c Все места заняты."})
                return
            applicants.append({"id": tg_id, "name": worker_name})
            req["applicants"] = applicants
            await save_shift_request(redis, ns, req_id, req)
            for admin_id in ADMIN_IDS:
                try:
                    await tg("sendMessage", {
                        "chat_id": admin_id,
                        "text": f"\U0001f44b <b>Новый отклик</b>\n\n\U0001f4cb {req['description']}\n\U0001f464 {worker_name}\n\nПодтвердить?",
                        "parse_mode": "HTML",
                        "reply_markup": admin_confirm_kb(req_id, tg_id)
                    })
                except Exception:
                    pass
            await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": "\u2705 Отклик отправлен!"})
            await send_msg(tg_id, f"\u2705 <b>Вы откликнулись!</b>\n\n\U0001f4cb {req['description']}\n\nОжидайте подтверждения.")

        elif data.startswith("confirm:"):
            if not is_admin(tg_id):
                await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": "\u274c Нет доступа."})
                return
            parts = data.split(":")
            req_id, worker_id = parts[1], int(parts[2])
            req = await get_shift_request(redis, ns, req_id)
            if not req:
                await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": "\u274c Заявка не найдена."})
                return
            confirmed = req.get("confirmed", [])
            total = req["count"]
            applicants = req.get("applicants", [])
            worker_name = next((a["name"] for a in applicants if a["id"] == worker_id), f"ID:{worker_id}")
            if worker_id in confirmed:
                await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": "Уже подтверждён."})
                return
            if len(confirmed) >= total:
                await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": "\u274c Все места заняты."})
                return
            confirmed.append(worker_id)
            req["confirmed"] = confirmed
            await save_shift_request(redis, ns, req_id, req)
            spots_taken = len(confirmed)
            try:
                await tg("editMessageText", {
                    "chat_id": chat_id, "message_id": message_id,
                    "text": f"\u2705 <b>Принят:</b> {worker_name}\n\U0001f4cb {req['description']}\n\U0001f465 {spots_taken}/{total}",
                    "parse_mode": "HTML"
                })
            except Exception:
                pass
            await send_msg(worker_id, f"\u2705 <b>Вы приняты на смену!</b>\n\n\U0001f4cb {req['description']}")
            new_kb = shift_request_kb(req_id, spots_taken, total)
            for uid_str, mid in req.get("message_ids", {}).items():
                try:
                    await edit_inline_markup(int(uid_str), mid, new_kb)
                except Exception:
                    pass
            await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": f"\u2705 {worker_name} принят!"})

        elif data.startswith("reject:"):
            if not is_admin(tg_id):
                await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": "\u274c Нет доступа."})
                return
            parts = data.split(":")
            req_id, worker_id = parts[1], int(parts[2])
            req = await get_shift_request(redis, ns, req_id)
            if not req:
                await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": "\u274c Заявка не найдена."})
                return
            applicants = req.get("applicants", [])
            worker_name = next((a["name"] for a in applicants if a["id"] == worker_id), f"ID:{worker_id}")
            req["applicants"] = [a for a in applicants if a["id"] != worker_id]
            await save_shift_request(redis, ns, req_id, req)
            try:
                await tg("editMessageText", {
                    "chat_id": chat_id, "message_id": message_id,
                    "text": f"\u274c <b>Отклонён:</b> {worker_name}\n\U0001f4cb {req['description']}",
                    "parse_mode": "HTML"
                })
            except Exception:
                pass
            await send_msg(worker_id, f"\u274c <b>Ваш отклик отклонён.</b>\n\n\U0001f4cb {req['description']}")
            await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": f"\u274c {worker_name} отклонён."})

        else:
            await tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": ""})


async def handle_update(update: dict):
    """Main dispatcher for Telegram updates."""
    logger.info("STEPLOG START parse")
    callback = update.get("callback_query")
    if callback:
        await handle_callback_query(callback)
        return
    msg = update.get("message")
    if not msg:
        return

    chat_id = msg["chat"]["id"]
    tg_id = msg["from"]["id"]
    text = msg.get("text", "").strip()
    loc = msg.get("location")
    kb = get_kb(tg_id)

    async with redis_client() as (redis, ns):
        session = await get_session(redis, ns, tg_id)
        emp = await get_employee(redis, ns, tg_id)

        # Admin flows (multi-step)
        if is_admin(tg_id) and await handle_admin_cmd(chat_id, tg_id, text, session, redis, ns):
            return

        # Start or force registration
        if text == "/start" or (not emp and not session):
            await save_session(redis, ns, tg_id, {"state": "awaiting_name"})
            await send_msg(chat_id, "\U0001f44b <b>Добро пожаловать!</b>\n\nДля регистрации введите ваше <b>ФИО</b>:")
            return

        # Registration steps
        if await handle_registration(chat_id, tg_id, text, session, redis, ns):
            return

        # Not registered guard
        if not emp:
            await save_session(redis, ns, tg_id, {"state": "awaiting_name"})
            await send_msg(chat_id, "Вы не зарегистрированы. Введите ваше <b>ФИО</b>:")
            return

        # Sqm flow for tent/floor installation
        if is_sqm_worker(tg_id) or is_driver(tg_id):
            if await handle_sqm_flow(chat_id, tg_id, text, session, redis, ns):
                return

        # Geolocation handling
        if loc and session:
            if await handle_location(chat_id, tg_id, loc, session, emp, redis, ns):
                return

        # Menu commands
        if text:
            if await handle_command(chat_id, tg_id, text, session, emp, redis, ns):
                return

        # Fallback
        await send_msg(chat_id, "Используйте кнопки ниже \u2b07\ufe0f", kb)


# ─────────────────────────────────
# FastAPI Application
# ─────────────────────────────────
app = FastAPI(
    title="Telegram TimeTracker Bot",
    description="Telegram бот для учёта рабочего времени сотрудников с геолокацией, расчётом зарплаты и системой премий/штрафов.",
    version="1.0.0",
)


class SetWebhookRequest(BaseModel):
    webhook_url: str = Field(..., description="Full webhook URL to register with Telegram (e.g. https://runtime.codewords.ai/run/<service_id>/webhook)")


class SetWebhookResponse(BaseModel):
    success: bool = Field(..., description="Whether the webhook was set")
    bot_configured: bool = Field(..., description="Whether bot token is available")
    message: str = Field(..., description="Result message")

@app.post("/send-weekly-summary")
async def send_weekly_summary_endpoint():
    """Send weekly salary summary to all employees. Call from a weekly scheduler."""
    logger.info("STEPLOG START weekly_summary")
    now = datetime.now(timezone.utc)
    sent, failed = 0, 0
    async with redis_client() as (redis, ns):
        ids = await get_all_employee_ids(redis, ns)
        for eid in ids:
            try:
                tg_id = int(eid)
                emp = await get_employee(redis, ns, tg_id)
                if not emp:
                    continue
                shifts = await get_shifts(redis, ns, tg_id)
                month_shifts = [s for s in shifts if datetime.fromisoformat(s["start_time"]).month == now.month and datetime.fromisoformat(s["start_time"]).year == now.year]
                total_h = sum(s["hours"] for s in month_shifts)
                base = round(total_h * emp["hourly_rate"], 2)
                sqm_j = await get_sqm_jobs(redis, ns, tg_id)
                sqm_earn = round(sum(j["earned"] for j in sqm_j if datetime.fromisoformat(j["date"]).month == now.month), 2)
                d_sh = await get_driver_shifts(redis, ns, tg_id)
                drv_earn = round(sum(d["earned"] for d in d_sh if datetime.fromisoformat(d["date"]).month == now.month), 2)
                bn = await get_bonuses(redis, ns, tg_id)
                month_bn = [b for b in bn if datetime.fromisoformat(b["date"]).month == now.month]
                bonus_s = sum(b["amount"] for b in month_bn if b["type"] == "bonus")
                penalty_s = sum(b["amount"] for b in month_bn if b["type"] == "penalty")
                adv_all = await get_advances(redis, ns, tg_id)
                adv_s = round(sum(a["amount"] for a in adv_all if datetime.fromisoformat(a["date"]).month == now.month), 2)
                total = round(base + sqm_earn + drv_earn + bonus_s - penalty_s - adv_s, 2)

                lines = [
                    f"\U0001f4c5 <b>Сводка за {now.strftime('%B %Y')}</b>",
                    f"\U0001f552 Часы: <b>{round(total_h, 2)} ч</b> ({len(month_shifts)} смен)",
                    f"\U0001f4b2 Базовая: {base} руб",
                ]
                if sqm_earn > 0:
                    lines.append(f"\U0001f4d0 Монтаж: {sqm_earn} руб")
                if drv_earn > 0:
                    lines.append(f"\U0001f697 Водитель: {drv_earn} руб")
                if bonus_s > 0:
                    lines.append(f"\U0001f381 Премии: +{bonus_s} руб")
                if penalty_s > 0:
                    lines.append(f"\u26a0\ufe0f Штрафы: -{penalty_s} руб")
                if adv_s > 0:
                    lines.append(f"\U0001f4b3 Аванс: -{adv_s} руб")
                lines.append(f"\n\U0001f4b0 <b>Накоплено: {total} руб</b>")

                await send_msg(tg_id, "\n".join(lines), get_kb(tg_id))
                sent += 1
            except Exception as e:
                logger.warning("Could not send summary", tg_id=eid, error=str(e))
                failed += 1
    return {"sent": sent, "failed": failed, "month": now.month, "year": now.year}


@app.post("/", response_model=SetWebhookResponse)
async def set_telegram_webhook(request: SetWebhookRequest):
    """Register or update the Telegram webhook URL for the bot.

    Provide the full webhook URL and this endpoint will configure
    Telegram to send updates to it.
    """
    logger.info("STEPLOG START set_webhook", url=request.webhook_url)
    token = get_token()
    url = f"https://api.telegram.org/bot{token}/setWebhook"
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(url, json={"url": request.webhook_url})
        r.raise_for_status()
        data = r.json()
    return SetWebhookResponse(
        success=data.get("ok", False),
        bot_configured=True,
        message=data.get("description", "Webhook set"),
    )


@app.post("/webhook")
async def telegram_webhook(request: Request):
    """Receive Telegram updates via webhook (direct or via relay)."""
    raw = await request.json()
    # Support both relay format {"defaultInputs":..., "payload":...} and direct Telegram format
    if "payload" in raw and "defaultInputs" in raw:
        update = raw["payload"]
    else:
        update = raw
    logger.info("Telegram update received", update_id=update.get("update_id"))
    await handle_update(update)
    return {"ok": True}


# ─────────────────────────────────
# Admin API
# ─────────────────────────────────
@app.api_route("/employees", methods=["GET", "POST"])
async def list_employees():
    """List all registered employees (admin)."""
    async with redis_client() as (redis, ns):
        ids = await get_all_employee_ids(redis, ns)
        employees = []
        for eid in ids:
            emp = await get_employee(redis, ns, int(eid))
            if emp:
                session = await get_session(redis, ns, int(eid))
                on_shift = bool(session and session.get("state") == "on_shift")
                shifts = await get_shifts(redis, ns, int(eid))
                total_hours = sum(s["hours"] for s in shifts)
                employees.append({**emp, "on_shift": on_shift, "total_shifts": len(shifts), "total_hours": round(total_hours, 2)})
    return {"employees": employees}


@app.api_route("/employees/{tg_id}/shifts", methods=["GET", "POST"])
async def get_employee_shifts(tg_id: int):
    """Get shifts for an employee (admin)."""
    async with redis_client() as (redis, ns):
        emp = await get_employee(redis, ns, tg_id)
        shifts = await get_shifts(redis, ns, tg_id)
    return {"employee": emp, "shifts": shifts}


@app.api_route("/employees/{tg_id}/salary", methods=["GET", "POST"])
async def get_employee_salary(tg_id: int, month: Optional[int] = None, year: Optional[int] = None):
    """Calculate salary for an employee (admin)."""
    now = datetime.now(timezone.utc)
    m = month or now.month
    y = year or now.year
    async with redis_client() as (redis, ns):
        emp = await get_employee(redis, ns, tg_id)
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found")
        shifts = await get_shifts(redis, ns, tg_id)
        bonuses = await get_bonuses(redis, ns, tg_id)
    month_shifts = [s for s in shifts if datetime.fromisoformat(s["start_time"]).month == m and datetime.fromisoformat(s["start_time"]).year == y]
    total_hours = sum(s["hours"] for s in month_shifts)
    base = round(total_hours * emp["hourly_rate"], 2)
    month_bonuses = [b for b in bonuses if datetime.fromisoformat(b["date"]).month == m and datetime.fromisoformat(b["date"]).year == y]
    bonus_sum = sum(b["amount"] for b in month_bonuses if b["type"] == "bonus")
    penalty_sum = sum(b["amount"] for b in month_bonuses if b["type"] == "penalty")
    total = round(base + bonus_sum - penalty_sum, 2)
    return {"employee": emp["name"], "month": m, "year": y, "hours": round(total_hours, 2), "base_salary": base, "bonuses": bonus_sum, "penalties": penalty_sum, "total": total, "shifts_count": len(month_shifts)}


class BonusRequest(BaseModel):
    amount: float = Field(..., description="Amount in rubles", gt=0)
    reason: str = Field(..., description="Reason for bonus/penalty")
    bonus_type: Literal["bonus", "penalty"] = Field(..., description="Type: 'bonus' or 'penalty'")


@app.post("/employees/{tg_id}/bonus")
async def add_bonus(tg_id: int, req: BonusRequest):
    """Add a bonus or penalty for an employee (admin)."""
    async with redis_client() as (redis, ns):
        emp = await get_employee(redis, ns, tg_id)
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found")
        bonuses = await get_bonuses(redis, ns, tg_id)
        entry = {
            "amount": req.amount,
            "reason": req.reason,
            "type": req.bonus_type,
            "date": datetime.now(timezone.utc).isoformat(),
        }
        bonuses.append(entry)
        await save_bonuses(redis, ns, tg_id, bonuses)

    # Notify employee via Telegram
    icon = "\U0001f381" if req.bonus_type == "bonus" else "\u26a0\ufe0f"
    label = "Премия" if req.bonus_type == "bonus" else "Штраф"
    try:
        await send_msg(
            tg_id,
            f"{icon} <b>Новое начисление: {label}</b>\n\n"
            f"\U0001f4b0 Сумма: <b>{req.amount} руб</b>\n"
            f"\U0001f4dd Причина: {req.reason}",
            get_kb(tg_id),
        )
    except Exception:
        logger.warning("Could not notify employee", tg_id=tg_id)

    return {"success": True, "entry": entry}


if __name__ == "__main__":
    run_service(app)
