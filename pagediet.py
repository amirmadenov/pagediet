#!/usr/bin/env python3
"""PageDiet: measure web bloat, compression ratios, duplicates and bandwidth cost."""
from __future__ import annotations

import argparse
import bz2
from collections import defaultdict
import gzip
import hashlib
from html import escape
import json
import lzma
import math
import os
from pathlib import Path
import re
import stat
import sys

VERSION = "0.1.0"
TEXT_EXTS = {".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".json", ".svg", ".xml", ".txt", ".map"}
MINIFY_EXTS = {".html", ".htm", ".css", ".js", ".mjs", ".cjs"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".bmp", ".ico", ".tif", ".tiff"}
SKIP_DIRS = {".git", ".hg", ".svn"}
DEFAULT_IMAGE_KB = 200
DEFAULT_PRICE_PER_GB = 2.0
LARGE_GAIN_MIN_BYTES = 512
LARGE_GAIN_RATIO = 0.25
WRITE_GZ_MIN_RATIO = 0.10
REPARSE_ATTR = 0x400

RE_CSS_COMMENT = re.compile(r"/\*[^*]*\*+(?:[^/*][^*]*\*+)*/")
RE_HTML_COMMENT = re.compile(r"<!--[\s\S]*?-->")
RE_JS_LINE_COMMENT = re.compile(r"(^|[ \t]+)//[^\n]*", re.MULTILINE)
RE_SPACES = re.compile(r"[ \t]+")
RE_NEWLINES = re.compile(r"\n+")


class Problem(Exception):
    """Expected user-facing CLI error."""


def is_reparse_or_link(path: Path) -> bool:
    """Return True if path is a symlink or Windows reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & REPARSE_ATTR)


def human_bytes(value: int) -> str:
    """Format byte count using binary IEC units."""
    size = float(abs(value))
    sign = "-" if value < 0 else ""
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{sign}{size:.0f} {unit}" if unit == "B" else f"{sign}{size:.1f} {unit}"
        size /= 1024
    return f"{sign}{size:.1f} TiB"


def pct_saved(raw: int, compressed: int) -> float:
    """Return percentage reduction (0.0 if raw is zero or no savings)."""
    if raw <= 0:
        return 0.0
    return max(0.0, (raw - compressed) * 100.0 / raw)


def estimate_minified_bytes(ext: str, data: bytes) -> int | None:
    """Return an approximate regex-based minification byte count for CSS/JS/HTML."""
    if ext not in MINIFY_EXTS or not data:
        return None
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    if ext == ".css":
        text = RE_CSS_COMMENT.sub("", text)
    elif ext in {".html", ".htm"}:
        text = RE_HTML_COMMENT.sub("", text)
    elif ext in {".js", ".mjs", ".cjs"}:
        text = RE_CSS_COMMENT.sub("", text)
        text = RE_JS_LINE_COMMENT.sub(r"\1", text)
    lines = [RE_SPACES.sub(" ", line).strip() for line in text.split("\n")]
    compact = RE_NEWLINES.sub("\n", "\n".join(line for line in lines if line))
    return min(len(data), len(compact.encode("utf-8")))


def compress_metrics(data: bytes) -> dict[str, object]:
    """Measure raw, gzip-9, bz2, lzma sizes and SHA-256 hash for a payload."""
    raw = len(data)
    gz_bytes = len(gzip.compress(data, compresslevel=9, mtime=0))
    bz2_bytes = len(bz2.compress(data, compresslevel=9))
    lzma_bytes = len(lzma.compress(data))
    candidates = (("gzip", gz_bytes), ("bz2", bz2_bytes), ("lzma", lzma_bytes))
    best_codec, best_bytes = min(candidates, key=lambda item: item[1])
    if best_bytes >= raw:
        best_codec, best_bytes = "raw", raw
    return {
        "raw_bytes": raw,
        "gzip_bytes": gz_bytes,
        "bz2_bytes": bz2_bytes,
        "lzma_bytes": lzma_bytes,
        "best_codec": best_codec,
        "best_bytes": best_bytes,
        "best_saved_pct": round(pct_saved(raw, best_bytes), 1),
        "gzip_saved_pct": round(pct_saved(raw, gz_bytes), 1),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def iter_files(root: Path, include_node_modules: bool) -> tuple[list[Path], int]:
    """Walk root safely, skipping symlinks, VCS dirs, and optionally node_modules."""
    files: list[Path] = []
    skipped = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            skipped += 1
            continue
        dirs: list[Path] = []
        for entry in entries:
            entry_path = Path(entry.path)
            if is_reparse_or_link(entry_path):
                skipped += 1
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file(follow_symlinks=False)
            except OSError:
                skipped += 1
                continue
            if is_dir:
                if entry.name in SKIP_DIRS or (not include_node_modules and entry.name == "node_modules"):
                    skipped += 1
                    continue
                dirs.append(entry_path)
            elif is_file:
                files.append(entry_path)
        stack.extend(reversed(dirs))
    return files, skipped


def analyze_directory(
    root: Path,
    *,
    include_node_modules: bool = False,
    image_limit_kb: int = DEFAULT_IMAGE_KB,
    price_per_gb: float = DEFAULT_PRICE_PER_GB,
    write_gz: bool = False,
) -> dict[str, object]:
    """Scan folder, compute compression stats, detect bloat flags and duplicates."""
    if not root.exists():
        raise Problem(f"Folder not found: {root}")
    if is_reparse_or_link(root) or not root.is_dir():
        raise Problem(f"Target must be an ordinary directory, not a link or file: {root}")

    paths, skipped_entries = iter_files(root, include_node_modules)
    image_limit_bytes = image_limit_kb * 1024
    by_hash: dict[str, list[dict[str, object]]] = defaultdict(list)
    records: list[dict[str, object]] = []
    unreadable = 0
    written_gz: list[dict[str, object]] = []

    for path in paths:
        try:
            data = path.read_bytes()
        except OSError:
            unreadable += 1
            continue
        rel = path.relative_to(root).as_posix()
        ext = path.suffix.lower()
        metrics = compress_metrics(data)
        raw = int(metrics["raw_bytes"])
        gz = int(metrics["gzip_bytes"])
        minify_est = estimate_minified_bytes(ext, data)
        flags: list[str] = []
        if ext in TEXT_EXTS and raw >= LARGE_GAIN_MIN_BYTES and (raw - gz) / raw >= LARGE_GAIN_RATIO:
            flags.append("high_compress_gain")
        if ext == ".map":
            flags.append("source_map")
        if ext in IMAGE_EXTS and raw > image_limit_bytes:
            flags.append("large_image")

        record: dict[str, object] = {
            "path": rel,
            "ext": ext or "(none)",
            "is_text": ext in TEXT_EXTS,
            **metrics,
            "minify_estimate_bytes": minify_est,
            "flags": flags,
        }
        records.append(record)
        if raw > 0:
            by_hash[str(metrics["sha256"])].append(record)

        if write_gz and ext in TEXT_EXTS and raw > 0 and (raw - gz) / raw >= WRITE_GZ_MIN_RATIO:
            gz_path = Path(str(path) + ".gz")
            if os.path.lexists(gz_path) and is_reparse_or_link(gz_path):
                continue
            compressed = gzip.compress(data, compresslevel=9, mtime=0)
            gz_path.write_bytes(compressed)
            written_gz.append({
                "source": rel,
                "gz_path": gz_path.relative_to(root).as_posix(),
                "raw_bytes": raw,
                "gz_bytes": len(compressed),
            })

    duplicates: list[dict[str, object]] = []
    duplicate_waste = 0
    for digest, group in sorted(by_hash.items(), key=lambda kv: (-len(kv[1]) * int(kv[1][0]["raw_bytes"]), kv[0])):
        if len(group) > 1:
            for item in group:
                item["flags"].append("duplicate")
            size_each = int(group[0]["raw_bytes"])
            wasted = size_each * (len(group) - 1)
            duplicate_waste += wasted
            duplicates.append({
                "sha256": digest,
                "size_bytes": size_each,
                "count": len(group),
                "wasted_bytes": wasted,
                "paths": [str(item["path"]) for item in group],
            })

    records.sort(key=lambda r: (-int(r["raw_bytes"]), str(r["path"])))
    total_raw = sum(int(r["raw_bytes"]) for r in records)
    total_gzip = sum(int(r["gzip_bytes"]) for r in records)
    total_best = sum(int(r["best_bytes"]) for r in records)
    source_map_bytes = sum(int(r["raw_bytes"]) for r in records if "source_map" in r["flags"])
    large_images = [str(r["path"]) for r in records if "large_image" in r["flags"]]
    high_gain_text = [str(r["path"]) for r in records if "high_compress_gain" in r["flags"]]
    source_maps = [str(r["path"]) for r in records if "source_map" in r["flags"]]

    # 1,000 visits * 10^-9 GB/byte = bytes / 1,000,000
    cost_raw_1k = (total_raw / 1_000_000.0) * price_per_gb
    cost_gzip_1k = (total_gzip / 1_000_000.0) * price_per_gb

    return {
        "version": VERSION,
        "root": root.name or str(root),
        "settings": {
            "include_node_modules": include_node_modules,
            "image_limit_kb": image_limit_kb,
            "price_per_gb": price_per_gb,
            "write_gz": write_gz,
        },
        "summary": {
            "file_count": len(records),
            "skipped_entries": skipped_entries,
            "unreadable_files": unreadable,
            "total_raw_bytes": total_raw,
            "total_gzip_bytes": total_gzip,
            "total_best_bytes": total_best,
            "gzip_saved_pct": round(pct_saved(total_raw, total_gzip), 1),
            "best_saved_pct": round(pct_saved(total_raw, total_best), 1),
            "duplicate_groups": len(duplicates),
            "duplicate_waste_bytes": duplicate_waste,
            "source_map_count": len(source_maps),
            "source_map_bytes": source_map_bytes,
            "large_image_count": len(large_images),
            "high_gain_text_count": len(high_gain_text),
            "cost_per_1k_visits_raw_usd": round(cost_raw_1k, 4),
            "cost_per_1k_visits_gzip_usd": round(cost_gzip_1k, 4),
            "cost_saved_per_1k_visits_usd": round(cost_raw_1k - cost_gzip_1k, 4),
            "written_gz_count": len(written_gz),
        },
        "flags": {
            "high_compress_gain": high_gain_text,
            "large_images": large_images,
            "source_maps": source_maps,
        },
        "duplicates": duplicates,
        "written_gz": written_gz,
        "files": records,
    }


def render_table(report: dict[str, object]) -> str:
    """Format a terminal-friendly summary and per-file compression table."""
    summary = report["summary"]
    settings = report["settings"]
    lines = [
        f"PageDiet {report['version']} · {report['root']}",
        (
            f"Files: {summary['file_count']}   Raw: {human_bytes(summary['total_raw_bytes'])}   "
            f"Gzip-9: {human_bytes(summary['total_gzip_bytes'])} (-{summary['gzip_saved_pct']:.1f}%)   "
            f"Best: {human_bytes(summary['total_best_bytes'])} (-{summary['best_saved_pct']:.1f}%)"
        ),
        (
            f"Cost / 1,000 visits (@ ${settings['price_per_gb']:.2f}/GB): "
            f"${summary['cost_per_1k_visits_raw_usd']:.4f} raw -> "
            f"${summary['cost_per_1k_visits_gzip_usd']:.4f} gzipped "
            f"(saves ${summary['cost_saved_per_1k_visits_usd']:.4f})"
        ),
        "",
    ]
    files: list[dict[str, object]] = report["files"]  # type: ignore[assignment]
    if not files:
        lines.append("No files found.")
    else:
        header = f"{'File':<36} {'Raw':>9} {'Gzip-9':>9} {'Bz2':>9} {'Lzma':>9} {'Best':>11}  Flags"
        lines.append(header)
        lines.append("-" * len(header))
        for item in files:
            name = str(item["path"])
            if len(name) > 36:
                name = "..." + name[-33:]
            best_label = f"{item['best_codec']}(-{item['best_saved_pct']:.0f}%)"
            flag_str = ",".join(item["flags"]) or "-"  # type: ignore[arg-type]
            if item["minify_estimate_bytes"] is not None:
                flag_str += f" [min~{human_bytes(int(item['minify_estimate_bytes']))}]"
            lines.append(
                f"{name:<36} {human_bytes(int(item['raw_bytes'])):>9} "
                f"{human_bytes(int(item['gzip_bytes'])):>9} {human_bytes(int(item['bz2_bytes'])):>9} "
                f"{human_bytes(int(item['lzma_bytes'])):>9} {best_label:>11}  {flag_str}"
            )
    dups: list[dict[str, object]] = report["duplicates"]  # type: ignore[assignment]
    if dups:
        lines.extend(["", f"Duplicates: {summary['duplicate_groups']} group(s), {human_bytes(int(summary['duplicate_waste_bytes']))} wasted:"])
        for dup in dups:
            lines.append(f"  {human_bytes(int(dup['size_bytes']))} x{dup['count']}: " + ", ".join(dup["paths"]))  # type: ignore[arg-type]
    if report["written_gz"]:
        lines.append(f"\nWrote {summary['written_gz_count']} .gz sibling file(s) (originals untouched).")
    if summary["skipped_entries"] or summary["unreadable_files"]:
        lines.append(f"Skipped entries: {summary['skipped_entries']}, unreadable files: {summary['unreadable_files']}.")
    return "\n".join(lines)


HTML_STYLE = """<style>
:root{color-scheme:dark;--bg:#0f172a;--card:#182336;--line:#334155;--txt:#e6edf7;--muted:#9fb2cc;--accent:#7fe8cb;--warn:#fdaa9f}
*{box-sizing:border-box}body{margin:auto;max-width:74rem;padding:2.5rem 1.25rem 4rem;background:var(--bg);color:var(--txt);font:15px/1.5 system-ui,sans-serif}
h1{margin:.3rem 0;font-size:clamp(1.8rem,4vw,2.9rem);letter-spacing:-.03em}.eyebrow{color:var(--accent);font:700 .75rem monospace;letter-spacing:.14em;text-transform:uppercase}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr));gap:.8rem;margin:1.3rem 0}
article,section{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:1rem 1.1rem;margin-bottom:1rem}
article span{display:block;color:var(--muted);font-size:.85rem}article strong{font-size:1.4rem;font-variant-numeric:tabular-nums}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}th,td{padding:.55rem .4rem;border-top:1px solid var(--line);text-align:right;vertical-align:top}
th:first-child,td:first-child,th:last-child,td:last-child{text-align:left}td:first-child{overflow-wrap:anywhere}
.muted{color:var(--muted)}.warn{color:var(--warn)}.good{color:var(--accent)}
@media print{:root{color-scheme:light;--bg:#fff;--card:#fff;--line:#cbd5e1;--txt:#0f172a;--muted:#475569;--accent:#0f766e;--warn:#b91c1c}}
</style>"""


def render_html(report: dict[str, object]) -> str:
    """Render a self-contained offline HTML report with strict CSP."""
    summary: dict[str, object] = report["summary"]  # type: ignore[assignment]
    settings: dict[str, object] = report["settings"]  # type: ignore[assignment]
    cards = [
        ("Files scanned", str(summary["file_count"]), ""),
        ("Raw total", human_bytes(int(summary["total_raw_bytes"])), ""),
        ("Gzip-9 total", f"{human_bytes(int(summary['total_gzip_bytes']))} (-{summary['gzip_saved_pct']:.1f}%)", "good"),
        ("Best codec total", f"{human_bytes(int(summary['total_best_bytes']))} (-{summary['best_saved_pct']:.1f}%)", "good"),
        ("Cost / 1k visits (raw -> gz)", f"${summary['cost_per_1k_visits_raw_usd']:.4f} -> ${summary['cost_per_1k_visits_gzip_usd']:.4f}", ""),
        ("Duplicate waste", human_bytes(int(summary["duplicate_waste_bytes"])), "warn" if summary["duplicate_waste_bytes"] else ""),
    ]
    cards_html = "".join(f'<article><span>{escape(k)}</span><strong class="{cls}">{escape(v)}</strong></article>' for k, v, cls in cards)
    rows_html = []
    for item in report["files"]:  # type: ignore[attr-defined]
        min_note = f" (min~{human_bytes(int(item['minify_estimate_bytes']))})" if item["minify_estimate_bytes"] is not None else ""
        flags = ", ".join(item["flags"]) + min_note
        rows_html.append(
            f"<tr><td>{escape(str(item['path']))}</td>"
            f"<td>{escape(human_bytes(int(item['raw_bytes'])))}</td>"
            f"<td>{escape(human_bytes(int(item['gzip_bytes'])))}</td>"
            f"<td>{escape(human_bytes(int(item['bz2_bytes'])))}</td>"
            f"<td>{escape(human_bytes(int(item['lzma_bytes'])))}</td>"
            f"<td>{escape(str(item['best_codec']))} (-{item['best_saved_pct']:.0f}%)</td>"
            f"<td>{escape(flags or '—')}</td></tr>"
        )
    dups_html = ""
    if report["duplicates"]:
        dup_items = "".join(
            f"<li>{escape(human_bytes(int(d['size_bytes'])))} × {d['count']} ({escape(human_bytes(int(d['wasted_bytes'])))} wasted): "
            f"{escape(', '.join(d['paths']))}</li>"
            for d in report["duplicates"]  # type: ignore[attr-defined]
        )
        dups_html = f"<section><h2>Duplicates</h2><ul>{dup_items}</ul></section>"
    return (
        "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\">"
        f"<title>PageDiet · {escape(str(report['root']))}</title>{HTML_STYLE}</head>"
        f"<body><header><div class=\"eyebrow\">Offline Web Bloat Report</div><h1>PageDiet · {escape(str(report['root']))}</h1>"
        f"<p class=\"muted\">Egress price: ${settings['price_per_gb']:.2f}/GB (1 GB = 10⁹ bytes) · "
        f"Large image threshold: {settings['image_limit_kb']} KiB · Minify sizes are regex estimates.</p></header>"
        f"<div class=\"cards\">{cards_html}</div>"
        f"<section><h2>Assets</h2><table><thead><tr><th>File</th><th>Raw</th><th>Gzip-9</th><th>Bz2</th><th>Lzma</th><th>Best</th><th>Flags / Estimate</th></tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody></table></section>{dups_html}</body></html>\n"
    )


def positive_int(raw: str) -> int:
    try:
        val = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("expected integer >= 1") from None
    if val < 1:
        raise argparse.ArgumentTypeError("expected integer >= 1")
    return val


def non_negative_float(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("expected number >= 0") from None
    if not math.isfinite(val) or val < 0:
        raise argparse.ArgumentTypeError("expected finite number >= 0")
    return val


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pagediet", description=__doc__)
    parser.add_argument("folder", type=Path, help="site build or output folder to inspect")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--json", type=Path, metavar="OUT", help="write JSON report to OUT")
    parser.add_argument("--html", type=Path, metavar="OUT", help="write offline HTML report to OUT")
    parser.add_argument("--write-gz", action="store_true", help="write .gz siblings (level 9) for text assets saving >= 10%%")
    parser.add_argument("--price-per-gb", type=non_negative_float, default=DEFAULT_PRICE_PER_GB, help="egress cost in $/GB (default: 2.0)")
    parser.add_argument("--image-limit-kb", type=positive_int, default=DEFAULT_IMAGE_KB, help="flag images above this KiB threshold (default: 200)")
    parser.add_argument("--include-node-modules", action="store_true", help="include node_modules directory")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    try:
        report = analyze_directory(
            args.folder,
            include_node_modules=args.include_node_modules,
            image_limit_kb=args.image_limit_kb,
            price_per_gb=args.price_per_gb,
            write_gz=args.write_gz,
        )
        print(render_table(report))
        if args.json:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.html:
            args.html.parent.mkdir(parents=True, exist_ok=True)
            args.html.write_text(render_html(report), encoding="utf-8")
        return 0
    except Problem as exc:
        print(f"pagediet: {exc}", file=sys.stderr)
    except OSError as exc:
        print(f"pagediet: I/O error: {exc}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
