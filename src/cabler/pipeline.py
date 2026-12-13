"""Command line for the acquisition pipeline.

Usage: python -m cabler.pipeline list
       python -m cabler.pipeline register {dev,staging,production}
       python -m cabler.pipeline check {dev,staging,production} [SOURCE ...] [--json]
       python -m cabler.pipeline fetch {dev,staging,production} SOURCE ... [--yes] [--force]
       python -m cabler.pipeline load {dev,staging,production} SOURCE ...
       python -m cabler.pipeline diff {dev,staging,production} SOURCE ...
       python -m cabler.pipeline apply {dev,staging,production} SOURCE ...
       python -m cabler.pipeline tiles {dev,staging,production} SOURCE
           [--yes] [--limit N] [--workers N] [--verify]
       python -m cabler.pipeline catalogue {dev,staging,production} SOURCE ...
       python -m cabler.pipeline validate {dev,staging,production} SOURCE ...
       python -m cabler.pipeline review {dev,staging,production} SOURCE
           [--suggestion S] [--limit N]
       python -m cabler.pipeline core {dev,staging,production}
       python -m cabler.pipeline queue {dev,staging,production} [--tier T] [--limit N]
       python -m cabler.pipeline decide {dev,staging,production} SOURCE LAYER KEY DECISION
           --reason TEXT --reviewer NAME
       python -m cabler.pipeline evaluate {dev,staging,production}
       python -m cabler.pipeline places {dev,staging,production}
       python -m cabler.pipeline windcore {dev,staging,production}
       python -m cabler.pipeline exitcheck {dev,staging,production} [--fast] [--no-files]
       python -m cabler.pipeline dictionary {dev,staging,production} [--check]
       python -m cabler.pipeline sites {dev,staging,production} [--list]
       python -m cabler.pipeline site-decide {dev,staging,production} PROFILE KEY DECISION
           --reason TEXT --reviewer NAME
       python -m cabler.pipeline site-package {dev,staging,production} PROFILE
       python -m cabler.pipeline cost {dev,staging,production} AREA [--workers N]
       python -m cabler.pipeline cost-report {dev,staging,production} [--limit N]
       python -m cabler.pipeline route {dev,staging,production} UNIT_KEY
           [--res 25,10,2,hybrid] [--workers N]
       python -m cabler.pipeline route-study {dev,staging,production} PROFILE [--workers N]
           [--sensitivity | --fine]
       python -m cabler.pipeline benchmark-export {dev,staging,production} PROFILE
       python -m cabler.pipeline benchmark-import {dev,staging,production} PROFILE
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import psycopg
import rasterio.errors

from cabler import (
    apply,
    benchmark,
    checks,
    core,
    costsurface,
    db,
    dictionary,
    diff,
    evaluate,
    fetch,
    layercheck,
    load,
    places,
    remote,
    routes,
    sitepack,
    sites,
    sources,
    terrain,
    tiles,
    validate,
    windcore,
)
from cabler.apply import ApplyError
from cabler.core import CoreError
from cabler.diff import DiffError
from cabler.envgen import NAMES
from cabler.geotiff import GeoTiffError
from cabler.load import LoadError
from cabler.remote import RemoteError
from cabler.sources import SourceSpec
from cabler.terrain import CatalogueError
from cabler.tilefiles import TileError, TileFiles
from cabler.tiles import TilesError
from cabler.validate import ValidateError


def _select(specs: dict[str, SourceSpec], wanted: list[str]) -> list[SourceSpec]:
    if not wanted:
        return list(specs.values())
    unknown = [w for w in wanted if w not in specs]
    if unknown:
        known = ", ".join(sorted(specs))
        raise SystemExit(f"unknown source(s): {', '.join(unknown)}; known sources: {known}")
    return [specs[w] for w in wanted]


def _require_registered(
    conn: psycopg.Connection[Any], selected: list[SourceSpec], env: str
) -> None:
    ids = [spec.source_id for spec in selected]
    rows = conn.execute("SELECT source_id FROM meta.source WHERE source_id = ANY(%s)", (ids,))
    missing = sorted(set(ids) - {row[0] for row in rows.fetchall()})
    if missing:
        raise SystemExit(
            f"not registered in {env}: {', '.join(missing)}. "
            f"Run: python -m cabler.pipeline register {env}"
        )


def _describe(result: checks.CheckResult) -> str:
    state = result.remote
    modified = state.last_modified.isoformat() if state.last_modified else "-"
    return (
        f"{result.source_id:<18} {result.outcome:<13} etag={state.etag or '-'}  "
        f"modified={modified}  size={state.content_length or '-'}"
    )


def _own_downloads(selected: list[SourceSpec]) -> list[SourceSpec]:
    """The selected sources that download for themselves; the others are named and left out."""
    for spec in selected:
        if spec.shares is not None:
            print(f"{spec.source_id:<18} shares the files of {spec.shares}; fetch that source")
    return [spec for spec in selected if spec.shares is None]


def _run_checks(env: str, selected: list[SourceSpec], as_json: bool) -> int:
    results: list[checks.CheckResult] = []
    selected = _own_downloads(selected) if not as_json else [s for s in selected if not s.shares]
    failures = 0
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        conn.autocommit = True
        _require_registered(conn, selected, env)
        with remote.make_client() as client:
            for spec in selected:
                try:
                    result = checks.check_source(conn, client, spec)
                except RemoteError as exc:
                    failures += 1
                    print(f"ERROR {spec.source_id}: {exc}", file=sys.stderr)
                    continue
                results.append(result)
                if not as_json:
                    print(_describe(result))
    if as_json:
        print(json.dumps([r.to_json() for r in results], indent=2))
    return 1 if failures else 0


def _human(size: int | None) -> str:
    if size is None:
        return "unknown size"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{size} B"
        value /= 1000
    return f"{size} B"


def _run_fetch(env: str, selected: list[SourceSpec], *, yes: bool, force: bool) -> int:
    failures = 0
    selected = _own_downloads(selected)
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        conn.autocommit = True
        _require_registered(conn, selected, env)
        with remote.make_client() as client:
            for spec in selected:
                try:
                    if not yes:
                        plan = checks.check_source(conn, client, spec)
                        wanted = force or plan.outcome != "unchanged"
                        action = "would download" if wanted else "up to date, nothing to download"
                        size = _human(plan.remote.content_length)
                        print(f"{spec.source_id:<18} {action} ({size}) from {plan.remote.url}")
                        continue
                    result = fetch.fetch_source(conn, client, spec, fetch.raw_dir(env), force=force)
                except RemoteError as exc:
                    failures += 1
                    print(f"ERROR {spec.source_id}: {exc}", file=sys.stderr)
                    continue
                where = result.path or "-"
                shown = "up to date" if result.status == "skipped" else _human(result.size)
                print(
                    f"{result.status:<10} {spec.source_id:<18} {shown}  "
                    f"sha256={(result.sha256 or '-')[:12]}  {where}"
                )
    if not yes and not failures:
        print("Nothing was downloaded. Add --yes to download for real.")
    return 1 if failures else 0


def _run_load(
    env: str, selected: list[SourceSpec], everything: dict[str, SourceSpec] | None = None
) -> int:
    failures = 0
    everything = everything or {spec.source_id: spec for spec in selected}
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        conn.autocommit = True
        _require_registered(conn, selected, env)
        for spec in selected:
            parent = everything.get(spec.shares) if spec.shares else None
            try:
                result = load.load_source(conn, spec, fetch.raw_dir(env), parent)
            except (RemoteError, LoadError) as exc:
                failures += 1
                print(f"ERROR {spec.source_id}: {exc}", file=sys.stderr)
                continue
            counts = ", ".join(f"{k} {n:,}" for k, n in result.counts.items()) or "nothing new"
            print(f"{result.status:<10} {spec.source_id:<18} {counts}")
    return 1 if failures else 0


def _run_diff(env: str, selected: list[SourceSpec]) -> int:
    failures = 0
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        conn.autocommit = True
        _require_registered(conn, selected, env)
        for spec in selected:
            try:
                result = diff.diff_source(conn, spec)
            except DiffError as exc:
                failures += 1
                print(f"ERROR {spec.source_id}: {exc}", file=sys.stderr)
                continue
            if not result.steps:
                print(f"{result.status:<10} {spec.source_id:<18} nothing new to compare")
            for step in result.steps:
                if step.baseline:
                    summary = f"first snapshot: {step.added:,} objects"
                else:
                    summary = (
                        f"+{step.added:,} added  ~{step.changed:,} changed  "
                        f"-{step.removed:,} removed  "
                        f"(of {step.total_before:,} before, {step.total_after:,} now)"
                    )
                print(f"{result.status:<10} {spec.source_id:<18} {summary}")
    return 1 if failures else 0


def _run_apply(env: str, selected: list[SourceSpec]) -> int:
    failures = 0
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        conn.autocommit = True
        _require_registered(conn, selected, env)
        for spec in selected:
            try:
                result = apply.apply_source(conn, spec)
            except ApplyError as exc:
                failures += 1
                print(f"ERROR {spec.source_id}: {exc}", file=sys.stderr)
                continue
            if not result.steps:
                print(f"{result.status:<10} {spec.source_id:<18} nothing new to apply")
            for step in result.steps:
                print(
                    f"{result.status:<10} {spec.source_id:<18} "
                    f"+{step.opened:,} opened  -{step.closed:,} closed  "
                    f"({step.current:,} current)"
                )
            if result.steps:
                last = result.steps[-1]
                kinds = ", ".join(f"{k} {n:,}" for k, n in last.kinds.items())
                flags = ", ".join(f"{k} {n:,}" for k, n in last.flags.items()) or "none"
                print(f"{'':<29}kinds: {kinds}")
                print(f"{'':<29}findings: {flags}")
    return 1 if failures else 0


def _run_validate(env: str, selected: list[SourceSpec]) -> int:
    failures = 0
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        conn.autocommit = True
        _require_registered(conn, selected, env)
        for spec in selected:
            try:
                result = validate.validate_source(conn, spec)
            except ValidateError as exc:
                failures += 1
                print(f"ERROR {spec.source_id}: {exc}", file=sys.stderr)
                continue
            if not result.steps:
                print(f"{result.status:<10} {spec.source_id:<18} nothing new to validate")
            for step in result.steps:
                verdict = "PASSED" if step.outcome == "passed" else "QUARANTINED"
                print(
                    f"{result.status:<10} {spec.source_id:<18} {verdict}  "
                    f"{step.errors} errors, {step.warnings} warnings  ({step.total:,} objects)"
                )
                for problem in step.problems:
                    print(f"{'':<29}problem: {problem}")
                if step.rules:
                    found = ", ".join(f"{k} {n:,}" for k, n in step.rules.items())
                    print(f"{'':<29}findings: {found}")
                if step.outcome == "quarantined":
                    failures += 1
    return 1 if failures else 0


def _run_catalogue(env: str, selected: list[SourceSpec]) -> int:
    failures = 0
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        conn.autocommit = True
        _require_registered(conn, selected, env)
        for spec in selected:
            try:
                result = terrain.catalogue_source(conn, spec, fetch.raw_dir(env))
            except (CatalogueError, GeoTiffError) as exc:
                failures += 1
                print(f"ERROR {spec.source_id}: {exc}", file=sys.stderr)
                continue
            x_min, y_min, x_max, y_max = result.extent
            print(
                f"catalogued {spec.source_id:<16} {result.tiles:,} tiles ({result.new:,} new), "
                f"{result.area_km2:,.1f} km2"
            )
            corners = f"{x_min:,.0f} {y_min:,.0f} to {x_max:,.0f} {y_max:,.0f}"
            print(f"{'':<29}extent: {corners} (EPSG:25832)")
            flags = ", ".join(f"{k} {n:,}" for k, n in result.flags.items()) or "none"
            print(f"{'':<29}findings: {flags}")
            print(
                f"{'':<29}set: {result.duplicate_corners} duplicate corners, "
                f"{result.overlaps} overlaps, {result.holes} holes ({result.hole_km2} km2)"
            )
            if result.unreadable:
                failures += 1
                print(f"{'':<29}unreadable: {len(result.unreadable):,} tiles (not catalogued)")
                for tile, reason in list(result.unreadable.items())[:10]:
                    print(f"{'':<31}{tile}: {reason}")
    return 1 if failures else 0


def _visible(text: object) -> str:
    """Text from a downloaded file with its control characters written out, never sent raw."""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in str(text))


def _run_review(env: str, spec: SourceSpec, suggestion: str | None, limit: int) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        counts = validate.review_counts(conn, spec.source_id)
        if not counts:
            print(f"{spec.source_id}: nothing to review (validate the source first)")
            return 0
        summary = ", ".join(f"{k} {n:,}" for k, n in counts.items())
        print(f"{spec.source_id}: substations without a tagged voltage: {summary}")
        for row in validate.review_rows(conn, spec.source_id, suggestion, limit):
            key, kind, name, operator, subtype, line_v, line_d, type_hint, lon, lat = row
            evidence = []
            if line_v is not None:
                evidence.append(f"line {line_v:,} V at {line_d} m")
            if type_hint:
                evidence.append(f"type {_visible(subtype or '-')} -> {type_hint}")
            print(
                f"  {_visible(key):<14} {kind:<18} {_visible(name or operator or '-'):<28.28} "
                f"{'; '.join(evidence) or 'no evidence':<44} {lon},{lat}"
            )
    return 0


def _run_core(env: str) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        try:
            result = core.build_substations(conn)
        except CoreError as exc:
            print(f"ERROR core: {exc}", file=sys.stderr)
            return 1
    counts = result.counts
    print(f"core build {result.build_id}  hash {result.content_hash[:16]}")
    print(f"{'':<4}sources: {', '.join(f'{k} {v}' for k, v in result.source_versions.items())}")
    print(
        f"{'':<4}substations {counts['substations']:,}: strict {counts['strict']:,}, "
        f"likely {counts['likely']:,}, inclusive {counts['inclusive']:,}"
    )
    tiers = ", ".join(f"{t} {counts[f'tier_{t}']:,}" for t in "ABCD")
    print(f"{'':<4}review tiers: {tiers}; audit sample {counts['audit_sample']:,}")
    return 0


def _run_queue(env: str, tier: str | None, limit: int) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        rows = core.queue_rows(conn, tier, limit)
    if not rows:
        print("nothing to review (run: core, or every case has a decision)")
        return 0
    for source, layer, key, name, row_tier, impact, reach, hint, audit, lon, lat in rows:
        mark = "audit" if audit else ""
        print(
            f"{row_tier or '-'} {_visible(source):<12} {layer:<13} {_visible(key):<12} "
            f"{_visible(name):<24.24} impact {impact:<4} reach {reach:<4} "
            f"{_visible(hint):<19} {mark:<5} {lon},{lat}"
        )
    return 0


def _run_evaluate(env: str) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        try:
            result = evaluate.evaluate_rules(conn)
        except CoreError as exc:
            print(f"ERROR evaluate: {exc}", file=sys.stderr)
            return 1
    for line in evaluate.format_report(result):
        print(line)
    return 0


def _run_places(env: str) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        try:
            result = places.check_places(conn)
        except CoreError as exc:
            print(f"ERROR places: {exc}", file=sys.stderr)
            return 1
    for line in places.format_report(result):
        print(line)
    return 0


def _run_windcore(env: str) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        try:
            result = windcore.build_wind_units(conn, require_snapshot=True)
        except CoreError as exc:
            print(f"ERROR windcore: {exc}", file=sys.stderr)
            return 1
        except psycopg.errors.SerializationFailure:
            # a build that stored a new rules version first: nothing of this one was kept
            msg = "another build ran at the same time; run windcore again"
            print(f"ERROR windcore: {msg}", file=sys.stderr)
            return 1
    for line in windcore.format_report(result):
        print(line)
    return 0


def _run_exitcheck(env: str, *, fast: bool, files: bool) -> int:
    expected = layercheck.expected_sources(sources.load_all().values())
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        report = layercheck.run_checks(
            conn, validity=not fast, files=files, raw=fetch.raw_dir(env), expected=expected
        )
        # the findings of a long scan are shown before anything is stored
        for line in layercheck.format_report(report):
            print(line)
        try:
            run_id = layercheck.store_report(conn, report, {"validity": not fast, "files": files})
        except psycopg.Error as exc:
            print(f"ERROR exitcheck: the report could not be stored: {exc}", file=sys.stderr)
            return 1
    print(f"stored as check run {run_id}")
    return 0 if report.passed else 1


DICTIONARY_PATH = db.REPO_ROOT / "docs" / "data-dictionary.md"


def _run_dictionary(env: str, *, check: bool) -> int:
    with db.connect("ro", environ={"CABLER_ENV": env}) as conn:
        found = dictionary.read(conn)
    gaps = dictionary.missing(found)
    for gap in gaps:
        print(f"ERROR dictionary: no description for {gap}", file=sys.stderr)
    if gaps:
        return 1
    text = dictionary.render(found)
    name = DICTIONARY_PATH.name
    if check:
        written = DICTIONARY_PATH.read_text(encoding="utf-8") if DICTIONARY_PATH.is_file() else ""
        if written != text:
            print(f"ERROR dictionary: {name} is out of date; run make dictionary", file=sys.stderr)
            return 1
        print(f"{name} is up to date (migration {found.migration:04d})")
        return 0
    DICTIONARY_PATH.write_text(text, encoding="utf-8")
    columns = sum(len(r.columns) for r in found.relations)
    print(
        f"wrote {name}: {len(found.relations)} tables and views, {columns} columns, "
        f"{len(found.functions)} functions (migration {found.migration:04d})"
    )
    return 0


def _print_proposals(rows: list[tuple[Any, ...]]) -> None:
    if not rows:
        print("no candidates (run: sites)")
        return
    print("proposals of the newest survey:")
    for profile, rank, key, status, *values, who in rows:
        wind, subs, agri, forest, art, protected, relief, parcels = values
        relief_text = "-" if relief is None else f"{float(relief):.0f} m"
        print(
            f"  {profile:<18} {rank:>2} {key:<16} {status:<9} wind {wind:<4} subst {subs:<3} "
            f"agri {float(agri):.2f} forest {float(forest):.2f} artificial {float(art):.2f} "
            f"protected {float(protected):.2f} relief {relief_text:<6} parcels {parcels:,}"
            + (f"  ({_visible(who)})" if who else "")
        )


def _run_sites(env: str, *, list_only: bool) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        if not list_only:
            try:
                with (
                    tempfile.TemporaryDirectory(prefix="cabler-sites-") as scratch,
                    TileFiles(conn, fetch.raw_dir(env), Path(scratch), verify=False) as files,
                ):
                    result = sites.survey(conn, files, require_snapshot=True)
            except (CoreError, TileError, rasterio.errors.RasterioError, OSError) as exc:
                print(f"ERROR sites: {exc}", file=sys.stderr)
                return 1
            for line in sites.format_report(result):
                print(line)
        rows = sites.proposal_rows(conn)
    _print_proposals(rows)
    return 0


def _run_site_decide(env: str, args: argparse.Namespace) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        try:
            decision_id = sites.record_decision(
                conn,
                args.profile,
                args.key,
                args.decision,
                reason=args.reason,
                reviewer=args.reviewer,
            )
        except CoreError as exc:
            print(f"ERROR site-decide: {exc}", file=sys.stderr)
            return 1
        rows = sites.proposal_rows(conn)
    print(f"decision {decision_id}: {args.profile}/{args.key} -> {args.decision}")
    _print_proposals([r for r in rows if r[0] == args.profile])
    return 0


def _run_site_package(env: str, profile: str) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        try:
            with (
                tempfile.TemporaryDirectory(prefix="cabler-package-") as scratch,
                TileFiles(conn, fetch.raw_dir(env), Path(scratch), verify=True) as files,
            ):
                result = sitepack.write_package(conn, profile, fetch.raw_dir(env).parent, files)
        except (CoreError, TileError, rasterio.errors.RasterioError, OSError) as exc:
            print(f"ERROR site-package: {exc}", file=sys.stderr)
            return 1
    for line in sitepack.format_report(result):
        print(line)
    return 0


def _run_cost(env: str, request: str, workers: int) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        try:
            with (
                TileFiles(conn, fetch.raw_dir(env), kept_scratch(env), verify=False) as files,
            ):
                result = costsurface.build_area(
                    conn, fetch.raw_dir(env).parent, request, files,
                    workers=workers, env=env, raw=fetch.raw_dir(env),
                )  # fmt: skip
        except (CoreError, TileError, rasterio.errors.RasterioError, OSError) as exc:
            print(f"ERROR cost: {exc}", file=sys.stderr)
            return 1
    for line in costsurface.format_report(result):
        print(line)
    return 0


def kept_scratch(env: str) -> Path:
    """The scratch folder kept between route runs: unpacked terrain is reused, not rewritten."""
    return costsurface.worker_scratch(fetch.raw_dir(env))


ROUTE_ERRORS = (CoreError, TileError, rasterio.errors.RasterioError, OSError, ValueError)


def _run_route(env: str, unit_key: str, resolutions: tuple[str, ...], workers: int) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        try:
            with (
                TileFiles(conn, fetch.raw_dir(env), kept_scratch(env), verify=False) as files,
            ):
                result = routes.route_unit(
                    conn, fetch.raw_dir(env).parent, unit_key, files, resolutions=resolutions,
                    workers=workers, env=env, raw=fetch.raw_dir(env),
                )  # fmt: skip
        except ROUTE_ERRORS as exc:
            print(f"ERROR route: {exc}", file=sys.stderr)
            return 1
    for line in routes.format_route(result):
        print(line)
    return 0


def _run_route_study(env: str, profile: str, workers: int, *, sensitivity: bool,
                     fine: bool) -> int:  # fmt: skip
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        try:
            with (
                TileFiles(conn, fetch.raw_dir(env), kept_scratch(env), verify=False) as files,
            ):
                build: dict[str, Any] = {"workers": workers, "env": env, "raw": fetch.raw_dir(env)}
                data = fetch.raw_dir(env).parent
                if fine:
                    lines = routes.format_reference_1m(
                        routes.run_reference_1m(conn, data, profile, files, **build)
                    )
                elif sensitivity:
                    lines = routes.format_sensitivity(
                        routes.run_sensitivity(conn, data, profile, files, **build)
                    )
                else:
                    lines = routes.format_study(
                        routes.run_study(conn, data, profile, files, **build)
                    )
        except ROUTE_ERRORS as exc:
            print(f"ERROR route-study: {exc}", file=sys.stderr)
            return 1
    for line in lines:
        print(line)
    return 0


PROPY = r'"C:\Program Files\ArcGIS\Pro\bin\Python\scripts\propy.bat"'


def _run_benchmark(env: str, action: str, profile: str) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        try:
            with (
                TileFiles(conn, fetch.raw_dir(env), kept_scratch(env), verify=False) as files,
            ):
                data = fetch.raw_dir(env).parent
                if action == "benchmark-export":
                    done = benchmark.export(conn, data, profile, files)
                    adapter = benchmark.windows_path(
                        Path(__file__).resolve().parents[2] / "adapters/arcgis/sa_benchmark.py"
                    )
                    print(f"exported {done.pairs} pairs to {done.folder}")
                    print("run on Windows (ArcGIS Pro, Spatial Analyst):")
                    print(f'  & {PROPY} -s "{adapter}" "{done.windows_folder}"')
                    print(f"then: make benchmark-import ENV={env} SITE={profile}")
                    return 0
                imported = benchmark.import_results(conn, data, profile, files)
        except ROUTE_ERRORS as exc:
            print(f"ERROR {action}: {exc}", file=sys.stderr)
            return 1
    for line in benchmark.format_import(imported):
        print(line)
    return 0


def _resolutions(text: str) -> tuple[str, ...]:
    chosen = tuple(part.strip() for part in text.split(",") if part.strip())
    wrong = [r for r in chosen if r not in routes.RESOLUTIONS]
    if not chosen or wrong:
        msg = f"--res {text}: give one or more of {','.join(routes.RESOLUTIONS)}"
        raise argparse.ArgumentTypeError(msg)
    return chosen


def _run_cost_report(env: str, limit: int) -> int:
    with db.connect("ro", environ={"CABLER_ENV": env}) as conn:
        rows = costsurface.report_rows(conn, limit)
    for line in costsurface.format_rows(rows):
        print(line)
    return 0


def _run_decide(env: str, args: argparse.Namespace) -> int:
    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        try:
            decision_id = core.record_decision(
                conn,
                args.source,
                args.layer,
                args.key,
                args.decision,
                reason=args.reason,
                reviewer=args.reviewer,
            )
        except CoreError as exc:
            print(f"ERROR decide: {exc}", file=sys.stderr)
            return 1
    print(f"decision {decision_id}: {args.source}/{args.layer}/{args.key} -> {args.decision}")
    return 0


def _run_tiles(
    env: str, spec: SourceSpec, *, yes: bool, limit: int | None, workers: int, verify: bool = False
) -> int:
    def progress(done: int, total: int, fetched: int) -> None:
        if done % 500 == 0 or done == total:
            print(f"  {done:,} of {total:,} tiles  ({_human(fetched)})", flush=True)

    with db.connect("app", environ={"CABLER_ENV": env}) as conn:
        conn.autocommit = True
        _require_registered(conn, [spec], env)
        if verify:
            checked = tiles.verify_tiles(
                conn, spec, fetch.raw_dir(env), fix=yes, workers=workers, on_progress=progress
            )
            print(
                f"{spec.source_id}: checked {checked.checked:,} tiles; {checked.ok:,} ok, "
                f"{checked.corrupt:,} corrupt, {checked.missing:,} missing"
            )
            for name in checked.names:
                print(f"  BAD {name}")
            if checked.corrupt + checked.missing and not yes:
                print("Nothing was changed. Add --yes to set damaged tiles aside and mark them.")
            elif checked.repaired:
                print("Damaged tiles are marked; run the tiles command again to fetch them.")
            return 1 if (checked.corrupt + checked.missing and not yes) else 0
        try:
            with remote.make_client() as client:
                result = tiles.fetch_tiles(
                    conn,
                    client,
                    spec,
                    fetch.raw_dir(env),
                    yes=yes,
                    limit=limit,
                    workers=workers,
                    on_progress=progress,
                )
        except (RemoteError, TilesError) as exc:
            print(f"ERROR {spec.source_id}: {exc}", file=sys.stderr)
            return 1
    print(
        f"{spec.source_id}: {result.listed:,} tiles listed; {result.new:,} new, "
        f"{result.changed:,} changed, {result.unchanged:,} unchanged, {result.removed:,} removed"
    )
    if not yes:
        wanted = result.new + result.changed
        print(f"Would download {wanted:,} tiles ({_human(result.planned_bytes)}).")
        print("Nothing was downloaded. Add --yes to download for real.")
        return 0
    got = _human(result.bytes_fetched)
    print(f"fetched {result.fetched:,} tiles ({got}); {result.failed:,} failed")
    for failure in result.failures:
        print(f"  FAILED {failure}", file=sys.stderr)
    return 1 if result.failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="show the sources defined in config/sources")
    register = commands.add_parser("register", help="write sources and licences to the database")
    register.add_argument("name", choices=NAMES)
    check = commands.add_parser("check", help="ask publishers whether data changed (no download)")
    check.add_argument("name", choices=NAMES)
    check.add_argument("sources", nargs="*", help="source ids (default: all)")
    check.add_argument("--json", action="store_true", help="print machine-readable results")
    fetch_cmd = commands.add_parser("fetch", help="download changed sources as immutable snapshots")
    fetch_cmd.add_argument("name", choices=NAMES)
    fetch_cmd.add_argument("sources", nargs="+", help="source ids to download")
    fetch_cmd.add_argument(
        "--yes", action="store_true", help="really download (default: plan only)"
    )
    fetch_cmd.add_argument("--force", action="store_true", help="download even if unchanged")
    load_cmd = commands.add_parser("load", help="load fetched snapshots into the raw schema")
    load_cmd.add_argument("name", choices=NAMES)
    load_cmd.add_argument("sources", nargs="+", help="source ids to load")
    diff_cmd = commands.add_parser("diff", help="compare loaded snapshots with their predecessors")
    diff_cmd.add_argument("name", choices=NAMES)
    diff_cmd.add_argument("sources", nargs="+", help="source ids to diff")
    apply_cmd = commands.add_parser("apply", help="apply diffed snapshots to the staging state")
    apply_cmd.add_argument("name", choices=NAMES)
    apply_cmd.add_argument("sources", nargs="+", help="source ids to apply")
    validate_cmd = commands.add_parser("validate", help="judge applied snapshots")
    validate_cmd.add_argument("name", choices=NAMES)
    validate_cmd.add_argument("sources", nargs="+", help="source ids to validate")
    review_cmd = commands.add_parser("review", help="list substations needing a voltage decision")
    review_cmd.add_argument("name", choices=NAMES)
    review_cmd.add_argument("source", help="source id")
    review_cmd.add_argument("--suggestion", help="only this suggestion")
    review_cmd.add_argument("--limit", type=int, default=20, help="rows to show")
    tiles_cmd = commands.add_parser("tiles", help="fetch the tiles listed by an index source")
    tiles_cmd.add_argument("name", choices=NAMES)
    tiles_cmd.add_argument("source", help="source id")
    tiles_cmd.add_argument("--yes", action="store_true", help="really download")
    tiles_cmd.add_argument("--limit", type=int, help="only the first N missing tiles")
    tiles_cmd.add_argument("--workers", type=int, default=6, help="parallel downloads")
    tiles_cmd.add_argument(
        "--verify", action="store_true", help="re-check stored tiles against checksums"
    )
    catalogue_cmd = commands.add_parser("catalogue", help="catalogue the tiles of terrain sources")
    catalogue_cmd.add_argument("name", choices=NAMES)
    catalogue_cmd.add_argument("sources", nargs="+", help="source ids to catalogue")
    core_cmd = commands.add_parser("core", help="build the core substations from validated data")
    core_cmd.add_argument("name", choices=NAMES)
    queue_cmd = commands.add_parser("queue", help="substations a person should look at")
    queue_cmd.add_argument("name", choices=NAMES)
    queue_cmd.add_argument("--tier", choices=list("ABCD"), help="only this tier")
    queue_cmd.add_argument("--limit", type=int, default=20, help="rows to show")
    evaluate_cmd = commands.add_parser("evaluate", help="measure the hint rules")
    evaluate_cmd.add_argument("name", choices=NAMES)
    places_cmd = commands.add_parser("places", help="measure the places of substations and units")
    places_cmd.add_argument("name", choices=NAMES)
    windcore_cmd = commands.add_parser("windcore", help="build the core wind units")
    windcore_cmd.add_argument("name", choices=NAMES)
    exit_cmd = commands.add_parser("exitcheck", help="judge every data layer; exit 1 on an error")
    exit_cmd.add_argument("name", choices=NAMES)
    exit_cmd.add_argument(
        "--fast", action="store_true", help="skip the geometry validity scan (a partial check)"
    )
    exit_cmd.add_argument(
        "--no-files", action="store_true", help="do not look for the snapshot files on disk"
    )
    dictionary_cmd = commands.add_parser(
        "dictionary", help="write docs/data-dictionary.md from the comments in the database"
    )
    dictionary_cmd.add_argument("name", choices=NAMES)
    dictionary_cmd.add_argument(
        "--check", action="store_true", help="only compare with the written file; exit 1 if stale"
    )
    sites_cmd = commands.add_parser("sites", help="survey the benchmark sites, show proposals")
    sites_cmd.add_argument("name", choices=NAMES)
    sites_cmd.add_argument(
        "--list", action="store_true", help="only show the proposals of the newest survey"
    )
    site_decide_cmd = commands.add_parser(
        "site-decide", help="approve or veto a candidate site of the newest survey"
    )
    site_decide_cmd.add_argument("name", choices=NAMES)
    site_decide_cmd.add_argument("profile", help="profile, for example nrw_farmland")
    site_decide_cmd.add_argument("key", help="square, for example E0331N5621_10k")
    site_decide_cmd.add_argument("decision", choices=sites.DECISIONS)
    site_decide_cmd.add_argument("--reason", required=True, help="why, in one sentence")
    site_decide_cmd.add_argument("--reviewer", required=True, help="who decides")
    package_cmd = commands.add_parser("site-package", help="write the package of an approved site")
    package_cmd.add_argument("name", choices=NAMES)
    package_cmd.add_argument("profile", help="profile, for example nrw_farmland")
    cost_cmd = commands.add_parser("cost", help="make the cost surface of an area")
    cost_cmd.add_argument("name", choices=NAMES)
    cost_cmd.add_argument(
        "area", help="site:nrw_farmland, pair:<wind unit key> or box:x_min,y_min,x_max,y_max"
    )
    cost_cmd.add_argument("--workers", type=int, default=8, help="processes that build tiles")
    cost_report_cmd = commands.add_parser("cost-report", help="the newest cost areas")
    cost_report_cmd.add_argument("name", choices=NAMES)
    cost_report_cmd.add_argument("--limit", type=int, default=20, help="how many areas")
    route_cmd = commands.add_parser("route", help="route a wind unit to its nearest substation")
    route_cmd.add_argument("name", choices=NAMES)
    route_cmd.add_argument("unit_key", help="wind unit key (MaStR), for example SEE900860141953")
    route_cmd.add_argument(
        "--res", type=_resolutions, default=("hybrid",), help="25, 10, 2 or hybrid, comma separated"
    )
    route_cmd.add_argument("--workers", type=int, default=8, help="processes that build tiles")
    study_cmd = commands.add_parser("route-study", help="the resolution study of a benchmark site")
    study_cmd.add_argument("name", choices=NAMES)
    study_cmd.add_argument("profile", help="benchmark site profile, for example nrw_farmland")
    study_cmd.add_argument("--workers", type=int, default=8, help="processes that build tiles")
    study_kind = study_cmd.add_mutually_exclusive_group()
    study_kind.add_argument(
        "--sensitivity", action="store_true", help="forest, residential, motorway x0.5 and x2"
    )
    study_kind.add_argument("--fine", action="store_true", help="the hybrid on 1 m cells")
    for action, text in (
        ("benchmark-export", "write the Spatial Analyst folder of a benchmark site"),
        ("benchmark-import", "read the Spatial Analyst routes back and compare them"),
    ):
        bench_cmd = commands.add_parser(action, help=text)
        bench_cmd.add_argument("name", choices=NAMES)
        bench_cmd.add_argument("profile", help="benchmark site profile, for example nrw_farmland")
    decide_cmd = commands.add_parser("decide", help="record a decision about one substation")
    decide_cmd.add_argument("name", choices=NAMES)
    decide_cmd.add_argument("source", help="source id, for example osm_nrw")
    decide_cmd.add_argument("layer", choices=["points", "lines", "multipolygons"])
    decide_cmd.add_argument("key", help="OSM key, for example n123 or w456")
    decide_cmd.add_argument("decision", choices=core.DECISIONS)
    decide_cmd.add_argument("--reason", required=True, help="why, in one sentence")
    decide_cmd.add_argument("--reviewer", required=True, help="who decides")
    args = parser.parse_args(argv)

    specs = sources.load_all()
    if args.action == "list":
        for spec in specs.values():
            print(f"{spec.source_id:<22} {spec.licence_id:<16} {spec.url}")
        return 0

    if args.action == "check":
        return _run_checks(args.name, _select(specs, args.sources), args.json)

    if args.action == "fetch":
        selected = _select(specs, args.sources)
        return _run_fetch(args.name, selected, yes=args.yes, force=args.force)

    if args.action == "load":
        return _run_load(args.name, _select(specs, args.sources), specs)

    if args.action == "diff":
        return _run_diff(args.name, _select(specs, args.sources))

    if args.action == "apply":
        return _run_apply(args.name, _select(specs, args.sources))

    if args.action == "tiles":
        (tile_spec,) = _select(specs, [args.source])
        if tile_spec.shares is not None:
            raise SystemExit(f"{tile_spec.source_id} shares the files of {tile_spec.shares}")
        return _run_tiles(
            args.name,
            tile_spec,
            yes=args.yes,
            limit=args.limit,
            workers=args.workers,
            verify=args.verify,
        )

    if args.action == "catalogue":
        return _run_catalogue(args.name, _select(specs, args.sources))

    if args.action == "validate":
        return _run_validate(args.name, _select(specs, args.sources))

    if args.action == "review":
        (spec,) = _select(specs, [args.source])
        return _run_review(args.name, spec, args.suggestion, args.limit)

    if args.action == "core":
        return _run_core(args.name)

    if args.action == "queue":
        return _run_queue(args.name, args.tier, args.limit)

    if args.action == "evaluate":
        return _run_evaluate(args.name)

    if args.action == "places":
        return _run_places(args.name)

    if args.action == "windcore":
        return _run_windcore(args.name)

    if args.action == "exitcheck":
        return _run_exitcheck(args.name, fast=args.fast, files=not args.no_files)

    if args.action == "dictionary":
        return _run_dictionary(args.name, check=args.check)

    if args.action == "sites":
        return _run_sites(args.name, list_only=args.list)

    if args.action == "site-decide":
        return _run_site_decide(args.name, args)

    if args.action == "site-package":
        return _run_site_package(args.name, args.profile)

    if args.action == "decide":
        return _run_decide(args.name, args)

    if args.action == "cost":
        if args.workers < 1:
            raise SystemExit("--workers must be at least 1")
        return _run_cost(args.name, args.area, args.workers)

    if args.action == "cost-report":
        return _run_cost_report(args.name, args.limit)

    if args.action in ("benchmark-export", "benchmark-import"):
        return _run_benchmark(args.name, args.action, args.profile)

    if args.action in ("route", "route-study"):
        if args.workers < 1:
            raise SystemExit("--workers must be at least 1")
        if args.action == "route":
            return _run_route(args.name, args.unit_key, args.res, args.workers)
        return _run_route_study(args.name, args.profile, args.workers,
                                sensitivity=args.sensitivity, fine=args.fine)  # fmt: skip

    with db.connect("app", environ={"CABLER_ENV": args.name}) as conn:
        for spec in specs.values():
            created = sources.register(conn, spec)
            print(f"{'created' if created else 'updated':<8} {spec.source_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
