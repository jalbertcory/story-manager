import type { CSSProperties } from "react";
import type { Book, BookSectionChange } from "../types";
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  getBookCleanedChapters,
  getOriginalBookFiles,
  refreshBook,
} from "../api/books";
import { getLibraryBookInfo, getWebChecks } from "../api/library";
import { getApiCoverUrl, useCoverVersions } from "../api/covers";
import QuickEditDialog from "./QuickEditDialog";
import { sanitizeChapterHtml } from "../lib/chapterHtml";
import UniverseMembership from "./UniverseMembership";
import StoryRecap from "./StoryRecap";
import { checkResult, lastUpdateLabel, libraryPath } from "../lib/library";
import { formatBytes } from "../lib/format";
import Icon from "./ui/Icon";
import { queryKeys } from "../lib/queryKeys";

export default function BookOverview({
  book,
  onBack,
  onSection,
  backLabel = "Back to library",
}: {
  book: Book;
  onBack: () => void;
  onSection: BookSectionChange;
  backLabel?: string;
}) {
  const client = useQueryClient();
  const [chaptersOpen, setChaptersOpen] = useState(false);
  const [chapterSearch, setChapterSearch] = useState("");
  const [recapOpen, setRecapOpen] = useState(false);
  const [quickEditOpen, setQuickEditOpen] = useState(false);
  useCoverVersions();
  const info = useQuery({
    queryKey: queryKeys.libraryBookInfo.detail(book.id),
    queryFn: ({ signal }) => getLibraryBookInfo(book.id, { signal }),
  });
  const originalFiles = useQuery({
    queryKey: queryKeys.originalBookFiles(book.id),
    queryFn: ({ signal }) => getOriginalBookFiles(book.id, { signal }),
  });
  const chapters = useQuery({
    queryKey: queryKeys.cleanedChapters(book.id),
    queryFn: ({ signal }) => getBookCleanedChapters(book.id, { signal }),
    enabled: chaptersOpen && Boolean(book.current_path),
  });
  const refresh = useMutation({
    mutationFn: () => refreshBook(book.id),
    onSuccess: (updated) => {
      client.setQueryData(queryKeys.books.detail(book.id), updated);
      void client.invalidateQueries({
        queryKey: queryKeys.activeProcessingJobs,
      });
    },
  });
  const checking = ["queued", "processing"].includes(book.refresh_status || "");
  const isWeb = book.source_type === "web";
  const webChecks = useQuery({
    queryKey: queryKeys.webChecks,
    queryFn: getWebChecks,
    enabled: isWeb,
  });
  // A check that just finished has a new result to show.
  useEffect(() => {
    if (isWeb && !checking)
      void client.invalidateQueries({ queryKey: queryKeys.webChecks });
  }, [client, isWeb, checking]);
  const check = webChecks.data?.find((item) => item.book_id === book.id);
  const lastCheck = checkResult(book, check);
  const lastUpdate = lastUpdateLabel(check);
  const data = info.data;
  return (
    <section className="book-overview">
      <nav className="breadcrumbs" aria-label="Book location">
        <button className="btn-text" onClick={onBack}>
          ← {backLabel}
        </button>
        {data?.universe_name && (
          <>
            <span>/</span>
            <a
              href={libraryPath({
                group: "universe",
                universe: data.universe_id,
                universeName: data.universe_name,
              })}
            >
              {data.universe_name}
            </a>
          </>
        )}
        {book.series && (
          <>
            <span>/</span>
            <a
              href={libraryPath({
                group: data?.universe_id ? "universe" : "series",
                series: book.series,
                ...(data?.universe_id
                  ? {
                      universe: data.universe_id,
                      universeName: data.universe_name,
                    }
                  : {}),
              })}
            >
              {book.series}
            </a>
          </>
        )}
      </nav>
      <div
        className="book-hero"
        style={
          book.cover_path
            ? ({
                "--hero-cover": `url("${getApiCoverUrl(book.id)}")`,
              } as CSSProperties)
            : undefined
        }
      >
        <button
          type="button"
          className="book-hero-cover-button"
          onClick={() => setQuickEditOpen(true)}
          aria-label={book.cover_path ? "Change cover" : "Add a cover"}
          title={book.cover_path ? "Change cover" : "Add a cover"}
        >
          {book.cover_path ? (
            <img
              className="book-hero-cover"
              src={getApiCoverUrl(book.id)}
              alt={`${book.title} cover`}
            />
          ) : (
            <span className="book-hero-cover cover-placeholder">
              Add a cover
            </span>
          )}
        </button>
        <div className="book-hero-copy">
          <h2>{book.title}</h2>
          <p className="book-hero-author">{book.author || "Unknown author"}</p>
          {book.series && (
            <p className="hint">
              {book.series}
              {book.series_index != null ? ` · Book ${book.series_index}` : ""}
            </p>
          )}
          <div className="group-formats">
            {book.current_path && <span>EPUB</span>}
            {data?.audio_playable && <span>Audiobook</span>}
            {book.source_type === "web" && <span>Web novel</span>}
          </div>
          <div className="workspace-actions">
            {book.current_path && (
              <a
                className="btn-primary"
                href={`/api/books/${book.id}/download`}
                download
              >
                <Icon name="download" size={16} />
                Download EPUB
              </a>
            )}
            {data?.audio_playable && (
              <button
                className="btn-primary"
                onClick={() => onSection("audiobooks", "listen-read")}
              >
                <Icon name="headphones" size={16} />
                Listen
              </button>
            )}
            <button onClick={() => setQuickEditOpen(true)}>
              <Icon name="edit" size={16} />
              Quick edit
            </button>
            <button onClick={() => onSection("details")}>
              <Icon name="settings" size={16} />
              Edit details
            </button>
          </div>
        </div>
      </div>
      {quickEditOpen && (
        <QuickEditDialog book={book} onClose={() => setQuickEditOpen(false)} />
      )}
      {!book.current_path && (
        <p className="workspace-notice">
          {book.download_status === "pending"
            ? "Your book is being imported."
            : "This book does not have a downloadable EPUB yet."}
        </p>
      )}
      {info.error && (
        <p className="error" role="alert">
          Could not load audiobook and universe information:{" "}
          {info.error.message}
        </p>
      )}
      {book.notes && (
        <div className="overview-section">
          <h3>Notes</h3>
          <p className="book-notes">{book.notes}</p>
        </div>
      )}
      {book.current_path && (
        <details
          className="workspace-disclosure"
          onToggle={(e) => setRecapOpen(e.currentTarget.open)}
        >
          <summary>
            {book.series ? "Recap: the story so far" : "Recap"} (spoilers)
          </summary>
          {recapOpen && <StoryRecap bookId={book.id} />}
        </details>
      )}
      <details className="workspace-disclosure" aria-label="Original files">
        <summary>Original files</summary>
        <p className="hint">
          Download the original EPUB and imported audio files.
        </p>
        {originalFiles.isLoading && (
          <p role="status">Loading original files…</p>
        )}
        {originalFiles.error && (
          <p role="alert" className="error">
            {originalFiles.error.message}
          </p>
        )}
        {originalFiles.data?.length === 0 && (
          <p>No original EPUB or audio files are available.</p>
        )}
        <ul className="original-file-list">
          {originalFiles.data?.map((file) => (
            <li key={file.download_url}>
              <div>
                <strong>{file.filename}</strong>
                <p className="hint">
                  {file.edition_name ? `${file.edition_name} · ` : ""}
                  {formatBytes(file.size_bytes)}
                </p>
              </div>
              <a
                href={file.download_url}
                download
                aria-label={`Download original ${file.kind === "epub" ? "EPUB" : "audio"}: ${file.filename}`}
              >
                <Icon name="download" size={16} />
                Download
              </a>
            </li>
          ))}
        </ul>
      </details>
      <details
        className="workspace-disclosure"
        onToggle={(e) => setChaptersOpen(e.currentTarget.open)}
      >
        <summary>Browse chapters</summary>
        {chapters.isLoading && <p role="status">Loading chapters…</p>}
        {chapters.error && (
          <p role="alert" className="error">
            {chapters.error.message}
          </p>
        )}
        {!book.current_path ? (
          <p>Chapters will appear after the book is imported.</p>
        ) : (
          <>
            <input
              aria-label="Search chapters"
              placeholder="Find a chapter"
              value={chapterSearch}
              onChange={(e) => setChapterSearch(e.target.value)}
            />
            {(chapters.data || [])
              .filter((chapter) =>
                chapter.title
                  .toLowerCase()
                  .includes(chapterSearch.toLowerCase()),
              )
              .map((chapter) => (
                <details
                  className="chapter-preview-item"
                  key={chapter.filename}
                >
                  <summary>{chapter.title}</summary>
                  <div
                    className="chapter-preview-content"
                    dangerouslySetInnerHTML={{
                      __html: sanitizeChapterHtml(chapter.content),
                    }}
                  />
                </details>
              ))}
            {chapters.data?.length === 0 && <p>No chapters found.</p>}
          </>
        )}
      </details>
      <div className="overview-section">
        <div>
          <h3>Audiobooks</h3>
          <p className="hint">
            Listen to an edition, import narration, or open AI production.
          </p>
        </div>
        <button onClick={() => onSection("audiobooks", "sources")}>
          Manage audiobooks
        </button>
      </div>
      {isWeb && (
        <div className="overview-section">
          <div>
            <h3>Web updates</h3>
            <p className={`book-row-status book-row-status--${lastCheck.tone}`}>
              Last check: {lastCheck.label}
            </p>
            {lastUpdate && lastCheck.state !== "updated" && (
              <p className="hint">Last update: {lastUpdate}</p>
            )}
            <p className="hint">
              <a href={`/books/${book.id}/details`}>
                See every update to this book
              </a>
              {" · "}
              <a href="/updates">All followed stories</a>
            </p>
          </div>
          <button
            disabled={checking || refresh.isPending}
            onClick={() => refresh.mutate()}
          >
            {checking ? "Checking for updates…" : "Check for updates"}
          </button>
          {refresh.error && (
            <p role="alert" className="error">
              {refresh.error.message}
            </p>
          )}
          {refresh.isSuccess && checking && (
            <p role="status">Update check queued.</p>
          )}
        </div>
      )}
      <details className="workspace-disclosure">
        <summary>Universe membership</summary>
        <UniverseMembership
          key={`${book.id}-${data?.universe_name}`}
          bookId={book.id}
          series={book.series}
          currentName={data?.universe_name}
        />
      </details>
      <details className="workspace-disclosure">
        <summary>Cleaning, identifiers, and recovery</summary>
        <p className="hint">
          Review cleaning rules, edit identifiers, or restore an earlier version
          of this book.
        </p>
        <button onClick={() => onSection("details")}>Open book settings</button>
      </details>
    </section>
  );
}
