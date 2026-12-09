import json

import aiofiles
from passlib.context import CryptContext
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from core.models.chat import ChatMessage, Conversation
from core.models.habit import Habit
from core.models.routine import Routine
from core.models.user import User, UserActivityLog

from .database import Base, get_db

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

"""
This module is responsible for running database migrations and seeding the database with initial data.
"""


async def seed_users(db: AsyncSession, file_path: str):
    print(f"Seeding Users from {file_path}...")
    async with aiofiles.open(file_path, "r") as file:
        content = await file.read()
        users_data = json.loads(content)

    for data in users_data:
        hashed_password = pwd_context.hash(data["password"])
        stmt = (
            pg_insert(User)
            .values(
                full_name=data["full_name"],
                email=data["email"],
                password=hashed_password,
                plan=data.get("plan"),
                subscription_status=data.get("subscription_status", "basic"),
            )
            .on_conflict_do_update(
                index_elements=["email"],
                set_={
                    "full_name": data["full_name"],
                    "password": hashed_password,
                    "plan": data.get("plan"),
                    "subscription_status": data.get("subscription_status", "basic"),
                },
            )
        )
        await db.execute(stmt)
    await db.commit()


async def seed_routines(db: AsyncSession, file_path: str):
    print(f"Seeding Routines from {file_path}...")
    async with aiofiles.open(file_path, "r") as file:
        content = await file.read()
        routines_data = json.loads(content)

    for data in routines_data:
        user_result = await db.execute(
            select(User).where(User.email == data["user_email"])
        )
        user = user_result.scalar_one_or_none()
        if not user:
            print(
                f"User {data['user_email']} not found, skipping routine '{data['name']}'"
            )
            continue

        result = await db.execute(
            select(Routine).where(
                Routine.name == data["name"], Routine.user_id == user.id
            )
        )
        existing = result.scalar_one_or_none()
        if existing is None:
            db.add(
                Routine(
                    user_id=user.id,
                    name=data["name"],
                    time_of_day=data["time_of_day"],
                    period_of_day=data.get("period_of_day"),
                    frequency=data["frequency"],
                )
            )
        else:
            existing.time_of_day = data["time_of_day"]
            existing.period_of_day = data.get("period_of_day")
            existing.frequency = data["frequency"]
    await db.commit()


async def seed_habits(db: AsyncSession, file_path: str):
    print(f"Seeding Habits from {file_path}...")
    async with aiofiles.open(file_path, "r") as file:
        content = await file.read()
        habits_data = json.loads(content)

    for data in habits_data:
        user_result = await db.execute(
            select(User).where(User.email == data["user_email"])
        )
        user = user_result.scalar_one_or_none()
        if not user:
            print(
                f"User {data['user_email']} not found, skipping habit '{data['name']}'"
            )
            continue

        routine_result = await db.execute(
            select(Routine).where(
                Routine.name == data["routine_name"], Routine.user_id == user.id
            )
        )
        routine = routine_result.scalar_one_or_none()
        if not routine:
            print(
                f"Routine {data['routine_name']} not found for user, skipping habit '{data['name']}'"
            )
            continue

        result = await db.execute(
            select(Habit)
            .options(selectinload(Habit.routines))
            .where(Habit.name == data["name"], Habit.user_id == user.id)
        )
        existing = result.scalar_one_or_none()
        if existing is None:
            new_habit = Habit(
                user_id=user.id,
                name=data["name"],
                reminder_time=data["reminder_time"],
                estimated_time=data["estimated_time"],
                days_of_week=data["days_of_week"],
            )
            new_habit.routines.append(routine)
            db.add(new_habit)
        else:
            existing.reminder_time = data["reminder_time"]
            existing.estimated_time = data["estimated_time"]
            existing.days_of_week = data["days_of_week"]
            if routine not in existing.routines:
                existing.routines.append(routine)
    await db.commit()


async def run_seed_functions():
    """Runs all seed functions"""
    from db.database import engine

    # Ensure tables are created if not using Alembic purely
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async for db in get_db():
        await seed_users(db, "db/seed/users.json")
        await seed_routines(db, "db/seed/routines.json")
        await seed_habits(db, "db/seed/habits.json")
        break


def apply_migrations():
    """Runs Alembic Migrations."""
    # command.upgrade(config.Config("alembic.ini"), "head")
    # pass


def main():
    print("Running migrations...")
    apply_migrations()

    print("Running Seed...")
    import asyncio

    asyncio.run(run_seed_functions())
    print("Migrations & Seeding complete!")


if __name__ == "__main__":
    main()
