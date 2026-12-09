from datetime import date, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import delete, distinct, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.messages import HABIT_MESSAGES, ROUTINE_MESSAGES
from core.models.habit import ActivityLog, Habit
from core.models.routine import Routine
from core.models.user import UserActivityLog
from core.schemas.habit import (
    ActivityLogResponse,
    CheckInRequest,
    CreateHabitRequest,
    HabitResponse,
    SyncActionEnum,
    SyncActivityRequest,
    UpdateHabitRequest,
)
from core.utils import (
    attach_activity,
    check_reminder_before_routine,
    fmt_days,
    get_activity_window,
    is_time_in_period,
    today_in,
)


class HabitService:
    @staticmethod
    @staticmethod
    def _parse_hhmm_secs(time_str: str) -> int:
        h, m = map(int, time_str.split(":"))
        return h * 3600 + m * 60

    @staticmethod
    def _parse_hhmmss_secs(duration_str: str) -> int:
        h, m, s = map(int, duration_str.split(":"))
        return h * 3600 + m * 60 + s

    @classmethod
    async def _check_reminder_conflict(
        cls,
        db: AsyncSession,
        user_id: str,
        reminder_time: str | None,
        estimated_time: str,
        habit_days: list[int],
        exclude_habit_id: UUID | None = None,
    ) -> None:
        """Verify habit time block [reminder_time, reminder_time + estimated_time) does not overlap with another habit on overlapping days."""
        if not reminder_time:
            return

        target_start = cls._parse_hhmm_secs(reminder_time)
        target_end = target_start + cls._parse_hhmmss_secs(estimated_time)

        query = select(Habit).where(
            Habit.user_id == user_id,
            Habit.days_of_week.overlap(habit_days),
            Habit.deleted_at.is_(None),
        )
        if exclude_habit_id:
            query = query.where(Habit.id != exclude_habit_id)

        existing_habits = (await db.execute(query)).scalars().all()
        for existing in existing_habits:
            if not existing.reminder_time:
                continue
            existing_start = cls._parse_hhmm_secs(existing.reminder_time)
            existing_duration = cls._parse_hhmmss_secs(
                existing.estimated_time or "00:15:00"
            )
            existing_end = existing_start + existing_duration

            if max(target_start, existing_start) < min(target_end, existing_end):
                overlapping_days = set(habit_days) & set(existing.days_of_week)
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=HABIT_MESSAGES.HABIT_TIME_CONFLICT.format(
                        time=reminder_time,
                        days=fmt_days(list(overlapping_days)),
                    ),
                )

    @staticmethod
    def _validate_habit_routines_compatibility(
        habit_name: str,
        habit_days: list[int],
        reminder_time: str | None,
        routines: list,
    ) -> None:
        """Validate habit days and reminder time against all routines it belongs to in a single O(N) pass."""
        habit_days_set = set(habit_days)
        seen_days_by_period: dict[str, dict[int, str]] = {}

        active_routines = [
            r for r in routines if getattr(r, "deleted_at", None) is None
        ]

        for routine in active_routines:
            routine_frequency_set = set(routine.frequency or [])

            if not habit_days_set.issubset(routine_frequency_set):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=HABIT_MESSAGES.HABIT_DAYS_EXCEED_ROUTINE.format(
                        habit_name=habit_name,
                        routine_name=routine.name,
                    ),
                )

            period = routine.period_of_day
            period_key = period.value if hasattr(period, "value") else str(period)
            if reminder_time:
                if not is_time_in_period(period, reminder_time):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=HABIT_MESSAGES.REMINDER_OUT_OF_PERIOD.format(
                            habit_name=habit_name,
                            reminder_time=reminder_time,
                            routine_name=routine.name,
                            period=period_key,
                        ),
                    )

                is_earlier, diff_mins, start_str = check_reminder_before_routine(
                    routine.time_of_day, reminder_time
                )
                if is_earlier:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=HABIT_MESSAGES.REMINDER_TOO_EARLY.format(
                            habit_name=habit_name,
                            routine_name=routine.name,
                            diff_mins=diff_mins,
                            start=start_str,
                        ),
                    )

            active_days = habit_days_set & routine_frequency_set
            period_days_map = seen_days_by_period.setdefault(period_key, {})

            overlapping_days = [day for day in active_days if day in period_days_map]
            if overlapping_days:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=ROUTINE_MESSAGES.HABIT_CONFLICT.format(
                        habit_name=habit_name,
                        period=period_key,
                        days=fmt_days(overlapping_days),
                    ),
                )

            for day in active_days:
                period_days_map[day] = routine.name

    async def create_habit(
        self,
        user_id: str,
        subscription_status: str,
        payload: CreateHabitRequest,
        db: AsyncSession,
        tz: str | None = None,
    ) -> dict:
        free_limit_reached = HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=HABIT_MESSAGES.FREE_LIMIT_REACHED,
        )

        if subscription_status != "pro":
            count_result = await db.execute(
                select(func.count(Habit.id)).where(
                    Habit.user_id == user_id,
                    Habit.deleted_at.is_(None),
                )
            )
            habit_count = count_result.scalar_one()
            if habit_count >= 2:
                raise free_limit_reached

        habit_days = sorted(set(payload.days_of_week))
        await self._check_reminder_conflict(
            db, user_id, payload.reminder_time, payload.estimated_time, habit_days
        )
        new_habit = Habit(
            user_id=user_id,
            name=payload.name.strip(),
            reminder_time=payload.reminder_time,
            estimated_time=payload.estimated_time,
            days_of_week=habit_days,
        )
        db.add(new_habit)
        await db.commit()
        await db.refresh(new_habit, ["activity_logs"])
        habit = HabitResponse.model_validate(new_habit)
        attach_activity([habit], subscription_status, tz=tz)
        return {
            "message": HABIT_MESSAGES.CREATED,
            "habit": habit.model_dump(),
        }

    async def get_all(
        self,
        user_id: str,
        subscription_status: str,
        db: AsyncSession,
        tz: str | None = None,
    ) -> list[HabitResponse]:
        from_date, to_date = get_activity_window(subscription_status, tz)
        query = (
            select(Habit)
            .options(
                selectinload(
                    Habit.activity_logs.and_(
                        ActivityLog.activity_date >= from_date,
                        ActivityLog.activity_date <= to_date,
                    )
                )
            )
            .where(Habit.user_id == user_id, Habit.deleted_at.is_(None))
            .order_by(Habit.created_at.desc())
        )
        if subscription_status != "pro":
            query = query.limit(2)

        result = await db.execute(query)
        habits = [HabitResponse.model_validate(h) for h in result.scalars().all()]
        return attach_activity(habits, subscription_status, tz=tz)

    async def get_by_day(
        self,
        user_id: str,
        day_digit: int,
        subscription_status: str,
        db: AsyncSession,
        tz: str | None = None,
    ) -> list[HabitResponse]:
        invalid_day = HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=HABIT_MESSAGES.INVALID_DAY_DIGIT,
        )

        if day_digit not in range(7):
            raise invalid_day

        from_date, to_date = get_activity_window(subscription_status, tz)
        query = (
            select(Habit)
            .options(
                selectinload(
                    Habit.activity_logs.and_(
                        ActivityLog.activity_date >= from_date,
                        ActivityLog.activity_date <= to_date,
                    )
                )
            )
            .where(
                Habit.user_id == user_id,
                Habit.days_of_week.contains([day_digit]),
                Habit.deleted_at.is_(None),
            )
            .order_by(Habit.created_at.desc())
        )
        if subscription_status != "pro":
            query = query.limit(2)

        result = await db.execute(query)
        habits = [HabitResponse.model_validate(h) for h in result.scalars().all()]
        return attach_activity(habits, subscription_status, tz=tz)

    async def get_habit(
        self,
        user_id: str,
        habit_id: str,
        subscription_status: str,
        db: AsyncSession,
        tz: str | None = None,
    ) -> HabitResponse:
        not_found = HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=HABIT_MESSAGES.NOT_FOUND,
        )

        try:
            habit_uuid = UUID(habit_id)
        except (ValueError, TypeError):
            raise not_found

        from_date, to_date = get_activity_window(subscription_status, tz)
        result = await db.execute(
            select(Habit)
            .options(
                selectinload(
                    Habit.activity_logs.and_(
                        ActivityLog.activity_date >= from_date,
                        ActivityLog.activity_date <= to_date,
                    )
                )
            )
            .where(
                Habit.id == habit_uuid,
                Habit.user_id == user_id,
                Habit.deleted_at.is_(None),
            )
        )
        habit = result.scalar_one_or_none()
        if not habit:
            raise not_found

        habit_resp = HabitResponse.model_validate(habit)
        attach_activity([habit_resp], subscription_status, tz=tz)
        return habit_resp

    async def update_habit(
        self,
        habit_id: str,
        user_id: str,
        subscription_status: str,
        payload: UpdateHabitRequest,
        db: AsyncSession,
        tz: str | None = None,
    ) -> dict:
        """Update an existing habit and evaluate standalone & routine compatibility guardrails."""
        not_found = HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=HABIT_MESSAGES.NOT_FOUND,
        )

        try:
            habit_uuid = UUID(habit_id)
        except (ValueError, TypeError):
            raise not_found

        result = await db.execute(
            select(Habit)
            .options(selectinload(Habit.routines), selectinload(Habit.activity_logs))
            .where(
                Habit.id == habit_uuid,
                Habit.user_id == user_id,
                Habit.deleted_at.is_(None),
            )
        )
        habit = result.scalars().first()
        if not habit:
            raise not_found

        habit_days = sorted(set(payload.days_of_week))
        await self._check_reminder_conflict(
            db,
            user_id,
            payload.reminder_time,
            payload.estimated_time,
            habit_days,
            exclude_habit_id=habit_uuid,
        )
        if habit.routines:
            self._validate_habit_routines_compatibility(
                payload.name.strip(), habit_days, payload.reminder_time, habit.routines
            )
        habit.name = payload.name.strip()
        habit.reminder_time = payload.reminder_time
        habit.estimated_time = payload.estimated_time
        habit.days_of_week = habit_days
        await db.commit()

        from_date, to_date = get_activity_window(subscription_status, tz)
        refreshed_result = await db.execute(
            select(Habit)
            .options(
                selectinload(
                    Habit.activity_logs.and_(
                        ActivityLog.activity_date >= from_date,
                        ActivityLog.activity_date <= to_date,
                    )
                )
            )
            .where(Habit.id == habit_uuid)
        )
        habit = refreshed_result.scalar_one()
        habit_resp = HabitResponse.model_validate(habit)
        attach_activity([habit_resp], subscription_status, tz=tz)
        return {
            "message": HABIT_MESSAGES.UPDATED,
            "habit": habit_resp.model_dump(),
        }

    async def delete_habit(self, habit_id: str, user_id: str, db: AsyncSession) -> dict:
        not_found = HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=HABIT_MESSAGES.NOT_FOUND,
        )

        try:
            habit_uuid = UUID(habit_id)
        except (ValueError, TypeError):
            raise not_found

        result = await db.execute(
            select(Habit)
            .options(selectinload(Habit.routines).selectinload(Routine.habits))
            .where(
                Habit.id == habit_uuid,
                Habit.user_id == user_id,
                Habit.deleted_at.is_(None),
            )
        )
        habit = result.scalars().first()
        if not habit:
            raise not_found

        # Routines that only have this habit in them are deleted with it
        active_routines = [r for r in habit.routines if r.deleted_at is None]
        orphaned_routines = [
            r
            for r in active_routines
            if len([h for h in r.habits if h.deleted_at is None]) <= 1
        ]

        for routine in orphaned_routines:
            await db.delete(routine)
        await db.delete(habit)
        await db.commit()

        return {
            "message": (
                HABIT_MESSAGES.HABIT_AND_ROUTINES_DELETED
                if orphaned_routines
                else HABIT_MESSAGES.DELETED
            )
        }

    async def get_activity_log(
        self,
        habit_id: str,
        user_id: str,
        scope: str,
        target_date: str | None,
        db: AsyncSession,
        tz: str | None = None,
    ) -> ActivityLogResponse:
        not_found = HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=HABIT_MESSAGES.NOT_FOUND,
        )
        invalid_date = HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=HABIT_MESSAGES.INVALID_DATE_FORMAT,
        )
        invalid_scope = HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=HABIT_MESSAGES.INVALID_SCOPE,
        )

        try:
            habit_uuid = UUID(habit_id)
        except (ValueError, TypeError):
            raise not_found

        habit_check = await db.execute(
            select(Habit.id).where(
                Habit.id == habit_uuid,
                Habit.user_id == user_id,
                Habit.deleted_at.is_(None),
            )
        )
        if not habit_check.scalar_one_or_none():
            raise not_found

        if target_date:
            try:
                base_date = datetime.strptime(target_date, "%Y-%m-%d").date()
            except ValueError:
                raise invalid_date
        else:
            base_date = today_in(tz)

        from core.utils import generate_activity_grid

        scope = scope.upper()
        if scope not in ("MONTH", "YEAR"):
            raise invalid_scope

        base_date = base_date or today_in(tz)
        if scope == "MONTH":
            from_date = base_date.replace(day=1)
            next_month = from_date.replace(day=28) + timedelta(days=4)
            to_date = next_month - timedelta(days=next_month.day)
        else:
            from_date = base_date.replace(month=1, day=1)
            to_date = base_date.replace(month=12, day=31)

        activity_query = await db.execute(
            select(ActivityLog.activity_date).where(
                ActivityLog.habit_id == habit_uuid,
                ActivityLog.activity_date >= from_date,
                ActivityLog.activity_date <= to_date,
            )
        )
        activity_dates = {row for row in activity_query.scalars().all()}

        grid_data = generate_activity_grid(
            habit_uuid, activity_dates, scope, base_date=base_date, tz=tz
        )
        return ActivityLogResponse(**grid_data)

    async def sync_activity(
        self, user_id: str, payload: SyncActivityRequest, db: AsyncSession
    ) -> dict:
        habit_ids = list({a.habit_id for a in payload.activities})

        habit_check = await db.execute(
            select(Habit.id).where(Habit.id.in_(habit_ids), Habit.user_id == user_id)
        )
        valid_habit_ids = {h for h in habit_check.scalars().all()}

        parsed_activities = []
        for activity in payload.activities:
            if activity.habit_id not in valid_habit_ids:
                continue
            try:
                act_date = date.fromisoformat(activity.date)
            except ValueError:
                continue
            parsed_activities.append((activity, act_date))

        # Batch-fetch all existing logs in a single query
        lookup_pairs = [(a.habit_id, d) for a, d in parsed_activities]
        existing_result = await db.execute(
            select(ActivityLog).where(
                tuple_(ActivityLog.habit_id, ActivityLog.activity_date).in_(
                    lookup_pairs
                )
            )
        )
        existing_map = {
            (log.habit_id, log.activity_date): log
            for log in existing_result.scalars().all()
        }

        processed = 0
        for activity, act_date in parsed_activities:
            existing_log = existing_map.get((activity.habit_id, act_date))

            if activity.action == SyncActionEnum.CHECK_IN:
                if not existing_log:
                    db.add(
                        ActivityLog(habit_id=activity.habit_id, activity_date=act_date)
                    )
                    processed += 1
            elif activity.action == SyncActionEnum.UNDO_CHECK_IN:
                if existing_log:
                    await db.delete(existing_log)
                    processed += 1

        await db.flush()

        user_uuid = UUID(user_id)
        affected_dates = {act_date for _, act_date in parsed_activities}
        if affected_dates:
            active_dates_query = await db.execute(
                select(distinct(ActivityLog.activity_date))
                .join(Habit, ActivityLog.habit_id == Habit.id)
                .where(
                    Habit.user_id == user_uuid,
                    Habit.deleted_at.is_(None),
                    ActivityLog.activity_date.in_(affected_dates),
                )
            )
            dates_with_checkins = set(active_dates_query.scalars().all())
            dates_without_checkins = affected_dates - dates_with_checkins

            user_logs_query = await db.execute(
                select(UserActivityLog.activity_date).where(
                    UserActivityLog.user_id == user_uuid,
                    UserActivityLog.activity_date.in_(affected_dates),
                )
            )
            existing_user_dates = set(user_logs_query.scalars().all())

            for d in dates_with_checkins - existing_user_dates:
                db.add(UserActivityLog(user_id=user_uuid, activity_date=d))

            to_remove = dates_without_checkins & existing_user_dates
            if to_remove:
                await db.execute(
                    delete(UserActivityLog).where(
                        UserActivityLog.user_id == user_uuid,
                        UserActivityLog.activity_date.in_(to_remove),
                    )
                )

        await db.commit()
        return {"message": HABIT_MESSAGES.SYNC_SUCCESSFUL, "processed": processed}

    async def check_in(
        self,
        habit_id: str,
        user_id: str,
        payload: CheckInRequest,
        db: AsyncSession,
        rdb: Redis,
        tz: str | None = None,
    ) -> dict:
        not_found = HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=HABIT_MESSAGES.NOT_FOUND,
        )
        invalid_date = HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=HABIT_MESSAGES.INVALID_DATE_FORMAT,
        )

        try:
            habit_uuid = UUID(habit_id)
        except (ValueError, TypeError):
            raise not_found

        habit_check = await db.execute(
            select(Habit.id).where(
                Habit.id == habit_uuid,
                Habit.user_id == user_id,
                Habit.deleted_at.is_(None),
            )
        )
        if not habit_check.scalar_one_or_none():
            raise not_found

        if payload.date:
            try:
                act_date = date.fromisoformat(payload.date)
            except ValueError:
                raise invalid_date
        else:
            act_date = today_in(tz)

        existing = await db.execute(
            select(ActivityLog).where(
                ActivityLog.habit_id == habit_uuid,
                ActivityLog.activity_date == act_date,
            )
        )
        if not existing.scalars().first():
            db.add(ActivityLog(habit_id=habit_uuid, activity_date=act_date))

        user_uuid = UUID(str(user_id))
        user_log_check = await db.execute(
            select(UserActivityLog.id).where(
                UserActivityLog.user_id == user_uuid,
                UserActivityLog.activity_date == act_date,
            )
        )
        if not user_log_check.scalar_one_or_none():
            db.add(UserActivityLog(user_id=user_uuid, activity_date=act_date))

        await db.commit()

        undo_token = str(uuid4())
        cache_key = f"habit_undo:{user_id}:{habit_uuid}:{act_date.isoformat()}"
        await rdb.set(cache_key, undo_token, ex=300)

        return {
            "message": HABIT_MESSAGES.CHECK_IN_SUCCESSFUL,
            "date": act_date.isoformat(),
            "undo_token": undo_token,
            "undo_expires_in": 300,
        }

    async def undo_check_in(
        self,
        habit_id: str,
        user_id: str,
        payload: CheckInRequest,
        undo_token: str,
        db: AsyncSession,
        rdb: Redis,
        tz: str | None = None,
    ) -> dict:
        not_found = HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=HABIT_MESSAGES.NOT_FOUND,
        )
        invalid_date = HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=HABIT_MESSAGES.INVALID_DATE_FORMAT,
        )
        undo_expired = HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=HABIT_MESSAGES.UNDO_EXPIRED,
        )
        invalid_undo_token = HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=HABIT_MESSAGES.INVALID_UNDO_TOKEN,
        )

        try:
            habit_uuid = UUID(habit_id)
        except (ValueError, TypeError):
            raise not_found

        habit_check = await db.execute(
            select(Habit.id).where(
                Habit.id == habit_uuid,
                Habit.user_id == user_id,
                Habit.deleted_at.is_(None),
            )
        )
        if not habit_check.scalar_one_or_none():
            raise not_found

        if payload.date:
            try:
                act_date = date.fromisoformat(payload.date)
            except ValueError:
                raise invalid_date
        else:
            act_date = today_in(tz)

        cache_key = f"habit_undo:{user_id}:{habit_uuid}:{act_date.isoformat()}"
        cached_token = await rdb.get(cache_key)

        if not cached_token:
            raise undo_expired

        cached_token_str = (
            cached_token.decode("utf-8")
            if isinstance(cached_token, bytes)
            else str(cached_token)
        )
        if cached_token_str != undo_token:
            raise invalid_undo_token

        existing = await db.execute(
            select(ActivityLog).where(
                ActivityLog.habit_id == habit_uuid,
                ActivityLog.activity_date == act_date,
            )
        )
        existing_log = existing.scalars().first()
        if existing_log:
            await db.delete(existing_log)
            await db.flush()

            user_uuid = UUID(str(user_id))
            remaining_check = await db.execute(
                select(ActivityLog.id)
                .join(Habit, ActivityLog.habit_id == Habit.id)
                .where(
                    Habit.user_id == user_uuid,
                    Habit.deleted_at.is_(None),
                    ActivityLog.activity_date == act_date,
                )
                .limit(1)
            )
            if not remaining_check.scalar_one_or_none():
                await db.execute(
                    delete(UserActivityLog).where(
                        UserActivityLog.user_id == user_uuid,
                        UserActivityLog.activity_date == act_date,
                    )
                )

            await db.commit()

        await rdb.delete(cache_key)

        return {
            "message": HABIT_MESSAGES.UNDO_CHECK_IN_SUCCESSFUL,
            "date": act_date.isoformat(),
        }
