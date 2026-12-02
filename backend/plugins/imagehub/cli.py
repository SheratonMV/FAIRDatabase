"""CLI for the imagehub plugin: ``flask imagehub <command>``.

Commands get their connection the way a request does, so audit rows land in
``g.db`` and join the transaction of the change they record.
"""
import collections
import json
import os

import click
from flask import current_app, g

from kernel.audit import record

from . import config, ingest
from .draft import DraftError, build_draft, describe
from .export import ExportError, build_export
from .helpers import treatment_flags
from .ingest import (
    DISK_ROOT,
    actor_id,
    actor_scope,
    annotation_zip,
    derived_mappings,
    image_folders,
    import_via,
    load_match_index,
    match_image,
    propose_aliases,
    read_metadata,
    select_images,
    upload_image,
    upload_via_json,
    walk_images,
    write_catalog_reports,
    write_images,
    write_reports,
    write_wells,
)
from .rules import apply_steps
from . import runs
from . import values as extra_values

REPORT_DIR = "uploads/imagehub-reports"
# What import-via would do, in a dry run.
DRY_RUN_WORDS = {"inserted": "would insert", "updated": "would update"}
# Filters of the export command that every dataset has; the others come from ui.filters.
BUILTIN_FILTERS = {"min_regions": True, "annotated": False, "in_bucket": False}


def dataset_option(command):
    return click.option(
        "--dataset", "dataset_id", metavar="ID",
        help="Dataset config id. Default: IMAGEHUB_DATASET, or else the one config "
             "that is not an example.",
    )(command)


def _dataset(dataset_id):
    try:
        return config.get(dataset_id)
    except config.ConfigError as exc:
        raise click.ClickException(str(exc))


def _metadata_source(source, ds):
    if source:
        return source
    if "source" not in ds.metadata:
        raise click.UsageError(f"dataset {ds.id} has no metadata.source: give --source")
    return os.path.join(DISK_ROOT, ds.metadata["source"])


def _require_source(source):
    if not os.path.exists(source):
        raise click.ClickException(
            f"{source} not found. Is the disk connected? Mount it in WSL, then run: "
            "docker compose restart flask-app"
        )


def _print_sheets(data, ds):
    required = "/".join(ds.metadata["required"])
    separator = ds.metadata.get("workbook_group_separator")
    click.echo(f"workbook | sheet | cols | rows | no {required} | blank | notes")
    for s in data["sheets"]:
        notes = []
        if s["missing_core"]:
            notes.append("missing " + ",".join(s["missing_core"]))
        for key in sorted(s):
            if key.endswith("_with_data") or key.startswith("wells_without_"):
                notes.append(f"{key}={s[key]}")
        skipped = sum(v for k, v in s.items()
                      if k.startswith("skipped_no_") and not k.endswith("_with_data"))
        workbook = s["workbook"].split(separator)[0] if separator else s["workbook"]
        click.echo(
            f"{workbook} | {s['sheet']} | {s['columns']} | {s.get('wells', 0)} | "
            f"{skipped} | {s.get('skipped_blank', 0)} | {'; '.join(notes)}"
        )
    click.echo(
        f"TOTAL rows={len(data['wells'])} legends={len(data['legends'])} "
        f"skipped={len(data['report'])}"
    )


def _print_mappings(data, ds=None):
    """Per derived field, the raw values that cleaning changes or flags.

    Values that only lose surrounding spaces or are split as written are counted,
    not listed: a VID list would otherwise fill the screen.
    """
    ds = ds or config.get(data["dataset"])
    derived = ds.metadata.get("derived") or {}
    for field, mapping in derived_mappings(data["wells"], ds).items():
        # Only the splitting steps: what the value looks like "as written".
        splitting = [
            step for step in derived[field]["steps"]
            if step in ("strip", "drop_empty") or (isinstance(step, dict) and "split" in step)
        ]
        flags = treatment_flags({t for norm, _ in mapping.values() for t in norm})
        plain = 0
        click.echo(f"\n{field}: raw | cleaned | rows | flag")
        for raw, (norm, count) in sorted(
            mapping.items(), key=lambda kv: str(kv[0]).strip().lower()
        ):
            flag = "; ".join(f"{t}: {flags[t]}" for t in norm if t in flags)
            if norm == apply_steps(raw, splitting) and not flag:
                plain += 1
                continue
            click.echo(f"{raw!r} | {' + '.join(norm)} | {count} | {flag}")
        click.echo(f"({plain} values kept as written)")


def _print_catalog(images):
    totals = collections.Counter(i["match_status"] for i in images)
    click.echo(f"TOTAL images={len(images)} {dict(totals)}")
    click.echo("\nby reason: " + repr(dict(collections.Counter(
        i["match_reason"] for i in images if i["match_reason"]
    ))))
    groups = collections.defaultdict(collections.Counter)
    for i in images:
        groups[(i["source_zip"], i["folder"] or "")][i["match_status"]] += 1
        if i["match_reason"]:
            groups[(i["source_zip"], i["folder"] or "")][i["match_reason"]] += 1
    click.echo("\nfolders that are not fully matched: zip | folder | counts")
    for (zip_name, folder), counts in sorted(groups.items()):
        if counts["unmatched"] or counts["ambiguous"]:
            click.echo(f"{zip_name[:12]} | {folder} | {dict(counts)}")


def register(routes):
    @routes.cli.command("import-metadata")
    @dataset_option
    @click.option("--source", help="xlsx, csv, folder or zip. Default: the config's metadata.source on the disk.")
    @click.option("--as", "email", help="Admin or curator email; needed with --apply.")
    @click.option("--apply", is_flag=True,
                  help="Write to the database. Without it nothing is written.")
    def import_metadata(dataset_id, source, email, apply):
        """Import the sample rows of the sheets (dry run unless --apply)."""
        ds = _dataset(dataset_id)
        source = _metadata_source(source, ds)
        _require_source(source)
        data = read_metadata(source, dataset=ds)
        _print_sheets(data, ds)
        _print_mappings(data, ds)
        if not apply:
            click.echo("\nDRY RUN: nothing written. Use --apply --as <email> to import.")
            return
        if not email:
            raise click.UsageError("--apply needs --as <email>")
        with current_app.test_request_context("/"):
            current_app.preprocess_request()
            with g.db.cursor() as cur:
                owner = actor_id(cur, email)
                status, counts = write_wells(cur, data, owner)
            g.db.commit()
        paths = write_reports(REPORT_DIR, data, status, dataset=ds)
        click.echo(f"\nAPPLIED: {dict(counts)}. Reports: {', '.join(paths)}")

    @routes.cli.command("propose-aliases")
    @dataset_option
    @click.option("--source", help="Default: the config's metadata.source on the disk.")
    def propose_aliases_command(dataset_id, source):
        """Compare image folders on the disk with the groups in the sheets."""
        ds = _dataset(dataset_id)
        source = _metadata_source(source, ds)
        _require_source(source)
        results, unused = propose_aliases(read_metadata(source, dataset=ds)["wells"],
                                          image_folders(DISK_ROOT, dataset=ds), dataset=ds)
        keys = [k["image"] for k in (ds.images.get("match") or {}).get("keys") or ()]
        click.echo(f"kind | zip | folder | experiment | images | ({', '.join(keys)}) in that "
                   f"experiment | {keys[0] if keys else 'first key'} values")
        for r in sorted(results, key=lambda r: (r["kind"] == "exact", r["zip"], r["folder"])):
            click.echo(
                f"{r['kind']} | {r['zip'][:12]} | {r['folder']} | {r['experiment']} | "
                f"{r['images']} | {r['matched']} | {','.join(r['first_values'])}"
            )
        click.echo("\nexperiments with no image folder: " + repr(unused))

    @routes.cli.command("catalog")
    @dataset_option
    @click.option("--as", "email",
                  help="Admin or curator email: whose images, linked to their own sample rows; "
                       "needed with --apply.")
    @click.option("--apply", is_flag=True,
                  help="Write to the database. Without it nothing is written.")
    def catalog(dataset_id, email, apply):
        """List the zips and link images to sample rows. Extracts nothing."""
        ds = _dataset(dataset_id)
        if apply and not email:
            raise click.UsageError("--apply needs --as <email>")
        walked = walk_images(DISK_ROOT, dataset=ds)
        if not walked["images"]:
            _require_source(os.path.join(DISK_ROOT, annotation_zip(ds) or ""))
        with current_app.test_request_context("/"):
            current_app.preprocess_request()
            with g.db.cursor() as cur:
                try:
                    owner = actor_id(cur, email) if email else None
                except ValueError as exc:
                    raise click.ClickException(str(exc))
                if not owner:
                    click.echo("note: without --as the images are matched against every "
                               "user's sample rows; --apply matches only the --as user's.")
                index = load_match_index(cur, dataset=ds, owner_id=owner)
                images = [match_image(i, index, dataset=ds) for i in walked["images"]]
                _print_catalog(images)
                click.echo(
                    f"\nnot parsed={len(walked['unparsed'])} "
                    f"nested not opened={len(walked['nested'])} "
                    f"zips missing={walked['missing_zips']}"
                )
                status, counts = {}, {}
                if apply:
                    status, counts = write_images(cur, images, owner, keep=ds.extra_fields)
                paths, without = write_catalog_reports(REPORT_DIR, walked, images, status, cur,
                                                       dataset=ds, owner_id=owner)
            g.db.commit()
        click.echo(f"sample rows without images={len(without)} " + repr(dict(
            collections.Counter(w[-1] for w in without)
        )))
        click.echo(("APPLIED: " + repr(dict(counts))) if apply
                   else "DRY RUN: nothing written to the database.")
        click.echo("Reports: " + ", ".join(paths.values()))

    @routes.cli.command("import-values")
    @dataset_option
    @click.option("--source", required=True, type=click.Path(dir_okay=False),
                  help="csv: source_zip, source_member and one column per extra field.")
    @click.option("--as", "email", help="Admin or curator email: whose images; needed with --apply.")
    @click.option("--apply", is_flag=True,
                  help="Write to the database. Without it nothing is written.")
    @click.option("--backup-done", is_flag=True,
                  help="Confirms a database backup was made; needed with --apply.")
    def import_values(dataset_id, source, email, apply, backup_done):
        """Set extra image fields (images.extra_fields) from a csv. Prints counts only."""
        ds = _dataset(dataset_id)
        if apply and not email:
            raise click.UsageError("--apply needs --as <email>")
        if apply and not backup_done:
            raise click.UsageError("--apply needs --backup-done: make a database backup first")
        if not os.path.isfile(source):
            raise click.ClickException(f"no file {source}")
        with open(source, encoding="utf-8-sig", newline="") as fh:
            try:
                values, columns, problems = extra_values.read_values(fh, ds.extra_fields)
            except extra_values.ValuesError as exc:
                raise click.ClickException(f"{os.path.basename(source)}: {exc}")
        click.echo(f"dataset={ds.id}  source={os.path.basename(source)}  fields={', '.join(columns)}")
        click.echo(f"csv rows usable={len(values)}  rows with a problem={len(problems)}")
        for line, reason in problems[:20]:
            click.echo(f"  line {line}: {reason}")
        if not email:
            click.echo("DRY RUN: give --as <email> to compare with that user's images.")
            return
        with current_app.test_request_context("/"):
            current_app.preprocess_request()
            with g.db.cursor() as cur:
                try:
                    owner = actor_id(cur, email)
                except ValueError as exc:
                    raise click.ClickException(str(exc))
                images = extra_values.own_images(cur, owner, ds.id, columns)
                plan = extra_values.plan_values(values, images, columns)
                counts = plan["counts"]
                other = extra_values.other_owner_count(
                    cur, owner, ds.id, [k for k in values if k not in images])
                click.echo(f"joined to your images={counts['joined']}  "
                           f"not in your catalog={counts['not_in_own_catalog']} "
                           f"(of which another owner's image={other})")
                for name, c in counts["fields"].items():
                    click.echo(f"  {name}: set={c['set']} changed={c['changed']} "
                               f"removed={c['removed']} unchanged={c['unchanged']}")
                click.echo(f"images to write={counts['images_to_write']}")
                if not apply:
                    g.db.rollback()
                    click.echo("DRY RUN: nothing written to the database.")
                    return
                if problems:
                    raise click.ClickException("rows with a problem: fix the csv first")
                written = extra_values.write_values(cur, owner, ds.id, plan["updates"])
                record("imagehub_images", actor=owner, action="import_values", after={
                    "dataset": ds.id, "source": os.path.basename(source), "fields": columns,
                    "written": written, "joined": counts["joined"],
                    "not_in_own_catalog": counts["not_in_own_catalog"],
                    "per_field": counts["fields"],
                })
            g.db.commit()
        click.echo(f"APPLIED: images written={written}")

    @routes.cli.command("upload")
    @dataset_option
    @click.option("--as", "email", required=True)
    @click.option("--name", help="Exact file name.")
    @click.option("--group", "--experiment", "group", help="The image's group (experiment).")
    @click.option("--field", "fields", multiple=True, metavar="NAME=VALUE",
                  help="An image field from the file name; repeat for more.")
    @click.option("--source-zip")
    @click.option("--annotated", is_flag=True, help="Only images with annotations.")
    @click.option("--limit", default=50, show_default=True)
    def upload(dataset_id, email, name, group, fields, source_zip, annotated, limit):
        """Upload a selection to the bucket. Already uploaded files are skipped."""
        ds = _dataset(dataset_id)
        wanted = _image_fields(fields, ds)
        with current_app.test_request_context("/"):
            current_app.preprocess_request()
            with g.db.cursor() as cur:
                owner = actor_id(cur, email)
                try:
                    images = select_images(
                        cur, name=name, experiment=group, fields=wanted,
                        source_zip=source_zip, annotated=annotated, limit=limit,
                        dataset=ds.id,
                    )
                except ValueError as exc:
                    raise click.UsageError(str(exc))
                results = collections.Counter()
                for image in images:
                    if not image["storage_path"]:
                        _require_source(os.path.join(DISK_ROOT, image["source_zip"]))
                    outcome = upload_image(cur, image)
                    results[outcome] += 1
                    click.echo(f"{outcome} | {image['original_name']} | {image['id']}")
                    g.db.commit()
                record("imagehub_images", actor=owner, action="upload", after=dict(results))
            g.db.commit()
        click.echo(f"DONE: {dict(results)}")

    @routes.cli.command("import-via")
    @dataset_option
    @click.option("--as", "email", required=True)
    @click.option("--zip", "source_zip",
                  help="Zip with the json. Default: the dataset's annotation zip.")
    @click.option("--member", required=True, help="Path of the json inside the zip.")
    @click.option("--only", help="Import one image file name only.")
    @click.option("--upload-json", is_flag=True,
                  help="Also put the original json in the bucket, unchanged (with --apply).")
    @click.option("--apply", is_flag=True,
                  help="Write to the database. Without it nothing is written.")
    def import_via_command(dataset_id, email, source_zip, member, only, upload_json, apply):
        """Link the regions of a VIA json to the --as user's catalogued images.

        The annotator comes from the file name by the dataset's annotator_pattern
        (with the example config, set_AA.json is AA); a file with
        no known suffix is 'unknown'. Without --apply it only reports what it
        would do.
        """
        ds = _dataset(dataset_id)
        source_zip = source_zip or annotation_zip(ds)
        if not source_zip:
            raise click.UsageError("this dataset has no annotation zip: give --zip")
        _require_source(os.path.join(DISK_ROOT, source_zip))
        with current_app.test_request_context("/"):
            current_app.preprocess_request()
            with g.db.cursor() as cur:
                try:
                    owner = actor_id(cur, email)
                except ValueError as exc:
                    raise click.ClickException(str(exc))
                report = import_via(cur, source_zip, member, owner, only=only, dataset=ds)
                if upload_json and apply:
                    path = upload_via_json(cur, source_zip, member, owner, dataset=ds)
                    record("imagehub_annotations", actor=owner, action="upload_json",
                           after={"storage_path": path})
                    click.echo(f"json in bucket: {path}")
            if apply:
                g.db.commit()
            else:
                g.db.rollback()
        if not apply:
            report = [(filename, DRY_RUN_WORDS.get(status, status)) for filename, status in report]
        for filename, status in report:
            click.echo(f"{status} | {filename}")
        click.echo("counts: " + ", ".join(
            f"{status} {n}" for status, n in sorted(collections.Counter(s for _, s in report).items())))
        if not apply:
            click.echo("DRY RUN: nothing written. Use --apply to import"
                       + (" and to put the json in the bucket." if upload_json else "."))

    @routes.cli.command("export", context_settings={
        "ignore_unknown_options": True, "allow_extra_args": True,
    })
    @dataset_option
    @click.option("--as", "email", required=True)
    @click.option("--min-regions", "min_regions", help="At least this many regions from one annotator.")
    @click.option("--annotated", is_flag=True)
    @click.option("--in-bucket", "in_bucket", is_flag=True)
    @click.option("--max-images", default=2000, show_default=True)
    @click.option("--list-filters", is_flag=True, help="Show the dataset's filters and stop.")
    @click.pass_context
    def export(ctx, dataset_id, email, max_images, list_filters, **builtin):
        """Build one export zip from a filter, same as the Export button.

        As on the page, a curator exports only their own images and sample rows;
        an admin exports everyone's.

        The dataset's ui.filters add their own options, by query parameter:
        a parameter from_day is --from-day. See them with --list-filters.
        """
        ds = _dataset(dataset_id)
        params = filter_params(ds)
        if list_filters:
            for param, label in params.items():
                click.echo(f"--{param.replace('_', '-')} | {label}")
            return
        filters = {k: ("1" if v is True else v) for k, v in builtin.items() if v}
        filters.update(_parse_filters(ctx.args, params))
        filters["dataset"] = ds.id
        with current_app.test_request_context("/"):
            current_app.preprocess_request()
            with g.db.cursor() as cur:
                try:
                    user_id, scope = actor_scope(cur, email)
                    result = build_export(
                        cur, filters, user_id, max_images=max_images, only_owner=scope,
                    )
                except (ExportError, ValueError) as exc:
                    raise click.ClickException(str(exc))
            g.db.commit()
        click.echo(
            f"{result['n_files']} files, {result['size_bytes'] / 1048576:.1f} MB, "
            f"{result['n_missing']} missing: {result['path']}"
        )
        if result["dashboard_note"]:
            click.echo(result["dashboard_note"])

    @routes.cli.command("init")
    @click.option("--dataset", "dataset_id", required=True, metavar="ID",
                  help="Id of the new dataset: a lower-case letter, then letters, digits or _.")
    @click.option("--images", required=True,
                  help="Zip or folder of images on the data disk: relative to it, or a full path.")
    @click.option("--sheet", required=True, help="Sample sheet (.xlsx or .csv) on the data disk.")
    @click.option("--sheet-name", help="Sheet of the workbook to read. Default: the first with rows.")
    @click.option("--write", is_flag=True, help="Save the draft to datasets/local/<ID>.yaml.")
    @click.option("--force", is_flag=True, help="With --write: replace a file that is there.")
    def init(dataset_id, images, sheet, sheet_name, write, force):
        """Draft a dataset config from a sample sheet and image file names.

        Finds the sheet column whose values are in the file names, writes the
        file name pattern and suggests filters. Prints the draft and what it
        would match; changes nothing unless --write.
        """
        try:
            result = build_draft(dataset_id, images, sheet, ingest.DISK_ROOT, sheet_name)
        except DraftError as exc:
            raise click.ClickException(str(exc))
        target = os.path.join(config.DATASET_DIRS[1], f"{dataset_id}.yaml")
        shipped = config.load_dir(config.DATASET_DIRS[0])
        if write and dataset_id in shipped:
            raise click.ClickException(f"{dataset_id!r} is the id of a shipped example "
                                       f"({shipped[dataset_id].source}); choose another id")
        if write and os.path.exists(target) and not force:
            raise click.ClickException(f"{target} is already there; add --force to replace it")
        if not write:
            click.echo(result.yaml)
        click.echo("\n".join(describe(result.summary)))
        if write:
            os.makedirs(config.DATASET_DIRS[1], exist_ok=True)
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(result.yaml)
            click.echo(f"\nSaved to {target}. Check it, then run: "
                       f"flask imagehub import-metadata --dataset {dataset_id}")
        else:
            click.echo("\nNothing saved. Add --write to save the draft to "
                       f"datasets/local/{dataset_id}.yaml.")

    @routes.cli.command("add-model")
    @click.option("--file", "path", required=True, type=click.Path(exists=True, dir_okay=False),
                  help="The weight file, as the server sees it (e.g. under uploads/).")
    @click.option("--name", required=True,
                  help="Short name, e.g. cellpose_organoid; part of the bucket key.")
    @click.option("--source-url", help="Where the weights come from.")
    @click.option("--licence", help="The licence of the weights, as stated by the source.")
    @click.option("--as", "email", help="Admin or curator email; needed with --apply.")
    @click.option("--apply", is_flag=True,
                  help="Upload to the bucket. Without it nothing is written.")
    def add_model(path, name, source_url, licence, email, apply):
        """Put model weights in the bucket imagehub-models, by sha256.

        Weights already there (same sha256) are not uploaded again, under any
        name. Prints the sha256: run-start takes it as --model.
        """
        if apply and not email:
            raise click.UsageError("--apply needs --as <email>")
        with open(path, "rb") as fh:
            content = fh.read()
        with current_app.test_request_context("/"):
            current_app.preprocess_request()
            with g.db.cursor() as cur:
                owner = actor_id(cur, email) if email else None
                try:
                    result = runs.add_model(content, name, source_url=source_url,
                                            licence=licence, actor=owner, apply=apply)
                except runs.RunError as exc:
                    raise click.ClickException(str(exc))
                if result["status"] == "added":
                    record("imagehub_models", actor=owner, action="add", after={
                        k: result[k] for k in ("sha256", "name", "weights_path", "size_bytes")
                    })
            g.db.commit()
        click.echo(f"{result['status']} | {result['name']} | {result['size_bytes']} bytes")
        click.echo(f"weights: {result['weights_path']}")
        click.echo(f"sha256: {result['sha256']}")
        if result["status"] == "would add":
            click.echo("DRY RUN: nothing uploaded.")

    @routes.cli.command("run-start", context_settings={
        "ignore_unknown_options": True, "allow_extra_args": True,
    })
    @dataset_option
    @click.option("--as", "email", required=True, help="Admin or curator email: the run's owner.")
    @click.option("--model", "sha256", required=True, help="sha256 of weights from add-model.")
    @click.option("--params", "params_path", required=True,
                  type=click.Path(exists=True, dir_okay=False),
                  help="JSON file with the tool's parameters (an object).")
    @click.option("--tool", default="cellpose", show_default=True)
    @click.option("--ground-truth", "ground_truth_label", metavar="ANNOTATOR",
                  help="Put this annotator's regions in the manifest, per image.")
    @click.option("--min-regions", "min_regions", help="At least this many regions from one annotator.")
    @click.option("--annotated", is_flag=True)
    @click.option("--in-bucket", "in_bucket", is_flag=True)
    @click.option("--max-images", default=runs.MAX_RUN_IMAGES, show_default=True)
    @click.option("--list-filters", is_flag=True, help="Show the dataset's filters and stop.")
    @click.option("--apply", is_flag=True,
                  help="Record the run and write its folder. Without it nothing is written.")
    @click.pass_context
    def run_start(ctx, dataset_id, email, sha256, params_path, tool, ground_truth_label,
                  max_images, list_filters, apply, **builtin):
        """Start an analysis run on a selection: the same filters as export.

        Writes uploads/imagehub-runs/<run id>/ with manifest.json and a copy of
        the weights, for a tool outside FAIRDatabase to run on. Images that are
        not on the disk are skipped with a warning. A run with the same model,
        parameters and images is refused while it is still running.
        """
        ds = _dataset(dataset_id)
        params = filter_params(ds)
        if list_filters:
            for param, label in params.items():
                click.echo(f"--{param.replace('_', '-')} | {label}")
            return
        filters = {k: ("1" if v is True else v) for k, v in builtin.items() if v}
        filters.update(_parse_filters(ctx.args, params))
        try:
            with open(params_path, encoding="utf-8") as fh:
                parameters = json.load(fh)
        except ValueError as exc:
            raise click.ClickException(f"{params_path} is not JSON: {exc}")
        with current_app.test_request_context("/"):
            current_app.preprocess_request()
            try:
                with g.db.cursor() as cur:
                    owner = actor_id(cur, email)
                    sidecar = runs.find_model(sha256)
                    if sidecar is None:
                        raise runs.RunError(f"no model with sha256 {sha256}: add it with add-model")
                    result = runs.start_run(
                        cur, ds, filters, owner, sidecar, parameters, tool=tool,
                        ground_truth_label=ground_truth_label, max_images=max_images,
                        apply=apply,
                    )
                    if apply:
                        record("imagehub_runs", actor=owner, action="start", after={
                            "id": result["run_id"], "dataset": ds.id, "tool": tool,
                            "weights_sha256": sha256, "n_images": len(result["image_ids"]),
                        })
            except runs.RunError as exc:
                g.db.rollback()
                raise click.ClickException(str(exc))
            g.db.commit()
        for skipped in result["skipped"]:
            click.echo(f"skipped | {skipped['original_name']} | {skipped['reason']}")
        click.echo(f"{result['status']} | {count(len(result['image_ids']), 'image')} | "
                   f"{len(result['skipped'])} skipped | model {sidecar['name']} {sha256[:12]}")
        if apply:
            click.echo(f"run: {result['run_id']}")
            click.echo(f"folder: {result['folder']}")
        else:
            if result.get("duplicate_of"):
                click.echo(f"note: run {result['duplicate_of']} with this model, these "
                           "parameters and these images is still running; --apply will refuse.")
            click.echo("DRY RUN: nothing written.")

    @routes.cli.command("run-import")
    @click.argument("folder", type=click.Path(exists=True, file_okay=False))
    @click.option("--as", "email", required=True,
                  help="The run's owner, or an admin.")
    @click.option("--apply", is_flag=True,
                  help="Write the annotations and close the run. Without it nothing is written.")
    def run_import(folder, email, apply):
        """Read FOLDER/results.json of a run and close the run.

        Every image must belong to the run, and the file must follow the format
        imagehub-results/1 (see the README); otherwise nothing is written. The
        regions become annotations labelled run-<first 8 of the run id>, owned by
        the run's owner. A closed run is left as it is.
        """
        with current_app.test_request_context("/"):
            current_app.preprocess_request()
            try:
                with g.db.cursor() as cur:
                    actor = actor_id(cur, email)
                    result = runs.import_results(cur, folder, actor, apply=apply)
                    names = {}
                    if result["rows"]:
                        cur.execute(
                            "SELECT id, original_name FROM _fd.imagehub_images "
                            "WHERE id = ANY(%s::uuid[])", ([r[0] for r in result["rows"]],))
                        names = {str(i): n for i, n in cur.fetchall()}
                    if result["status"] == "imported":
                        record("imagehub_runs", actor=actor, action="import", after={
                            "id": result["run"]["id"], "status": result["run_status"],
                            **collections.Counter(r[2] for r in result["rows"]),
                        })
            except runs.RunError as exc:
                g.db.rollback()
                raise click.ClickException(str(exc))
            g.db.commit()
        run = result["run"]
        if result["status"] == "closed already":
            click.echo(f"run {run['id']} is {run['status']} already "
                       f"(closed {run['finished_at']:%Y-%m-%d %H:%M}); nothing to do.")
            return
        per_image = result["metrics"]["images"]
        for image_id, n_objects, status in result["rows"]:
            scores = (per_image[image_id].get("metrics") or {})
            f1 = f" | f1 {scores['f1']:.3f}" if "f1" in scores else ""
            click.echo(f"{status} | {names.get(image_id, image_id)} | "
                       f"{count(n_objects, 'object')}{f1}")
        for image_id in result["missing"]:
            click.echo(f"no result | {image_id}")
        summary = result["metrics"].get("summary")
        if summary:
            click.echo("summary | " + ", ".join(f"{k} {v}" for k, v in summary.items()))
        label = runs.run_label(run["id"])
        click.echo(f"{result['status']} | run {run['id']} | {result['run_status']} | "
                   f"{count(len(result['rows']), 'image')} | label {label}")
        if not apply:
            click.echo("DRY RUN: nothing written.")


def count(n, word):
    """``1 image``, ``2 images``, ``0 images``."""
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def filter_params(ds):
    """``{query parameter: label}`` of the dataset's filters, in config order."""
    params = {}
    for f in ds.ui.get("filters") or ():
        label = f.get("label", f["field"])
        if f["type"] == "range":
            params.update(zip(f["params"], f.get("labels") or (f"{label} from", f"{label} to")))
        else:
            params[f["param"]] = label
    return params


def _parse_filters(args, params):
    """``--name value`` pairs from the extra command line, for the dataset's filters."""
    filters, rest = {}, list(args)
    while rest:
        option = rest.pop(0)
        param = option[2:].replace("-", "_") if option.startswith("--") else None
        if "=" in (param or ""):
            param, value = param.split("=", 1)
            rest.insert(0, value)
        if param not in params:
            raise click.UsageError(
                f"unknown option {option}; this dataset's filters: "
                + ", ".join(f"--{p.replace('_', '-')}" for p in params)
            )
        if not rest:
            raise click.UsageError(f"{option} needs a value")
        filters[param] = rest.pop(0)
    return filters


def _image_fields(pairs, ds):
    """``NAME=VALUE`` texts as image fields; whole-number fields become numbers."""
    names = ds.image_fields
    fields = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or name not in names:
            raise click.UsageError(
                f"--field {pair}: use NAME=VALUE with an image field: {', '.join(sorted(names))}")
        if name in ds.int_fields:
            try:
                value = int(value)
            except ValueError:
                raise click.UsageError(f"--field {pair}: {name} is a whole number")
        elif name in ds.float_fields:
            try:
                value = float(value)
            except ValueError:
                raise click.UsageError(f"--field {pair}: {name} is a number")
        fields[name] = value
    return fields
