r"""Headless real-model benchmark for the translation pipeline.

Runs the *actual* worker (pipeline.py) against a trimmed EPUB with a real
llama-server, and reports wall time, tokens/sec, VRAM, QA flags, and samples.

Usage (from the repo root):
    .\.venv\Scripts\python.exe scripts\benchmark.py "book.epub" --chapters 3

The scratch DB and exports stay under data/bench/ so the real library is untouched.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))

from app.config import ensure_local_dirs  # noqa: E402
from app.db import Database  # noqa: E402
from app.epub.exporter import export_book_epub  # noqa: E402
from app.epub.parser import ingest_epub_to_db  # noqa: E402
from app.llm.server_mgr import LlamaServerManager  # noqa: E402
from app.translator.pipeline import EventBus, TranslationWorker  # noqa: E402
from trim_epub import trim_epub  # noqa: E402


def _get_or_create_book(db: Database, epub: Path, model: str, args: argparse.Namespace) -> int:
    with db.read_conn() as conn:
        row = conn.execute("SELECT id, status FROM books ORDER BY id LIMIT 1").fetchone()
    if row is not None:
        book_id = int(row["id"])
        with db.write_conn() as conn:
            conn.execute(
                "UPDATE books SET status = 'paused', updated_at = datetime('now') WHERE id = ?",
                (book_id,),
            )
        return book_id

    book_id = ingest_epub_to_db(
        db,
        epub,
        genre_preset=args.genre,
        honorifics_mode="keep",
        filter_watermarks=True,
        seed_cultivation_glossary=True,
    )
    settings = {
        "model_name": model,
        "critic_enabled": not args.no_critic,
        "consistency_enabled": not args.no_consistency,
        "polish_enabled": False,
    }
    with db.write_conn() as conn:
        conn.execute(
            "UPDATE books SET settings_json = ?, updated_at = datetime('now') WHERE id = ?",
            (json.dumps(settings), book_id),
        )
    return book_id


async def _watch_events(queue: asyncio.Queue[dict[str, Any]], stop: asyncio.Event) -> None:
    started = time.perf_counter()
    while not stop.is_set():
        try:
            msg = await asyncio.wait_for(queue.get(), timeout=1.0)
        except asyncio.TimeoutError:
            continue
        event = msg.get("event")
        data = msg.get("data") or {}
        elapsed = time.perf_counter() - started
        if event == "batch_done":
            flagged = sum(1 for item in data.get("items", []) if item.get("qa_flags"))
            print(
                f"[{elapsed:7.1f}s] batch {data.get('chapter_index')} "
                f"{data.get('done_paras')}/{data.get('total_paras')} paras "
                f"tps={data.get('tps')} flagged_in_batch={flagged}",
                flush=True,
            )
        elif event == "job_status":
            print(f"[{elapsed:7.1f}s] status -> {data.get('status')}", flush=True)


async def _watch_gpu(stop: asyncio.Event) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    while not stop.is_set():
        stats = await asyncio.to_thread(LlamaServerManager.get_gpu_stats)
        if stats.get("available"):
            samples.append(stats)
        try:
            await asyncio.wait_for(stop.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass
    return samples


def _print_report(db: Database, book_id: int, wall: float, samples: list[dict[str, Any]]) -> None:
    counts = db.refresh_book_counts(book_id)
    with db.read_conn() as conn:
        tokens = conn.execute(
            "SELECT COALESCE(SUM(tokens_out), 0) AS t FROM paragraphs WHERE book_id = ?",
            (book_id,),
        ).fetchone()["t"]
        sample_rows = conn.execute(
            """
            SELECT chapter_id, para_index, src_clean_text, trans_text, status, qa_flags_json
            FROM paragraphs
            WHERE book_id = ? AND status IN ('done', 'qa_flagged')
            ORDER BY chapter_id, para_index
            LIMIT 2
            """,
            (book_id,),
        ).fetchall()
        flagged = conn.execute(
            """
            SELECT src_clean_text, trans_text, qa_flags_json
            FROM paragraphs
            WHERE book_id = ? AND status = 'qa_flagged'
            ORDER BY id DESC LIMIT 3
            """,
            (book_id,),
        ).fetchall()

    peak_vram = max((s.get("vram_used_mb", 0) for s in samples), default=0)
    print("\n=== RESULT ===")
    print(f"wall: {wall/60:.1f} min | paragraphs {counts['done_paras']}/{counts['total_paras']}")
    print(
        f"QA flagged: {counts['flagged_paras']} | failed: {counts['error_paras']} | "
        f"tokens_out: {tokens}"
    )
    if wall > 0:
        print(f"effective output: {tokens / wall:.1f} tok/s (includes critic/consistency)")
    if samples:
        print(
            f"peak VRAM: {peak_vram} MB / {samples[0].get('vram_total_mb')} MB | "
            f"max temp {max(s.get('temp_c', 0) for s in samples)}C"
        )

    print("\n--- translated sample ---")
    for row in sample_rows:
        flags = db.parse_json_field(row["qa_flags_json"], [])
        print(f"\n[ch{row['chapter_id']} p{row['para_index']}] {row['status']} {flags}")
        print("ZH:", row["src_clean_text"][:220])
        print("EN:", (row["trans_text"] or "")[:420])

    if flagged:
        print("\n--- QA-flagged examples ---")
        for row in flagged:
            flags = db.parse_json_field(row["qa_flags_json"], [])
            print(f"\nflags: {flags}")
            print("ZH:", row["src_clean_text"][:160])
            print("EN:", (row["trans_text"] or "")[:300])


async def run(args: argparse.Namespace) -> None:
    ensure_local_dirs()
    if args.profile:
        from app.model_profiles import get_profile

        profile = get_profile(args.profile)
        args.model = profile.model_file or args.model
        args.ctx = profile.ctx_ladder[0]
        print(f"profile {profile.name}: {profile.label} -> {args.model} @ {args.ctx}", flush=True)
    bench_dir = ROOT / "data" / "bench"
    bench_dir.mkdir(parents=True, exist_ok=True)

    source = args.epub.resolve()
    trimmed = bench_dir / f"{args.slug}_{args.chapters}ch.epub"
    if args.rebuild or not trimmed.exists():
        stats = trim_epub(source, trimmed, args.chapters)
        print(f"trimmed -> {trimmed.name}: {stats}", flush=True)

    db_path = bench_dir / f"{args.slug}_{args.chapters}ch.db"
    if args.fresh and db_path.exists():
        db_path.unlink()
    db = Database(db_path)
    db.init_schema()
    book_id = _get_or_create_book(db, trimmed, args.model, args)
    counts = db.refresh_book_counts(book_id)
    with db.read_conn() as conn:
        pending = conn.execute(
            "SELECT COUNT(*) AS n FROM paragraphs WHERE book_id = ? AND status = 'pending'",
            (book_id,),
        ).fetchone()["n"]
    print(
        f"book {book_id}: {counts['total_chapters']} chapters, "
        f"{counts['total_paras']} paragraphs, {pending} pending",
        flush=True,
    )
    if pending == 0:
        print("Nothing pending; use --fresh to rebuild the scratch DB.")
        return

    mgr = LlamaServerManager()
    mgr.config.ctx_size = args.ctx
    t0 = time.perf_counter()
    await mgr.start(args.model)
    print(
        f"llama-server ready in {time.perf_counter() - t0:.1f}s "
        f"(active ctx {mgr.active_ctx_size})",
        flush=True,
    )

    bus = EventBus()
    worker = TranslationWorker(db, mgr, bus)
    queue = bus.subscribe()
    stop = asyncio.Event()
    watcher = asyncio.create_task(_watch_events(queue, stop))
    gpu_task = asyncio.create_task(_watch_gpu(stop))

    wall = 0.0
    try:
        t0 = time.perf_counter()
        await worker.start_book(book_id)
        assert worker._task is not None
        try:
            await asyncio.wait_for(asyncio.shield(worker._task), timeout=args.wall_cap)
        except asyncio.TimeoutError:
            print(f"\nwall cap {args.wall_cap}s reached; pausing...", flush=True)
            worker.request_pause()
            try:
                await asyncio.wait_for(worker._task, timeout=300)
            except asyncio.TimeoutError:
                worker._task.cancel()
                try:
                    await worker._task
                except asyncio.CancelledError:
                    pass
        wall = time.perf_counter() - t0
    finally:
        stop.set()
        await asyncio.gather(watcher, gpu_task, return_exceptions=True)
        bus.unsubscribe(queue)
        await mgr.stop()

    _print_report(db, book_id, wall, await _collect_gpu(gpu_task))

    for mode in ("clean", "preserve"):
        try:
            out = export_book_epub(
                db=db,
                book_id=book_id,
                mode=mode,
                include_untranslated=True,
                output_dir=bench_dir / "exports",
            )
            print(f"export {mode}: {out}")
        except Exception as exc:  # noqa: BLE001 - benchmark should report, not crash
            print(f"export {mode} failed: {exc}")


async def _collect_gpu(task: asyncio.Task[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    try:
        return await task
    except Exception:
        return []


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("epub", type=Path)
    ap.add_argument("--chapters", type=int, default=3)
    ap.add_argument("--slug", default="bench")
    ap.add_argument("--model", default="Qwen3-4B-Instruct-2507-Q4_K_M.gguf")
    ap.add_argument("--profile", default="", help="model profile name (overrides --model/--ctx)")
    ap.add_argument("--ctx", type=int, default=8192)
    ap.add_argument("--genre", default="zh_cultivation")
    ap.add_argument("--fresh", action="store_true", help="delete the scratch DB first")
    ap.add_argument("--rebuild", action="store_true", help="re-trim the EPUB")
    ap.add_argument("--no-critic", action="store_true")
    ap.add_argument("--no-consistency", action="store_true")
    ap.add_argument("--wall-cap", type=int, default=7200)
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
