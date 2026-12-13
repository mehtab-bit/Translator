import React, { useEffect, useState } from "react";
import { GitBranch, Lock, Plus, Sparkles, Trash2, Unlock } from "lucide-react";
import {
  apiFetch,
  Book,
  GlossaryRevisionHistory,
  GlossaryStyle,
  GlossaryTerm,
  RevisionPlan,
} from "../api/client";

interface Props {
  books: Book[];
  selectedBookId: number | null;
  onSelectBook: (id: number) => void;
  onError: (msg: string) => void;
}

const SPEECH_STYLES = ["neutral", "formal", "rough", "archaic", "playful"];

const STYLE_OPTIONS: { key: keyof GlossaryStyle; label: string; values: { value: string; label: string }[] }[] = [
  {
    key: "honorific_policy",
    label: "Honorifics",
    values: [
      { value: "keep", label: "Keep (-san, -sama)" },
      { value: "localize", label: "Localize (Mr./Lord)" },
      { value: "drop", label: "Drop" },
    ],
  },
  {
    key: "term_treatment",
    label: "Cultivation / game terms",
    values: [
      { value: "keep", label: "Keep glossary terms" },
      { value: "translate", label: "Translate descriptively" },
      { value: "explain", label: "Keep + explain in context" },
    ],
  },
  {
    key: "spelling",
    label: "Spelling",
    values: [
      { value: "US", label: "US English" },
      { value: "UK", label: "UK English" },
    ],
  },
  {
    key: "name_order",
    label: "Name order",
    values: [
      { value: "western", label: "Western (given first)" },
      { value: "original", label: "Original (family first)" },
    ],
  },
];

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

  const [glossaryRev, setGlossaryRev] = useState(0);
  const [style, setStyle] = useState<GlossaryStyle | null>(null);
  const [savingStyle, setSavingStyle] = useState(false);
  const [history, setHistory] = useState<GlossaryRevisionHistory | null>(null);

  const [sinceRev, setSinceRev] = useState<number | null>(null);
  const [plan, setPlan] = useState<RevisionPlan | null>(null);
  const [planLoading, setPlanLoading] = useState(false);

  const [newSrc, setNewSrc] = useState("");
  const [newEn, setNewEn] = useState("");
  const [newCat, setNewCat] = useState("character");
  const [newPronoun, setNewPronoun] = useState("");

  const loadGlossary = async () => {
    if (!bookId) return;
    const params = new URLSearchParams();
    if (category) params.set("category", category);
    if (search.trim()) params.set("q", search.trim());
    const data = await apiFetch<{
      terms: GlossaryTerm[];
      ruby_hints: unknown[];
      glossary_rev: number;
      style: GlossaryStyle;
    }>(`/api/glossary/${bookId}?${params.toString()}`);
    setTerms(data.terms);
    setRubyCount(data.ruby_hints.length);
    setGlossaryRev(data.glossary_rev);
    setStyle(data.style);
    setSinceRev((current) => (current === null ? data.glossary_rev : current));
  };

  const loadHistory = async () => {
    if (!bookId) return;
    const data = await apiFetch<GlossaryRevisionHistory>(
      `/api/glossary/${bookId}/revisions?limit=50`
    );
    setHistory(data);
  };

  useEffect(() => {
    setSinceRev(null);
    setPlan(null);
  }, [bookId]);

  useEffect(() => {
    loadGlossary().catch((e) => onError(e.message));
    loadHistory().catch(() => undefined);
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
      await loadHistory();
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
      await loadHistory();
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : "Update failed");
    }
  };

  const handleStyleChange = async (key: keyof GlossaryStyle, value: string) => {
    if (!bookId) return;
    setSavingStyle(true);
    try {
      const data = await apiFetch<{ style: GlossaryStyle }>(`/api/glossary/${bookId}/style`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ [key]: value }),
      });
      setStyle(data.style);
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : "Failed to save style sheet");
    } finally {
      setSavingStyle(false);
    }
  };

  const previewRevision = async () => {
    if (!bookId) return;
    setPlanLoading(true);
    try {
      const query = new URLSearchParams({
        since_rev: String(sinceRev ?? 0),
        limit: "200",
      });
      const data = await apiFetch<RevisionPlan>(
        `/api/glossary/${bookId}/revision-plan?${query.toString()}`
      );
      setPlan(data);
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : "Failed to build revision preview");
    } finally {
      setPlanLoading(false);
    }
  };

  const applyRevision = async (mode: "cosmetic" | "all") => {
    if (!bookId) return;
    setPlanLoading(true);
    try {
      const data = await apiFetch<RevisionPlan>(`/api/glossary/${bookId}/revision`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ since_rev: sinceRev ?? 0, limit: 200, mode }),
      });
      setPlan(data);
      setSinceRev(data.glossary_rev);
      await loadGlossary();
      await loadHistory();
    } catch (err: unknown) {
      onError(err instanceof Error ? err.message : "Revision run failed");
    } finally {
      setPlanLoading(false);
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
      await loadHistory();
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
            <span className="badge" title="Every glossary edit increases this number">
              glossary rev {glossaryRev}
            </span>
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

      <div className="card">
        <div className="row-flex" style={{ justifyContent: "space-between" }}>
          <strong>Style sheet</strong>
          <span className="muted">Applies to every future translation batch</span>
        </div>
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))",
            gap: 12,
            marginTop: 12,
          }}
        >
          {STYLE_OPTIONS.map((option) => (
            <label key={option.key} style={{ display: "flex", flexDirection: "column", gap: 4 }}>
              <span className="muted" style={{ fontSize: 12 }}>
                {option.label}
              </span>
              <select
                value={style?.[option.key] ?? ""}
                disabled={savingStyle}
                onChange={(e) => handleStyleChange(option.key, e.target.value)}
              >
                {option.values.map((value) => (
                  <option key={value.value} value={value.value}>
                    {value.label}
                  </option>
                ))}
              </select>
            </label>
          ))}
        </div>
      </div>

      <div className="card">
        <div className="row-flex" style={{ justifyContent: "space-between" }}>
          <div className="row-flex">
            <GitBranch size={16} />
            <strong>Apply glossary changes to earlier chapters</strong>
          </div>
          <span className="muted">since revision {sinceRev ?? glossaryRev}</span>
        </div>

        <div className="row-flex" style={{ marginTop: 10 }}>
          <button className="btn btn-sm" disabled={planLoading} onClick={previewRevision}>
            {planLoading ? "Working..." : "Preview changes"}
          </button>
          {plan && (
            <>
              <span className="badge">{plan.affected_count} paragraphs affected</span>
              <span className="badge">{plan.cosmetic_count} cosmetic</span>
              <span className="badge">{plan.semantic_count} need re-translation</span>
              {plan.capped && <span className="badge">capped at {plan.limit}</span>}
            </>
          )}
        </div>

        {plan && plan.changed_terms.length > 0 && (
          <div style={{ marginTop: 12 }}>
            <div className="muted" style={{ marginBottom: 6 }}>
              Changed terms:{" "}
              {plan.changed_terms
                .slice(0, 12)
                .map((t) => t.src_term)
                .join(", ")}
              {plan.changed_terms.length > 12 ? " …" : ""}
            </div>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Chapter</th>
                    <th>Source</th>
                    <th>Current English</th>
                    <th>Terms</th>
                    <th>Kind</th>
                  </tr>
                </thead>
                <tbody>
                  {plan.affected.slice(0, 6).map((item) => (
                    <tr key={item.paragraph_id}>
                      <td className="muted">
                        {item.chapter_index}:{item.para_index}
                      </td>
                      <td>{item.src}</td>
                      <td>{item.current}</td>
                      <td className="muted">{item.terms.join(", ")}</td>
                      <td>
                        <span className={item.kind === "semantic" ? "badge" : "muted"}>
                          {item.kind}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="row-flex" style={{ marginTop: 10 }}>
              <button
                className="btn btn-sm"
                disabled={planLoading || plan.cosmetic_count === 0}
                onClick={() => applyRevision("cosmetic")}
                title="Rename safe spelling variants only; nothing is re-translated"
              >
                Apply cosmetic renames
              </button>
              <button
                className="btn btn-primary btn-sm"
                disabled={planLoading}
                onClick={() => applyRevision("all")}
                title="Rename safe variants and queue semantic changes for re-translation"
              >
                Apply and mark stale
              </button>
              {plan.renamed !== undefined && (
                <span className="muted">
                  last run: {plan.renamed} renamed, {plan.marked_stale ?? 0} stale
                </span>
              )}
            </div>
          </div>
        )}

        {history && history.entries.length > 0 && (
          <details style={{ marginTop: 12 }}>
            <summary className="muted">Revision history ({history.entries.length})</summary>
            <div className="table-wrap" style={{ marginTop: 8 }}>
              <table>
                <thead>
                  <tr>
                    <th>Rev</th>
                    <th>Term</th>
                    <th>Change</th>
                    <th>When</th>
                  </tr>
                </thead>
                <tbody>
                  {history.entries.slice(0, 20).map((entry, index) => (
                    <tr key={`${entry.rev}-${index}`}>
                      <td>{entry.rev}</td>
                      <td>{entry.src_term}</td>
                      <td className="muted">
                        {entry.action === "delete" ? "deleted" : entry.field}:{" "}
                        {entry.old_value || "—"} → {entry.new_value || "—"}
                      </td>
                      <td className="muted">{entry.created_at}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        )}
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
              <th>Character sheet</th>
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
                  <div style={{ display: "flex", flexDirection: "column", gap: 4, minWidth: 200 }}>
                    <input
                      placeholder="Name variants (comma separated)"
                      defaultValue={t.name_variants}
                      onBlur={(e) => {
                        if (e.target.value.trim() !== t.name_variants) {
                          handlePatch(t.id, { name_variants: e.target.value.trim() });
                        }
                      }}
                    />
                    <select
                      value={t.speech_style || ""}
                      onChange={(e) =>
                        handlePatch(t.id, { speech_style: e.target.value || null })
                      }
                    >
                      <option value="">Speech style (optional)</option>
                      {SPEECH_STYLES.map((styleName) => (
                        <option key={styleName} value={styleName}>
                          {styleName}
                        </option>
                      ))}
                    </select>
                    <input
                      placeholder="Relationships"
                      defaultValue={t.relationships}
                      onBlur={(e) => {
                        if (e.target.value.trim() !== t.relationships) {
                          handlePatch(t.id, { relationships: e.target.value.trim() });
                        }
                      }}
                    />
                  </div>
                </td>
                <td title={`revision ${t.rev}`}>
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
                      apiFetch(`/api/glossary/item/${t.id}`, { method: "DELETE" }).then(
                        async () => {
                          await loadGlossary();
                          await loadHistory();
                        }
                      )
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
