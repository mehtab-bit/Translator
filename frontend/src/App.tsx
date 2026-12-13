import React, { useCallback, useEffect, useState } from "react";
import { Activity, BookMarked, BookOpen, Eraser, Library, Moon, Sun } from "lucide-react";
import { apiFetch, Book, SystemStatus } from "./api/client";
import { CleanupPage } from "./pages/CleanupPage";
import { GlossaryPage } from "./pages/GlossaryPage";
import { LibraryPage } from "./pages/LibraryPage";
import { MonitorPage } from "./pages/MonitorPage";
import { ReaderPage } from "./pages/ReaderPage";

type Tab = "library" | "monitor" | "glossary" | "cleanup" | "reader";

export const App: React.FC = () => {
  const [tab, setTab] = useState<Tab>("library");
  const [theme, setTheme] = useState<"dark" | "light">("dark");
  const [books, setBooks] = useState<Book[]>([]);
  const [system, setSystem] = useState<SystemStatus | null>(null);
  const [selectedBookId, setSelectedBookId] = useState<number | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
  }, [theme]);

  const refreshAll = useCallback(async () => {
    try {
      const [bData, sData] = await Promise.all([
        apiFetch<Book[]>("/api/books"),
        apiFetch<SystemStatus>("/api/system/status"),
      ]);
      setBooks(bData);
      setSystem(sData);
    } catch {
      // ignore transient poll errors
    }
  }, []);

  useEffect(() => {
    refreshAll();
    const intervalMs = system?.download_state.active ? 1000 : 5000;
    const timer = setInterval(refreshAll, intervalMs);
    return () => clearInterval(timer);
  }, [refreshAll, system?.download_state.active]);

  const handleSelectBook = (bookId: number, goTo?: "monitor" | "glossary" | "cleanup" | "reader") => {
    setSelectedBookId(bookId);
    if (goTo) setTab(goTo);
  };

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <BookOpen size={18} color="var(--accent)" />
          <span>NovelLoom</span>
          <span className="muted" style={{ fontWeight: 400 }}>
            Local AI EPUB Translator
          </span>
        </div>

        <nav className="nav-tabs">
          <button
            className={`nav-tab ${tab === "library" ? "active" : ""}`}
            onClick={() => setTab("library")}
          >
            <Library size={15} /> Library
          </button>
          <button
            className={`nav-tab ${tab === "monitor" ? "active" : ""}`}
            onClick={() => setTab("monitor")}
          >
            <Activity size={15} /> Monitor
          </button>
          <button
            className={`nav-tab ${tab === "glossary" ? "active" : ""}`}
            onClick={() => setTab("glossary")}
          >
            <BookMarked size={15} /> Glossary
          </button>
          <button
            className={`nav-tab ${tab === "cleanup" ? "active" : ""}`}
            onClick={() => setTab("cleanup")}
          >
            <Eraser size={15} /> Cleanup
          </button>
          <button
            className={`nav-tab ${tab === "reader" ? "active" : ""}`}
            onClick={() => setTab("reader")}
          >
            <BookOpen size={15} /> Reader
          </button>
        </nav>

        <div className="status-strip">
          {system?.gpu.available && (
            <span className="pill">
              <span className="dot good" />
              {system.gpu.vram_used_mb} / {system.gpu.vram_total_mb} MB · {system.gpu.temp_c}°C
            </span>
          )}
          <span className="pill">
            <span className={`dot ${system?.llama_healthy ? "good" : "warn"}`} />
            {system?.active_model || (system?.llama_healthy ? "External LLM" : "LLM Idle")}
          </span>
          <button
            className="btn btn-sm"
            onClick={() => setTheme((t) => (t === "dark" ? "light" : "dark"))}
            title="Toggle theme"
          >
            {theme === "dark" ? <Sun size={14} /> : <Moon size={14} />}
          </button>
        </div>
      </header>

      <main className="main-container">
        {errorMsg && (
          <div className="error-banner">
            <span>{errorMsg}</span>
            <button className="btn btn-sm" onClick={() => setErrorMsg(null)}>
              Dismiss
            </button>
          </div>
        )}

        {tab === "library" && (
          <LibraryPage
            books={books}
            system={system}
            onRefresh={refreshAll}
            onSelectBook={handleSelectBook}
            onError={setErrorMsg}
          />
        )}
        {tab === "monitor" && (
          <MonitorPage
            books={books}
            selectedBookId={selectedBookId}
            onSelectBook={(id) => setSelectedBookId(id)}
            onRefresh={refreshAll}
          />
        )}
        {tab === "glossary" && (
          <GlossaryPage
            books={books}
            selectedBookId={selectedBookId}
            onSelectBook={(id) => setSelectedBookId(id)}
            onError={setErrorMsg}
          />
        )}
        {tab === "cleanup" && (
          <CleanupPage
            books={books}
            selectedBookId={selectedBookId}
            onSelectBook={(id) => setSelectedBookId(id)}
            onError={setErrorMsg}
          />
        )}
        {tab === "reader" && (
          <ReaderPage
            books={books}
            selectedBookId={selectedBookId}
            onSelectBook={(id) => setSelectedBookId(id)}
            onError={setErrorMsg}
          />
        )}
      </main>
    </div>
  );
};
