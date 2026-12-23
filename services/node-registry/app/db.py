"""SQLAlchemy models and database helpers for Node Registry Service."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Engine,
    Index,
    Integer,
    String,
    create_engine,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


class StorageNodeRecord(Base):
    __tablename__ = "nodes"
    __table_args__ = (
        CheckConstraint("status IN ('UP', 'DOWN')", name="ck_nodes_status"),
        CheckConstraint("used_bytes >= 0", name="ck_nodes_used_bytes_nonneg"),
        Index("ix_nodes_name", "name", unique=True),
        Index("ix_nodes_status_last_seen", "status", "last_seen"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(128), nullable=False, unique=True)
    base_url = Column(String(512), nullable=False)
    last_seen = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
    status = Column(String(16), nullable=False, default="UP")
    used_bytes = Column(BigInteger, nullable=False, default=0)
    notification_pending = Column(Boolean, nullable=False, default=False)
    notified_at = Column(DateTime(timezone=True), nullable=True)


def create_db_engine(database_url: str) -> Engine:
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    return create_engine(database_url, future=True, pool_pre_ping=True, connect_args=connect_args)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(bind=engine)


def check_db_health(engine: Engine) -> tuple[bool, str]:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, "ok"
    except Exception as exc:
        return False, str(exc)
