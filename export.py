"""
export.py — tracklist file serialisation (the easylist contract).

Turns a list of crate/session tracks into a downloadable file: csv, tsv, xlsx
or json. The column contract is deliberately the one easylist
(github.com/borjacasilda/easylist) reads back: first column artist, second
column track, header row included — so a file exported here can be bulk-imported
into easylist (or any spreadsheet) as-is.

This module never touches Spotify or the database: it takes filenames (or
already-parsed rows) and returns bytes. The filename → (artist, title) split is
the same contract as enrich._parse and the UI's parseLabel ("Artist - Track
[EP].ext"; the [bracket] is an EP/label tag, dropped here). It is re-implemented
rather than imported from enrich so this module (and its tests) never drags the
heavy analyze/TF import chain.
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


def rows_from_filenames(filenames: list) -> list:
    """Shape filenames into export rows [{'artist': ..., 'track': ...}], in order.

    Nameless entries (a session slot whose track was later deleted) are skipped —
    there is nothing to write for them; callers report the skip count themselves.
    """
    rows = []
    for fn in filenames:
        if not fn:
            continue
        artist, title = parse_artist_title(fn)
        rows.append({"artist": artist, "track": title})
    return rows


def tracks_to_file(rows: list, fmt: str) -> bytes:
    """Serialize rows into file bytes with artist/track columns (header included).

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
        writer.writerow(["artist", "track"])
        writer.writerows((r["artist"], r["track"]) for r in rows)
        return buf.getvalue().encode("utf-8")
    # xlsx — openpyxl only here, so csv/json exports never need it loaded.
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["artist", "track"])
    for r in rows:
        ws.append([r["artist"], r["track"]])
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
