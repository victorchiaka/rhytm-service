import uuid

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import relationship

from core.models.routine import routine_habits
from db.database import Base


class Habit(Base):
    __tablename__ = "habits"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name = Column(Text, nullable=False)
    reminder_time = Column(Text, nullable=False)
    estimated_time = Column(Text, nullable=False, server_default="00:15:00")
    days_of_week = Column(ARRAY(Integer), nullable=False)
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    deletion_id = Column(
        UUID(as_uuid=True),
        ForeignKey("deletions.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    user = relationship("User", back_populates="habits")
    routines = relationship(
        "Routine", secondary=routine_habits, back_populates="habits"
    )
    deletion = relationship("Deletion", foreign_keys=[deletion_id])
    activity_logs = relationship(
        "ActivityLog",
        back_populates="habit",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class ActivityLog(Base):
    __tablename__ = "activity_log"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    habit_id = Column(
        UUID(as_uuid=True), ForeignKey("habits.id", ondelete="CASCADE"), nullable=False
    )
    activity_date = Column(Date, nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    habit = relationship("Habit", back_populates="activity_logs")

    __table_args__ = (
        UniqueConstraint("habit_id", "activity_date", name="idx_activity_lookup"),
    )
