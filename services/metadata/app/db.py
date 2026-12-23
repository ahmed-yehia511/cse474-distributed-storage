"""SQLAlchemy models and database helpers for Metadata Service."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    Engine,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


class FileRecord(Base):
    __tablename__ = "files"
    __table_args__ = (
        CheckConstraint("size >= 0", name="ck_files_size_nonneg"),
        CheckConstraint(
            "status IN ('UPLOADING', 'AVAILABLE', 'FAILED')",
            name="ck_files_status",
        ),
        Index("ix_files_owner_id", "owner_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    owner_id = Column(Integer, nullable=False)
    filename = Column(String(255), nullable=False)
    size = Column(BigInteger, nullable=False)
    status = Column(String(16), nullable=False, default="UPLOADING")
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class ChunkRecord(Base):
    __tablename__ = "chunks"
    __table_args__ = (
        UniqueConstraint("file_id", "chunk_no", name="uq_chunks_file_chunk_no"),
        CheckConstraint("chunk_no >= 0", name="ck_chunks_no_nonneg"),
        CheckConstraint("size >= 0", name="ck_chunks_size_nonneg"),
        Index("ix_chunks_file_id", "file_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    file_id = Column(Integer, ForeignKey("files.id", ondelete="CASCADE"), nullable=False)
    chunk_no = Column(Integer, nullable=False)
    hash = Column(String(64), nullable=False)
    size = Column(BigInteger, nullable=False)


class ChunkLocation(Base):
    __tablename__ = "chunk_locations"
    __table_args__ = (
        UniqueConstraint("chunk_id", "node_id", name="uq_chunk_locations_chunk_node"),
        Index("ix_chunk_locations_chunk_id", "chunk_id"),
        Index("ix_chunk_locations_node_id", "node_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    chunk_id = Column(Integer, ForeignKey("chunks.id", ondelete="CASCADE"), nullable=False)
    node_id = Column(String(128), nullable=False)


def create_db_engine(database_url: str) -> Engine:
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    engine = create_engine(database_url, future=True, pool_pre_ping=True, connect_args=connect_args)
    if database_url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _enable_sqlite_fk(dbapi_conn, _record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
    return engine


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
