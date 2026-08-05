import os
import asyncpg

DATABASE_URL = os.environ["DATABASE_URL"]


async def get_pool():
    # Neon requires SSL
    return await asyncpg.create_pool(DATABASE_URL, ssl="require", min_size=1, max_size=5)


async def init_db(pool):
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS people (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT now()
            )
            """
        )
        # Migration safety: older versions of this bot used different
        # columns. Add what we need now, and remove old leftover
        # columns/constraints that would otherwise block inserts.
        await conn.execute(
            "ALTER TABLE people ADD COLUMN IF NOT EXISTS face_token TEXT"
        )
        await conn.execute(
            "ALTER TABLE people DROP COLUMN IF EXISTS embedding"
        )


async def save_person(pool, name, face_token):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO people (name, face_token) VALUES ($1, $2)",
            name, face_token,
        )


async def get_name_by_face_token(pool, face_token):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT name FROM people WHERE face_token = $1", face_token
        )
        return row["name"] if row else None


async def delete_person(pool, name):
    async with pool.acquire() as conn:
        result = await conn.execute("DELETE FROM people WHERE name = $1", name)
        return result
