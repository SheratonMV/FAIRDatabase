"""Draft a dataset config from a sample sheet and image file names, for
``flask imagehub init``. Pure: no Flask, no database.

The hard part of a new config is the file name pattern. This module reads the
sheet's headers and rows and the names of the image files, then:

1. finds the sheet column whose values occur in the file names: the match key;
2. splits the file names on ``_ - .`` and spaces and builds a regex with named
   groups: parts that are the same in every name stay as they are, digits become
   ``\\d+``, letters a class such as ``[A-Z]+``; a part whose values are in a
   sheet column is named after that column;
3. suggests a select filter for each text column with 2 to 20 different values.

The draft is checked with the config loader (``config.Dataset``) before it is
shown, and the summary counts with that checked draft (``rules.parse_filename``),
so what it reports is what the catalog would do.
"""
import collections
import os
import re
import unicodedata
import zipfile

import yaml

from . import config
from .helpers import dedupe_headers, to_text
from .ingest import NESTED_SEPARATOR, _is_junk, _is_lock_file, _iter_sheets
from .rules import parse_filename

__all__ = ["DraftError", "Draft", "build_draft", "list_images", "read_sheet", "resolve"]

IMAGE_EXTENSIONS = {
    ".tif", ".tiff", ".png", ".jpg", ".jpeg", ".bmp", ".gif", ".czi", ".nd2", ".lif",
    ".lsm", ".ims", ".dcm", ".jp2", ".webp",
}
SHEET_EXTENSIONS = (".xlsx", ".csv")
# Names used to build the pattern; the summary counts all names.
MAX_SAMPLE = 5000
MAX_FILTER_VALUES = 20
# Zips inside zips are opened this deep.
MAX_NESTED_DEPTH = 2
# A key spans at most this many parts of a name, e.g. LEAF-0001 is two.
MAX_KEY_PARTS = 6
EXAMPLES = 5

_SPLIT_RE = re.compile(r"([_\-. ]+)")
_RUN_RE = re.compile(r"[A-Za-z]+|\d+|[^A-Za-z\d]+")


class DraftError(ValueError):
    """Input the draft cannot be made from; the message says what to do."""


# ── input ─────────────────────────────────────────────────────────────────────

def resolve(path, disk_root):
    """``(absolute path, path relative to the data root)``. The file or folder must
    be on the data disk: configs name their files relative to it."""
    root = os.path.realpath(disk_root)
    full = os.path.realpath(path if os.path.isabs(path) else os.path.join(root, path))
    if not os.path.exists(full):
        raise DraftError(f"{path}: not found (looked for {full})")
    if os.path.commonpath([root, full]) != root or full == root:
        raise DraftError(
            f"{path}: not on the data disk ({root}). Put it there, or set "
            "IMAGEHUB_DISK_ROOT to the folder that holds it."
        )
    return full, os.path.relpath(full, root).replace(os.sep, "/")


Image = collections.namedtuple("Image", "source kind member name nested")
"""One image file: the zip or folder it is in (relative to the data root), which
of the two (``zip`` or ``folder``), its path there, its base name, and whether it
is inside a zip in a zip."""


def _extension(name):
    return os.path.splitext(name)[1].lower()


def _from_zip(zf, zip_rel, prefix, depth, found, other):
    for info in zf.infolist():
        member = info.filename
        if _is_junk(member):
            continue
        extension = _extension(member)
        if extension == ".zip" and depth < MAX_NESTED_DEPTH:
            # A member of a stored or deflated zip can be read in place: nothing
            # is extracted, nothing large is held in memory.
            with zf.open(info) as stream, zipfile.ZipFile(stream) as inner:
                _from_zip(inner, zip_rel, f"{prefix}{member}{NESTED_SEPARATOR}", depth + 1, found, other)
        elif extension in IMAGE_EXTENSIONS:
            found.append(Image(zip_rel, "zip", prefix + member, member.rsplit("/", 1)[-1], bool(prefix)))
        else:
            other[extension or "(none)"] += 1


def list_images(path, rel):
    """Every image file in a zip, or in a folder (loose or in zips), zips in zips
    included. Returns ``(images, other)``: other counts the other files by extension."""
    found, other = [], collections.Counter()
    if os.path.isdir(path):
        for directory, folders, files in os.walk(path):
            folders.sort()
            for name in sorted(files):
                full = os.path.join(directory, name)
                inside = os.path.relpath(full, path).replace(os.sep, "/")
                extension = _extension(name)
                if name.startswith(".") or _is_lock_file(name):
                    continue
                if extension == ".zip":
                    with zipfile.ZipFile(full) as zf:
                        _from_zip(zf, f"{rel}/{inside}", "", 0, found, other)
                elif extension in IMAGE_EXTENSIONS:
                    found.append(Image(rel, "folder", inside, name, False))
                else:
                    other[extension or "(none)"] += 1
    elif _extension(path) == ".zip":
        with zipfile.ZipFile(path) as zf:
            _from_zip(zf, rel, "", 0, found, other)
    else:
        raise DraftError(f"{rel}: give a folder or a .zip of images")
    return found, other


Column = collections.namedtuple("Column", "header field values")
"""A sheet column: its header, the config field it gets, and its value per row
(text with outer spaces removed, or None)."""


def field_name(header, used):
    """A config field name for a header: lower case, ``_`` between words, without a
    part in brackets ("Dose (mg)" -> dose), unique among ``used``."""
    text = unicodedata.normalize("NFKD", header).encode("ascii", "ignore").decode()
    bare = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", text)
    text = bare if bare.strip() else text
    name = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:40] or "column"
    if not name[0].isalpha():
        name = f"c_{name}"[:40]
    base, n = name, 2
    while name in used:
        name, n = f"{base}_{n}", n + 1
    used.add(name)
    return name


def read_sheet(path, sheet_name=None):
    """``(sheet name, other sheet names, columns, row count)`` of the sheet to draft
    from: the one named, or the first with rows. The first row holds the headers;
    empty rows are left out."""
    name = os.path.basename(path)
    if not name.lower().endswith(SHEET_EXTENSIONS):
        raise DraftError(f"{name}: give an .xlsx or .csv sample sheet")
    with open(path, "rb") as fh:
        sheets = [(sheet, rows) for sheet, rows in _iter_sheets(name, fh) if rows]
    if not sheets:
        raise DraftError(f"{name}: has no rows")
    names = [sheet for sheet, _ in sheets]
    if sheet_name is not None:
        if sheet_name not in names:
            raise DraftError(f"{name}: no sheet {sheet_name!r}; sheets: {', '.join(names)}")
        chosen = names.index(sheet_name)
    else:
        chosen = 0
    sheet, rows = sheets[chosen]
    headers = dedupe_headers(rows[0])
    body = [r for r in rows[1:] if any(to_text(c) is not None for c in r)]
    used, columns = set(), []
    for i, header in enumerate(headers):
        values = [(to_text(r[i]) or "").strip() or None if i < len(r) else None for r in body]
        if header.startswith("(no header") and not any(values):
            continue
        columns.append(Column(header.strip(), field_name(header, used), values))
    return sheet, [n for n in names if n != sheet], columns, len(body)


# ── the match key ─────────────────────────────────────────────────────────────

def split_name(name):
    """``(parts, separators, extension)``: ``A_b-3.tif`` -> ``([A, b, 3], [_, -], .tif)``."""
    stem, extension = os.path.splitext(name)
    pieces = _SPLIT_RE.split(stem)
    return pieces[0::2], pieces[1::2], extension


def _spans(parts, separators):
    """Every run of up to MAX_KEY_PARTS neighbouring parts, as written in the name:
    ``{text: (first, last)}``; the first occurrence wins."""
    out = {}
    for first in range(len(parts)):
        text = ""
        for last in range(first, min(len(parts), first + MAX_KEY_PARTS)):
            text += (separators[last - 1] if last > first else "") + parts[last]
            out.setdefault(text, (first, last))
    return out


KeyScore = collections.namedtuple("KeyScore", "column names_found values_found where")
"""How well a column's values match the names: the share of names with one of its
values, the share of its values found, and where in each name it was found
(``"name"`` for the whole file name, or ``(first, last)`` parts)."""


def score_keys(columns, names):
    """Every column with at least two values that occurs in a name, best first."""
    spans = [(name, _spans(*split_name(name)[:2])) for name in names]
    scores = []
    for column in columns:
        values = {v for v in column.values if v}
        if len(values) < 2:
            continue
        where, found = {}, set()
        for name, stem_spans in spans:
            if name in values:
                where[name], hit = "name", name
            else:
                hit = next((t for t in stem_spans if t in values), None)
                if hit is None:
                    continue
                where[name] = stem_spans[hit]
            found.add(hit)
        if where:
            scores.append(KeyScore(column, len(where) / len(names), len(found) / len(values), where))
    # Most names found; then a column that tells rows apart (a file name or sample
    # id, not a well shared by nine images); then most values found.
    def rank(s):
        filled = [v for v in s.column.values if v]
        unique = len(set(filled)) / len(filled)
        return (s.names_found * unique, s.names_found, s.values_found)
    return sorted(scores, key=rank, reverse=True)


# ── the pattern ───────────────────────────────────────────────────────────────

def _literal(text):
    """``text`` as a regex, without needless backslashes (before - and spaces)."""
    return re.escape(text).replace("\\-", "-").replace("\\ ", " ")


def _kind(run):
    return "d" if run.isdigit() else "a" if run.isalpha() else "o"


def _char_class(values, extra=""):
    chars = set("".join(values)) | set(extra)
    out = ("0-9" if chars & set("0123456789") else "") \
        + ("A-Z" if any(c.isupper() for c in chars) else "") \
        + ("a-z" if any(c.islower() for c in chars) else "")
    # A - goes last, where it needs no backslash.
    marks = sorted(c for c in chars if not c.isalnum())
    out += "".join(re.escape(c) for c in marks if c != "-") + ("-" if "-" in marks else "")
    return f"[{out}]+"


def _letters(values):
    if all(v.isupper() for v in values):
        return "[A-Z]+"
    if all(v.islower() for v in values):
        return "[a-z]+"
    return "[A-Za-z]+"


def _runs(values):
    """The runs of letters, digits and other characters of each value, if all values
    have the same runs in the same order (other characters the same); else None."""
    runs = [_RUN_RE.findall(v) for v in values]
    first = runs[0]
    if any(len(r) != len(first) or [_kind(x) for x in r] != [_kind(x) for x in first] for r in runs):
        return None
    columns = list(zip(*runs))
    if any(_kind(c[0]) == "o" and len(set(c)) > 1 for c in columns):
        return None
    return columns


def _run_regex(column):
    """Regex for one run: as written if it is the same everywhere."""
    if len(set(column)) == 1:
        return _literal(column[0])
    return r"\d+" if _kind(column[0]) == "d" else _letters(column)


def _column_for(values, columns, skip):
    """The sheet column that holds (nearly) all of these values, or None."""
    wanted = set(values)
    best = None
    for column in columns:
        if column.field in skip:
            continue
        have = {v for v in column.values if v}
        share = len(wanted & have) / len(wanted)
        if share >= 0.9 and (best is None or share > best[0]):
            best = (share, column)
    return best[1] if best else None


Slot = collections.namedtuple("Slot", "regex group int_ field")
"""One part of the pattern: its regex (with a named group, if any), the group name,
whether the group holds whole numbers, and the sheet column it was named after."""


class _Names:
    """Group names: valid field names, unique, not a built-in column."""

    def __init__(self, taken=()):
        self.used = set(taken) | set(config.BUILTIN_COLUMNS)

    def take(self, wanted, fallback):
        name = wanted if wanted and re.match(r"^[a-z][a-z0-9_]{0,40}$", wanted) else fallback
        base, n = name, 2
        while name in self.used:
            name, n = f"{base}_{n}", n + 1
        self.used.add(name)
        return name


def _slot(values, position, columns, names, key=None):
    """The pattern for one part of the names (``values``: that part of each name)."""
    distinct = sorted(set(values))
    if key is not None:
        runs = _runs(distinct)
        inner = "".join(_run_regex(c) for c in runs) if runs else _char_class(distinct)
        group = names.take(key.field, key.field)
        return Slot(f"(?P<{group}>{inner})", group, False, key)
    if len(distinct) == 1:
        return Slot(_literal(distinct[0]), None, False, None)
    runs = _runs(distinct)
    if runs is None:
        return Slot(_char_class(distinct), None, False, None)
    column = _column_for(distinct, columns, names.used)
    if column is not None or all(len(set(c)) > 1 for c in runs):
        # The whole part varies (D15, top) or is a sheet value: one group.
        group = names.take(column.field if column else None, f"part{position + 1}")
        regex = "".join(_run_regex(c) for c in runs)
        int_ = len(runs) == 1 and _kind(runs[0][0]) == "d"
        return Slot(f"(?P<{group}>{regex})", group, int_, column)
    # A fixed word with a number that varies (s1, day03): the number is the group,
    # named after a sheet column that holds those numbers, or after the word.
    out, group, int_, named = "", None, False, None
    for i, c in enumerate(runs):
        if len(set(c)) == 1 or group is not None:
            out += _run_regex(c)
            continue
        column = _column_for([str(int(v)) if v.isdigit() else v for v in c], columns, names.used)
        word = runs[i - 1][0].lower() if i and _kind(runs[i - 1][0]) == "a" else None
        group = names.take(column.field if column else word, f"part{position + 1}")
        int_ = _kind(c[0]) == "d"
        named = column
        out += f"(?P<{group}>{_run_regex(c)})"
    return Slot(out, group, int_, named)


Pattern = collections.namedtuple("Pattern", "regex slots extensions ignore_case shape_share")


def build_pattern(names, columns, key):
    """A regex for the most common form of the names (same number of parts and the
    same separators). ``key`` is the KeyScore of the match key, or None."""
    whole_name = key is not None and collections.Counter(
        key.where.values()).most_common(1)[0][0] == "name"
    # With the key as one part of a name, its parts count as one.
    shapes = collections.defaultdict(list)
    for name in names:
        parts, seps, extension = split_name(name)
        span = key.where.get(name) if key is not None and not whole_name else None
        if isinstance(span, tuple):
            first, last = span
            joined = parts[first]
            for i in range(first + 1, last + 1):
                joined += seps[i - 1] + parts[i]
            parts = parts[:first] + [joined] + parts[last + 1:]
            seps = seps[:first] + seps[last:]
            span = first
        shapes[(len(parts), tuple(seps), span)].append((parts, extension))
    (count, seps, key_at), members = max(shapes.items(), key=lambda kv: len(kv[1]))
    names_ = _Names()
    slots = []
    for position in range(count):
        values = [parts[position] for parts, _ in members]
        slots.append(_slot(values, position, columns, names_,
                           key.column if key is not None and position == key_at else None))
    # Neighbouring parts that vary and are not a group become one class: the
    # four parts of a GUID read as [0-9A-F-]+, not as four classes.
    regex, pending = "", None
    for position, slot in enumerate(slots):
        sep = seps[position - 1] if position else ""
        plain = slot.group is None and slot.regex.startswith("[")
        if plain and pending is not None:
            pending = (pending[0] + [v for v in (parts[position] for parts, _ in members)], pending[1] + sep)
            continue
        if pending is not None:
            regex += _char_class(pending[0], pending[1])
            pending = None
        regex += _literal(sep)
        if plain:
            pending = ([parts[position] for parts, _ in members], "")
        else:
            regex += slot.regex
    if pending is not None:
        regex += _char_class(pending[0], pending[1])
    found = sorted({ext for _, ext in members})
    extensions = sorted({e.lower() for e in found})
    ignore_case = any(e != e.lower() for e in found)
    ext_regex = (re.escape(extensions[0]) if len(extensions) == 1
                 else r"\.(?:" + "|".join(re.escape(e[1:]) for e in extensions) + ")")
    body = regex + ext_regex
    if whole_name:
        group = names_.take(key.column.field, key.column.field)
        slots.insert(0, Slot(None, group, False, key.column))
        body = f"(?P<{group}>{body})"
    return Pattern(f"^{body}$", [s for s in slots if s.group], extensions, ignore_case,
                   len(members) / len(names))


# ── the draft ─────────────────────────────────────────────────────────────────

def _folder_level(images):
    """The first folder level whose name differs between the images of one zip
    or folder (the group); 1 if none does."""
    paths = [i.member.split(NESTED_SEPARATOR)[0].split("/")[:-1] for i in images]
    depth = min((len(p) for p in paths), default=0)
    for level in range(depth):
        if len({p[level] for p in paths}) > 1:
            return level + 1
    return 1


# Words in a header that point to a column a filter must not show: a filter
# lists every value of its column on the page.
_PERSON_WORDS = {
    "person", "people", "patient", "donor", "participant", "grower", "owner", "operator",
    "author", "researcher", "technician", "analyst", "user", "email", "mail", "contact",
    "initials", "investigator", "student", "responsible", "phone", "address", "who", "by",
}
_NAME_WORDS = {"name", "names", "naam"}
# "Compound name" or "file name" is no person.
_THING_WORDS = {
    "file", "compound", "drug", "cell", "line", "gene", "strain", "species", "plate", "sample",
    "condition", "treatment", "image", "folder", "experiment", "protein", "antibody", "marker",
    "stain", "channel", "plasmid", "construct", "medium", "reagent", "tissue", "organism",
}
_TEXT_WORDS = {
    "note", "notes", "comment", "comments", "remark", "remarks", "description", "opmerking",
    "opmerkingen", "observation", "observations", "text", "memo", "details", "info",
}
_CODE_WORDS = {
    "id", "ids", "identifier", "code", "codes", "barcode", "number", "nr", "no", "num",
    "accession", "mrn", "bsn", "ssn", "dob", "birth", "birthdate", "key",
}
_PERSON_RE = re.compile(r"^[A-Z][a-z'’-]+(?: [A-Z][a-z'’-]+)+$")
_CODE_RE = re.compile(r"^[A-Za-z]{0,6}[-_ ]?\d{3,}[A-Za-z]*$")


def _words(header):
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", header)
    return set(re.findall(r"[a-z0-9]+", spaced.lower()))


def sensitive(column):
    """Why a column may be sensitive (people's names, free text, ids or codes),
    or None. Errs on the safe side: it only keeps a column out of the filters."""
    words = _words(column.header)
    values = [v for v in column.values if v]
    share = lambda test: sum(map(test, values)) / len(values) if values else 0
    if words & _PERSON_WORDS or (words & _NAME_WORDS and not words & _THING_WORDS) \
            or share(lambda v: "@" in v or bool(_PERSON_RE.match(v))) >= 0.5:
        return "may hold people's names"
    if words & _TEXT_WORDS or share(lambda v: len(v) > 40 or len(v.split()) > 4) >= 0.5:
        return "may be free text"
    if words & _CODE_WORDS or share(lambda v: bool(_CODE_RE.match(v))) >= 0.8:
        return "may be an id or code"
    return None


def suggest_filters(columns, skip):
    """``(filters, left out)``: a select filter per text column with 2 to
    MAX_FILTER_VALUES values, and the columns that may be sensitive, with why.
    Numbers (sites, concentrations) are left out: a list of numbers is a poor filter."""
    out, left_out = [], []
    for column in columns:
        values = {v for v in column.values if v}
        if column.field in skip or not 2 <= len(values) <= MAX_FILTER_VALUES:
            continue
        if all(re.fullmatch(r"-?\d+(\.\d+)?", v) for v in values):
            continue
        reason = sensitive(column)
        if reason:
            left_out.append((column.header, reason))
            continue
        param = column.field if column.field not in config.RESERVED_PARAMS else f"{column.field}_filter"
        out.append({"param": param, "field": f"sample.{column.field}", "type": "select",
                    "label": column.header, "values": len(values)})
    return out, left_out


def _scalar(value):
    text = yaml.safe_dump(value, default_flow_style=True, width=10_000, allow_unicode=True)
    return text.strip().removesuffix("...").strip()


def _quoted(text):
    return "'" + text.replace("'", "''") + "'"


def _flow(mapping):
    return "{" + ", ".join(f"{k}: {_scalar(v)}" for k, v in mapping.items()) + "}"


Draft = collections.namedtuple("Draft", "yaml dataset summary")


def render(dataset_id, title, sheet_rel, columns, key, pattern, archives, filters):
    """The draft as YAML text, in the layout of the shipped configs, with a short
    comment per section."""
    key_field = key.column.field if key else columns[0].field
    lines = [
        "# Drafted by flask imagehub init: check every line, then remove this comment.",
        f"id: {dataset_id}",
        f"title: {_scalar(title)}",
        "",
        "metadata:",
        f"  source: {_scalar(sheet_rel)}",
        f"  required: [{key_field}]",
        "  fields:",
    ]
    for column in columns:
        spec = {"header": column.header}
        if key and column.field == key_field:
            spec["strip"] = True
        lines.append(f"    {column.field}: {_flow(spec)}")
    lines += [
        "",
        "images:",
        f"  extensions: [{', '.join(pattern.extensions)}]",
        "  archives:",
        *(f"    - {_flow(a)}" for a in archives),
        "  filename:",
        f"    pattern: {_quoted(pattern.regex)}",
    ]
    if pattern.ignore_case:
        lines.append("    ignore_case: true")
    lines.append("    fields:")
    for slot in pattern.slots:
        spec = {"groups": [slot.group]}
        if slot.int_:
            spec["type"] = "int"
        lines.append(f"      {slot.group}: {_flow(spec)}")
    if key:
        image_field = next(s.group for s in pattern.slots if s.field is key.column)
        lines += ["  match:", "    keys:", f"      - {{image: {image_field}, sample: {key_field}}}"]
    if filters:
        lines += ["", "ui:", "  filters:"]
        lines += [f"    - {_flow({k: v for k, v in f.items() if k != 'values'})}" for f in filters]
    lines += ["", "export:",
              "  # List sensitive columns here: people's names, free text, ids that lead to a",
              "  # person. They never go in an export. Use the names under columns below.",
              "  exclude: []",
              "  sections:"]
    for title, columns_ in _export_sections(columns, pattern):
        lines += [f"    - title: {title}", "      columns:"]
        lines += [f"        - {_flow(c)}" for c in columns_]
    return "\n".join(lines) + "\n"


def _export_sections(columns, pattern):
    """One export column per image field and per sheet column; a sheet column with
    the name of an image field (the key, a well) is left out: same value."""
    image = [
        {"name": "image_file", "description": "Path of the image in this zip"},
        {"name": "original_name", "description": "File name as on the disk"},
        {"name": "group", "from": "group", "description": "Folder of the image"},
        *({"name": s.group, "from": f"image.{s.group}", "description": "From the file name"}
          for s in pattern.slots),
        {"name": "match_status", "description": "matched or unmatched"},
    ]
    used = {c["name"] for c in image}
    sample = []
    for column in columns:
        if column.field in used:
            continue
        name = column.field if column.field not in config.BUILTIN_COLUMNS else f"sample_{column.field}"
        used.add(name)
        sample.append({"name": name, "from": f"sample.{column.field}",
                       "description": f"Sheet column {column.header}"})
    return [("Image", image)] + ([("Sample", sample)] if sample else [])


def build_draft(dataset_id, images_path, sheet_path, disk_root, sheet_name=None):
    """Read the sheet and the image names and return a checked Draft. Raises
    DraftError for input it cannot use."""
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", dataset_id or ""):
        raise DraftError(f"{dataset_id!r}: an id is 1-40 characters: a lower-case letter, "
                         "then letters, digits or _")
    images_full, images_rel = resolve(images_path, disk_root)
    sheet_full, sheet_rel = resolve(sheet_path, disk_root)
    images, other = list_images(images_full, images_rel)
    if not images:
        seen = ", ".join(f"{e} ({n})" for e, n in other.most_common(5)) or "no files"
        raise DraftError(f"{images_rel}: no image files found ({seen})")
    sheet, other_sheets, columns, rows = read_sheet(sheet_full, sheet_name)
    if not columns or not rows:
        raise DraftError(f"{sheet_rel}: sheet {sheet!r} has no headers or no rows")

    names = sorted({i.name for i in images})
    step = max(1, len(names) // MAX_SAMPLE)
    sample = names[::step][:MAX_SAMPLE]
    keys = score_keys(columns, sample)
    key = keys[0] if keys and keys[0].names_found >= 0.5 else None
    pattern = build_pattern(sample, columns, key)

    # One entry per zip, and one for the folder if it holds loose images.
    sources = collections.defaultdict(list)
    for image in images:
        sources[(image.kind, image.source)].append(image)
    archives = [{kind: source, "folder_level": _folder_level(members)}
                for (kind, source), members in sorted(sources.items(), key=lambda kv: kv[0][1])]
    key_fields = {key.column.field} if key else set()
    filters, left_out = suggest_filters(columns, key_fields)
    title = dataset_id.replace("_", " ")
    text = render(dataset_id, title, sheet_rel, columns, key, pattern, archives, filters)
    try:
        dataset = config.Dataset(yaml.safe_load(text), f"{dataset_id}.yaml (draft)")
    except config.ConfigError as exc:  # a bug here, not the user's input
        raise DraftError(f"the draft does not pass the config check: {exc}") from None

    parsed = [(i, parse_filename(dataset, i.name)) for i in images]
    summary = {
        "sheet": sheet, "other_sheets": other_sheets, "rows": rows, "columns": len(columns),
        "images": len(images), "names": len(names), "sample": len(sample),
        "other_files": other, "archives": archives,
        "nested": sum(i.nested for i in images),
        "keys": keys[:3], "key": key, "shape_share": pattern.shape_share,
        "matching": sum(p is not None for _, p in parsed),
        "not_matching": sorted({i.name for i, p in parsed if p is None}),
        "filters": filters, "left_out": left_out, "slots": pattern.slots,
    }
    if key:
        image_field = next(s.group for s in pattern.slots if s.field is key.column)
        image_keys = {p[image_field] for _, p in parsed if p}
        sheet_keys = [v for v in key.column.values if v]
        summary["rows_linked"] = sum(v in image_keys for v in key.column.values if v)
        summary["rows_with_key"] = len(sheet_keys)
        summary["images_linked"] = sum(1 for _, p in parsed if p and p[image_field] in set(sheet_keys))
    return Draft(text, dataset, summary)


# ── the report ────────────────────────────────────────────────────────────────

def _share(part, whole):
    return f"{part} of {whole} ({100 * part / whole:.0f}%)" if whole else "0"


def describe(summary):
    """The summary in plain sentences, one per line."""
    s = summary
    lines = [f"Sheet {s['sheet']!r}: {s['rows']} rows, {s['columns']} columns."]
    if s["other_sheets"]:
        lines.append(f"  The workbook has other sheets too ({', '.join(s['other_sheets'])}); "
                     "use --sheet-name to draft from another one.")
    lines.append(f"Images: {s['images']} files ({s['names']} different names)"
                 + (f"; the pattern was built from {s['sample']} of the names." if s["sample"] < s["names"] else "."))
    if s["other_files"]:
        lines.append("  Other files, not used: " + ", ".join(
            f"{e} ({n})" for e, n in s["other_files"].most_common(6)))
    for archive in s["archives"]:
        kind = "zip" if "zip" in archive else "folder"
        lines.append(f"  {kind} {archive[kind]}: the group of an image is the name of its folder at "
                     f"level {archive['folder_level']} (images.archives).")
    if s["nested"]:
        lines.append(f"  {s['nested']} images are inside a zip within a zip. The catalog does not open "
                     "those: unzip them into the outer zip, or leave them out.")
    lines.append("")
    if s["key"]:
        k = s["key"]
        lines.append(f"Match key: column {k.column.header!r} (field {k.column.field}). Its values occur in "
                     f"{_share(round(k.names_found * s['sample']), s['sample'])} file names, and "
                     f"{k.values_found:.0%} of its values occur in a file name.")
        for other in s["keys"][1:]:
            lines.append(f"  Also found in the names: {other.column.header!r} "
                         f"({other.names_found:.0%} of the names).")
    else:
        lines.append("Match key: none. No sheet column has values that occur in at least half "
                     "of the file names; add images.match by hand.")
        for other in s["keys"]:
            lines.append(f"  Closest: {other.column.header!r} ({other.names_found:.0%} of the names).")
    lines.append(f"Pattern: built from the most common form of the names "
                 f"({s['shape_share']:.0%} of them).")
    for slot in s["slots"]:
        source = f"; named after column {slot.field.header!r}" if slot.field else ""
        lines.append(f"  group {slot.group}{' (whole numbers)' if slot.int_ else ''}{source}")
    lines.append(f"Files that match the pattern: {_share(s['matching'], s['images'])}.")
    if s["not_matching"]:
        lines.append("  Names that do not match, for example:")
        lines += [f"    {n}" for n in s["not_matching"][:EXAMPLES]]
    if s["key"]:
        lines.append(f"Sheet rows linked to an image: {_share(s['rows_linked'], s['rows_with_key'])}.")
        lines.append(f"Images linked to a sheet row: {_share(s['images_linked'], s['images'])}.")
    if s["filters"]:
        lines.append("Filters: " + ", ".join(f"{f['label']} ({f['values']} values)" for f in s["filters"]) + ".")
    else:
        lines.append(f"Filters: none (no text column with 2 to {MAX_FILTER_VALUES} values that is "
                     "not left out).")
    if s["left_out"]:
        lines.append("  Not suggested as filters, as they may be sensitive: " + "; ".join(
            f"{header} ({why})" for header, why in s["left_out"]) + ".")
    lines += ["", "Before the first export: check the sheet for sensitive columns (people's names, "
                  "free text, ids that lead to a person) and list them under export.exclude. "
                  "The draft lists none."]
    return lines
