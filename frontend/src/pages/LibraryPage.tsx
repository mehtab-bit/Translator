import React, { useEffect, useRef, useState } from "react";
import {
  BookOpen,
  Download,
  Files,
  Pause,
  Play,
  RefreshCw,
  Trash2,
  Upload,
} from "lucide-react";
import { apiFetch, Book, ExportReadiness, ExportSnapshot, ModelProfile, SystemStatus } from "../api/client";

interface Props {
  books: Book[];
  system: SystemStatus | null;
  onRefresh: () => Promise<void>;
  onSelectBook: (bookId: number, goTo?: "monitor" | "glossary" | "reader") => void;
  onError: (msg: string) => void;
}

export const LibraryPage: React.FC<Props> = ({
  books,
  system,
  onRefresh,
  onSelectBook,
  onError,
}) => {
  const fileInput = useRef<HTMLInputElement | null>(null);
  const [dragging, setDragging] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [genrePreset, setGenrePreset] = useState("zh_cultivation");
  const [honorifics, setHonorifics] = useState("keep");
  const [filterWatermarks, setFilterWatermarks] = useState(true);
  const [seedGlossary, setSeedGlossary] = useState(true);
  const [customRepo, setCustomRepo] = useState("");
  const [extUrl, setExtUrl] = useState(system?.runtime_config.external_base_url || "");
  const [busyId, setBusyId] = useState<number | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<number | null>(null);
  const [confirmDeleteModel, setConfirmDeleteModel] = useState<string | null>(null);
  const [profiles, setProfiles] = useState<ModelProfile[]>([]);

  useEffect(() => {
    apiFetch<ModelProfile[]>("/api/profiles")
      .then(setProfiles)
      .catch(() => {});
  }, []);

  // Range-export panel: one book at a time.
  const [snapshotBookId, setSnapshotBookId] = useState<number | null>(null);
  const [rangeFrom, setRangeFrom] = useState(1);
  const [rangeTo, setRangeTo] = useState(1);
  const [readiness, setReadiness] = useState<ExportReadiness | null>(null);
  const [readinessError, setReadinessError] = useState<string | null>(null);
  const [allowErrors, setAllowErrors] = useState(false);
  const [snapshots, setSnapshots] = useState<ExportSnapshot[]>([]);

  const loadSnapshots = async (bookId: number) => {
    try {
      setSnapshots(await apiFetch<ExportSnapshot[]>(`/api/books/${bookId}/snapshots`));
    } catch {
      setSnapshots([]);
    }
  };

  const openSnapshots = async (b: Book) => {
    if (snapshotBookId === b.id) {
      setSnapshotBookId(null);
      return;
    }
    setSnapshotBookId(b.id);
    setReadiness(null);
    setReadinessError(null);
    setAllowErrors(false);
    let from = 1;
    let to = Math.min(Math.max(1, b.total_chapters), 10);
    try {
      const existing = await apiFetch<ExportSnapshot[]>(`/api/books/${b.id}/snapshots`);
      setSnapshots(existing);
      // Continue where the last early snapshot stopped.
      const last = existing.find((s) => s.kind === "early");
      if (last) {
        from = Math.min(b.total_chapters, last.chapter_to + 1);
        to = Math.min(b.total_chapters, from + 9);
      }
    } catch {
      setSnapshots([]);
    }
    setRangeFrom(from);
    setRangeTo(to);
  };

  const checkRange = async (bookId: number, from: number, to: number) => {
    setReadinessError(null);
    try {
      const res = await apiFetch<ExportReadiness>(
        `/api/books/${bookId}/readiness?chapter_from=${from}&chapter_to=${to}`
      );
      setReadiness(res);
    } catch (e: unknown) {
      setReadiness(null);
      setReadinessError(e instanceof Error ? e.message : "Range is not valid");
    }
  };

  useEffect(() => {
    if (snapshotBookId === null) return;
    if (rangeFrom < 1 || rangeTo < rangeFrom) {
      setReadiness(null);
      return;
    }
    const timer = window.setTimeout(() => {
      checkRange(snapshotBookId, rangeFrom, rangeTo).catch(() => {});
    }, 250);
    return () => window.clearTimeout(timer);
  }, [snapshotBookId, rangeFrom, rangeTo]);

  const handleCreateSnapshot = async (bookId: number) => {
    setBusyId(bookId);
    try {
      await apiFetch(`/api/books/${bookId}/snapshots`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          kind: "early",
          chapter_from: rangeFrom,
          chapter_to: rangeTo,
          allow_errors: allowErrors,
        }),
      });
      await loadSnapshots(bookId);
      await onRefresh();
    } catch (e: unknown) {
      // A blocked range carries the readiness payload; show it instead of a toast.
      if (e instanceof Error && (e as Error & { payload?: unknown }).payload) {
        setReadiness((e as Error & { payload: ExportReadiness }).payload);
      }
      onError(e instanceof Error ? e.message : "Snapshot failed");
    } finally {
      setBusyId(null);
    }
  };

  const handleUpload = async (file: File) => {
    setUploading(true);
    try {
      const fd = new FormData();
      fd.append("file", file);
      fd.append("genre_preset", genrePreset);
      fd.append("honorifics_mode", honorifics);
      fd.append("filter_watermarks", String(filterWatermarks));
      fd.append("seed_cultivation_glossary", String(seedGlossary));
      const res = await fetch("/api/books/upload", { method: "POST", body: fd });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || "Upload failed");
      }
      await onRefresh();
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Upload failed");
    } finally {
      setUploading(false);
    }
  };

  const handleStart = async (bookId: number) => {
    setBusyId(bookId);
    try {
      await apiFetch(`/api/jobs/${bookId}/start`, { method: "POST" });
      await onRefresh();
      onSelectBook(bookId, "monitor");
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Failed to start");
    } finally {
      setBusyId(null);
    }
  };

  const handlePause = async () => {
    try {
      await apiFetch("/api/jobs/pause", { method: "POST" });
      await onRefresh();
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Failed to pause");
    }
  };

  const handleExport = async (bookId: number, mode: "preserve" | "clean") => {
    const book = books.find((b) => b.id === bookId);
    if (book && book.error_count > 0) {
      const ok = window.confirm(
        `${book.error_count} paragraph(s) still have no translation (failed after retries). ` +
          `They will fall back to the original source text in the export. Export anyway?`
      );
      if (!ok) return;
    }
    setBusyId(bookId);
    try {
      const res = await apiFetch<{ download_url: string }>(
        `/api/books/${bookId}/export`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode, include_untranslated: true }),
        }
      );
      window.open(res.download_url, "_blank");
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Export failed");
    } finally {
      setBusyId(null);
    }
  };

  const handlePatchBook = async (bookId: number, patch: Record<string, unknown>) => {
    try {
      await apiFetch(`/api/books/${bookId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      await onRefresh();
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Failed updating book");
    }
  };

  const handleRequeueFlagged = async (bookId: number) => {
    try {
      await apiFetch(`/api/jobs/${bookId}/requeue`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: "qa_flagged" }),
      });
      await onRefresh();
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Failed to requeue");
    }
  };

  const handleDelete = async (bookId: number) => {
    setBusyId(bookId);
    try {
      await apiFetch(`/api/books/${bookId}`, { method: "DELETE" });
      setConfirmDeleteId(null);
      await onRefresh();
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Delete failed");
    } finally {
      setBusyId(null);
    }
  };

  const handleDeleteModel = async (filename: string) => {
    try {
      await apiFetch(`/api/system/models/${encodeURIComponent(filename)}`, {
        method: "DELETE",
      });
      setConfirmDeleteModel(null);
      await onRefresh();
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Model delete failed");
    }
  };

  const handleDownloadModel = async (repoOrId: string) => {
    try {
      await apiFetch("/api/system/models/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model_id_or_repo: repoOrId }),
      });
      await onRefresh();
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Model download failed");
    }
  };

  const handleCancelDownload = async () => {
    try {
      await apiFetch("/api/system/models/download/cancel", { method: "POST" });
      await onRefresh();
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Cancel failed");
    }
  };

  const handleSaveRuntime = async () => {
    try {
      await apiFetch("/api/system/runtime", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ external_base_url: extUrl }),
      });
      await onRefresh();
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Failed to update runtime");
    }
  };

  return (
    <div className="grid-2">
      <div className="card">
        <div className="card-header">
          <h2 className="card-title">Novel Library &amp; Queue</h2>
          <span className="muted">{books.length} books stored locally</span>
        </div>

        <div
          className={`upload-zone ${dragging ? "dragging" : ""}`}
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => {
            e.preventDefault();
            setDragging(false);
            const f = e.dataTransfer.files?.[0];
            if (f) handleUpload(f);
          }}
        >
          <Upload size={22} style={{ marginBottom: 6, opacity: 0.8 }} />
          <div style={{ fontWeight: 600, marginBottom: 6 }}>
            Drop Chinese or Japanese .EPUB here
          </div>
          <div className="row-flex" style={{ justifyContent: "center", marginBottom: 10 }}>
            <select value={genrePreset} onChange={(e) => setGenrePreset(e.target.value)}>
              <option value="zh_cultivation">Chinese · Xianxia / Wuxia (Default)</option>
              <option value="zh_general">Chinese · General Fiction</option>
              <option value="ja_ln">Japanese · Light Novel</option>
              <option value="ja_general">Japanese · General Fiction</option>
            </select>
            {genrePreset.startsWith("ja") && (
              <select value={honorifics} onChange={(e) => setHonorifics(e.target.value)}>
                <option value="keep">Honorifics: Keep (-san, -senpai)</option>
                <option value="localize">Honorifics: Localize (Mr./Senior)</option>
                <option value="drop">Honorifics: Drop</option>
              </select>
            )}
          </div>
          <div className="row-flex" style={{ justifyContent: "center", marginBottom: 12 }}>
            <label className="muted" style={{ display: "flex", gap: 5, alignItems: "center" }}>
              <input
                type="checkbox"
                checked={filterWatermarks}
                onChange={(e) => setFilterWatermarks(e.target.checked)}
              />
              Strip webnovel ad lines
            </label>
            {genrePreset === "zh_cultivation" && (
              <label className="muted" style={{ display: "flex", gap: 5, alignItems: "center" }}>
                <input
                  type="checkbox"
                  checked={seedGlossary}
                  onChange={(e) => setSeedGlossary(e.target.checked)}
                />
                Seed cultivation realms glossary
              </label>
            )}
          </div>
          <input
            ref={fileInput}
            type="file"
            accept=".epub"
            hidden
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) handleUpload(f);
              e.target.value = "";
            }}
          />
          <button
            className="btn btn-primary"
            disabled={uploading}
            onClick={() => fileInput.current?.click()}
          >
            {uploading ? "Parsing EPUB..." : "Choose .EPUB File"}
          </button>
        </div>

        <div className="book-list">
          {books.length === 0 && (
            <div className="muted" style={{ textAlign: "center", padding: 24 }}>
              No books imported yet. Upload an EPUB above to begin.
            </div>
          )}

          {books.map((b) => {
            const isRunning = b.status === "running";
            return (
              <div className="book-row" key={b.id}>
                <div className="row-flex">
                  <div>
                    <div style={{ fontWeight: 600, fontSize: 15 }}>
                      {b.title_en || b.title_src}
                    </div>
                    <div className="muted">
                      {b.title_en ? `${b.title_src} · ` : ""}
                      {b.total_chapters} chapters · {b.done_paras.toLocaleString()} /{" "}
                      {b.total_paras.toLocaleString()} paragraphs ({b.progress_pct}%)
                    </div>
                  </div>
                  <div className="row-flex">
                    <span className={`badge ${b.source_lang}`}>
                      {b.source_lang.toUpperCase()} · {b.genre_preset}
                    </span>
                    <span
                      className={`badge ${
                        b.status === "completed"
                          ? "good"
                          : b.status === "error"
                          ? "bad"
                          : isRunning
                          ? "warn"
                          : ""
                      }`}
                    >
                      {b.status}
                    </span>
                    {b.qa_flagged_count > 0 && (
                      <span className="badge warn">{b.qa_flagged_count} QA flagged</span>
                    )}
                    {b.error_count > 0 && (
                      <span className="badge bad">{b.error_count} failed</span>
                    )}
                  </div>
                </div>

                <div className="progress-track">
                  <div
                    className={`progress-fill ${b.status === "completed" ? "good" : ""}`}
                    style={{ width: `${b.progress_pct}%` }}
                  />
                </div>

                <div className="row-flex">
                  <div className="row-flex">
                    {isRunning ? (
                      <button className="btn btn-sm" onClick={handlePause} disabled={system?.worker_pausing}>
                        <Pause size={14} /> {system?.worker_pausing ? "Pausing..." : "Pause"}
                      </button>
                    ) : (
                      <button
                        className="btn btn-primary btn-sm"
                        disabled={
                          busyId === b.id ||
                          (system?.worker_busy && system.active_book_id !== b.id) ||
                          b.status === "completed"
                        }
                        onClick={() => handleStart(b.id)}
                      >
                        <Play size={14} /> {b.done_paras > 0 ? "Resume" : "Translate"}
                      </button>
                    )}

                    <button
                      className="btn btn-sm"
                      onClick={() => onSelectBook(b.id, "glossary")}
                    >
                      Glossary ({b.glossary_count})
                    </button>
                    <button
                      className="btn btn-sm"
                      onClick={() => onSelectBook(b.id, "reader")}
                    >
                      <BookOpen size={14} /> Read
                    </button>

                    {b.qa_flagged_count > 0 && (
                      <button
                        className="btn btn-sm"
                        onClick={() => handleRequeueFlagged(b.id)}
                      >
                        <RefreshCw size={13} /> Retry Flagged
                      </button>
                    )}
                  </div>

                  <div className="row-flex">
                    <select
                      value={b.settings.profile || ""}
                      onChange={(e) => handlePatchBook(b.id, { profile: e.target.value })}
                      title="Model profile (language, model, context ladder)"
                    >
                      <option value="">
                        Auto profile ({b.source_lang === "zh" ? "Chinese" : "Japanese"})
                      </option>
                      {profiles.map((p) => (
                        <option key={p.name} value={p.name}>
                          {p.label}
                        </option>
                      ))}
                    </select>

                    <select
                      value={b.settings.model_name || ""}
                      onChange={(e) =>
                        handlePatchBook(b.id, { model_name: e.target.value || null })
                      }
                      title="Explicit model override (takes a back seat to a profile)"
                    >
                      <option value="">Auto model</option>
                      {system?.local_models.map((m) => (
                        <option key={m.name} value={m.name}>
                          {m.name}
                        </option>
                      ))}
                    </select>

                    <label className="muted" style={{ display: "flex", gap: 4, alignItems: "center" }}>
                      <input
                        type="checkbox"
                        checked={Boolean(b.settings.polish_enabled)}
                        onChange={(e) =>
                          handlePatchBook(b.id, { polish_enabled: e.target.checked })
                        }
                      />
                      2nd-Pass Polish
                    </label>

                    <label className="muted" style={{ display: "flex", gap: 4, alignItems: "center" }} title="Review each scene against the source and repair real errors">
                      <input
                        type="checkbox"
                        checked={b.settings.critic_enabled !== false}
                        onChange={(e) =>
                          handlePatchBook(b.id, { critic_enabled: e.target.checked })
                        }
                      />
                      Critic
                    </label>

                    <label className="muted" style={{ display: "flex", gap: 4, alignItems: "center" }} title="Normalize names, terms, and chapter titles at the end of each chapter">
                      <input
                        type="checkbox"
                        checked={b.settings.consistency_enabled !== false}
                        onChange={(e) =>
                          handlePatchBook(b.id, { consistency_enabled: e.target.checked })
                        }
                      />
                      Consistency
                    </label>

                    <button
                      className="btn btn-sm"
                      disabled={busyId === b.id}
                      onClick={() => handleExport(b.id, "preserve")}
                      title="Structure-Preserving EPUB (Mode A)"
                    >
                      <Download size={13} /> Mode A
                    </button>
                    <button
                      className="btn btn-sm"
                      disabled={busyId === b.id}
                      onClick={() => handleExport(b.id, "clean")}
                      title="Clean Reflowable EPUB 3 (Mode B)"
                    >
                      <Download size={13} /> Mode B
                    </button>
                    <button
                      className="btn btn-sm"
                      onClick={() => openSnapshots(b)}
                      title="Export a finished chapter range as an immutable snapshot"
                    >
                      <Files size={13} /> Ranges
                    </button>
                    {confirmDeleteId === b.id ? (
                      <div className="row-flex">
                        <button
                          className="btn btn-sm btn-danger"
                          disabled={busyId === b.id}
                          onClick={() => handleDelete(b.id)}
                        >
                          {busyId === b.id ? "Deleting..." : "Confirm Delete"}
                        </button>
                        <button
                          className="btn btn-sm"
                          disabled={busyId === b.id}
                          onClick={() => setConfirmDeleteId(null)}
                        >
                          Cancel
                        </button>
                      </div>
                    ) : (
                      <button
                        className="btn btn-sm btn-danger"
                        disabled={busyId === b.id}
                        onClick={() => setConfirmDeleteId(b.id)}
                        title="Delete book"
                      >
                        <Trash2 size={13} />
                      </button>
                    )}
                  </div>

                  {snapshotBookId === b.id && (
                    <div
                      style={{
                        marginTop: 12,
                        paddingTop: 12,
                        borderTop: "1px solid var(--border)",
                        display: "flex",
                        flexDirection: "column",
                        gap: 10,
                      }}
                    >
                      <div className="row-flex">
                        <span style={{ fontWeight: 600, fontSize: 13 }}>Range snapshot</span>
                        <div className="row-flex">
                          <label className="muted">
                            Chapters{" "}
                            <input
                              type="number"
                              min={1}
                              max={b.total_chapters}
                              value={rangeFrom}
                              style={{ width: 70 }}
                              onChange={(e) => setRangeFrom(Number(e.target.value) || 1)}
                            />{" "}
                            to{" "}
                            <input
                              type="number"
                              min={1}
                              max={b.total_chapters}
                              value={rangeTo}
                              style={{ width: 70 }}
                              onChange={(e) => setRangeTo(Number(e.target.value) || 1)}
                            />{" "}
                            of {b.total_chapters}
                          </label>
                        </div>
                      </div>

                      {readinessError && <div className="muted">{readinessError}</div>}

                      {readiness && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                          <div className="muted">
                            {readiness.chapters.length} chapter(s) · {readiness.totals.done}{" "}
                            translated · {readiness.totals.flagged} flagged ·{" "}
                            {readiness.totals.pending} pending · {readiness.totals.error} failed
                          </div>
                          <div
                            style={{
                              maxHeight: 150,
                              overflowY: "auto",
                              display: "flex",
                              flexDirection: "column",
                              gap: 2,
                            }}
                          >
                            {readiness.chapters.map((c) => (
                              <div key={c.chapter_id} className="row-flex">
                                <span style={{ fontSize: 12 }}>
                                  {c.chapter_index}. {c.title}
                                </span>
                                <span className="muted" style={{ fontSize: 12 }}>
                                  {c.done}/{c.total}
                                  {c.error > 0 && ` · ${c.error} failed`}
                                  {c.pending > 0 && ` · ${c.pending} pending`}
                                  {c.flagged > 0 && ` · ${c.flagged} flagged`}
                                  {c.eligible ? (
                                    <span className="badge good" style={{ marginLeft: 6 }}>
                                      ready
                                    </span>
                                  ) : (
                                    <span className="badge warn" style={{ marginLeft: 6 }}>
                                      blocked
                                    </span>
                                  )}
                                </span>
                              </div>
                            ))}
                          </div>

                          {readiness.totals.error > 0 && (
                            <label className="muted" style={{ fontSize: 12 }}>
                              <input
                                type="checkbox"
                                checked={allowErrors}
                                onChange={(e) => setAllowErrors(e.target.checked)}
                              />{" "}
                              Include a placeholder for failed paragraphs (otherwise blocked)
                            </label>
                          )}

                          <div className="row-flex">
                            <button
                              className="btn btn-sm btn-primary"
                              disabled={
                                busyId === b.id ||
                                readiness.totals.pending > 0 ||
                                (readiness.totals.error > 0 && !allowErrors)
                              }
                              onClick={() => handleCreateSnapshot(b.id)}
                            >
                              Save snapshot
                            </button>
                            <span className="muted" style={{ fontSize: 12 }}>
                              {readiness.totals.pending > 0
                                ? "Waiting for pending paragraphs in this range"
                                : readiness.totals.error > 0 && !allowErrors
                                  ? "Fixed by retrying or by allowing placeholders"
                                  : "Written once, never modified"}
                            </span>
                          </div>
                        </div>
                      )}

                      {snapshots.length > 0 && (
                        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                          <span className="muted" style={{ fontSize: 12 }}>
                            Saved snapshots
                          </span>
                          {snapshots.map((s) => (
                            <div key={s.snapshot_id} className="row-flex">
                              <span style={{ fontSize: 12 }}>
                                {s.kind} · ch {s.chapter_from}–{s.chapter_to} ·{" "}
                                {(s.file_size / 1024).toFixed(0)} KB · {s.created_at}
                              </span>
                              <a
                                className="btn btn-sm"
                                href={`/api/books/${s.book_id}/snapshots/${s.snapshot_id}/download`}
                                target="_blank"
                                rel="noreferrer"
                              >
                                <Download size={12} /> EPUB
                              </a>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      </div>

      <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <div className="card">
          <div className="card-header">
            <h2 className="card-title">Local Models (D:\...\models)</h2>
            <span className="muted">{system?.disk_free_gb ?? "—"} GB free on D:</span>
          </div>

          {system?.local_models.length ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 8, marginBottom: 14 }}>
              {system.local_models.map((m) => (
                <div
                  key={m.name}
                  className="row-flex"
                  style={{
                    padding: "8px 10px",
                    border: "1px solid var(--border)",
                    borderRadius: 8,
                    background: "var(--bg)",
                  }}
                >
                  <div>
                    <div style={{ fontWeight: 600, fontSize: 13 }}>{m.name}</div>
                    <div className="muted">{(m.size_mb / 1024).toFixed(2)} GB</div>
                  </div>
                  <div className="row-flex">
                    <span className={`badge ${m.active ? "good" : ""}`}>
                      {m.active ? "Loaded in VRAM" : "Ready"}
                    </span>
                    {confirmDeleteModel === m.name ? (
                      <>
                        <button
                          className="btn btn-sm btn-danger"
                          onClick={() => handleDeleteModel(m.name)}
                        >
                          Confirm
                        </button>
                        <button
                          className="btn btn-sm"
                          onClick={() => setConfirmDeleteModel(null)}
                        >
                          Cancel
                        </button>
                      </>
                    ) : (
                      <button
                        className="btn btn-sm btn-danger"
                        onClick={() => setConfirmDeleteModel(m.name)}
                        title="Delete model file"
                      >
                        <Trash2 size={12} />
                      </button>
                    )}
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="muted" style={{ marginBottom: 12 }}>
              No GGUF models downloaded yet. Pick one below for your RTX 3050 6GB:
            </div>
          )}

          {system?.download_state && system.download_state.status !== "idle" && (
            <div
              style={{
                marginBottom: 14,
                padding: "10px 12px",
                borderRadius: 8,
                border: `1px solid ${
                  system.download_state.status === "error" ? "var(--bad)" : "var(--border)"
                }`,
                background: "var(--bg)",
              }}
            >
              <div className="row-flex" style={{ marginBottom: 6 }}>
                <span style={{ fontSize: 12, fontWeight: 600 }}>
                  {system.download_state.active
                    ? `${
                        system.download_state.status === "resolving"
                          ? "Resolving HuggingFace URL"
                          : "Downloading"
                      } ${system.download_state.filename || system.download_state.model_id}...`
                    : system.download_state.status === "error"
                    ? `Download failed: ${system.download_state.error}`
                    : system.download_state.status === "completed"
                    ? `Downloaded ${system.download_state.filename}`
                    : `Download ${system.download_state.status}`}
                </span>
                <div className="row-flex">
                  {system.download_state.active && (
                    <>
                      <span className="muted">
                        {system.download_state.downloaded_mb} / {system.download_state.total_mb} MB (
                        {system.download_state.percent}%)
                        {system.download_state.speed_mbps
                          ? ` · ${system.download_state.speed_mbps} MB/s`
                          : ""}
                      </span>
                      <button className="btn btn-sm btn-danger" onClick={handleCancelDownload}>
                        Cancel
                      </button>
                    </>
                  )}
                </div>
              </div>
              {system.download_state.active && (
                <div className="progress-track">
                  <div
                    className="progress-fill"
                    style={{ width: `${system.download_state.percent}%` }}
                  />
                </div>
              )}
            </div>
          )}

          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {system?.curated_models.map((cm) => (
              <div
                key={cm.id}
                style={{
                  padding: "9px 10px",
                  border: "1px solid var(--border)",
                  borderRadius: 8,
                  background: "var(--bg)",
                }}
              >
                <div className="row-flex">
                  <div style={{ fontWeight: 600, fontSize: 13 }}>{cm.label}</div>
                  <button
                    className="btn btn-sm"
                    disabled={system.download_state.active}
                    onClick={() => handleDownloadModel(cm.id)}
                  >
                    <Download size={12} /> ~{cm.approx_gb} GB
                  </button>
                </div>
                <div className="muted" style={{ marginTop: 3 }}>
                  {cm.recommended_for}
                </div>
              </div>
            ))}
          </div>

          <div className="row-flex" style={{ marginTop: 12 }}>
            <input
              style={{ flex: 1 }}
              placeholder="Or HuggingFace repo_id (e.g. unsloth/Qwen3-4B-Instruct-2507-GGUF)"
              value={customRepo}
              onChange={(e) => setCustomRepo(e.target.value)}
            />
            <button
              className="btn btn-sm"
              disabled={!customRepo.trim() || system?.download_state.active}
              onClick={() => handleDownloadModel(customRepo.trim())}
            >
              Fetch
            </button>
          </div>
        </div>

        <div className="card">
          <div className="card-header">
            <h2 className="card-title">Runtime Endpoint</h2>
          </div>
          <div className="muted" style={{ marginBottom: 8 }}>
            Leave blank to auto-manage local <code>llama-server.exe</code> on RTX 3050 VRAM. Or
            point to Ollama/LM Studio (e.g. <code>http://127.0.0.1:11434</code>).
          </div>
          <div className="row-flex">
            <input
              style={{ flex: 1 }}
              placeholder="Managed local llama-server (default)"
              value={extUrl}
              onChange={(e) => setExtUrl(e.target.value)}
            />
            <button className="btn btn-sm" onClick={handleSaveRuntime}>
              Save
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
