"""
export.py — tracklist file serialisation (easylist-compatible, DJ-enriched).

Turns a list of crate/session tracks into a downloadable file: csv, tsv, xlsx
or json. Columns: artist, track, ep, label, bpm, key. The FIRST TWO columns
keep easylist's positional contract (first column artist, second column track,
header row included) so a file exported here still bulk-imports into easylist
(github.com/borjacasilda/easylist) as-is; the extra columns carry what a DJ
actually reads off a tracklist (EP tag, Discogs label, BPM, Camelot key).

This module never touches Spotify or the database: it takes DB-shaped track
rows (plus an optional track_id→discogs map for the label) and returns bytes,
so it stays importable/testable offline. The filename → artist/track/[EP]
split is the same contract as enrich._parse and the UI's parseLabel
("Artist - Track [EP].ext"). It is re-implemented rather than imported from
enrich so this module never drags the heavy analyze/TF import chain.
"""
import csv
import io
import json
import re

# format -> (media type, file extension). The four formats easylist supports.
EXPORT_FORMATS: "dict[str, tuple]" = {
    "csv": ("text/csv", "csv"),
    "tsv": ("text/tab-separated-values", "tsv"),
    "xlsx": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "xlsx",
    ),
    "json": ("application/json", "json"),
}

# Column order of every export. artist/track FIRST is load-bearing (easylist's
# positional import reads columns 1-2); the rest is DJ-facing metadata.
EXPORT_COLUMNS: tuple = ("artist", "track", "ep", "label", "bpm", "key")


def parse_artist_title(filename: str) -> tuple:
    """'Artist - Track [EP].ext' → (artist, title). Same split as enrich._parse.

    No ' - ' separator → ("", whole-name): the title alone is still exportable
    and searchable on Spotify.
    """
    name = re.sub(r"\.(wav|mp3|flac|aiff?)$", "", filename or "", flags=re.I)
    m = re.search(r"\[(.+?)\]", name)
    if m:
        name = name.replace(m.group(0), "").strip()
    i = name.find(" - ")
    if i < 0:
        return ("", name.strip())
    return (name[:i].strip(), name[i + 3:].strip())


def _parse_ep(filename: str) -> str:
    """The [bracketed] EP/label tag from a filename, or '' (UI parseLabel rule)."""
    m = re.search(r"\[(.+?)\]", filename or "")
    return m.group(1).strip() if m else ""


def row_from_track(filename: str, features: "dict | None" = None,
                   label: "str | None" = None) -> dict:
    """One export row (EXPORT_COLUMNS) from a track's stored data.

    `features` is the tracks.features JSONB (bpm + camelot live there);
    `label` comes from the Discogs enrichment. Missing data → empty cells,
    never a crash: level-1 / unenriched tracks must export fine.
    """
    artist, title = parse_artist_title(filename)
    feats = features or {}
    bpm = feats.get("bpm")
    return {
        "artist": artist,
        "track": title,
        "ep": _parse_ep(filename),
        "label": label or "",
        # One decimal, like the UI's BPM column — the raw float is noise here.
        "bpm": round(float(bpm), 1) if bpm else "",
        "key": feats.get("camelot") or "",
    }


def rows_from_tracks(track_rows: list, labels_by_id: "dict | None" = None) -> list:
    """Shape DB track rows into export rows, in the given order.

    `track_rows` are dicts with filename / track_id / features (what
    database.list_tracks returns); `labels_by_id` maps str(track_id) → the
    track's Discogs dict (database.track_discogs_map) for the label column.
    Nameless entries (a session slot whose track was later deleted) are
    skipped — there is nothing to write for them.
    """
    labels_by_id = labels_by_id or {}
    rows = []
    for r in track_rows:
        if not r.get("filename"):
            continue
        d = labels_by_id.get(str(r.get("track_id"))) or {}
        rows.append(row_from_track(r["filename"], r.get("features"),
                                   d.get("label")))
    return rows


def tracks_to_file(rows: list, fmt: str) -> bytes:
    """Serialize rows into file bytes (EXPORT_COLUMNS order, header included).

    Raises ValueError on unknown formats — the API maps it to 422, the MCP tool
    to its error envelope.
    """
    if fmt not in EXPORT_FORMATS:
        raise ValueError(
            f"Unsupported export format: '{fmt}'. "
            f"Use one of: {', '.join(sorted(EXPORT_FORMATS))}."
        )
    if fmt == "json":
        return json.dumps(rows, ensure_ascii=False).encode("utf-8")
    if fmt in ("csv", "tsv"):
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter="\t" if fmt == "tsv" else ",",
                            lineterminator="\n")
        writer.writerow(EXPORT_COLUMNS)
        writer.writerows([r.get(c, "") for c in EXPORT_COLUMNS] for r in rows)
        return buf.getvalue().encode("utf-8")
    # xlsx — openpyxl only here, so csv/json exports never need it loaded.
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(list(EXPORT_COLUMNS))
    for r in rows:
        ws.append([r.get(c, "") for c in EXPORT_COLUMNS])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def export_filename(name: str, fmt: str) -> str:
    """Safe ASCII attachment filename for the exported file (easylist rule)."""
    cleaned = "".join(
        ch if ch.isalnum() or ch in ("-", "_") else "_"
        for ch in (name or "").strip()
    ).strip("_")
    base = cleaned or "tracklist"
    return f"{base}.{EXPORT_FORMATS[fmt][1]}"
