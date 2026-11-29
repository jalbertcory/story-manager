import type {
  ClipboardEvent,
  DragEvent,
  FormEvent,
  KeyboardEvent,
} from "react";
import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { updateBook } from "../api/books";
import {
  bumpCoverVersion,
  getApiCoverUrl,
  setBookCoverUrl,
  uploadBookCover,
  useCoverVersions,
} from "../api/covers";
import { getSeries } from "../api/series";
import { invalidateBookViews, queryKeys } from "../lib/queryKeys";
import { buildBookPath } from "../lib/navigation";
import type { CatalogBook } from "../types";
import type { Body } from "../api/client";
import Icon from "./ui/Icon";

export type QuickEditBook = Pick<
  CatalogBook,
  | "id"
  | "title"
  | "author"
  | "series"
  | "series_index"
  | "cover_path"
  | "user_genre_tags"
>;

type BookUpdate = Body<"/api/books/{book_id}", "put">;

const FOCUSABLE =
  'button:not([disabled]), [href], input:not([disabled]):not([type="file"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

const splitTags = (value: string) =>
  value
    .split(",")
    .map((tag) => tag.trim())
    .filter(Boolean);

const imageFile = (files: FileList | null | undefined) =>
  Array.from(files ?? []).find((file) => file.type.startsWith("image/"));

/**
 * The fields people change most often — cover, series, title, author, tags —
 * in one dialog that opens straight from a book row or the book page, so
 * filing a book into a series or giving it a cover does not need a trip
 * through the full details page.
 */
export default function QuickEditDialog({
  book,
  onClose,
}: {
  book: QuickEditBook;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const titleId = useId();
  const seriesListId = useId();
  const dialogRef = useRef<HTMLElement>(null);
  const seriesRef = useRef<HTMLInputElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  // Seeded once: background refetches must not overwrite what is being typed.
  const [seeded] = useState(() => ({
    title: book.title || "",
    author: book.author || "",
    series: book.series || "",
    seriesIndex: book.series_index != null ? String(book.series_index) : "",
    tags: (book.user_genre_tags || []).join(", "),
  }));
  const [title, setTitle] = useState(seeded.title);
  const [author, setAuthor] = useState(seeded.author);
  const [series, setSeries] = useState(seeded.series);
  const [seriesIndex, setSeriesIndex] = useState(seeded.seriesIndex);
  const [tags, setTags] = useState(seeded.tags);
  const [coverUrl, setCoverUrl] = useState("");
  const [hasCover, setHasCover] = useState(Boolean(book.cover_path));
  const [dragging, setDragging] = useState(false);
  useCoverVersions();

  const allSeries = useQuery({
    queryKey: queryKeys.series,
    queryFn: getSeries,
  });

  const coverSaved = () => {
    setHasCover(true);
    setCoverUrl("");
    bumpCoverVersion(book.id);
    invalidateBookViews(queryClient, book.id);
    void queryClient.invalidateQueries({
      queryKey: queryKeys.books.detail(book.id),
    });
  };
  const upload = useMutation({
    mutationFn: (file: File) => uploadBookCover(book.id, file),
    onSuccess: coverSaved,
  });
  const fromUrl = useMutation({
    mutationFn: (url: string) => setBookCoverUrl(book.id, url),
    onSuccess: coverSaved,
  });
  const save = useMutation({
    mutationFn: (update: BookUpdate) => updateBook(book.id, update),
    onSuccess: (updated) => {
      queryClient.setQueryData(queryKeys.books.detail(book.id), updated);
      invalidateBookViews(queryClient, book.id);
      onClose();
    },
  });
  const coverBusy = upload.isPending || fromUrl.isPending;
  const busy = coverBusy || save.isPending;

  // Move focus into the dialog, and return it to the opener on close.
  useEffect(() => {
    const opener =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    seriesRef.current?.focus();
    return () => {
      if (opener?.isConnected) opener.focus();
    };
  }, []);

  const changes = (): BookUpdate => ({
    ...(title.trim() !== seeded.title ? { title: title.trim() } : {}),
    ...(author.trim() !== seeded.author ? { author: author.trim() } : {}),
    ...(series.trim() !== seeded.series
      ? { series: series.trim() || null }
      : {}),
    ...(seriesIndex.trim() !== seeded.seriesIndex
      ? {
          series_index: seriesIndex.trim()
            ? Number.parseFloat(seriesIndex)
            : null,
        }
      : {}),
    ...(splitTags(tags).join(",") !== splitTags(seeded.tags).join(",")
      ? { user_genre_tags: splitTags(tags) }
      : {}),
  });
  const dirty = Object.keys(changes()).length > 0;
  const urlPending = coverUrl.trim() !== "";

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (busy || !title.trim()) return;
    const update = changes();
    if (Object.keys(update).length === 0) onClose();
    else save.mutate(update);
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (event.key === "Escape") {
      event.stopPropagation();
      if (!busy) onClose();
      return;
    }
    if (event.key !== "Tab" || !dialogRef.current) return;
    const focusable = Array.from(
      dialogRef.current.querySelectorAll<HTMLElement>(FOCUSABLE),
    );
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last?.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first?.focus();
    }
  };

  const handleDrop = (event: DragEvent<HTMLElement>) => {
    event.preventDefault();
    setDragging(false);
    const file = imageFile(event.dataTransfer.files);
    if (file && !coverBusy) upload.mutate(file);
  };
  // Pasting an image anywhere in the dialog sets it as the cover; pasted text
  // still goes to whichever field has focus.
  const handlePaste = (event: ClipboardEvent<HTMLElement>) => {
    const file = imageFile(event.clipboardData.files);
    if (!file || coverBusy) return;
    event.preventDefault();
    upload.mutate(file);
  };

  const coverError = upload.error ?? fromUrl.error;

  return createPortal(
    <div
      className="confirm-action-backdrop"
      role="presentation"
      onMouseDown={() => {
        if (!busy) onClose();
      }}
    >
      <section
        ref={dialogRef}
        className={`confirm-action-dialog quick-edit-dialog${dragging ? " is-dragging" : ""}`}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onMouseDown={(event) => event.stopPropagation()}
        onKeyDown={handleKeyDown}
        onPaste={handlePaste}
        onDragOver={(event) => {
          event.preventDefault();
          setDragging(true);
        }}
        onDragLeave={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget as Node | null))
            setDragging(false);
        }}
        onDrop={handleDrop}
      >
        <h2 id={titleId}>Quick edit</h2>
        <form className="quick-edit-form" onSubmit={submit}>
          <div className="quick-edit-cover">
            <button
              type="button"
              className="quick-edit-cover-button"
              onClick={() => fileRef.current?.click()}
              disabled={coverBusy}
              aria-label={hasCover ? "Replace cover image" : "Add cover image"}
            >
              {hasCover ? (
                <img src={getApiCoverUrl(book.id)} alt="" />
              ) : (
                <span className="quick-edit-cover-empty">No cover</span>
              )}
              <span className="quick-edit-cover-hint">
                {upload.isPending
                  ? "Uploading…"
                  : hasCover
                    ? "Replace"
                    : "Choose image"}
              </span>
            </button>
            <input
              ref={fileRef}
              type="file"
              accept=".jpg,.jpeg,.png,.webp"
              hidden
              aria-label="Cover image file"
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (file) upload.mutate(file);
              }}
            />
            <p className="hint">Click, drop, or paste an image.</p>
          </div>
          <div className="quick-edit-fields">
            <div className="quick-edit-series-row">
              <label>
                Series
                <input
                  ref={seriesRef}
                  list={seriesListId}
                  value={series}
                  onChange={(event) => setSeries(event.target.value)}
                  placeholder="Standalone"
                  autoComplete="off"
                />
              </label>
              <datalist id={seriesListId}>
                {(allSeries.data ?? []).map((name) => (
                  <option key={name} value={name} />
                ))}
              </datalist>
              <label className="quick-edit-order">
                Order
                <input
                  type="number"
                  step="0.01"
                  value={seriesIndex}
                  onChange={(event) => setSeriesIndex(event.target.value)}
                  placeholder="#"
                />
              </label>
            </div>
            <label>
              Title
              <input
                value={title}
                onChange={(event) => setTitle(event.target.value)}
                required
              />
            </label>
            <label>
              Author
              <input
                value={author}
                onChange={(event) => setAuthor(event.target.value)}
              />
            </label>
            <label>
              Your genre tags
              <input
                value={tags}
                onChange={(event) => setTags(event.target.value)}
                placeholder="Comma separated"
              />
            </label>
            <div className="quick-edit-url-row">
              <label>
                Cover from image URL
                <input
                  type="url"
                  value={coverUrl}
                  onChange={(event) => setCoverUrl(event.target.value)}
                  onKeyDown={(event) => {
                    // Enter here sets the cover rather than saving the form.
                    if (event.key !== "Enter" || !urlPending) return;
                    event.preventDefault();
                    if (!coverBusy) fromUrl.mutate(coverUrl.trim());
                  }}
                  placeholder="https://…"
                />
              </label>
              <button
                type="button"
                onClick={() => fromUrl.mutate(coverUrl.trim())}
                disabled={!urlPending || coverBusy}
              >
                {fromUrl.isPending ? "Fetching…" : "Set cover"}
              </button>
            </div>
            {coverError && (
              <p className="error" role="alert">
                {coverError.message}
              </p>
            )}
            {save.error && (
              <p className="error" role="alert">
                {save.error.message}
              </p>
            )}
          </div>
          <div className="confirm-action-buttons quick-edit-buttons">
            <a
              className="quick-edit-more"
              href={buildBookPath(book.id, "details")}
            >
              <Icon name="settings" size={15} />
              All details
            </a>
            <button
              type="button"
              className="btn-text"
              onClick={onClose}
              disabled={busy}
            >
              {dirty ? "Cancel" : "Close"}
            </button>
            <button type="submit" className="btn-primary" disabled={busy}>
              {save.isPending ? "Saving…" : "Save"}
            </button>
          </div>
        </form>
      </section>
    </div>,
    document.body,
  );
}

/** A button that opens the quick-edit dialog for one book. */
export function QuickEditButton({
  book,
  label,
  className = "btn-text quick-edit-trigger",
}: {
  book: QuickEditBook;
  /** Visible text; without it the button is icon-only. */
  label?: string;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  // Browsers that do not focus a clicked button (Safari) would otherwise drop
  // focus to the page when the dialog closes.
  const buttonRef = useRef<HTMLButtonElement>(null);
  return (
    <>
      <button
        ref={buttonRef}
        type="button"
        className={className}
        onClick={() => setOpen(true)}
        aria-label={label ? undefined : `Quick edit ${book.title}`}
        title={label ? undefined : "Quick edit"}
      >
        <Icon name="edit" size={16} />
        {label}
      </button>
      {open && (
        <QuickEditDialog
          book={book}
          onClose={() => {
            setOpen(false);
            buttonRef.current?.focus();
          }}
        />
      )}
    </>
  );
}
