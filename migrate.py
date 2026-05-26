#!/usr/bin/env python3
"""
Migration script: Export data from CodeWords Redis → Railway Redis
Run locally: python migrate.py
"""
import asyncio, json, os
import redis.asyncio as aioredis

# Source: CodeWords Redis (set CODEWORDS_REDIS_URL)
# Target: Railway Redis (set RAILWAY_REDIS_URL)
SOURCE_URL = os.environ["CODEWORDS_REDIS_URL"]
TARGET_URL = os.environ["RAILWAY_REDIS_URL"]
SOURCE_NS  = os.environ.get("SOURCE_NS", "waiterwork_bot_5fab8c60")  # CodeWords service namespace
TARGET_NS  = os.environ.get("TARGET_NS", "tt")  # Railway namespace

KEYS_TO_MIGRATE = [
    "employee:*", "session:*", "shifts:*", "bonuses:*",
    "sqm_jobs:*", "driver_shifts:*", "advances:*", "schedule:*",
    "employees_index",
]

async def migrate():
    src = await aioredis.from_url(SOURCE_URL, decode_responses=True)
    tgt = await aioredis.from_url(TARGET_URL, decode_responses=True)
    total = 0
    for pattern in KEYS_TO_MIGRATE:
        full_pattern = f"{SOURCE_NS}:{pattern}"
        keys = await src.keys(full_pattern)
        for key in keys:
            new_key = key.replace(SOURCE_NS, TARGET_NS, 1)
            ktype = await src.type(key)
            if ktype == "string":
                val = await src.get(key)
                await tgt.set(new_key, val)
                total += 1
            elif ktype == "set":
                members = await src.smembers(key)
                if members:
                    await tgt.delete(new_key)
                    await tgt.sadd(new_key, *members)
                    total += 1
            print(f"  ✅ {key} → {new_key}")
    await src.aclose()
    await tgt.aclose()
    print(f"\n🎉 Migrated {total} keys!")

asyncio.run(migrate())
