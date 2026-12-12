import React, { useEffect, useState } from "react";
import { Lock, Plus, Sparkles, Trash2, Unlock } from "lucide-react";
import { apiFetch, Book, GlossaryTerm } from "../api/client";

interface Props {
  books: Book[];
  selectedBookId: number | null;
  onSelectBook: (id: number) => void;
  onError: (msg: string) => void;
}

export const GlossaryPage: React.FC<Props> = ({
  books,
  selectedBookId,
  onSelectBook,
  onError,
}) => {
  const bookId = selectedBookId ?? books[0]?.id ?? null;
  const [terms, setTerms] = useState<GlossaryTerm[]>([]);
  const [rubyCount, setRubyCount] = useState(0);
  const [category, setCategory] = useState("");
  const [search, setSearch] = useState("");
  const [scouting, setScouting] = useState(false);

  const [newSrc, setNewSrc] = useState("");
  const [newEn, setNewEn] = useState("");
  const [newCat, setNewCat] = useState("character");
  const [newPronoun, setNewPronoun] = useState("");

  const loadGlossary = async () => {
    if (!bookId) return;
    const params = new URLSearchParams();
    if (category) params.set("category", category);
    if (search.trim()) params.set("q", search.trim());
    const data = await apiFetch<{ terms: GlossaryTerm[]; ruby_hints: unknown[] }>(
      `/api/glossary/${bookId}?${params.toString()}`
    );
    setTerms(data.terms);
    setRubyCount(data.ruby_hints.length);
  };

  useEffect(() => {
    loadGlossary().catch((e) => onError(e.message));
  }, [bookId, category, search]);

  const handleAdd = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!bookId || !newSrc.trim() || !newEn.trim()) return;
    try {
      await apiFetch(`/api/glossary/${bookId}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          src_term: newSrc.trim(),
          en_term: newEn.trim(),
          category: newCat,
          gender_pronoun: newPronoun || null,
          locked: true,
        }),
      });
      setNewSrc("");
      setNewEn("");
      await loadGlossary();
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : "Failed to add term");
    }
  };

  const handlePatch = async (termId: number, patch: Record<string, unknown>) => {
    try {
      await apiFetch(`/api/glossary/item/${termId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      await loadGlossary();
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : "Update failed");
    }
  };

  const handleScoutRange = async (chapterStart: number, chapterEnd: number) => {
    if (!bookId) return;
    setScouting(true);
    try {
      await apiFetch(`/api/glossary/${bookId}/scout`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ chapter_start: chapterStart, chapter_end: chapterEnd }),
      });
      await loadGlossary();
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : "Entity scout failed");
    } finally {
      setScouting(false);
    }
  };

  const selectedBook = books.find((b) => b.id === bookId) ?? null;

  if (!bookId) {
    return <div className="card muted">Import a book first to manage its glossary.</div>;
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      <div className="card">
        <div className="row-flex">
          <div className="row-flex">
            <select value={bookId} onChange={(e) => onSelectBook(Number(e.target.value))}>
              {books.map((b) => (
                <option key={b.id} value={b.id}>
                  {b.title_en || b.title_src}
                </option>
              ))}
            </select>
            <select value={category} onChange={(e) => setCategory(e.target.value)}>
              <option value="">All Categories</option>
              <option value="character">Character</option>
              <option value="realm">Cultivation Realm</option>
              <option value="technique">Technique / Skill</option>
              <option value="sect">Sect / Org</option>
              <option value="location">Location</option>
              <option value="title">Title</option>
              <option value="item">Item / Artifact</option>
              <option value="term">Term</option>
            </select>
            <input
              placeholder="Search terms..."
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </div>

          <div className="row-flex">
            {rubyCount > 0 && <span className="badge">{rubyCount} furigana hints harvested</span>}
            <button
              className="btn btn-primary btn-sm"
              disabled={scouting}
              onClick={() => handleScoutRange(1, 3)}
            >
              <Sparkles size={14} /> {scouting ? "Scanning..." : "Auto-Scan Ch 1-3"}
            </button>
            <button
              className="btn btn-sm"
              disabled={scouting}
              title="Samples chapters evenly across the whole book to discover late-appearing characters and terms"
              onClick={() =>
                handleScoutRange(1, Math.max(1, selectedBook?.total_chapters ?? 1))
              }
            >
              <Sparkles size={14} /> Scan Whole Book
            </button>
          </div>
        </div>

        <form className="row-flex" style={{ marginTop: 12 }} onSubmit={handleAdd}>
          <input
            placeholder="Source term (e.g. 林枫)"
            value={newSrc}
            onChange={(e) => setNewSrc(e.target.value)}
          />
          <input
            placeholder="English term (e.g. Lin Feng)"
            value={newEn}
            onChange={(e) => setNewEn(e.target.value)}
          />
          <select value={newCat} onChange={(e) => setNewCat(e.target.value)}>
            <option value="character">character</option>
            <option value="realm">realm</option>
            <option value="technique">technique</option>
            <option value="sect">sect</option>
            <option value="location">location</option>
            <option value="title">title</option>
            <option value="item">item</option>
            <option value="term">term</option>
          </select>
          <select value={newPronoun} onChange={(e) => setNewPronoun(e.target.value)}>
            <option value="">Pronoun (optional)</option>
            <option value="he/him">he/him</option>
            <option value="she/her">she/her</option>
            <option value="they/them">they/them</option>
            <option value="it">it</option>
          </select>
          <button className="btn btn-sm" type="submit">
            <Plus size={14} /> Add Term
          </button>
        </form>
      </div>

      <div className="card table-wrap">
        <table>
          <thead>
            <tr>
              <th>Source</th>
              <th>Reading</th>
              <th>English</th>
              <th>Category</th>
              <th>Pronoun</th>
              <th>Lock</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {terms.map((t) => (
              <tr key={t.id}>
                <td style={{ fontWeight: 600 }}>{t.src_term}</td>
                <td className="muted">{t.reading || "—"}</td>
                <td>
                  <input
                    defaultValue={t.en_term}
                    onBlur={(e) => {
                      if (e.target.value.trim() && e.target.value.trim() !== t.en_term) {
                        handlePatch(t.id, { en_term: e.target.value.trim() });
                      }
                    }}
                  />
                </td>
                <td>
                  <select
                    value={t.category}
                    onChange={(e) => handlePatch(t.id, { category: e.target.value })}
                  >
                    <option value="character">character</option>
                    <option value="realm">realm</option>
                    <option value="technique">technique</option>
                    <option value="sect">sect</option>
                    <option value="location">location</option>
                    <option value="title">title</option>
                    <option value="item">item</option>
                    <option value="term">term</option>
                  </select>
                </td>
                <td>
                  <select
                    value={t.gender_pronoun || ""}
                    onChange={(e) =>
                      handlePatch(t.id, { gender_pronoun: e.target.value || null })
                    }
                  >
                    <option value="">—</option>
                    <option value="he/him">he/him</option>
                    <option value="she/her">she/her</option>
                    <option value="they/them">they/them</option>
                    <option value="it">it</option>
                  </select>
                </td>
                <td>
                  <button
                    className="btn btn-sm"
                    onClick={() => handlePatch(t.id, { locked: !t.locked })}
                    title={t.locked ? "Locked (protected)" : "Unlocked"}
                  >
                    {t.locked ? <Lock size={13} /> : <Unlock size={13} />}
                  </button>
                </td>
                <td>
                  <button
                    className="btn btn-sm btn-danger"
                    onClick={() =>
                      apiFetch(`/api/glossary/item/${t.id}`, { method: "DELETE" }).then(loadGlossary)
                    }
                  >
                    <Trash2 size={13} />
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
};
