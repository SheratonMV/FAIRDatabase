# Image hub plugin

Links image files to the sample rows of lab spreadsheets, stores a selection of the
images and their VIA annotations in a Supabase bucket, and makes everything queryable.
A selection can be exported as one zip with a dashboard, for people without database
access.

The plugin started with spheroid imaging, but nothing in the code depends on spheroid
columns: each dataset is described by one config file (see [Datasets](#datasets)).

- **Sample rows** (every row of every sheet) and the **image catalog** (every image in
  the zips) are complete in the database.
- **The bucket** holds only a selection, uploaded on request.
- **The images stay in zips** on a disk and are read from there when needed. Nothing is
  unzipped.
- **Analysis runs** of an outside tool, such as Cellpose, are recorded with their model
  weights, parameters and results (see [Analysis runs](#analysis-runs)).

Real data (images, workbooks, VIA json, reports, and the config of a real dataset) never
goes in git. Tests use `tests/synthetic.py`.

## Datasets

A dataset is one YAML file in `datasets/`. The shipped `datasets/spheroid_example.yaml`
describes a spheroid experiment with invented names, and is the reference for every key;
it is marked `example: true`. Configs of real datasets go in `datasets/local/`, which is
git-ignored: their experiment names, lab codes and annotator initials are real.

The active dataset is `IMAGEHUB_DATASET`, or else the one config that is not an example.
The pages take `?dataset=<id>`. Every row in the database carries its dataset id, so
several datasets live side by side; one dataset's pages and exports never show another's.

A config is checked when it is loaded: an unknown key, a wrong type, a regex that does
not compile or a field that does not exist stops the app with the file and key named.

| Section | Says |
|---|---|
| `metadata` | Which sheet headers become which fields (`header`, or `header_regex` with a unit), which fields a row needs, the columns of `metadata_long.csv` (`long_report`), and `derived` fields made with steps: `split`, `strip`, `lower`, `upper`, `synonyms`, `synonyms_any_case`, `split_off_prefix`, `replace`, `lower_capitalised`, `drop_empty`, `dedupe`. All other columns are kept in `props` under their own header |
| `images` | Which zips or folders to read (`archives`), at which folder level the experiment is, which copies to skip, and how a file name becomes fields (one regex with named groups, then per field: groups, a sum, a copy, upper case, synonyms, whole numbers) |
| `images.extra_fields` | Image values that do not come from the file name, such as a measurement made elsewhere: per field a `type` (`int`, `float` or `text`) and optionally a `label`, a `unit` and, for `float`, `decimals` for the pages. Set by `import-values`; kept by the catalog |
| `images.match` | Which image field must equal which sample field (`keys`; a list field matches on any of its values), which sample field a folder names (`group_field`), aliases, and groups where a missing key takes the group's only value (`infer_single`) |
| `annotations` | VIA files: the annotator's label from the file name, and labels for nested zips |
| `ui` | The query page: filters (select, exact text, or a range with a scale over a whole-number field or a `float` extra field), sort order, result columns, and the rows of the image page |
| `export` | The export zip: the columns of `metadata.csv` in sections, each with a description for `README.txt`, the sheet column groups, header merges, free-text notes, and `exclude`: columns that never go in an export |
| `dashboard` | The dashboard in the export, by `metadata.csv` column: which columns name a sample row and its label, the group, time and channel columns, units, the thumbnail caption, expected columns, default groups and values, the column the time series starts with (`time_series.default`), the annotator shown first, and tab names |

An entry of `images.archives` is a zip, `{zip: <path>, folder_level: N}`, or a folder
of loose images, `{folder: <path>, folder_level: N}`; both paths are relative to the
disk root. A folder is read like a zip by the catalog, upload and export: its files are
the members, named by their path inside the folder, and a member name cannot point out
of the folder. For a folder entry the image's `source_zip` (in the catalog, the
reports, the `import-values` csv and the export's `metadata.csv`) holds the folder
path, and `source_member` the file's path inside it. A zip inside a listed folder is
not opened (it is listed in `catalog_nested_not_opened.csv`), unless it is an
`images.archives` entry of its own.

In `ui` and `export` a field is named `group` (the image's experiment, or its folder),
`image.<field>` (from the file name, or an extra field) or `sample.<field>` (from the
sheet).

### Extra image fields

Some values belong to an image but are not in its file name, for example an area
measured by another program. Declare them under `images.extra_fields`; the names below
are invented:

```yaml
images:
  extra_fields:
    disc_area:
      type: float          # int, float or text
      label: Disc area     # optional
      unit: mm2            # optional: shown after the value on the pages
      decimals: 1          # optional, float only: rounds on the pages, not in the
                           # database or the export
    lesions:
      type: int
```

They are stored in `imagehub_images.fields` next to the file-name fields and can be used
as `image.disc_area` in `ui` (columns, filters, sort, image details) and in `export`.
A `range` filter works on a `float` field as on a whole-number one.

`import-values` (below) sets them. The catalog keeps them: a re-run replaces the
file-name fields as before but carries the declared extra fields over, and an image
that differs only in them is counted as unchanged. A key that is not declared is not
kept, so after a field is removed from the config, the next `catalog --apply` removes
its values; until then they are stored but not shown.

### Adding a dataset

1. Draft the config with `init` (below), or copy `datasets/spheroid_example.yaml` to
   `datasets/local/<id>.yaml`, set `id`, `title` and remove `example: true`.
2. Fill in `metadata` (with `source`, the sheets on the disk) and `images` for your sheets and file names. Dry runs show what
   would be read without writing anything: `import-metadata` lists the fields found per
   sheet, `catalog` lists how the images would link.
3. Fill in `ui`, `export` and `dashboard` with your own fields.
4. Restart the app. Commands take `--dataset <id>`; without it they use the active
   dataset.

### Drafting a config: `init`

The file name pattern is the hard part of a new config. `init` drafts it from your
sample sheet and the names of your images:

```bash
$SP init --dataset my_plates --images plates/run1.zip --sheet plates/samples.xlsx
$SP init --dataset my_plates --images plates/run1 --sheet plates/samples.csv --write
```

`--images` is a zip, or a folder of images (loose, or in zips; zips in zips are read
too); `--sheet` an .xlsx or .csv, with `--sheet-name` for another sheet than the
first. Both must be on the disk, given relative to `IMAGEHUB_DISK_ROOT` or as a full
path. Nothing is extracted and nothing is written to the database.

What it does:

- It finds the sheet column whose values occur in the file names, as the whole name
  or as a part of it, and makes it the match key. A column that tells rows apart wins
  over one that many images share (a file name over a well).
- It splits the names on `_ - .` and spaces and builds the pattern from their most
  common form: parts that are the same in every name stay as written, digits become
  `\d+`, letters a class such as `[A-Z]+`. A part whose values are in a sheet column
  becomes a named group after that column; a number after a fixed word (`s1`, `day03`)
  a whole-number group. Parts that vary without meaning, such as a GUID, become one
  class without a group.
- It proposes `images.archives`: a `zip` entry per zip, a `folder` entry for loose
  images, with the first folder level whose names differ.
- It suggests a select filter for each text column with 2 to 20 values. Columns that
  may be sensitive are left out, and the summary says which and why: a header or values
  that look like people's names (Grower, Imaged by, e-mail addresses), free text
  (Notes, long values) or ids and codes (Sample ID, Barcode, T-0012). The check errs on
  the safe side; add a filter by hand if you need one.
- It adds an `export` with one column per field and an empty `exclude: []`. List the
  sensitive columns there before the first export: the draft lists none.

The draft is checked with the config loader before it is shown. The summary counts
with that checked draft: how many files match the pattern, how many sheet rows and
images are linked, and some names that do not match. Without `--write` it prints the
draft and changes nothing; `--write` saves it to `datasets/local/<id>.yaml`, and
refuses to replace a file that is there unless you add `--force`. Read every line of
the draft: group names such as `part3` need a better name, and `ui` columns, sorting,
`derived` fields and the dashboard are not drafted.

What it does not do:

- It builds one pattern, from the most common form of the names. If another kind of
  image outnumbers the one you want (patches cut from full fields of view, masks,
  augmented copies), the draft follows that kind: it parses and links those, and not
  yours. Check the summary's "built from the most common form of the names (x% of
  them)" line and the names that do not match; if your images are among those, write
  the pattern for their form, or leave the other kind out with `images.skip`.
- Values are compared as written, after removing outer spaces: a sheet with `d15` and
  names with `D15` gives no key.
- Group names that come from neither a column nor a word are `part<N>`.
- No `derived` fields, `ui` columns or sort order, `extra_fields` or dashboard.
- The check for sensitive columns errs on the safe side (a compound such as "Retinoic
  Acid" looks like a name and gets no filter), and it is no guarantee: check the sheet
  yourself before the first export.

## Start the server

The plugin runs in the FAIRDatabase stack (`backend/docker-compose.yml`). The disk with
the zips is mounted read-only in the Flask container, at `/mnt/d` unless
`IMAGEHUB_DISK_ROOT` says otherwise; a local `docker-compose.override.yml` can add that
mount, which is not in git. Without the disk the app still works: images in the bucket
stay available, the others show "disk not connected".

### Environment variables

The Flask container only gets the variables listed for it in the compose files, so set
these under `flask-app: environment:` in your `docker-compose.override.yml`, then
`docker compose up -d flask-app`. The plugin reads them through `kernel.env.get`.

| Variable | Default | What it does |
|---|---|---|
| `IMAGEHUB_DISK_ROOT` | `/mnt/d` | Folder inside the container where the disk with the zips is mounted. Must match the mount's target. |
| `IMAGEHUB_DATASET` | the one config that is not an example | Active dataset, used when a command or page has no `--dataset` / `?dataset=`. |
| `IMAGEHUB_PUBLIC_STORAGE_URL` | `http://localhost:8000` | Where the browser reaches the storage gateway, for image URLs. |
| `SUPABASE_KEY` | set by `docker-compose.yml` | Anon key, added to browser image URLs; the gateway wants an API key on storage. |

`flask run` does not reload code. After changing a Python file or a config, run
`docker compose restart flask-app`.

## Commands

All run inside the container. In the examples, `$SP` stands for
`docker exec fairdatabase-flask flask imagehub`, and `--as` is an admin or curator
email. Every step can be repeated: a re-run adds no duplicates. Every command takes
`--dataset <id>`, and otherwise works on the active dataset.

What a command writes belongs to the `--as` user. Two users who load a workbook or zip
of the same name each get rows of their own, and neither user's re-run changes the
other's rows.

### 1. Import sample rows

Reads the workbooks (xlsx, csv, a folder or a zip) into `imagehub_wells`: `--source`,
or else the config's `metadata.source` on the disk. Without `--apply` nothing is
written, and it prints every derived value that the steps change.

```bash
$SP import-metadata
$SP import-metadata --apply --as you@example.org
```

Rows without a required field are skipped and reported. The raw value is always kept
next to the derived one.

### 2. Catalog the images

Lists the zips and folders, without extracting, and links images to sample rows. Same `--apply`
rule. Images are linked only to the `--as` user's own sample rows; a dry run without
`--as` matches against every user's rows, and says so.

```bash
$SP catalog
$SP catalog --apply --as you@example.org
```

To compare image folders with experiment names: `$SP propose-aliases`.

### 3. Import annotations

The annotator comes from the file name, by `annotations.annotator_pattern`.

```bash
$SP import-via --as you@example.org --member "Annotation/<folder>/set_AA.json"
$SP import-via --as you@example.org --member "Annotation/<folder>/set_AA.json" --apply --upload-json
```

Without `--apply` nothing is written: it lists each entry as `would insert`, `would
update`, `unchanged` or the reason it cannot be linked, with counts. (Before this
version `import-via` wrote straight away; a script that calls it now needs `--apply`.)
`--upload-json` also puts the original file in the bucket, with `--apply` only. Inside a
nested zip, write the path as `<zip>!/<member>`. Entries that cannot be linked are
listed, not fatal.

Entries are linked only to the `--as` user's own images, for an admin too, because the
annotations will be theirs. An entry whose image belongs to someone else is listed as
`image_of_another_user`.

### 4. Upload a selection

Needs at least one filter: `--name`, `--group` (or `--experiment`), `--field NAME=VALUE`
for an image field from the file name or an extra field (repeat it for more), `--source-zip` or
`--annotated`. Already uploaded files are skipped. TIFF files also get a JPEG
preview of the same size, because browsers cannot show TIFF. An 8-bit image is shown as
it is. A 16-bit greyscale image (often dim) gets a contrast stretch, per image: the
0.5th to 99.5th percentile of its pixel values as black to white (`display.py`). The file in the
bucket is the original. Other pixel formats get no preview. Bucket keys start with the dataset id:
`<dataset>/<experiment>/<image id>_<file name>`.

```bash
$SP upload --as you@example.org --annotated --source-zip Annotation.zip
$SP upload --as you@example.org --group "<name>" --field vid=1169 --field well=A2 --limit 50
```

### 5. Export

```bash
$SP export --as you@example.org --list-filters
$SP export --as you@example.org --experiment "<name>" --treatment ibrutinib --from-day 2 --to-day 4
```

Besides `--min-regions`, `--annotated` and `--in-bucket`, the options are the dataset's
`ui.filters`, by query parameter (`from_day` is `--from-day`); `--list-filters` shows them.
As on the page, a curator exports only their own images and sample rows, an admin
everyone's.

The **Export** button on the search page does the same for the current filters, up to
500 images. Zips stay in `backend/uploads/imagehub-exports/` until deleted with
`DELETE /imagehub/api/exports/<id>`; there is no delete button yet.

### 6. Import extra image values

Sets `images.extra_fields` from a csv with the columns `source_zip`, `source_member`
(the image's place on the disk, as in `catalog_report.csv`) and one column per extra
field; a csv may set some of the fields. An empty cell removes that value. Other keys
are never touched. Only the `--as` user's own images are written.

```csv
source_zip,source_member,disc_area,lesions
leaves.zip,Trial 2026/LEAF-0001_day01_top.png,12.345,2
leaves.zip,Trial 2026/LEAF-0002_day01_top.png,3.5,
```

```bash
$SP import-values --source values.csv --as you@example.org
$SP import-values --source values.csv --as you@example.org --apply --backup-done
```

Without `--apply` nothing is written; it prints counts per field (set, changed,
removed, unchanged) and how many rows are not in your catalog, never the values.
`--apply` needs `--backup-done`, to confirm a database backup was made, and is refused
while any csv row has a problem. A re-run with the same csv writes nothing. Each
`--apply` writes one audit row.

### Reports

`backend/uploads/imagehub-reports/`, overwritten by each run:

| File | Content |
|---|---|
| `metadata_report.csv` | Status per sheet row, including skipped rows |
| `metadata_long.csv` | Everything imported, one value per line |
| `catalog_report.csv` | Status and match reason per image |
| `wells_without_images.csv` | Sample rows that no image links to |
| `catalog_not_parsed.csv` | Images with another name form, such as screenshots |
| `catalog_nested_not_opened.csv` | Nested archives that were not opened |

## Analysis runs

A run is one pass of an outside tool, such as Cellpose, over a selection of images.
The tool runs on the host, in its own Python environment; imagehub keeps the model
weights, says what to run on, and stores what came out. It computes nothing itself:
regions and metrics are stored as the tool reports them.

1. `add-model` puts the weights in the bucket `imagehub-models` and prints their sha256.
2. `run-start` records the run (status `running`) and writes a run folder with
   `manifest.json` and a copy of the weights.
3. The tool reads the manifest, segments the images and writes `results.json` into
   the same folder.
4. `run-import` checks `results.json`, writes the regions as annotations and closes the
   run (`done` or `failed`).

Without `--apply` none of the three commands writes anything. Running `add-model` or
`run-import` again changes nothing; `run-start` makes a new run each time, but refuses
while a matching run is still running (see below).

### 7. Add model weights

```bash
cp cellpose_organoid backend/uploads/          # on the host: the container sees uploads/
$SP add-model --file uploads/cellpose_organoid --name cellpose_organoid \
    --source-url https://example.org/organoid-model --licence CC-BY-4.0
$SP add-model --file uploads/cellpose_organoid --name cellpose_organoid \
    --source-url https://example.org/organoid-model --licence CC-BY-4.0 \
    --as you@example.org --apply
```

The weights go to `models/<sha256>_<name>`, next to a sidecar `models/<sha256>.json`
(format `imagehub-model/1`: `sha256`, `name`, `weights_path`, `size_bytes`,
`source_url`, `licence`, `added_by`, `added_at`). The sidecar is keyed on the sha256
alone, so a run finds a model from its sha256; it is written last, so a model counts as
present only when both files are there. The same bytes are never uploaded twice, under
any name: the second time prints `exists` with the first name. The name may hold
letters, digits, `.`, `_` and `-`; files over 64 MB (the bucket's limit) are refused.

**Models have no owner.** The bucket is private, but any admin or curator can start a
run with any model's sha256. Record the source and licence when you add it.

### 8. Start a run

```bash
$SP run-start --as you@example.org --model <sha256> --params params.json \
    --experiment "<name>" --ground-truth AA
$SP run-start --as you@example.org --model <sha256> --params params.json \
    --experiment "<name>" --ground-truth AA --apply
```

`--params` is a JSON object with the tool's parameters, stored as given. The selection
takes the same filters as `export` (`--list-filters` shows them) and the same scope as
the pages: a curator gets only their own images, an admin everyone's. `--max-images`
(default 500) caps it. `--tool` defaults to `cellpose`. `--ground-truth <annotator>`
puts that annotator's hand-made regions in the manifest, per image, so the tool can
score itself.

Images that are not on the disk are skipped with a warning, also when they are in the
bucket: the tool reads the zips. While a run with the same owner, model, parameters and
images is still running, a second one is refused; once it is `done` or `failed`, the
same run can be started again on purpose, for a reproducibility check.

The run folder is `backend/uploads/imagehub-runs/<run id>/` (in the container
`/app/backend/uploads/...`). The Flask container runs as root, so the folder is handed
to the owner of `uploads/`, and the tool on the host can write to it.

### The run folder: manifest.json

Format `imagehub-run/1`:

| Key | Holds |
|---|---|
| `format` | `"imagehub-run/1"` |
| `run_id` | The run's id; also the folder's name |
| `dataset`, `tool` | The dataset id and the tool, e.g. `"cellpose"` |
| `parameters` | The `--params` object |
| `weights` | `{"sha256", "file", "name"}`: `file` is the weights' file name in this folder |
| `ground_truth_label` | The `--ground-truth` annotator, or `null` |
| `nested_separator` | `"!/"`: a `source_member` with it is `<nested zip>!/<member>` |
| `images` | One entry per image: `image_id`, `source_zip` (relative to the disk, `/mnt/d` by default), `source_member`, `width`, `height`, and with ground truth also `ground_truth` |

`ground_truth` is the annotator's VIA regions exactly as stored: polygons, but also
ellipses, circles and rectangles, all in image pixels, all files of that annotator for
the image together; `null` when the annotator did not annotate that image. The tool
rasterizes them itself.

### The tool's answer: results.json

Format `imagehub-results/1`, written into the run folder:

| Key | Holds |
|---|---|
| `format` | `"imagehub-results/1"` |
| `run_id` | Must be the run folder's name |
| `status` | `"done"` (default) or `"failed"` |
| `error` | Optional text, for a failed run |
| `tool_version` | Text; needed for a done run |
| `code_commit` | Optional git commit of the tool's code; kept only when the run has none (the server's image has no git, so it usually has none) |
| `environment` | Optional object: Python, library versions, GPU, ... |
| `timings` | Optional object, e.g. `{"total_seconds": 12.5}` |
| `images` | Per image: `image_id`, `regions` (VIA polygon regions), `n_objects` (the number of regions), `mask_sha256` (of the tool's label mask, or `null`), and for a run with ground truth optionally `metrics` |
| `summary` | Optional, only for a run with ground truth: the metrics over all images, plus `n_images` |

`metrics` holds `precision`, `recall` and `f1` (numbers from 0 to 1, at IoU 0.5),
`n_true` and `n_pred` (whole numbers; `n_pred` must equal the number of regions) and
optionally `iou_threshold`, which must be `0.5`. They are checked for type and range
only, not against each other or the ground truth.

### 9. Import the results

```bash
$SP run-import uploads/imagehub-runs/<run id> --as you@example.org
$SP run-import uploads/imagehub-runs/<run id> --as you@example.org --apply
```

Nothing is written unless the whole file is right: every image must be one of the run's
images and appear once, every region a VIA polygon of at least 3 points, and so on; all
problems are listed together. With `--apply` each image's regions become one annotation
with source the run's tool, `annotator_label` `run-<first 8 characters of the run id>`,
`source_file` `run:<run id>` and the `run_id`; an image where the tool found nothing
gets an annotation without regions, so the run shows it was processed. The run then gets
its status, tool version, environment and `metrics`: the summary, the timings, per image
`n_objects`, `mask_sha256` and its metrics, and `missing_image_ids` for images the file
has no entry for. A closed run is left as it is.

The image page shows, for an annotation made by a run, the run, the model name, the
weights' sha256 (short; the full value on hover) and the parameters.

### Deleting a run

`DELETE /imagehub/api/runs/<id>` removes the run, the annotations it made and its run
folder. Hand-made annotations and the model weights stay. While the run is still
`running` it is refused (409): the tool may still be writing to the folder. Import its
results first; a run that will not finish is closed by importing a `results.json` with
status `failed`.

### Who owns a run

A run belongs to the `--as` user who started it, and so do the annotations it makes,
also when an admin imports the results. Only that user or an admin may import or delete
it. An admin's run on other users' images belongs to the admin, and so do its
annotations on those images.

### Example

Invented values throughout; ids and hashes are shortened with `…`. `params.json`:

```json
{"diameter": 30, "flow_threshold": 0.4, "cellprob_threshold": 0.0}
```

```text
$ $SP run-start --as you@example.org --model 3f9a0c4e…b71d --params params.json --experiment "Exp 12" --ground-truth AA --apply
skipped | VID7_C4_1_02d00h00m.tif | in the bucket only: the disk is not connected
started | 2 images | 1 skipped | model cellpose_organoid 3f9a0c4e51d2
run: 0b6e2f1a-7c3d-4e5f-9a8b-1c2d3e4f5a6b
folder: uploads/imagehub-runs/0b6e2f1a-7c3d-4e5f-9a8b-1c2d3e4f5a6b
```

`manifest.json`:

```json
{
  "format": "imagehub-run/1",
  "run_id": "0b6e2f1a-7c3d-4e5f-9a8b-1c2d3e4f5a6b",
  "dataset": "spheroid_example",
  "tool": "cellpose",
  "parameters": {"diameter": 30, "flow_threshold": 0.4, "cellprob_threshold": 0.0},
  "weights": {"sha256": "3f9a0c4e…b71d", "file": "cellpose_organoid", "name": "cellpose_organoid"},
  "ground_truth_label": "AA",
  "nested_separator": "!/",
  "images": [
    {"image_id": "5d1c…", "source_zip": "Exp 12.zip", "source_member": "Exp 12/VID7_C2_1_02d00h00m.tif",
     "width": 1408, "height": 1040,
     "ground_truth": [{"shape_attributes": {"name": "ellipse", "cx": 610, "cy": 498, "rx": 41, "ry": 37},
                       "region_attributes": {}}]},
    {"image_id": "8e4f…", "source_zip": "Exp 12.zip", "source_member": "Exp 12/VID7_C3_1_02d00h00m.tif",
     "width": 1408, "height": 1040, "ground_truth": null}
  ]
}
```

`results.json`, written by the tool:

```json
{
  "format": "imagehub-results/1",
  "run_id": "0b6e2f1a-7c3d-4e5f-9a8b-1c2d3e4f5a6b",
  "status": "done",
  "tool_version": "cellpose 3.1.1",
  "code_commit": "4b8d2e6f0a1c3e5a7c9e1b3d5f7a9c1e3b5d7f9a",
  "environment": {"python": "3.11.9", "torch": "2.5.1", "gpu": "none"},
  "timings": {"total_seconds": 41.2},
  "images": [
    {"image_id": "5d1c…", "n_objects": 1, "mask_sha256": "9c0e…",
     "regions": [{"shape_attributes": {"name": "polygon", "all_points_x": [572, 650, 648, 575],
                                       "all_points_y": [462, 465, 533, 530]}, "region_attributes": {}}],
     "metrics": {"precision": 1.0, "recall": 1.0, "f1": 1.0, "n_true": 1, "n_pred": 1}},
    {"image_id": "8e4f…", "n_objects": 0, "mask_sha256": "e3b0…", "regions": []}
  ],
  "summary": {"precision": 1.0, "recall": 1.0, "f1": 1.0, "n_true": 1, "n_pred": 1, "n_images": 1}
}
```

```text
$ $SP run-import uploads/imagehub-runs/0b6e2f1a-7c3d-4e5f-9a8b-1c2d3e4f5a6b --as you@example.org --apply
inserted | VID7_C2_1_02d00h00m.tif | 1 object | f1 1.000
inserted | VID7_C3_1_02d00h00m.tif | 0 objects
summary | precision 1.0, recall 1.0, f1 1.0, n_true 1, n_pred 1, n_images 1
imported | run 0b6e2f1a-7c3d-4e5f-9a8b-1c2d3e4f5a6b | done | 2 images | label run-0b6e2f1a
```

## Query

### Pages

`/imagehub/ui` has the filters and columns of the dataset's `ui` section, plus minimum
regions (one annotator must reach it), annotated only and in bucket. Click an image for
its annotations and sample row; an annotation made by a run also shows that run's model
and parameters. Thumbnails show only for images in the bucket.
`/imagehub/api/images` takes the same filters and returns JSON, with the image and
sample fields of each image.

### SQL

Query the tables in Supabase Studio or with `psql` in the database container; example
queries are in `imagehub_queries.md`. Both connect with full rights, so the web routes'
ownership rules do not apply there.

Versions before this one had a read-only role, `imagehub_ro`, and
`python -m plugins.imagehub.query`. `sql/002_drop_query_role.sql` removes that role with
its grants and policies at the next start; no data is touched. An
`IMAGEHUB_RO_PASSWORD` left in `backend/.env` is no longer read and can be removed.

### Tables

| Table | Holds |
|---|---|
| `_fd.imagehub_wells` | One row per sample row: `dataset`, its source position, `fields` (the config's fields) and `props` (all other sheet columns under their own header) |
| `_fd.imagehub_images` | One row per image file: `dataset`, `fields` (from the file name), `experiment`, `well_id`, `match_status`, `source_zip`, `source_member`, `storage_path` |
| `_fd.imagehub_annotations` | `image_id`, `annotator_label`, `regions`, `source_file`, `source_storage_path`, `run_id` (null for hand-made annotations) |
| `_fd.imagehub_legends` | Legend sheets, as documentation |
| `_fd.imagehub_exports` | Who exported what, and what was missing |
| `_fd.imagehub_runs` | One row per analysis run: `tool`, `tool_version`, `model_name`, `weights_sha256`, `weights_path`, `parameters`, `selection` (the filter and the image ids), `n_images`, `environment`, `code_commit`, `status`, `metrics`, `started_at`, `finished_at` |

**Legacy columns.** `imagehub_wells` and `imagehub_images` still have the typed columns
of the first dataset: `vid`, `vids`, `well`, `volgnummer`, `treatment_raw`,
`treatment_norm`, `concentration`, `concentration_unit`, `tissue`, `stimulation`,
`stimulation_norm` on wells; `vid`, `well`, `field`, `timepoint_minutes`, `channel`,
`channel_norm`, `variant` on images (`imagehub_images.experiment` is not legacy: it is
the image's group). No code reads or writes them: rows imported before `fields` existed
keep their old values there, newer rows leave them empty. Read `fields` instead.

They are kept on purpose: the migrations run at every start and never drop a column or
a table. They can be removed later, in a separate migration, after a backup of the
database; that migration must also take them out of `sql/001_schema.sql` (which
creates and indexes them) and `sql/003_dataset.sql` (which copies them into `fields`),
or those files fail at the next start.

## The export zip

| File | Content |
|---|---|
| `images/` | The original files, unchanged, per experiment. From the bucket if present, else from the disk |
| `annotations/` | VIA json per annotator, only for the selected images. File names start with the label, or `unknown` |
| `metadata.csv` | One row per image, with the fields of its sample row |
| `README.txt` | Every column, with its description from the config or the Legend sheet |
| `dashboard.html` | Charts and thumbnails. Opens by double-click, works offline |
| `MISSING.txt` | Only if files could not be read: which ones, and why |

`metadata.csv` follows `export.sections`. The database keeps the raw values; only in
the csv, per the config: values can be rewritten by steps (for example the lab's own
spelling), a column can be empty without another (`only_if`), headers that differ only
in spelling share a column unless both occur in one sheet (`merge`), and text of several
words in a value column moves to `well_note` (`notes`). Midnight dates are shortened to
`YYYY-MM-DD`.

Check what you share: `metadata.csv` contains every sheet column, including coded
patient numbers, genetics, blood counts and treatment history, unless the config lists
it in `export.exclude`. An excluded column (a sheet header or a configured column,
compared without case) is left out of `metadata.csv`, `README.txt` and the dashboard,
also as a note in `well_note`; the database keeps it. The config refuses an excluded
column that the dashboard is built around or that a filter uses, since the filter line
would show its value.

## Dashboard

One file with no external requests; a Content-Security-Policy blocks them. A dashboard
in an export has its data, thumbnails (about 256 px) and annotation shapes embedded.
Thumbnails of 16-bit images get the same contrast stretch as the previews; the Images
tab and `README.txt` say so, and a thumbnail's tooltip gives its values. A thumbnail's
caption is `dashboard.caption.title` (a column, or a pattern such as
`"{well} · site {site}"`) and the time point; there is no time slider without a time
column, and no channel selector for a group with one channel. If
the file would pass 20 MB, the thumbnails are left out and the export says so. **Open
file** also takes a `metadata.csv` or Excel file in that layout, without thumbnails.

| Tab | Shows |
|---|---|
| Overview | Counts per group, expected columns, missing values per column |
| Images | Thumbnails per sample row with a time slider and annotation layers |
| Time series | Any numeric column over time: the median per condition, with each sample row as a faint line behind it |
| Values per group | Any numeric column per group, one dot per sample row with the median |
| Image vs values | Any two numeric columns, one dot per sample row. Click a dot for its images |
| Annotation status | Annotated images and regions per group and annotator |

The page names a group with the word of `export.contents.group`, as `README.txt` does,
unless `dashboard.group_label` gives one: set it when `dashboard.group` is another
column than the export's folders, e.g. `group: compound` with `group_label: compound`
while the images are in one folder per plate.

A tab with nothing to show is left out: Time series without a time column or without a
numeric column that has values, Annotation status when no image has a region count.

The time series first shows a region count if there is one, else the first numeric
column that changes over time within a sample row (a dose repeated on every image does
not). To start with another column, name it in the config:

```yaml
dashboard:
  time_series:
    default: segmented_area_um2   # a column of export.sections
```

If a file has no values in that column, the usual order applies. A sample row with
several images at one time point counts once, with their mean. The axis shows the unit of
an extra image field (`images.extra_fields.<field>.unit`), or the one in the column's
`dashboard.units` column if all rows agree.

This tab shows readable column names: the `label` of an extra image field, else the
column's `description` in `export.sections` up to its first punctuation mark, else the
column's own name. So start a description with a short name: `"Treatment, normalised;
combinations separated by ';'"` shows as "Treatment".

Which columns the page treats specially comes from the config's `dashboard` section,
which the export puts in the page; the example config also renames two tabs to "Flow
endpoints" and "Image vs flow". A file opened by hand keeps the layout of the dashboard
it is opened in; on a page without one, every row is its own sample.

`regions_total` adds annotators together, so a region marked by two annotators counts
twice. Prefer one annotator's column. SheetJS is in `dashboard_assets/xlsx.full.min.js`.

## Roles

| Role | Can |
|---|---|
| admin | Everything |
| curator | Read everything; upload; export; delete what they own |
| accessor | Read everything |
| visualizer | Nothing: pages answer 403, though the sidebar link still shows |

There are no per-user grants or privacy roles: pseudonymisation happens before the data
arrive. Every mutation writes one row to `_fd.plugin_audit`; imports write one per run,
with counts.

## Links between images and sample rows

| `match_status` | Meaning |
|---|---|
| `matched` | The image's match keys (within its experiment, if the config has a `group_field`) found one sample row |
| `inferred` | A key was missing from the file name; the experiment has one value for it and is listed in `infer_single` |
| `unmatched` | No sample row found; the reason is in `catalog_report.csv` |
| `ambiguous` | Several sample rows fit, none picked |

## Tests

```bash
docker exec fairdatabase-flask pytest plugins/imagehub/tests -q
node plugins/imagehub/tests/dashboard_smoke.js    # on the host: the app image has no node
```

The database tests write synthetic rows under a temporary user and remove them
afterwards; run them on a separate test stack, not on a database with real data.
`test_golden.py` compares the whole pipeline on synthetic data with snapshots in
`tests/golden/`, so a change in output is always visible. `tests/leaf_discs.yaml` is a
second, invented dataset with nothing in common with spheroids (no wells, VIDs or
annotations; one key column); `test_leaf_db.py` runs it next to the spheroid example
in one database and checks that pages, filters, uploads and exports never mix them.
`test_folder_archives.py` and `test_folder_archives_db.py` read the leaf discs from a
folder: the config check, the catalog, upload, export and a folder that is gone.
`test_init.py` drafts configs from synthetic plates, leaf discs, zips, folders and
sheets. `test_extra_values.py`, `test_extra_catalog_db.py` and `test_extra_values_db.py` cover
extra image fields: the csv check, the import, the catalog keeping them, and the
pages, filters, sort and export showing them. `test_end_to_end.py` runs the
whole flow through the real commands. `test_runs_*.py` cover analysis runs: the table,
`add-model`, `run-start`, `run-import`, the delete route and the image page, with
random bytes as model weights. `dashboard_smoke.js` renders every tab without a
browser, so charts still need a look by eye.

## Layout

```
plugin.py             manifest: tables, buckets, roles, sidebar entry
config.py             loads and checks the dataset configs
rules.py              runs a config: value steps, file name parsing
routes.py             pages and API
cli.py                flask imagehub <command>
ingest.py             sample rows, catalog, upload, VIA import; zips and folders
draft.py              drafts a dataset config (flask imagehub init)
values.py             extra image values from a csv (import-values)
export.py             the export zip
runs.py               analysis runs: model weights, run folders, results
dashboard.py          builds dashboard.html from dashboard_assets/
helpers.py            pure functions: parsing, filters, display
datasets/             dataset configs; datasets/local/ is git-ignored
sql/                  idempotent migrations, applied at boot
templates/imagehub/   search page and detail page
imagehub_queries.md   example SQL
tests/                pytest and the dashboard smoke test
```

## Third-party code

The offline dashboard uses SheetJS 0.20.3 (Apache License 2.0), and nothing else in the plugin does. `dashboard_assets/xlsx.full.min.js` is the unmodified official build from https://cdn.sheetjs.com/xlsx-0.20.3/package/dist/xlsx.full.min.js. Its licence is in `dashboard_assets/LICENSE-SheetJS.txt`.

## Credits

The imagehub plugin was written by Bénine Brouwer (University of Amsterdam / Amsterdam UMC) as a plugin for FAIRDatabase. If you use it in a publication, please cite this repository and the FAIRDatabase paper (Dorst et al., Front. Cell. Infect. Microbiol., 2024, doi:10.3389/fcimb.2024.1384809).
