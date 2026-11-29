import { useSyncExternalStore } from "react";
import { api, apiUrl, unwrap, multipart } from "./client";

export function uploadBookCover(bookId: number, file: File) {
  return unwrap(
    api.POST("/api/books/{book_id}/cover", {
      params: { path: { book_id: bookId } },
      body: { file },
      bodySerializer: multipart,
    }),
    "Cover upload failed",
  );
}

export function retryBookCover(bookId: number) {
  return unwrap(
    api.POST("/api/books/{book_id}/retry-cover", {
      params: { path: { book_id: bookId } },
    }),
    "Failed to retry cover",
  );
}

export function setBookCoverUrl(bookId: number, url: string) {
  return unwrap(
    api.POST("/api/books/{book_id}/cover-url", {
      params: { path: { book_id: bookId } },
      body: { url },
    }),
    "Failed to set cover from URL",
  );
}

// Cover files live at a deterministic URL, so the browser caches them. Each
// time a cover changes in this session its version is bumped and appended as
// a cache-busting query parameter, and subscribed components re-render so
// every copy of the cover on screen shows the new image.
const coverVersions = new Map<number, number>();
const coverListeners = new Set<() => void>();
let coverChanges = 0;

export function bumpCoverVersion(bookId: number) {
  coverVersions.set(bookId, (coverVersions.get(bookId) ?? 0) + 1);
  coverChanges += 1;
  for (const listener of coverListeners) listener();
}

function subscribeToCovers(listener: () => void) {
  coverListeners.add(listener);
  return () => {
    coverListeners.delete(listener);
  };
}

/** Re-renders the calling component whenever any cover changes. */
export function useCoverVersions() {
  return useSyncExternalStore(subscribeToCovers, () => coverChanges);
}

export function getApiCoverUrl(bookId: number) {
  const url = apiUrl("/api/covers/{book_id}", { book_id: bookId });
  const version = coverVersions.get(bookId);
  return version ? `${url}?v=${version}` : url;
}
