import React, { useCallback, useEffect, useState } from "react";
import { Check, Eraser, RotateCcw } from "lucide-react";
import {
  apiFetch,
  Book,
  CleanupItem,
  CleanupPayload,
  CleanupSummary,
} from "../api/client";

interface Props {
  books: Book[];
  selectedBookId: number | null;
  onSelectBook: (id: number) => void;
  onError: (msg: string) => void;
}

const CLASS_LABELS: Record<string, string> = {
  promo: "Promo",
  watermark: "Watermark",
  navigation: "Navigation",
  author_note: "Author note",
  front_back_matter: "Front/back matter",
  scene_break: "Scene break",
  heading: "Heading",
  body: "Body",
  unknown: "Unknown",
};

export const CleanupPage: React.FC<Props> = ({
  books,
  selectedBookId,
  onSelectBook,
  onError,
}) => {
  const activeBook =
    books.find((b) => b.id === selectedBookId) || books[0] || null;
  const [payload, setPayload] = useState<CleanupPayload | null>(null);
  const [hidden, setHidden] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState(false);

  const load = useCallback(async (bookId: number) => {
    try {
      setPayload(await apiFetch<CleanupPayload>(`/api/cleanup/${bookId}`));
    } catch {
      setPayload(null);
    }
  }, []);

  useEffect(() => {
    if (activeBook) load(activeBook.id);
  }, [activeBook?.id, activeBook?.done_paras, load]);

  const decide = async (item: CleanupItem, decision: "suppress" | "keep") => {
    if (!activeBook) return;
    setBusy(true);
    try {
      const res = await apiFetch<{ summary: CleanupSummary }>(
        `/api/cleanup/${activeBook.id}/decisions`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            text_hash: item.text_hash,
            decision,
            block_class: item.block_class,
            sample_text: item.text,
          }),
        }
      );
      setPayload((prev) =>
        prev ? { ...prev, summary: res.summary } : prev
      );
      setHidden((prev) => ({ ...prev, [item.text_hash]: true }));
      await load(activeBook.id);
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Cleanup decision failed");
    } finally {
      setBusy(false);
    }
  };

  const reclassify = async () => {
    if (!activeBook) return;
    setBusy(true);
    try {
      await apiFetch(`/api/cleanup/${activeBook.id}/reclassify`, { method: "POST" });
      setHidden({});
      await load(activeBook.id);
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Reclassification failed");
    } finally {
      setBusy(false);
    }
  };

  const summary = payload?.summary;
  const items = (payload?.items || []).filter((i) => !hidden[i.text_hash]);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      <div className="card">
        <div className="card-header">
          <h2 className="card-title">
            <Eraser size={15} /> Phase A cleanup
          </h2>
          <div className="row-flex">
            <select
              value={activeBook?.id ?? ""}
              onChange={(e) => onSelectBook(Number(e.target.value))}
            >
              {books.map((b) => (
                <option key={b.id} value={b.id}>
                  {b.title_en || b.title_src}
                </option>
              ))}
            </select>
            <button className="btn btn-sm" disabled={busy} onClick={reclassify}>
              Reclassify
            </button>
          </div>
        </div>

        {!summary ? (
          <div className="muted">Import a book to see its cleanup report.</div>
        ) : (
          <>
            <div className="row-flex" style={{ marginBottom: 10 }}>
              <span className="pill">Suppressed: {summary.suppressed}</span>
              <span className="pill">Filtered: {summary.skipped}</span>
              <span className="pill">
                Rate: {(summary.suppress_ratio * 100).toFixed(2)}%
              </span>
              <span className="pill">To review: {summary.review_count}</span>
              {summary.needs_attention && (
                <span className="badge bad">
                  Above the 3% safety threshold — review before translating
                </span>
              )}
            </div>

            <div className="row-flex" style={{ flexWrap: "wrap", marginBottom: 8 }}>
              {Object.entries(summary.classes)
                .filter(([, n]) => n > 0)
                .map(([name, n]) => (
                  <span key={name} className="badge">
                    {CLASS_LABELS[name] || name}: {n}
                  </span>
                ))}
            </div>

            <div className="muted" style={{ fontSize: 12 }}>
              Nothing is deleted. Restoring puts a block back in the translation queue;
              confirming keeps it out. Decisions apply to every occurrence in this book
              and survive re-runs.
            </div>
          </>
        )}
      </div>

      <div className="card">
        <div className="card-header">
          <h2 className="card-title">Review queue</h2>
          <span className="muted">
            {items.length} group(s)
            {payload?.decisions.length ? ` · ${payload.decisions.length} decision(s) saved` : ""}
          </span>
        </div>

        {items.length === 0 ? (
          <div className="muted" style={{ padding: 18, textAlign: "center" }}>
            Nothing to review. Suppressed blocks appear here, along with
            medium-confidence promos and author notes that were kept.
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
            {items.map((item) => (
              <div
                key={item.text_hash}
                style={{
                  border: "1px solid var(--border)",
                  borderRadius: 8,
                  padding: 10,
                  background: "var(--bg)",
                }}
              >
                <div className="row-flex" style={{ marginBottom: 6 }}>
                  <span className={`badge ${item.status === "suppressed" ? "warn" : ""}`}>
                    {CLASS_LABELS[item.block_class] || item.block_class}
                  </span>
                  <span className="muted" style={{ fontSize: 12 }}>
                    {item.confidence || "—"} · {item.reason || "no rule noted"} ·{" "}
                    {item.occurrences.length}×
                  </span>
                </div>

                {item.context?.before.map((line, i) => (
                  <div key={`b${i}`} className="muted para-src" style={{ opacity: 0.6 }}>
                    {line}
                  </div>
                ))}
                <div className="para-src" style={{ fontWeight: 600 }}>
                  {item.text}
                </div>
                {item.context?.after.map((line, i) => (
                  <div key={`a${i}`} className="muted para-src" style={{ opacity: 0.6 }}>
                    {line}
                  </div>
                ))}

                <div className="row-flex" style={{ marginTop: 8 }}>
                  <span className="muted" style={{ fontSize: 12 }}>
                    First at ch {item.occurrences[0].chapter_index} · para{" "}
                    {item.occurrences[0].para_index}
                  </span>
                  <div className="row-flex">
                    <button
                      className="btn btn-sm"
                      disabled={busy || item.status !== "suppressed"}
                      title="Put this text back in the translation queue"
                      onClick={() => decide(item, "keep")}
                    >
                      <RotateCcw size={12} /> Restore
                    </button>
                    <button
                      className="btn btn-sm btn-danger"
                      disabled={busy || item.status === "suppressed"}
                      title="Suppress this text everywhere in the book"
                      onClick={() => decide(item, "suppress")}
                    >
                      <Check size={12} /> Suppress
                    </button>
                  </div>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
};
