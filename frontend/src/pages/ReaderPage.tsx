import React, { useEffect, useState } from "react";
import { RefreshCw, Search, Sparkles } from "lucide-react";
import { apiFetch, Book, ChapterItem, ParagraphItem } from "../api/client";

interface Props {
  books: Book[];
  selectedBookId: number | null;
  onSelectBook: (id: number) => void;
  onError: (msg: string) => void;
}

export const ReaderPage: React.FC<Props> = ({
  books,
  selectedBookId,
  onSelectBook,
  onError,
}) => {
  const bookId = selectedBookId ?? books[0]?.id ?? null;
  const [chapters, setChapters] = useState<ChapterItem[]>([]);
  const [activeChId, setActiveChId] = useState<number | null>(null);
  const [paras, setParas] = useState<ParagraphItem[]>([]);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editDraft, setEditDraft] = useState("");
  const [searchQ, setSearchQ] = useState("");
  const [searchHits, setSearchHits] = useState<Array<Record<string, unknown>> | null>(null);

  useEffect(() => {
    if (!bookId) return;
    apiFetch<ChapterItem[]>(`/api/reader/${bookId}/chapters`)
      .then((chs) => {
        setChapters(chs);
        if (chs.length > 0) setActiveChId(chs[0].id);
      })
      .catch((e) => onError(e.message));
  }, [bookId]);

  const loadChapter = async (chId: number) => {
    if (!bookId) return;
    const data = await apiFetch<{ paragraphs: ParagraphItem[] }>(
      `/api/reader/${bookId}/chapters/${chId}`
    );
    setParas(data.paragraphs);
  };

  useEffect(() => {
    if (activeChId) {
      loadChapter(activeChId).catch((e) => onError(e.message));
    }
  }, [activeChId]);

  const handleSaveEdit = async (paraId: number) => {
    try {
      await apiFetch(`/api/reader/paragraphs/${paraId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ manual_override: editDraft, clear_flags: true }),
      });
      setEditingId(null);
      if (activeChId) await loadChapter(activeChId);
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Save failed");
    }
  };

  const handleRetranslate = async (paraId: number, polishOnly: boolean) => {
    try {
      await apiFetch(`/api/reader/paragraphs/${paraId}/retranslate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ polish_only: polishOnly }),
      });
      if (activeChId) await loadChapter(activeChId);
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : "Retranslate failed");
    }
  };

  const handleSearch = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!bookId || !searchQ.trim()) {
      setSearchHits(null);
      return;
    }
    try {
      const hits = await apiFetch<Array<Record<string, unknown>>>(
        `/api/reader/${bookId}/search?q=${encodeURIComponent(searchQ.trim())}`
      );
      setSearchHits(hits);
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : "Search failed");
    }
  };

  if (!bookId) {
    return <div className="card muted">Import a book first to open the reader.</div>;
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <div className="card row-flex">
        <select value={bookId} onChange={(e) => onSelectBook(Number(e.target.value))}>
          {books.map((b) => (
            <option key={b.id} value={b.id}>
              {b.title_en || b.title_src}
            </option>
          ))}
        </select>

        <form className="row-flex" onSubmit={handleSearch}>
          <input
            placeholder="Full-text search (EN or source)..."
            value={searchQ}
            onChange={(e) => {
              setSearchQ(e.target.value);
              if (!e.target.value.trim()) setSearchHits(null);
            }}
          />
          <button className="btn btn-sm" type="submit">
            <Search size={13} /> Search
          </button>
        </form>
      </div>

      {searchHits && (
        <div className="card">
          <div className="card-header">
            <h3 className="card-title">Search Results ({searchHits.length})</h3>
            <button className="btn btn-sm" onClick={() => setSearchHits(null)}>
              Close
            </button>
          </div>
          {searchHits.map((h) => (
            <div
              key={String(h.id)}
              className="para-pair"
              style={{ cursor: "pointer" }}
              onClick={() => {
                setActiveChId(Number(h.chapter_id));
                setSearchHits(null);
              }}
            >
              <div className="para-src">
                <strong>Ch {String(h.chapter_index)}:</strong> {String(h.src_text)}
              </div>
              <div className="para-en">{String(h.effective_en || "")}</div>
            </div>
          ))}
        </div>
      )}

      <div className="reader-layout">
        <div className="card chapter-sidebar">
          {chapters.map((c) => (
            <button
              key={c.id}
              className={`chapter-btn ${c.id === activeChId ? "active" : ""}`}
              onClick={() => setActiveChId(c.id)}
            >
              <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                {c.chapter_index}. {c.title_en || c.title_src || `Section ${c.chapter_index}`}
              </span>
              {c.flagged_paras > 0 && <span className="badge warn">{c.flagged_paras}</span>}
            </button>
          ))}
        </div>

        <div className="card">
          {paras.map((p) => (
            <div
              key={p.id}
              className={`para-pair ${p.status === "qa_flagged" ? "flagged" : ""}`}
            >
              <div className="para-src">{p.src_text}</div>
              <div>
                {editingId === p.id ? (
                  <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                    <textarea
                      rows={4}
                      value={editDraft}
                      onChange={(e) => setEditDraft(e.target.value)}
                    />
                    <div className="row-flex">
                      <button
                        className="btn btn-primary btn-sm"
                        onClick={() => handleSaveEdit(p.id)}
                      >
                        Save
                      </button>
                      <button className="btn btn-sm" onClick={() => setEditingId(null)}>
                        Cancel
                      </button>
                    </div>
                  </div>
                ) : (
                  <>
                    <div
                      className="para-en"
                      style={{ cursor: "text" }}
                      onClick={() => {
                        setEditingId(p.id);
                        setEditDraft(p.effective_en || "");
                      }}
                      title="Click to edit manually"
                    >
                      {p.effective_en || (
                        <span className="muted">(Pending translation)</span>
                      )}
                    </div>
                    <div className="row-flex" style={{ marginTop: 6 }}>
                      <div className="row-flex">
                        {p.qa_flags.length > 0 && (
                          <span className="badge warn">{p.qa_flags.join(", ")}</span>
                        )}
                        {p.manual_override && <span className="badge good">Edited</span>}
                      </div>
                      <div className="row-flex">
                        <button
                          className="btn btn-sm"
                          onClick={() => handleRetranslate(p.id, false)}
                        >
                          <RefreshCw size={12} /> Retranslate
                        </button>
                        {p.effective_en && (
                          <button
                            className="btn btn-sm"
                            onClick={() => handleRetranslate(p.id, true)}
                          >
                            <Sparkles size={12} /> Polish
                          </button>
                        )}
                      </div>
                    </div>
                  </>
                )}
              </div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
};
