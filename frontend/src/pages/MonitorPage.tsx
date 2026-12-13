import React, { useEffect, useState } from "react";
import { Pause, Play } from "lucide-react";
import { apiFetch, Book, GpuStats, PriorityRange } from "../api/client";

interface LiveItem {
  id: number;
  src: string;
  en: string;
  status: string;
  qa_flags: string[];
}

interface LogEntry {
  id: number;
  level: string;
  message: string;
  created_at: string;
}

interface Props {
  books: Book[];
  selectedBookId: number | null;
  onSelectBook: (id: number) => void;
  onRefresh: () => Promise<void>;
}

export const MonitorPage: React.FC<Props> = ({
  books,
  selectedBookId,
  onSelectBook,
  onRefresh,
}) => {
  const [liveItems, setLiveItems] = useState<LiveItem[]>([]);
  const [tps, setTps] = useState<number>(0);
  const [pausing, setPausing] = useState<boolean>(false);
  const [gpu, setGpu] = useState<GpuStats>({ available: false });
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [logLevel, setLogLevel] = useState<string>("all");
  const [chapterLabel, setChapterLabel] = useState<string>("");
  const [ranges, setRanges] = useState<PriorityRange[]>([]);
  const [rangeFrom, setRangeFrom] = useState(1);
  const [rangeTo, setRangeTo] = useState(1);
  const [rangeError, setRangeError] = useState<string | null>(null);

  const loadRanges = (bookId: number) => {
    apiFetch<PriorityRange[]>(`/api/books/${bookId}/priority-ranges`)
      .then(setRanges)
      .catch(() => setRanges([]));
  };

  const handlePrioritize = async (bookId: number) => {
    setRangeError(null);
    try {
      await apiFetch(`/api/books/${bookId}/priority-ranges`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ chapter_from: rangeFrom, chapter_to: rangeTo }),
      });
      loadRanges(bookId);
      await onRefresh();
    } catch (e: unknown) {
      setRangeError(e instanceof Error ? e.message : "Could not create the range");
    }
  };

  const handleCancelRange = async (bookId: number, rangeId: number) => {
    setRangeError(null);
    try {
      await apiFetch(`/api/books/${bookId}/priority-ranges/${rangeId}`, { method: "DELETE" });
      loadRanges(bookId);
    } catch (e: unknown) {
      setRangeError(e instanceof Error ? e.message : "Could not cancel the range");
    }
  };

  const activeBook =
    books.find((b) => b.status === "running") ||
    books.find((b) => b.id === selectedBookId) ||
    books[0] ||
    null;

  useEffect(() => {
    if (!activeBook) return;
    apiFetch<LogEntry[]>(`/api/jobs/${activeBook.id}/logs`).then(setLogs).catch(() => {});
    loadRanges(activeBook.id);
  }, [activeBook?.id, activeBook?.done_paras]);

  useEffect(() => {
    if (!activeBook) return;
    setRangeFrom(1);
    setRangeTo(Math.min(Math.max(1, activeBook.total_chapters), 10));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeBook?.id, activeBook?.total_chapters]);

  useEffect(() => {
    const es = new EventSource("/api/jobs/stream");
    es.addEventListener("heartbeat", (ev) => {
      const data = JSON.parse((ev as MessageEvent).data);
      if (data.tps) setTps(data.tps);
      setPausing(Boolean(data.pausing));
      if (data.gpu) setGpu(data.gpu);
    });
    es.addEventListener("batch_done", (ev) => {
      const data = JSON.parse((ev as MessageEvent).data);
      if (data.tps) setTps(data.tps);
      if (data.chapter_title) {
        setChapterLabel(`Ch ${data.chapter_index}: ${data.chapter_title}`);
      }
      if (Array.isArray(data.items)) {
        setLiveItems((prev) => [...data.items.reverse(), ...prev].slice(0, 30));
      }
      onRefresh();
    });
    es.addEventListener("job_status", () => {
      onRefresh();
    });
    return () => es.close();
  }, [onRefresh]);

  const remainingParas = activeBook ? Math.max(0, activeBook.total_paras - activeBook.done_paras) : 0;
  // Rough ~75 output tokens per paragraph average for ETA
  const estSeconds = tps > 0 ? Math.round((remainingParas * 75) / tps) : 0;
  const etaStr =
    estSeconds > 0
      ? estSeconds >= 3600
        ? `${(estSeconds / 3600).toFixed(1)}h`
        : `${Math.ceil(estSeconds / 60)}m`
      : "—";

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      <div className="card">
        <div className="row-flex">
          <div className="row-flex">
            <select
              value={activeBook?.id ?? ""}
              onChange={(e) => onSelectBook(Number(e.target.value))}
            >
              {books.map((b) => (
                <option key={b.id} value={b.id}>
                  {b.title_en || b.title_src} ({b.progress_pct}%)
                </option>
              ))}
            </select>
            {activeBook && (
              activeBook.status === "running" ? (
                <button
                  className="btn btn-sm"
                  disabled={pausing}
                  onClick={() => apiFetch("/api/jobs/pause", { method: "POST" }).then(onRefresh)}
                >
                  <Pause size={14} /> {pausing ? "Pausing..." : "Pause"}
                </button>
              ) : (
                <button
                  className="btn btn-primary btn-sm"
                  disabled={activeBook.status === "completed"}
                  onClick={() =>
                    apiFetch(`/api/jobs/${activeBook.id}/start`, { method: "POST" }).then(onRefresh)
                  }
                >
                  <Play size={14} /> Start / Resume
                </button>
              )
            )}
          </div>

          <div className="row-flex">
            <span className="pill">Speed: {tps > 0 ? `${tps} tok/s` : "—"}</span>
            <span className="pill">ETA: {etaStr}</span>
            {activeBook && (
              <span className="pill" title="Paragraphs that translated but failed quality checks">
                QA flagged: {activeBook.qa_flagged_count}
              </span>
            )}
            {activeBook && activeBook.error_count > 0 && (
              <span className="pill" title="Paragraphs with no translation after retries">
                Failed: {activeBook.error_count}
              </span>
            )}
            {activeBook && activeBook.stale_count > 0 && (
              <span
                className="pill"
                title="Paragraphs queued for re-translation after a glossary change; they run after normal work"
              >
                Stale: {activeBook.stale_count}
              </span>
            )}
            {gpu.available && (
              <span className="pill">
                VRAM: {gpu.vram_used_mb} / {gpu.vram_total_mb} MB · {gpu.temp_c}°C
              </span>
            )}
          </div>
        </div>

        {activeBook && (
          <div style={{ marginTop: 12 }}>
            <div className="row-flex" style={{ marginBottom: 6 }}>
              <span className="muted">{chapterLabel || "Ready"}</span>
              <span className="muted">
                {activeBook.done_paras.toLocaleString()} / {activeBook.total_paras.toLocaleString()} paragraphs (
                {activeBook.progress_pct}%)
              </span>
            </div>
            <div className="progress-track">
              <div className="progress-fill" style={{ width: `${activeBook.progress_pct}%` }} />
            </div>
          </div>
        )}
      </div>

      {activeBook && (
        <div className="card">
          <div className="card-header">
            <h2 className="card-title">Priority queue</h2>
            <span className="muted">
              Translation follows chapter order unless a range is prioritized
            </span>
          </div>

          <div className="row-flex">
            <label className="muted">
              Chapters{" "}
              <input
                type="number"
                min={1}
                max={activeBook.total_chapters}
                value={rangeFrom}
                style={{ width: 70 }}
                onChange={(e) => setRangeFrom(Number(e.target.value) || 1)}
              />{" "}
              to{" "}
              <input
                type="number"
                min={1}
                max={activeBook.total_chapters}
                value={rangeTo}
                style={{ width: 70 }}
                onChange={(e) => setRangeTo(Number(e.target.value) || 1)}
              />{" "}
              of {activeBook.total_chapters}
            </label>
            <button
              className="btn btn-sm btn-primary"
              onClick={() => handlePrioritize(activeBook.id)}
            >
              Prioritize
            </button>
            <span className="muted" style={{ fontSize: 12 }}>
              The worker finishes the current batch, then jumps here.
            </span>
          </div>

          {rangeError && (
            <div className="muted" style={{ marginTop: 8 }}>
              {rangeError}
            </div>
          )}

          {ranges.length > 0 && (
            <div style={{ marginTop: 10, display: "flex", flexDirection: "column", gap: 4 }}>
              {ranges.map((r) => (
                <div key={r.id} className="row-flex">
                  <span style={{ fontSize: 12 }}>
                    Ch {r.chapter_from}–{r.chapter_to} · rank {r.rank} · {r.done}/{r.total}
                    {r.pending > 0 && ` · ${r.pending} pending`}
                    {r.error > 0 && ` · ${r.error} failed`}
                    {r.status === "active" && (
                      <span className="badge good" style={{ marginLeft: 6 }}>
                        prioritized
                      </span>
                    )}
                    {r.status === "completed" && (
                      <span className="badge" style={{ marginLeft: 6 }}>
                        completed
                      </span>
                    )}
                    {r.status === "cancelled" && (
                      <span className="badge warn" style={{ marginLeft: 6 }}>
                        cancelled
                      </span>
                    )}
                  </span>
                  {r.status === "active" && (
                    <button
                      className="btn btn-sm"
                      onClick={() => handleCancelRange(activeBook.id, r.id)}
                    >
                      Cancel
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      <div className="grid-2">
        <div className="card">
          <div className="card-header">
            <h2 className="card-title">Live Translation Stream</h2>
          </div>
          {liveItems.length === 0 ? (
            <div className="muted" style={{ padding: 20, textAlign: "center" }}>
              Start or resume a book to watch paragraphs translate live.
            </div>
          ) : (
            <div>
              {liveItems.map((it) => (
                <div
                  key={`${it.id}-${it.en.slice(0, 10)}`}
                  className={`para-pair ${it.status === "qa_flagged" ? "flagged" : ""}`}
                >
                  <div className="para-src">{it.src}</div>
                  <div>
                    <div className="para-en">{it.en}</div>
                    {it.qa_flags.length > 0 && (
                      <div style={{ marginTop: 4 }}>
                        <span className="badge warn">{it.qa_flags.join(", ")}</span>
                      </div>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="card">
          <div className="card-header">
            <h2 className="card-title">Job Log</h2>
            <select value={logLevel} onChange={(e) => setLogLevel(e.target.value)}>
              <option value="all">All levels</option>
              <option value="error">Errors only</option>
              <option value="info">Info only</option>
            </select>
          </div>
          <div style={{ display: "flex", flexDirection: "column", gap: 6, maxHeight: 480, overflowY: "auto" }}>
            {logs
              .filter((l) => logLevel === "all" || l.level === logLevel)
              .map((l) => (
              <div key={l.id} style={{ fontSize: 12, borderBottom: "1px solid var(--border)", paddingBottom: 6 }}>
                <span className={`badge ${l.level === "error" ? "bad" : ""}`}>{l.level}</span>{" "}
                <span className="muted">{l.created_at}</span>
                <div style={{ marginTop: 2 }}>{l.message}</div>
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
};
