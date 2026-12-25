"""Calendar and attribution regressions found while integrating recurring invoices."""

import uuid
from datetime import UTC, date, datetime, tzinfo
from typing import ClassVar, Self, override

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import app_clock
from app.models.app_settings import AppSetting
from app.models.user import User
from app.models.workspace import Workspace
from app.services import admin_service
from app.services import invoice_schedule_service as schedules
from app.tasks import invoice_schedule_tasks
from tests.clock_helpers import instant_in


class FrozenDatetime(datetime):
    instant: ClassVar[datetime]


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> type[FrozenDatetime]:
    class FixedDatetime(FrozenDatetime):
        instant = datetime(2026, 10, 5, 1, tzinfo=UTC)

        @classmethod
        @override
        def now(cls, tz: tzinfo | None = None) -> Self:
            return instant_in(cls, cls.instant, tz)

    monkeypatch.setattr(app_clock, "datetime", FixedDatetime)
    monkeypatch.setattr(schedules, "datetime", FixedDatetime)
    return FixedDatetime


@pytest.mark.parametrize(
    ("zone", "instant", "local_day"),
    [
        ("America/Los_Angeles", datetime(2026, 10, 5, 1, tzinfo=UTC), date(2026, 10, 4)),
        ("Asia/Tokyo", datetime(2026, 10, 4, 23, tzinfo=UTC), date(2026, 10, 5)),
    ],
)
async def test_schedule_creation_keeps_the_workspace_first_period(
    client: AsyncClient,
    auth_headers: dict[str, str],
    session: AsyncSession,
    test_workspace: Workspace,
    frozen_clock: type[FrozenDatetime],
    zone: str,
    instant: datetime,
    local_day: date,
) -> None:
    frozen_clock.instant = instant
    test_workspace.kind = "business"
    test_workspace.timezone = zone
    session.add(AppSetting(key="timezone", value="UTC"))
    await session.commit()
    headers = {**auth_headers, "X-Workspace-Id": str(test_workspace.id)}

    # Both choosing "today" and leaving the default must keep period one.
    date_choices: tuple[dict[str, str], ...] = ({"start_date": local_day.isoformat()}, {})
    for dates in date_choices:
        response = await client.post(
            "/api/invoice-schedules",
            headers=headers,
            json={
                "name": "Monthly retainer",
                "frequency": "monthly",
                **dates,
                "lines": [{"description": "Service", "unit_price": "100"}],
            },
        )
        assert response.status_code == 201, response.text
        assert response.json()["start_date"] == local_day.isoformat()
        assert response.json()["next_sequence"] == 1
        assert response.json()["next_period_start"] == local_day.isoformat()


@pytest.mark.parametrize(
    ("zone", "instant", "expected_count"),
    [
        ("America/Los_Angeles", datetime(2026, 10, 5, 1, tzinfo=UTC), 0),
        ("Asia/Tokyo", datetime(2026, 10, 4, 23, tzinfo=UTC), 1),
    ],
)
async def test_schedule_worker_uses_each_workspace_calendar(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    frozen_clock: type[FrozenDatetime],
    zone: str,
    instant: datetime,
    expected_count: int,
) -> None:
    frozen_clock.instant = instant
    test_workspace.timezone = zone
    session.add(AppSetting(key="timezone", value="UTC"))
    schedule = await schedules.create_schedule(
        session,
        test_workspace.id,
        test_user.id,
        {
            "name": "Retainer",
            "frequency": "monthly",
            "start_date": date(2026, 10, 5),
            "lines": [{"description": "Service", "unit_price": "100"}],
        },
        today=date(2026, 10, 1),
    )
    await session.commit()
    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    assert await invoice_schedule_tasks._generate_one(maker, schedule.id) == expected_count
    # The next hourly pass cannot bill the same period twice.
    assert await invoice_schedule_tasks._generate_one(maker, schedule.id) == 0
    await session.refresh(schedule)
    assert schedule.next_sequence == 1 + expected_count


@pytest.mark.parametrize(
    ("cached_zone", "saved_zone", "expected_count"),
    [("UTC", "America/Los_Angeles", 0), ("America/Los_Angeles", "UTC", 1)],
)
async def test_schedule_worker_reads_past_a_stale_application_timezone(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    frozen_clock: type[FrozenDatetime],
    cached_zone: str,
    saved_zone: str,
    expected_count: int,
) -> None:
    setting = AppSetting(key="timezone", value=cached_zone)
    session.add(setting)
    schedule = await schedules.create_schedule(
        session,
        test_workspace.id,
        test_user.id,
        {
            "name": "Retainer",
            "frequency": "monthly",
            "start_date": date(2026, 10, 5),
            "lines": [{"description": "Service", "unit_price": "100"}],
        },
        today=date(2026, 10, 1),
    )
    await session.commit()
    assert str(await app_clock.get_timezone(session)) == cached_zone
    # A different process saves the setting without invalidating this cache.
    setting.value = saved_zone
    await session.commit()
    assert str(await app_clock.get_timezone(session)) == cached_zone
    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    assert await invoice_schedule_tasks._generate_one(maker, schedule.id) == expected_count
    await session.refresh(schedule)
    assert schedule.next_sequence == 1 + expected_count


async def test_deleting_a_schedule_author_preserves_and_continues_billing(
    postgres_sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_sessions() as session:
        admin = User(
            id=uuid.uuid4(),
            email="admin@example.invalid",
            hashed_password="unused",
            is_active=True,
            is_superuser=True,
            is_verified=True,
        )
        author = User(
            id=uuid.uuid4(),
            email="author@example.invalid",
            hashed_password="unused",
            is_active=True,
            is_superuser=False,
            is_verified=True,
        )
        session.add_all([admin, author])
        await session.flush()
        workspace = Workspace(
            id=uuid.uuid4(),
            name="Business",
            kind="business",
            created_by_user_id=admin.id,
        )
        session.add(workspace)
        await session.flush()
        schedule = await schedules.create_schedule(
            session,
            workspace.id,
            author.id,
            {
                "name": "Retainer",
                "frequency": "monthly",
                "start_date": date(2026, 10, 5),
                "lines": [{"description": "Service", "unit_price": "100"}],
            },
            today=date(2026, 10, 1),
        )
        author_id = author.id
        await session.commit()

        assert await admin_service.delete_user(session, author_id, admin.id, reason="Support ticket 12")
        await session.refresh(schedule)
        assert await session.get(User, author_id) is None
        assert schedule.user_id is None
        assert schedule.status == "active"
        [invoice] = await schedules.generate_due(session, schedule, today=date(2026, 10, 5))
        await session.commit()
        assert invoice.user_id is None
        assert invoice.workspace_id == workspace.id
        assert invoice.status == "open"
        assert invoice.sequence == 1
        assert invoice.total == 100
        assert schedule.next_sequence == 2
