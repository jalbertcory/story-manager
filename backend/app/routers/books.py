"""Book CRUD, search, chapter listing, and download endpoints."""

import asyncio
from pydantic import ValidationError
from ..book_snapshots import BookSnapshot
from .. import api_schemas as contracts
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Literal, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud, epub_editor, models, schemas
from ..config import LIBRARY_PATH, RECYCLE_BIN_RETENTION_DAYS
from ..database import get_db
from ..services.catalog import build_book_catalog_page, normalize_genre_tags
from ..services.audiobook_import import AUDIO_EXTENSIONS, imported_audiobook_dir
from ..services.chapter_history import build_chapter_update_history
from ..services.library_paths import book_audiobook_dir, remove_empty_parent_dirs
from ..services.metadata_jobs import queue_metadata_sync_job
from ..services.processing_queue import queue_processing_job
from ..services.book_recovery import (
    add_book_revision,
    get_book_revision,
    get_book_revisions,
    restore_snapshot,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def _recovery_files_available(book: models.Book) -> bool:
    paths = [book.immutable_path, book.current_path]
    return any(path and (LIBRARY_PATH.parent / path).is_file() for path in paths)


def _remove_book_files(book_id: int, relative_paths: list[str | None]) -> list[str]:
    removed_paths: list[str] = []

    for relative_path in relative_paths:
        if not relative_path:
            continue

        full_path = LIBRARY_PATH.parent / relative_path
        if full_path.exists():
            full_path.unlink()
            removed_paths.append(str(relative_path))
            remove_empty_parent_dirs(full_path)

    audiobook_dir = book_audiobook_dir(book_id)
    if audiobook_dir.exists():
        removed_paths.extend(str(path.relative_to(LIBRARY_PATH.parent)) for path in audiobook_dir.rglob("*") if path.is_file())
        shutil.rmtree(audiobook_dir)

    return removed_paths


async def _permanently_delete_book(db: AsyncSession, book: models.Book) -> None:
    """Delete the record before its files, so a failed commit never strands a row without files.

    Files left behind by a failed unlink are orphans that storage cleanup removes.
    """
    book_id = book.id
    relative_paths = [book.immutable_path, book.current_path, book.cover_path]
    await crud.delete_book(db, book=book)
    try:
        await asyncio.to_thread(_remove_book_files, book_id, relative_paths)
    except OSError:
        logger.exception("Deleted book %s but could not remove all of its files.", book.id)


def _book_cleanup_preview(book: models.Book, log_entries: int = 0) -> contracts.BookRemovalPreview:
    files: list[contracts.FileSize] = []

    for relative_path in [book.immutable_path, book.current_path, book.cover_path]:
        if not relative_path:
            continue

        full_path = LIBRARY_PATH.parent / relative_path
        size_bytes = full_path.stat().st_size if full_path.exists() and full_path.is_file() else 0
        files.append({"path": relative_path, "size_bytes": size_bytes})

    audiobook_dir = book_audiobook_dir(book.id)
    if audiobook_dir.exists():
        files.extend(
            {
                "path": str(path.relative_to(LIBRARY_PATH.parent)),
                "size_bytes": path.stat().st_size,
            }
            for path in audiobook_dir.rglob("*")
            if path.is_file()
        )

    return {
        "id": book.id,
        "title": book.title,
        "author": book.author,
        "files": files,
        "log_entries": log_entries,
    }


@router.get("/api/books", response_model=List[schemas.Book])
async def get_all_books(
    skip: int = 0,
    limit: int = 100,
    sort_by: str = "title",
    sort_order: str = "asc",
    db: AsyncSession = Depends(get_db),
) -> List[schemas.Book]:
    books = await crud.get_books(db, skip=skip, limit=limit, sort_by=sort_by, sort_order=sort_order)
    return [schemas.Book.model_validate(book) for book in books]


@router.get("/api/books/catalog", response_model=schemas.BookCatalogPage)
async def get_book_catalog(
    q: Optional[str] = None,
    series: Optional[str] = None,
    universe: Optional[int] = Query(default=None, ge=0),
    source: Optional[Literal["web", "epub", "audiobook"]] = None,
    view: Literal["all", "series", "standalone", "web"] = "series",
    review: Optional[Literal["missing-series", "refreshing", "refresh-error"]] = None,
    audiobook: Optional[Literal["available", "none", "playable", "unplayable"]] = None,
    genre: Optional[str] = None,
    sort_by: Literal[
        "title", "author", "word_count", "created_at", "updated_at", "audiobook_enabled", "series_index"
    ] = "title",
    sort_order: Literal["asc", "desc"] = "asc",
    limit: int = Query(default=30, ge=1, le=100),
    cursor: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
) -> schemas.BookCatalogPage:
    return await build_book_catalog_page(
        db,
        q=q,
        series=series,
        universe=universe,
        source=source,
        view=view,
        review=review,
        audiobook=audiobook,
        genre=genre,
        sort_by=sort_by,
        sort_order=sort_order,
        limit=limit,
        cursor=cursor,
    )


@router.get("/api/series", response_model=List[str])
async def list_series(db: AsyncSession = Depends(get_db)) -> List[str]:
    """Return all distinct series names in the library, sorted alphabetically."""
    return await crud.get_all_series(db)


@router.put("/api/series/{series_name}", response_model=contracts.SeriesRenamed)
async def rename_series(
    series_name: str, body: schemas.SeriesRename, db: AsyncSession = Depends(get_db)
) -> contracts.SeriesRenamed:
    """Rename a series, updating all books that belong to it."""
    new_name = body.new_name.strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="New series name cannot be empty")
    books = await crud.get_books_by_series(db, series=series_name, skip=0, limit=100000)
    for book in books:
        add_book_revision(
            db,
            book,
            action="series_changed",
            summary=f'Series renamed from "{series_name}" to "{new_name}"',
        )
    count = await crud.rename_series(db, old_name=series_name, new_name=new_name)
    if count == 0:
        raise HTTPException(status_code=404, detail="No books found with that series name")
    return {"updated": count, "old_name": series_name, "new_name": new_name}


@router.post("/api/series/merge", response_model=contracts.SeriesMerged)
async def merge_series(body: schemas.SeriesMerge, db: AsyncSession = Depends(get_db)) -> contracts.SeriesMerged:
    """Merge source series into target series."""
    source = body.source.strip()
    target = body.target.strip()
    if not source or not target:
        raise HTTPException(status_code=400, detail="Source and target series names are required")
    if source.lower() == target.lower():
        raise HTTPException(status_code=400, detail="Source and target series must be different")
    books = await crud.get_books_by_series(db, series=source, skip=0, limit=100000)
    for book in books:
        add_book_revision(
            db,
            book,
            action="series_changed",
            summary=f'Merged series "{source}" into "{target}"',
        )
    count = await crud.merge_series(db, source=source, target=target)
    if count == 0:
        raise HTTPException(status_code=404, detail="No books found in source series")
    return {"merged": count, "source": source, "target": target}


@router.post("/api/series/{series_name}/reorder", response_model=contracts.SeriesReordered)
async def reorder_series(
    series_name: str, body: schemas.SeriesReorder, db: AsyncSession = Depends(get_db)
) -> contracts.SeriesReordered:
    """Persist the order of every book in a series."""
    books = await crud.get_books_by_series(db, series=series_name, skip=0, limit=100000)
    for book in books:
        add_book_revision(
            db,
            book,
            action="series_changed",
            summary=f'Reordered series "{series_name}"',
        )
    count = await crud.reorder_series_books(db, series=series_name, ordered_book_ids=body.ordered_book_ids)
    if count == 0:
        raise HTTPException(status_code=404, detail="No books found with that series name")
    return {"updated": count, "series": series_name}


@router.get("/api/series/{series_name}/genres", response_model=schemas.SeriesMetadataSummary)
async def get_series_genres(
    series_name: str,
    db: AsyncSession = Depends(get_db),
) -> schemas.SeriesMetadataSummary:
    books = await crud.get_books_by_series(db, series=series_name, skip=0, limit=1)
    if not books:
        raise HTTPException(status_code=404, detail="No books found with that series name")

    canonical_name = books[0].series or series_name
    metadata = await crud.get_series_metadata(db, canonical_name)
    return schemas.SeriesMetadataSummary(
        series_name=canonical_name,
        user_genre_tags=list(metadata.user_genre_tags or []) if metadata else [],
    )


@router.put("/api/series/{series_name}/genres", response_model=schemas.SeriesMetadataSummary)
async def update_series_genres(
    series_name: str,
    body: schemas.SeriesGenresUpdate,
    db: AsyncSession = Depends(get_db),
) -> schemas.SeriesMetadataSummary:
    books = await crud.get_books_by_series(db, series=series_name, skip=0, limit=1)
    if not books:
        raise HTTPException(status_code=404, detail="No books found with that series name")

    crud.validate_genre_tags(body.user_genre_tags)
    canonical_name = books[0].series or series_name
    user_genre_tags = normalize_genre_tags(body.user_genre_tags)
    metadata = await crud.set_series_user_genre_tags(
        db,
        series_name=canonical_name,
        user_genre_tags=user_genre_tags,
    )
    return schemas.SeriesMetadataSummary(
        series_name=canonical_name,
        user_genre_tags=list(metadata.user_genre_tags or []) if metadata else [],
    )


@router.get("/api/books/search", response_model=List[schemas.Book])
async def search_books_unified(
    q: str,
    skip: int = 0,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
) -> List[models.Book]:
    return await crud.search_books(db, q=q, skip=skip, limit=limit)


@router.get("/api/books/search/author/{author}", response_model=List[schemas.Book])
async def search_books_by_author(
    author: str, skip: int = 0, limit: int = 100, db: AsyncSession = Depends(get_db)
) -> List[models.Book]:
    return await crud.get_books_by_author(db, author=author, skip=skip, limit=limit)


@router.get("/api/books/search/series/{series}", response_model=List[schemas.Book])
async def search_books_by_series(
    series: str, skip: int = 0, limit: int = 100, db: AsyncSession = Depends(get_db)
) -> List[models.Book]:
    return await crud.get_books_by_series(db, series=series, skip=skip, limit=limit)


@router.get("/api/books/count", response_model=contracts.BookCount)
async def count_books_endpoint(q: Optional[str] = None, db: AsyncSession = Depends(get_db)) -> contracts.BookCount:
    total = await crud.count_books(db, q=q)
    return {"total": total}


@router.get("/api/books/details", response_model=List[schemas.Book])
async def get_book_details(book_ids: List[int] = Query(alias="ids"), db: AsyncSession = Depends(get_db)) -> List[schemas.Book]:
    books = await crud.get_books_by_ids(db, book_ids=book_ids)
    return [schemas.Book.model_validate(book) for book in books]


@router.get("/api/books/{book_id}/update-history", response_model=schemas.BookChapterUpdateHistory)
async def get_book_update_history(book_id: int, db: AsyncSession = Depends(get_db)) -> schemas.BookChapterUpdateHistory:
    db_book = await crud.get_book(db, book_id=book_id)
    if db_book is None:
        raise HTTPException(status_code=404, detail="Book not found")

    logs = await crud.get_book_logs(db, book_id)
    return build_chapter_update_history(book_id, logs)


@router.get("/api/books/{book_id}", response_model=schemas.Book)
async def get_book(book_id: int, db: AsyncSession = Depends(get_db)) -> models.Book:
    db_book = await crud.get_book(db, book_id=book_id)
    if db_book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    return db_book


@router.put("/api/books/{book_id}", response_model=schemas.Book)
async def update_book_details(
    book_id: int,
    book_update: schemas.BookUpdate,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> models.Book:
    db_book = await crud.get_book(db, book_id=book_id)
    if db_book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    previous_title = db_book.title
    previous_author = db_book.author
    previous_series = db_book.series
    previous_remote_ids = db_book.metadata_remote_ids
    if book_update.user_genre_tags is not None:
        book_update.user_genre_tags = normalize_genre_tags(book_update.user_genre_tags)
    update_dict = book_update.model_dump(exclude_unset=True)
    changed_fields = [key for key, value in update_dict.items() if getattr(db_book, key) != value]
    if changed_fields:
        if any(field in {"removed_chapters", "content_selectors"} for field in changed_fields):
            action = "cleaning_rules_changed"
            summary = "Changed EPUB cleaning rules"
        elif any(field in {"series", "series_index"} for field in changed_fields):
            action = "series_changed"
            summary = "Changed series information"
        else:
            action = "metadata_changed"
            summary = "Changed " + ", ".join(field.replace("_", " ") for field in changed_fields)
        add_book_revision(db, db_book, action=action, summary=summary)
    updated_book = await crud.update_book(db=db, book=db_book, update_data=book_update)
    if "content_selectors" in update_dict or "removed_chapters" in update_dict:
        job = await queue_processing_job(
            db=db,
            job_type="clean_book",
            book_id=updated_book.id,
            target_type="book",
            target_id=updated_book.id,
            target_content_version=updated_book.content_version,
            dedupe_key=f"clean_book:book:{updated_book.id}",
            progress_detail="Queued after changing book cleaning rules",
        )
        response.headers["X-Processing-Job-Id"] = str(job.id)
    if (
        updated_book.title != previous_title
        or updated_book.author != previous_author
        or updated_book.series != previous_series
        or updated_book.metadata_remote_ids != previous_remote_ids
    ):
        await queue_metadata_sync_job(db, trigger="book_update", book_ids=[updated_book.id])
    if updated_book.series != previous_series:
        characters = await crud.audiobook.get_characters_for_book(db, updated_book.id)
        if updated_book.series and characters:
            await crud.audiobook.sync_book_roster_with_series(
                db,
                updated_book,
                characters,
                prefer_series=True,
            )
        elif not updated_book.series:
            await crud.audiobook.unlink_book_roster_from_series(db, updated_book.id)
        await crud.cleanup_orphaned_series_metadata(db)
    return updated_book


@router.get("/api/books/{book_id}/revisions", response_model=List[schemas.BookRevision])
async def list_book_revisions(book_id: int, db: AsyncSession = Depends(get_db)) -> list[models.BookRevision]:
    book = await crud.get_book(db, book_id=book_id)
    if book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    return await get_book_revisions(db, book_id)


@router.post("/api/books/{book_id}/revisions/{revision_id}/restore", response_model=schemas.Book)
async def restore_book_revision(
    book_id: int,
    revision_id: int,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> models.Book:
    book = await crud.get_book(db, book_id=book_id)
    revision = await get_book_revision(db, book_id, revision_id)
    if book is None or revision is None:
        raise HTTPException(status_code=404, detail="Book revision not found")

    try:
        snapshot = BookSnapshot.model_validate(revision.snapshot)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422, detail="This revision contains invalid book data and cannot be restored."
        ) from exc

    previous_rules = (list(book.removed_chapters or []), list(book.content_selectors or []))
    add_book_revision(db, book, action="revision_restored", summary=f"Restored revision {revision.id}: {revision.summary}")
    restore_snapshot(book, snapshot)
    await db.commit()
    await db.refresh(book)

    current_rules = (list(book.removed_chapters or []), list(book.content_selectors or []))
    if current_rules != previous_rules:
        job = await queue_processing_job(
            db=db,
            job_type="clean_book",
            book_id=book.id,
            target_type="book",
            target_id=book.id,
            target_content_version=book.content_version,
            dedupe_key=f"clean_book:book:{book.id}",
            progress_detail="Queued after restoring book history",
        )
        response.headers["X-Processing-Job-Id"] = str(job.id)
    return book


@router.post("/api/books/{book_id}/restore-original", response_model=schemas.Book)
async def restore_original_epub(book_id: int, db: AsyncSession = Depends(get_db)) -> models.Book:
    book = await crud.get_book(db, book_id=book_id)
    if book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    if not book.immutable_path or not book.current_path:
        raise HTTPException(status_code=409, detail="This book does not have both an original and current EPUB file.")

    immutable_path = LIBRARY_PATH.parent / book.immutable_path
    current_path = LIBRARY_PATH.parent / book.current_path
    if not immutable_path.is_file():
        raise HTTPException(status_code=409, detail="The original EPUB file is missing.")

    add_book_revision(
        db,
        book,
        action="original_restored",
        summary="Restored the current EPUB from the immutable original",
    )
    book.removed_chapters = []
    book.content_selectors = []
    current_path.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(shutil.copy2, immutable_path, current_path)
    book.current_word_count = await asyncio.to_thread(epub_editor.get_word_count, str(current_path))
    await crud.touch_book_content(db, book)
    await db.commit()
    await db.refresh(book)
    return book


@router.get("/api/books/{book_id}/chapters", response_model=list[epub_editor.EpubChapter])
async def get_book_chapters(book_id: int, db: AsyncSession = Depends(get_db)) -> list[epub_editor.EpubChapter]:
    db_book = await crud.get_book(db, book_id=book_id)
    if db_book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    if not db_book.immutable_path:
        raise HTTPException(status_code=404, detail="EPUB file not found")

    epub_path = LIBRARY_PATH.parent / db_book.immutable_path
    if not epub_path.exists():
        raise HTTPException(status_code=404, detail="EPUB file not found")

    return await asyncio.to_thread(epub_editor.get_chapters, str(epub_path))


@router.get("/api/books/{book_id}/cleaned-chapters", response_model=list[epub_editor.EpubChapter])
async def get_book_cleaned_chapters(book_id: int, db: AsyncSession = Depends(get_db)) -> list[epub_editor.EpubChapter]:
    db_book = await crud.get_book(db, book_id=book_id)
    if db_book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    if not db_book.current_path:
        raise HTTPException(status_code=404, detail="Cleaned EPUB file not found")

    epub_path = LIBRARY_PATH.parent / db_book.current_path
    if not epub_path.exists():
        raise HTTPException(status_code=404, detail="Cleaned EPUB file not found")

    return await asyncio.to_thread(epub_editor.get_chapters, str(epub_path))


@router.get(
    "/api/books/{book_id}/download",
    response_model=None,
    response_class=Response,
    responses=contracts.media_responses("application/epub+zip"),
)
async def download_book(book_id: int, db: AsyncSession = Depends(get_db)) -> FileResponse:
    db_book = await crud.get_book(db, book_id=book_id)
    if db_book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    if not db_book.current_path:
        raise HTTPException(status_code=404, detail="This book has no EPUB")
    current_path = LIBRARY_PATH.parent / db_book.current_path
    if not current_path.is_file():
        raise HTTPException(status_code=404, detail="EPUB file not found")
    filename = Path(db_book.current_path).name
    return FileResponse(
        current_path,
        media_type="application/epub+zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _original_epub_path(book: models.Book) -> Path | None:
    if not book.immutable_path:
        return None
    path = (LIBRARY_PATH.parent / book.immutable_path).resolve()
    return path if path.is_relative_to(LIBRARY_PATH.resolve()) and path.is_file() else None


def _original_audio_files(book_id: int, edition_id: int) -> dict[str, Path]:
    edition_dir = imported_audiobook_dir(book_id, edition_id).absolute()
    files: dict[str, Path] = {}
    # Direct uploads move from incoming to source during import. Keep their
    # download URLs stable and never expose derived chapter files or manifests.
    for folder in ("source", "incoming"):
        directory = edition_dir / folder
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if (
                path.suffix.lower() in AUDIO_EXTENSIONS
                and path.resolve().is_relative_to(directory.resolve())
                and directory.resolve().is_relative_to(edition_dir)
                and path.is_file()
            ):
                files.setdefault(path.name, path)
    return files


@router.get("/api/books/{book_id}/original-files", response_model=list[schemas.OriginalBookFile])
async def get_original_book_files(book_id: int, db: AsyncSession = Depends(get_db)) -> list[schemas.OriginalBookFile]:
    book = await crud.get_book(db, book_id=book_id)
    if book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    files = []
    epub_path = _original_epub_path(book)
    if epub_path is not None:
        files.append(
            schemas.OriginalBookFile(
                filename=epub_path.name,
                kind="epub",
                edition_name=None,
                size_bytes=epub_path.stat().st_size,
                download_url=f"/api/books/{book_id}/download-original",
            )
        )
    editions = await db.scalars(
        select(models.ImportedAudiobook)
        .where(models.ImportedAudiobook.book_id == book_id)
        .order_by(models.ImportedAudiobook.id)
    )
    for edition in editions:
        for filename, path in _original_audio_files(book_id, edition.id).items():
            files.append(
                schemas.OriginalBookFile(
                    filename=filename,
                    kind="audio",
                    edition_name=edition.name,
                    size_bytes=path.stat().st_size,
                    download_url=(f"/api/books/{book_id}/original-audio/{edition.id}?{urlencode({'filename': filename})}"),
                )
            )
    return files


@router.get(
    "/api/books/{book_id}/download-original",
    response_class=Response,
    responses=contracts.media_responses("application/epub+zip"),
)
async def download_original_epub(book_id: int, db: AsyncSession = Depends(get_db)) -> FileResponse:
    book = await crud.get_book(db, book_id=book_id)
    if book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    path = _original_epub_path(book)
    if path is None:
        raise HTTPException(status_code=404, detail="Original EPUB file not found")
    return FileResponse(path, media_type="application/epub+zip", filename=path.name)


@router.get(
    "/api/books/{book_id}/original-audio/{edition_id}",
    response_class=Response,
    responses=contracts.media_responses("application/octet-stream"),
)
async def download_original_audio(
    book_id: int, edition_id: int, filename: str, db: AsyncSession = Depends(get_db)
) -> FileResponse:
    book = await crud.get_book(db, book_id=book_id)
    edition = await db.get(models.ImportedAudiobook, edition_id)
    if book is None or edition is None or edition.book_id != book_id:
        raise HTTPException(status_code=404, detail="Imported audiobook not found")
    path = _original_audio_files(book_id, edition_id).get(filename)
    if path is None:
        raise HTTPException(status_code=404, detail="Original audio file not found")
    return FileResponse(path, media_type="application/octet-stream", filename=path.name)


@router.post("/api/books/remove-all", response_model=contracts.RemoveAllBooks)
async def remove_all_books(dry_run: bool = True, db: AsyncSession = Depends(get_db)) -> contracts.RemoveAllBooks:
    books = await crud.get_books(db, limit=100000)

    preview_books: list[contracts.BookRemovalPreview] = []
    total_files = 0
    total_bytes = 0
    total_logs = 0
    all_paths: list[str] = []

    for book in books:
        book_preview = _book_cleanup_preview(book)
        book_log_count = await crud.count_book_logs(db, book.id)
        preview_books.append(
            {
                **book_preview,
                "log_entries": book_log_count,
            }
        )
        total_logs += book_log_count
        total_files += len(book_preview["files"])
        total_bytes += sum(file["size_bytes"] for file in book_preview["files"])
        all_paths.extend(file["path"] for file in book_preview["files"])

    if not dry_run:
        recycled_books = await crud.recycle_all_books(db, retention_days=RECYCLE_BIN_RETENTION_DAYS)
        logger.warning("Moved %s books to the recycle bin.", recycled_books)

    return {
        "dry_run": dry_run,
        "book_count": len(books),
        "file_count": total_files,
        "total_bytes": total_bytes,
        "log_count": total_logs,
        "books": preview_books,
        "paths": all_paths,
        "recoverable": True,
        "retention_days": RECYCLE_BIN_RETENTION_DAYS,
    }


@router.get("/api/recycle-bin", response_model=schemas.RecycleBin)
async def get_recycle_bin(db: AsyncSession = Depends(get_db)) -> schemas.RecycleBin:
    books = await crud.get_recycled_books(db)
    return schemas.RecycleBin(
        retention_days=RECYCLE_BIN_RETENTION_DAYS,
        books=[
            schemas.RecycledBook.model_validate(
                {**schemas.Book.model_validate(book).model_dump(), "recovery_files_available": _recovery_files_available(book)}
            )
            for book in books
        ],
    )


@router.post("/api/recycle-bin/{book_id}/restore", response_model=schemas.Book)
async def restore_recycled_book(book_id: int, db: AsyncSession = Depends(get_db)) -> models.Book:
    book = await crud.get_book(db, book_id=book_id, include_deleted=True)
    if book is None or book.deleted_at is None:
        raise HTTPException(status_code=404, detail="Book not found in recycle bin")
    restored = await crud.restore_recycled_book(db, book)
    return restored


@router.delete("/api/recycle-bin/{book_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def permanently_delete_recycled_book(book_id: int, db: AsyncSession = Depends(get_db)) -> None:
    book = await crud.get_book(db, book_id=book_id, include_deleted=True)
    if book is None or book.deleted_at is None:
        raise HTTPException(status_code=404, detail="Book not found in recycle bin")
    await _permanently_delete_book(db, book)
    await crud.cleanup_orphaned_series_metadata(db)
    return None


@router.post("/api/recycle-bin/purge-expired", response_model=contracts.PurgedBooks)
async def purge_expired_recycled_books(db: AsyncSession = Depends(get_db)) -> contracts.PurgedBooks:
    now = datetime.now(timezone.utc)
    expired = [book for book in await crud.get_recycled_books(db) if book.purge_after and book.purge_after <= now]
    for book in expired:
        await _permanently_delete_book(db, book)
    if expired:
        await crud.cleanup_orphaned_series_metadata(db)
    return {"purged": len(expired)}


@router.delete("/api/books/by-title/{title}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_book_by_title(
    title: str,
    permanent: bool = False,
    db: AsyncSession = Depends(get_db),
) -> None:
    book = await crud.get_book_by_title(db, title=title, include_deleted=permanent)
    if book is None:
        return None

    if permanent:
        await _permanently_delete_book(db, book)
        await crud.cleanup_orphaned_series_metadata(db)
    else:
        await crud.recycle_book(db, book, retention_days=RECYCLE_BIN_RETENTION_DAYS)
    return None


@router.delete("/api/books/{book_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_book_by_id(
    book_id: int,
    permanent: bool = False,
    db: AsyncSession = Depends(get_db),
) -> None:
    book = await crud.get_book(db, book_id=book_id)
    if book is None:
        return None

    if permanent:
        await _permanently_delete_book(db, book)
        await crud.cleanup_orphaned_series_metadata(db)
    else:
        await crud.recycle_book(db, book, retention_days=RECYCLE_BIN_RETENTION_DAYS)
    return None
