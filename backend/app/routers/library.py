"""Universe organization and compact library group summaries."""

from .. import api_schemas as contracts
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud, models
from ..database import get_db
from ..services.library import LibraryBookInfo, library_book_info, library_groups
from ..services.library_groups import LibraryGroup, LibraryGroupsPage

router = APIRouter(prefix="/api/library", tags=["library"])


class UniverseMembership(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    book_id: int | None = None
    series: str | None = None


@router.get("/groups", response_model=list[LibraryGroup] | LibraryGroupsPage)
async def groups(
    group_by: Literal["series", "universe"] = "series",
    q: str = "",
    universe: int | None = Query(default=None, ge=0),
    source: Literal["web", "epub", "audiobook"] | None = None,
    genre: str | None = None,
    audiobook: Literal["available", "none", "playable", "unplayable"] | None = None,
    review: Literal["missing-series", "refreshing", "refresh-error"] | None = None,
    sort_by: Literal["title", "author", "word_count", "created_at", "updated_at"] = "title",
    sort_order: Literal["asc", "desc"] = "asc",
    limit: int | None = Query(default=None, ge=1, le=100),
    cursor: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> list[LibraryGroup] | LibraryGroupsPage:
    return await library_groups(
        db,
        group_by=group_by,
        q=q,
        universe=universe,
        source=source,
        genre=genre,
        audiobook=audiobook,
        review=review,
        sort_by=sort_by,
        sort_order=sort_order,
        limit=limit,
        cursor=cursor,
    )


@router.get("/universes", response_model=list[contracts.UniverseSummary])
async def universes(db: AsyncSession = Depends(get_db)) -> list[contracts.UniverseSummary]:
    rows = (await db.execute(select(models.Universe).order_by(models.Universe.name_key))).scalars()
    return [{"id": row.id, "name": row.name} for row in rows]


@router.get("/books/{book_id}/info", response_model=LibraryBookInfo)
async def book_info(book_id: int, db: AsyncSession = Depends(get_db)) -> LibraryBookInfo:
    if not await crud.get_book(db, book_id):
        raise HTTPException(404, "Book not found")
    return (await library_book_info(db, [book_id]))[book_id]


@router.put("/universe-membership", response_model=contracts.UniverseMembershipResult)
async def set_membership(body: UniverseMembership, db: AsyncSession = Depends(get_db)) -> contracts.UniverseMembershipResult:
    series = (body.series or "").strip()
    if bool(series) == (body.book_id is not None):
        raise HTTPException(422, "Choose either a series or a standalone book")
    book = None
    mapping = None
    if series:
        books = await crud.get_books_by_series(db, series, limit=1)
        if not books:
            raise HTTPException(404, "Series not found")
        series = books[0].series or series
        mapping = await db.get(models.UniverseSeries, series.lower())
    else:
        assert body.book_id is not None  # The exclusive series/book validation above guarantees this.
        book = await crud.get_book(db, body.book_id)
        if not book:
            raise HTTPException(404, "Book not found")
        if book.series:
            raise HTTPException(409, "Assign the universe to this book's series instead")

    name = " ".join((body.name or "").split())
    universe = None
    if name:
        key = name.casefold()
        if len(key) > 200:
            raise HTTPException(422, "Universe name is too long")
        universe = (await db.execute(select(models.Universe).where(models.Universe.name_key == key))).scalar_one_or_none()
        if universe is None:
            try:
                async with db.begin_nested():
                    universe = models.Universe(name=name, name_key=key)
                    db.add(universe)
                    await db.flush()
            except IntegrityError:
                universe = (await db.execute(select(models.Universe).where(models.Universe.name_key == key))).scalar_one()
    if book:
        book.universe_id = universe.id if universe else None
    elif universe:
        if mapping:
            mapping.universe_id = universe.id
        else:
            db.add(models.UniverseSeries(series_key=series.lower(), universe_id=universe.id))
    elif mapping:
        await db.delete(mapping)
    await db.commit()
    return {"universe_id": universe.id if universe else None, "universe_name": universe.name if universe else None}


@router.get("/web-checks", response_model=list[contracts.WebCheck])
async def web_checks(db: AsyncSession = Depends(get_db)) -> list[contracts.WebCheck]:
    from sqlalchemy import func

    latest = (
        select(
            models.BookLog.id,
            func.row_number()
            .over(partition_by=models.BookLog.book_id, order_by=(models.BookLog.timestamp.desc(), models.BookLog.id.desc()))
            .label("rank"),
        )
        .join(models.Book, models.Book.id == models.BookLog.book_id)
        .where(
            models.Book.deleted_at.is_(None),
            models.Book.source_type == models.SourceType.web,
            models.BookLog.entry_type.in_(["checked", "updated", "added", "error"]),
        )
        .subquery()
    )
    result = await db.execute(select(models.BookLog).join(latest, models.BookLog.id == latest.c.id).where(latest.c.rank == 1))
    # The latest check is usually "no changes", so the last check that actually
    # brought in chapters is reported alongside it.
    latest_update = (
        select(
            models.BookLog.id,
            func.row_number()
            .over(partition_by=models.BookLog.book_id, order_by=(models.BookLog.timestamp.desc(), models.BookLog.id.desc()))
            .label("rank"),
        )
        .where(models.BookLog.entry_type == "updated")
        .subquery()
    )
    updates = {
        row.book_id: row
        for row in (
            await db.execute(
                select(models.BookLog)
                .join(latest_update, models.BookLog.id == latest_update.c.id)
                .where(latest_update.c.rank == 1)
            )
        ).scalars()
    }
    checks: list[contracts.WebCheck] = []
    for row in result.scalars():
        update = updates.get(row.book_id)
        chapters_added = None
        if update is not None and update.new_chapter_count is not None:
            chapters_added = max(update.new_chapter_count - (update.previous_chapter_count or 0), 0)
        checks.append(
            {
                "book_id": row.book_id,
                "entry_type": row.entry_type,
                "timestamp": row.timestamp,
                "previous_chapter_count": row.previous_chapter_count,
                "new_chapter_count": row.new_chapter_count,
                "words_added": row.words_added,
                "detail": row.detail,
                "last_update_at": update.timestamp if update is not None else None,
                "last_update_chapters_added": chapters_added,
                "last_update_words_added": update.words_added if update is not None else None,
            }
        )
    return checks


@router.get("/web-updates", response_model=list[contracts.WebUpdateEvent])
async def web_updates(
    days: int = Query(default=30, ge=1, le=365), db: AsyncSession = Depends(get_db)
) -> list[contracts.WebUpdateEvent]:
    """Every check that brought in new content for a followed story, newest first."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = await db.execute(
        select(models.BookLog, models.Book)
        .join(models.Book, models.Book.id == models.BookLog.book_id)
        .where(
            models.Book.deleted_at.is_(None),
            models.Book.source_type == models.SourceType.web,
            models.BookLog.entry_type == "updated",
            models.BookLog.timestamp >= since,
        )
        .order_by(models.BookLog.timestamp.desc(), models.BookLog.id.desc())
        .limit(1000)
    )
    events: list[contracts.WebUpdateEvent] = []
    for log, book in rows.all():
        assert log.timestamp is not None  # The filter above excludes rows without a timestamp.
        events.append(
            {
                "id": log.id,
                "book_id": book.id,
                "title": book.title or "",
                "author": book.author,
                "has_cover": bool(book.cover_path),
                "timestamp": log.timestamp,
                "chapters_added": (
                    max((log.new_chapter_count or 0) - (log.previous_chapter_count or 0), 0)
                    if log.new_chapter_count is not None
                    else 0
                ),
                "words_added": max(log.words_added or 0, 0),
                "chapter_count": log.new_chapter_count,
            }
        )
    return events
