"""SQLAlchemy SQLite models for Storage Node Service."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Engine,
    Float,
    Index,
    Integer,
    String,
    create_engine,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


class StoredObject(Base):
    __tablename__ = "objects"
    __table_args__ = (
        CheckConstraint("size >= 0", name="ck_objects_size_nonneg"),
    )

    chunk_id = Column(String(128), primary_key=True)
    path = Column(String(512), nullable=False)
    size = Column(BigInteger, nullable=False)
    hash = Column(String(64), nullable=False)


class ChaosRule(Base):
    __tablename__ = "chaos_rules"
    __table_args__ = (
        CheckConstraint("type IN ('latency', 'error_rate')", name="ck_chaos_type"),
        Index("ix_chaos_rules_type", "type", unique=True),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    type = Column(String(32), nullable=False, unique=True)
    value = Column(Float, nullable=False, default=0.0)
    enabled = Column(Boolean, nullable=False, default=False)


def create_sqlite_engine(sqlite_path: str) -> Engine:
    Path(sqlite_path).parent.mkdir(parents=True, exist_ok=True)
    return create_engine(
        f"sqlite:///{sqlite_path}",
        future=True,
        connect_args={"check_same_thread": False},
    )


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def init_db(engine: Engine) -> None:
    Base.metadata.create_all(bind=engine)


def check_storage_health(engine: Engine, objects_dir: Path) -> tuple[bool, str]:
    try:
        objects_dir.mkdir(parents=True, exist_ok=True)
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, "ok"
    except Exception as exc:
        return False, str(exc)
