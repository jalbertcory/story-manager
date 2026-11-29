import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithClient } from "../test-utils";
import { updateBook } from "../api/books";
import { setBookCoverUrl, uploadBookCover } from "../api/covers";
import { QuickEditButton, type QuickEditBook } from "./QuickEditDialog";

vi.mock("../api/books", () => ({ updateBook: vi.fn() }));
vi.mock("../api/series", () => ({
  getSeries: vi.fn().mockResolvedValue(["Cradle", "Mistborn"]),
}));
vi.mock("../api/covers", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/covers")>()),
  uploadBookCover: vi.fn(),
  setBookCoverUrl: vi.fn(),
}));

const book: QuickEditBook = {
  id: 7,
  title: "Unsouled",
  author: "Will Wight",
  series: null,
  series_index: null,
  cover_path: null,
  user_genre_tags: null,
};

function open(overrides: Partial<QuickEditBook> = {}) {
  renderWithClient(<QuickEditButton book={{ ...book, ...overrides }} />);
  fireEvent.click(screen.getByRole("button", { name: "Quick edit Unsouled" }));
  return screen.getByRole("dialog");
}

describe("QuickEditDialog", () => {
  beforeEach(() => {
    vi.mocked(updateBook)
      .mockReset()
      .mockResolvedValue({} as never);
    vi.mocked(uploadBookCover)
      .mockReset()
      .mockResolvedValue({} as never);
    vi.mocked(setBookCoverUrl)
      .mockReset()
      .mockResolvedValue({} as never);
  });

  it("opens on the series field and saves only what changed", async () => {
    open();
    const series = screen.getByLabelText("Series");
    expect(series).toHaveFocus();

    fireEvent.change(series, { target: { value: " Cradle " } });
    fireEvent.change(screen.getByLabelText("Order"), {
      target: { value: "1" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(updateBook).toHaveBeenCalledWith(7, {
        series: "Cradle",
        series_index: 1,
      }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
  });

  it("clears the series", async () => {
    open({ series: "Cradle", series_index: 2 });
    fireEvent.change(screen.getByLabelText("Series"), {
      target: { value: "" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(updateBook).toHaveBeenCalledWith(7, { series: null }),
    );
  });

  it("saving with no changes just closes", () => {
    open();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(updateBook).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("uploads a chosen cover right away and shows it", async () => {
    open();
    const file = new File(["x"], "cover.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Cover image file"), {
      target: { files: [file] },
    });
    await waitFor(() => expect(uploadBookCover).toHaveBeenCalledWith(7, file));
    expect(
      await screen.findByRole("button", { name: "Replace cover image" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("uploads a dropped image", async () => {
    const dialog = open();
    const file = new File(["x"], "cover.jpg", { type: "image/jpeg" });
    fireEvent.drop(dialog, { dataTransfer: { files: [file] } });
    await waitFor(() => expect(uploadBookCover).toHaveBeenCalledWith(7, file));
  });

  it("sets the cover from a URL on Enter without saving the form", async () => {
    open();
    const url = screen.getByLabelText("Cover from image URL");
    fireEvent.change(url, { target: { value: "https://example.com/c.jpg" } });
    fireEvent.keyDown(url, { key: "Enter" });
    await waitFor(() =>
      expect(setBookCoverUrl).toHaveBeenCalledWith(
        7,
        "https://example.com/c.jpg",
      ),
    );
    expect(updateBook).not.toHaveBeenCalled();
  });

  it("shows a save error and stays open", async () => {
    vi.mocked(updateBook).mockRejectedValue(new Error("Failed to save"));
    open();
    fireEvent.change(screen.getByLabelText("Title"), {
      target: { value: "Soulsmith" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Failed to save",
    );
  });

  it("closes on Escape and returns focus to the opener", () => {
    const dialog = open();
    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Quick edit Unsouled" }),
    ).toHaveFocus();
  });
});
