"""SQLAlchemy models and database helpers for Replication Service."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Engine,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    select,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


class ReplicationPolicy(Base):
    __tablename__ = "replication_policies"
    __table_args__ = (
        CheckConstraint("default_factor >= 1", name="ck_policy_factor_pos"),
    )

    id = Column(Integer, primary_key=True)
    default_factor = Column(Integer, nullable=False, default=2)


class ReplicationTask(Base):
    __tablename__ = "replication_tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING', 'IN_PROGRESS', 'COMPLETED', 'FAILED')",
            name="ck_replication_tasks_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_replication_tasks_attempts_nonneg"),
        Index("ix_replication_tasks_status_created", "status", "created_at"),
        Index("ix_replication_tasks_chunk_id", "chunk_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    chunk_id = Column(String(128), nullable=False)
    source_node = Column(String(128), nullable=False)
    target_node = Column(String(128), nullable=False)
    replace_node = Column(String(128), nullable=True)
    expected_hash = Column(String(64), nullable=True)
    status = Column(String(16), nullable=False, default="PENDING")
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


def create_db_engine(database_url: str) -> Engine:
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    return create_engine(database_url, future=True, pool_pre_ping=True, connect_args=connect_args)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def init_db(engine: Engine, default_factor: int = 2) -> None:
    Base.metadata.create_all(bind=engine)
    with Session(engine) as db:
        policy = db.execute(
            select(ReplicationPolicy).where(ReplicationPolicy.id == 1)
        ).scalar_one_or_none()
        if policy is None:
            db.add(ReplicationPolicy(id=1, default_factor=default_factor))
            db.commit()


def check_db_health(engine: Engine) -> tuple[bool, str]:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, "ok"
    except Exception as exc:
        return False, str(exc)
