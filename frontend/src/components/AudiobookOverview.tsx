import type { Schemas } from "../api/client";
import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  alignImportedAudiobook,
  bulkImportedAudiobookAction,
  bulkResumeNarration,
  getAudiobookOverview,
  rebuildImportedAudiobook,
  retryImportedAudiobook,
} from "../api/audiobook";
import {
  ACTIVE_AUDIO_STATES,
  audioActionHref,
  audioStateClass,
  isEditionJobAction,
} from "../lib/audioState";
import type { AudioState, EditionJobAction } from "../lib/audioState";
import { queryKeys } from "../lib/queryKeys";
import { retryProcessingJob } from "../api/processing";
import { useLocation } from "../lib/router";
import AudiobookToolsPanel from "./AudiobookToolsPanel";
import ConfirmActionDialog from "./ConfirmActionDialog";

type OverviewBook = Schemas["AudiobookOverviewBook"];
type OverviewSource = Schemas["AudiobookOverviewSource"];
type BulkSkip = { reason: string };

const ATTENTION_FILTER = "attention";
const ALL_FILTER = "all";
// The bulk endpoints take at most this many editions or books per request.
const BULK_BATCH_SIZE = 500;

// AI narration states the bulk resume endpoint continues, with the label for
// doing so to many books at once.
const NARRATION_BULK_LABELS: Partial<Record<AudioState, string>> = {
  tts_failed: "Retry narration",
  tts_paused: "Resume narration",
  tts_partial: "Continue narration",
  tts_outdated: "Update narration",
};

const KIND_LABELS: Record<OverviewBook["audio_kind"], string> = {
  human: "Human narration",
  tts: "AI narration",
  both: "Human and AI narration",
};

async function queueEditionAction(
  action: EditionJobAction,
  editionId: number,
  jobId: number | null,
) {
  if (action === "retry_processing") {
    if (jobId == null)
      throw new Error("The failed processing job is unavailable.");
    return retryProcessingJob(jobId);
  }
  if (action === "retry_import") return retryImportedAudiobook(editionId);
  if (action === "rebuild") return rebuildImportedAudiobook(editionId);
  return alignImportedAudiobook(editionId);
}

// ``ids`` are human edition ids for an edition action, or book ids when
// resuming AI narration.
type BulkPlan = {
  action: Schemas["AudiobookBulkActionRequest"]["action"] | "resume_narration";
  label: string;
  ids: number[];
  bookIds: Set<number>;
  reviews?: { id: number; bookId: number; title: string; name: string }[];
};

// A state filter can be acted on in one go when every human edition shown in
// it has the same queueable next action, or when it is an AI narration state
// that can be continued.
function bulkPlanFor(books: OverviewBook[], filter: string): BulkPlan | null {
  if (filter === ALL_FILTER || filter === ATTENTION_FILTER) return null;
  const narrationLabel = NARRATION_BULK_LABELS[filter as AudioState];
  if (narrationLabel) {
    const bookIds = books
      .filter((book) =>
        book.sources.some(
          (source) => source.kind === "tts" && source.state === filter,
        ),
      )
      .map((book) => book.book_id);
    return bookIds.length > 1
      ? {
          action: "resume_narration",
          label: narrationLabel,
          ids: bookIds,
          bookIds: new Set(bookIds),
        }
      : null;
  }
  let plan: BulkPlan | null = null;
  for (const book of books) {
    for (const source of book.sources) {
      const next = source.next_action;
      if (
        source.state !== filter ||
        source.edition_id == null ||
        !next ||
        (next !== "review_matches" && !isEditionJobAction(next))
      ) {
        continue;
      }
      const action = next === "review_matches" ? "rematch" : next;
      if (plan && plan.action !== action) return null;
      plan ??= {
        action,
        label:
          action === "rematch"
            ? "Rematch to book text"
            : (source.next_action_label ?? next),
        ids: [],
        bookIds: new Set(),
      };
      plan.ids.push(source.edition_id);
      plan.bookIds.add(book.book_id);
      if (action === "rematch") {
        plan.reviews ??= [];
        plan.reviews.push({
          id: source.edition_id,
          bookId: book.book_id,
          title: book.title,
          name: source.name,
        });
      }
    }
  }
  return plan && plan.ids.length > 1 ? plan : null;
}

function queueBulkBatch(action: BulkPlan["action"], ids: number[]) {
  return action === "resume_narration"
    ? bulkResumeNarration({ book_ids: ids })
    : bulkImportedAudiobookAction({ action, edition_ids: ids });
}

async function runBulkPlan(plan: BulkPlan) {
  const queued: number[] = [];
  const skipped: BulkSkip[] = [];
  for (let start = 0; start < plan.ids.length; start += BULK_BATCH_SIZE) {
    try {
      const result = await queueBulkBatch(
        plan.action,
        plan.ids.slice(start, start + BULK_BATCH_SIZE),
      );
      queued.push(...result.queued);
      skipped.push(...result.skipped);
    } catch (error) {
      if (start === 0) throw error;
      // Earlier batches were already queued; say so rather than only failing.
      const message = error instanceof Error ? error.message : String(error);
      const remaining = plan.ids.length - start;
      throw new Error(
        `${describeBulkResult(plan.label, queued.length, skipped)} Stopped before the last ${plural(remaining, "audiobook")}: ${message}`,
        { cause: error },
      );
    }
  }
  return { queued, skipped };
}

function plural(count: number, noun: string) {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

function describeBulkResult(
  label: string,
  queued: number,
  skipped: BulkSkip[],
) {
  const parts = [
    queued > 0
      ? `${label} queued for ${plural(queued, "audiobook")}.`
      : "Nothing was queued.",
  ];
  if (skipped.length > 0) {
    const reasons = new Map<string, number>();
    for (const { reason } of skipped) {
      reasons.set(reason, (reasons.get(reason) ?? 0) + 1);
    }
    const summary = [...reasons]
      .map(([reason, count]) => (count > 1 ? `${reason} (${count})` : reason))
      .join("; ");
    parts.push(`Skipped ${skipped.length}: ${summary}.`);
  }
  return parts.join(" ");
}

function matchesFilter(book: OverviewBook, filter: string) {
  if (filter === ALL_FILTER) return true;
  if (filter === ATTENTION_FILTER) return book.needs_attention;
  return book.sources.some((source) => source.state === filter);
}

function RematchSelection({
  plan,
  disabled,
  onChange,
}: {
  plan: BulkPlan;
  disabled: boolean;
  onChange: (plan: BulkPlan) => void;
}) {
  const reviews = plan.reviews ?? [];
  const selected = new Set(plan.ids);
  function select(ids: Set<number>) {
    const editions = reviews.filter(({ id }) => ids.has(id));
    onChange({
      ...plan,
      ids: editions.map(({ id }) => id),
      bookIds: new Set(editions.map(({ bookId }) => bookId)),
    });
  }
  return (
    <>
      <p>
        Story Manager rereads each EPUB and keeps the audio and manual choices.
        Only editions still in review will be queued.
      </p>
      <div className="rematch-selection">
        <span aria-live="polite">
          {selected.size} of {reviews.length} selected
        </span>
        <button
          type="button"
          className="btn-text"
          disabled={disabled}
          onClick={() =>
            select(new Set(selected.size ? [] : reviews.map(({ id }) => id)))
          }
        >
          {selected.size ? "Clear selection" : "Select all"}
        </button>
      </div>
      <div
        className="processing-book-options rematch-editions"
        role="group"
        aria-label="Editions to rematch"
      >
        {reviews.map(({ id, title, name }) => (
          <label key={id}>
            <input
              type="checkbox"
              checked={selected.has(id)}
              disabled={disabled}
              onChange={(event) => {
                const ids = new Set(selected);
                if (event.target.checked) ids.add(id);
                else ids.delete(id);
                select(ids);
              }}
            />
            <span>
              <strong>{title}</strong>
              <small>
                Edition {id} · {name}
              </small>
            </span>
          </label>
        ))}
      </div>
    </>
  );
}

function SourceProgress({ source }: { source: OverviewSource }) {
  if (!ACTIVE_AUDIO_STATES.has(source.state) || source.progress_total <= 0) {
    return null;
  }
  return (
    <progress
      aria-label={`${source.name} progress`}
      value={source.progress_current}
      max={source.progress_total}
    />
  );
}

function AudiobookOverview() {
  const queryClient = useQueryClient();
  const { search } = useLocation();
  const [filter, setFilter] = useState(
    () => new URLSearchParams(search).get("state") || ALL_FILTER,
  );
  const [query, setQuery] = useState("");
  const [notice, setNotice] = useState("");
  // The plan the confirmation dialog shows, kept fixed while it is open so a
  // refetch cannot change which audiobooks "Queue all" sends.
  const [pendingBulk, setPendingBulk] = useState<BulkPlan | null>(null);

  const overview = useQuery({
    queryKey: queryKeys.audiobookOverview,
    queryFn: ({ signal }) => getAudiobookOverview({ signal }),
    // Follow running imports, alignment and narration closely; otherwise a
    // slow refresh catches work started elsewhere.
    refetchInterval: ({ state }) =>
      state.data?.books.some((book) =>
        book.sources.some((source) => ACTIVE_AUDIO_STATES.has(source.state)),
      )
        ? 10_000
        : 60_000,
  });

  const action = useMutation({
    mutationFn: ({
      next,
      source,
    }: {
      book: OverviewBook;
      next: EditionJobAction;
      source: OverviewSource & { edition_id: number };
    }) => queueEditionAction(next, source.edition_id, source.processing_job_id),
    onSuccess: (_edition, { book, source }) => {
      setNotice(`${source.next_action_label} queued for ${book.title}.`);
      refreshAfterQueueing();
      void queryClient.invalidateQueries({
        queryKey: queryKeys.audiobook.imports(book.book_id),
      });
    },
  });

  const bulk = useMutation({
    mutationFn: runBulkPlan,
    onSuccess: ({ queued, skipped }, plan) => {
      setPendingBulk(null);
      setNotice(describeBulkResult(plan.label, queued.length, skipped));
    },
    // A failed later batch may still have queued the earlier ones.
    onSettled: (_result, _error, plan) => {
      refreshAfterQueueing();
      for (const bookId of plan.bookIds) {
        void queryClient.invalidateQueries({
          queryKey:
            plan.action === "resume_narration"
              ? queryKeys.audiobook.status(bookId)
              : queryKeys.audiobook.imports(bookId),
        });
      }
    },
  });

  function refreshAfterQueueing() {
    for (const queryKey of [
      queryKeys.audiobookOverview,
      queryKeys.attentionDashboard,
      queryKeys.humanAudiobookRebuildPreview,
      queryKeys.processingJobs.all,
      queryKeys.activeProcessingJobs,
    ]) {
      void queryClient.invalidateQueries({ queryKey });
    }
  }

  const data = overview.data;
  const needle = query.trim().toLocaleLowerCase();
  const books = useMemo(
    () =>
      (data?.books ?? []).filter(
        (book) =>
          matchesFilter(book, filter) &&
          (!needle ||
            book.title.toLocaleLowerCase().includes(needle) ||
            book.author.toLocaleLowerCase().includes(needle)),
      ),
    [data, filter, needle],
  );
  const bulkPlan = useMemo(() => bulkPlanFor(books, filter), [books, filter]);

  const chips = [
    { key: ALL_FILTER, label: "All", count: data?.total_count ?? 0 },
    {
      key: ATTENTION_FILTER,
      label: "Needs attention",
      count: data?.attention_count ?? 0,
    },
    ...(data?.counts ?? []).map(({ state, label, count }) => ({
      key: state,
      label,
      count,
    })),
  ];

  const renderAction = (book: OverviewBook, source: OverviewSource) => {
    const next = source.next_action;
    if (!next || !source.next_action_label) return null;
    const href = audioActionHref(next, book.book_id);
    if (href) {
      return (
        <a className="audio-overview-link" href={href}>
          {source.next_action_label}
        </a>
      );
    }
    const editionId = source.edition_id;
    if (!isEditionJobAction(next) || editionId == null) return null;
    const busy =
      action.isPending && action.variables.source.edition_id === editionId;
    return (
      <button
        type="button"
        className="btn-sm"
        disabled={busy}
        aria-label={`${source.next_action_label}: ${book.title}, ${source.name}`}
        onClick={() => {
          setNotice("");
          action.mutate({
            book,
            next,
            source: { ...source, edition_id: editionId },
          });
        }}
      >
        {busy ? "Queueing…" : source.next_action_label}
      </button>
    );
  };

  return (
    <div className="attention-page audio-overview">
      <header className="attention-page-header">
        <div>
          <h2>Audiobooks</h2>
          <p>
            Every human-narrated and AI audiobook, its current state, and what
            to do next.
          </p>
        </div>
        <button
          className="btn-text"
          onClick={() => {
            void overview.refetch();
          }}
          disabled={overview.isFetching}
        >
          {overview.isFetching ? "Checking…" : "Refresh"}
        </button>
      </header>

      {overview.isLoading && <p>Checking audiobooks…</p>}
      {overview.error && (
        <p className="error" role="alert">
          {overview.error.message}
        </p>
      )}

      {data && (
        <>
          {!data.transcription_configured && (
            <p className="hint">
              No transcription provider is set up, so human audiobooks use
              estimated sentence timing.{" "}
              <a href="/settings/audio-ai">Set up transcription</a>
            </p>
          )}
          <div
            className="audio-overview-filters"
            role="group"
            aria-label="Filter audiobooks by state"
          >
            {chips.map((chip) => (
              <button
                key={chip.key}
                type="button"
                className="audio-overview-chip"
                aria-pressed={filter === chip.key}
                onClick={() => setFilter(chip.key)}
              >
                {chip.label} <span>{chip.count}</span>
              </button>
            ))}
          </div>
          <label className="audio-overview-search">
            Find audiobooks
            <input
              type="search"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="Title or author"
            />
          </label>
          {bulkPlan && (
            <div className="audio-overview-bulk">
              <button
                type="button"
                disabled={bulk.isPending}
                onClick={() => {
                  setNotice("");
                  bulk.reset();
                  setPendingBulk(bulkPlan);
                }}
              >
                {bulkPlan.label} for all {bulkPlan.ids.length}
              </button>
            </div>
          )}
          {notice && (
            <p className="job-queued-notice" role="status">
              {notice} <a href="/activity/processing">View processing</a>
            </p>
          )}
          {action.isError && (
            <p className="error" role="alert">
              {action.error.message}
            </p>
          )}
          {bulk.isError && !pendingBulk && (
            <p className="error" role="alert">
              {bulk.error.message}
            </p>
          )}

          {data.total_count === 0 ? (
            <p className="empty-state">
              No audiobooks yet.{" "}
              <a href="/import?type=audiobook">Import an audiobook</a> or enable
              AI narration on a book.
            </p>
          ) : books.length === 0 ? (
            <p className="empty-state">No audiobooks match this filter.</p>
          ) : (
            <ul className="audio-overview-list" aria-label="Audiobooks">
              {books.map((book) => (
                <li key={book.book_id} className="audio-overview-book">
                  <div className="audio-overview-title">
                    <a href={`/books/${book.book_id}/audiobooks?tab=sources`}>
                      {book.title}
                    </a>
                    <span>
                      {book.author || "Unknown author"} ·{" "}
                      {KIND_LABELS[book.audio_kind]}
                    </span>
                  </div>
                  <ul className="audio-overview-sources">
                    {book.sources.map((source) => (
                      <li
                        key={`${source.kind}-${source.edition_id ?? "tts"}`}
                        className="audio-overview-source"
                      >
                        <div className="audio-overview-source-main">
                          <span className="audio-overview-source-name">
                            {source.name}
                          </span>
                          <span className={audioStateClass(source.state)}>
                            {source.state_label}
                          </span>
                          {renderAction(book, source)}
                        </div>
                        <SourceProgress source={source} />
                        {source.state_detail && (
                          <small>{source.state_detail}</small>
                        )}
                      </li>
                    ))}
                  </ul>
                </li>
              ))}
            </ul>
          )}
        </>
      )}

      <section
        className="audio-overview-maintenance"
        aria-labelledby="audio-overview-maintenance"
      >
        <h2 id="audio-overview-maintenance">Maintenance</h2>
        <AudiobookToolsPanel />
      </section>

      {pendingBulk && (
        <ConfirmActionDialog
          open
          title={
            pendingBulk.reviews
              ? "Rematch to book text?"
              : `${pendingBulk.label} for ${plural(pendingBulk.ids.length, "audiobook")}?`
          }
          confirmLabel={
            pendingBulk.reviews &&
            pendingBulk.ids.length !== pendingBulk.reviews.length
              ? "Queue selected"
              : "Queue all"
          }
          confirmDisabled={!pendingBulk.ids.length}
          busyLabel="Queueing…"
          isPending={bulk.isPending}
          onCancel={() => setPendingBulk(null)}
          onConfirm={() => bulk.mutate(pendingBulk)}
        >
          {pendingBulk.reviews ? (
            <RematchSelection
              plan={pendingBulk}
              disabled={bulk.isPending}
              onChange={setPendingBulk}
            />
          ) : (
            <p>
              This queues one job for each audiobook shown. An audiobook whose
              state changed since this page loaded is skipped.
            </p>
          )}
          {bulk.isError && (
            <p className="error" role="alert">
              {bulk.error.message}
            </p>
          )}
        </ConfirmActionDialog>
      )}
    </div>
  );
}

export default AudiobookOverview;
