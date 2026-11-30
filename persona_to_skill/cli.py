#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The command line, which `pyproject.toml` declared eleven commits before it
existed.

    persona-to-skill fetch   <url> [--robots FILE]   may this be fetched
    persona-to-skill import  <file> --subject NAME --tier T2 --corpus DIR
    persona-to-skill gates   <bundle.json> --corpus DIR
    persona-to-skill eval    <manifest.json> --run run.json [--corpus DIR]
    persona-to-skill package <bundle.json> --corpus DIR --out DIR
    persona-to-skill punct   [PATH ...]

Every subcommand wraps a function that already existed and was already tested.
This module adds argument parsing and exit codes, and nothing else: a CLI that
contains judgement of its own is a second implementation, and the two drift.

Exit codes are the whole point of it being a command. 0 means the gate passed;
non-zero means it did not. Anything that prints a verdict and exits 0 is a gate
that cannot be put in a CI job, which is the same as not having one.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, List

from ._console import force_utf8
from .contract import SOURCE_TIERS
from .collect import fetch, importer, sanitize
from .deliver import package
from .gates import consent, holdout
from . import eval as evaluation
from . import validate_punct


def _load_json(path: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"no such file: {path}")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{path} is not valid JSON: {exc}")


def _print_verdicts(verdicts) -> None:
    for v in verdicts:
        mark = "PASS" if v.passed else "FAIL"
        print(f"  {mark}  {v.gate}")
        for e in v.errors:
            print(f"          {e}")
        for w in v.warnings:
            print(f"          (warning) {w}")


# ── fetch ───────────────────────────────────────────────

def cmd_fetch(args) -> int:
    """Whether a URL may be fetched, by robots.txt and nothing else.

    --robots takes a file rather than going to the network, because this
    command is also how you check what the decision WOULD be for a robots.txt
    you are holding. Reading the real one is a separate step the caller does.
    """
    robots = None
    if args.robots:
        robots = Path(args.robots).read_text(encoding="utf-8", errors="replace")
    d = fetch.decide(args.url, robots)
    print(f"  {d.verdict}  {args.url}")
    print(f"          {d.reason}")
    # d.may_fetch, not a comparison against a constant this module names
    # itself. The first version compared against fetch.FETCH_OK, which does not
    # exist: the constants are FETCH and IMPORT_ONLY. The entry-point guard
    # caught the missing module and nothing caught the wrong attribute, because
    # nothing ran the command. Hence tests/test_cli.py.
    if not d.may_fetch:
        print()
        print(fetch.refusal_message(args.url, d))
    return 0 if d.may_fetch else 1


# ── import ──────────────────────────────────────────────

def cmd_import(args) -> int:
    """Records in the import contract shape to a corpus directory on disk."""
    data = _load_json(args.file)

    records = data.get("records") if isinstance(data, dict) else data
    if not isinstance(records, list):
        raise SystemExit(
            f"{args.file}: expected a list of records, or an object with a "
            f'"records" list. Post Sync writes the latter.')

    contract = data.get("contract") if isinstance(data, dict) else None
    if contract == "persona-to-skill/import/v1":
        result = importer.from_postsync(records, args.subject, args.tier)
    else:
        result = importer.import_records(records, args.subject, args.tier)

    s = result.summary()
    print(f"  accepted {s['accepted']}   rejected {s['rejected']}")
    for why in s["reasons"]:
        n = sum(1 for _id, w in result.rejected if w == why)
        print(f"          {n}x  {why}")
    for note in result.notes:
        print(f"          note: {note}")

    if not result.accepted:
        print("\nnothing accepted, so nothing was written.")
        return 1

    # The manifest is written explicitly, because write_corpus only writes one
    # when given a path. G1 reads it, so an import that skipped it would leave
    # a corpus that no gate can consent-check: the first version of this
    # function did exactly that, and tests/test_cli.py caught it.
    manifest = Path(args.corpus) / "manifest.json"
    written = importer.write_corpus(result.accepted, args.corpus, manifest)
    print(f"\n  wrote {written['files']} sources to {written['corpus_dir']}")
    print(f"  manifest: {manifest}")
    return 0


# ── gates ───────────────────────────────────────────────

def _corpus_sources(corpus_dir):
    """What `import` recorded about each source it wrote.

    The tier and authorship of a source live here, not in the bundle, and
    the eval manifest's sources are usually not the bundle's.
    """
    path = Path(corpus_dir) / "manifest.json"
    if not path.exists():
        raise SystemExit(
            f"{path} is not there, so the tier and authorship of the eval "
            f"manifest's sources cannot be checked. Import the corpus with "
            f"`persona-to-skill import` rather than placing files by hand.")
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{path}: not valid JSON: {exc}") from None
    if not isinstance(records, list):
        raise SystemExit(f"{path}: expected a list of sources")
    bad = [i for i, r in enumerate(records) if not isinstance(r, dict)]
    if bad:
        raise SystemExit(f"{path}: entries {bad} are not source records. A "
                         f"corrupted corpus manifest is bad input, not a "
                         f"reason to raise AttributeError at the reader.")
    return records


def _derived(args, bundle=None):
    """The eval run these holdout observations came from, if given.

    Both halves or neither: a manifest without a run, or a run without the
    manifest it answers, cannot produce the join that B-reconcile compares
    against, and quietly ignoring one of them would be a flag that looks
    like it did something.
    """
    manifest_path = getattr(args, "eval_manifest", None)
    run_path = getattr(args, "eval_run", None)
    if manifest_path is None and run_path is None:
        return None
    if manifest_path is None or run_path is None:
        raise SystemExit("--eval-manifest and --eval-run go together: "
                         "a run without its manifest has no ground truth, "
                         "and a manifest without a run has no answers.")

    from .eval import suite  # noqa: PLC0415

    # A bad path or malformed JSON is ordinary bad input. `eval` turns
    # EvalError into a message; these flags raised a traceback instead, which
    # reads as a defect in the tool rather than in the file.
    try:
        manifest = suite.load_manifest(manifest_path)
        run = suite.load_run(run_path)
        reconciled = suite.reconcile(manifest, run)
    except suite.EvalError as exc:
        raise SystemExit(str(exc)) from None

    # The sources the eval manifest rests on, from the corpus manifest that
    # `import` wrote. They are usually NOT the bundle's sources: a holdout
    # drawn from material the reconstruction cites is not held back, so the
    # worked example's twelve questions rest entirely on s2, s5 and s7 while
    # the bundle cites s1 and s9.
    #
    # G1-consent reads `bundle.sources`, so until now those three went
    # through no tier check at all. A forbidden T3 source, or a T0 one whose
    # consent was never recorded, could underpin the whole measurement while
    # being absent from the bundle that publishes it. Authorship went
    # unchecked too, so a ghostwritten passage could stand as `subject_said`.
    cited = sorted({str(m["source_id"]) for m in manifest if m.get("source_id")})

    # A dict comprehension keeps the last record for a repeated id, so a
    # later T1 self-written entry would hide an earlier T3 ghostwritten one
    # and this check would read the tier it was never meant to see. Two
    # records for one id is ambiguous metadata, and the answer to ambiguous
    # metadata is not to pick one.
    records = _corpus_sources(args.corpus)
    counted = Counter(str(s.get("id")) for s in records)
    duplicated = sorted(i for i, n in counted.items() if n > 1)
    if duplicated:
        raise SystemExit(
            f"the corpus manifest describes these source ids more than once, "
            f"so their tier and authorship are ambiguous: {duplicated}")
    known = {str(s.get("id")): s for s in records}
    missing = [s for s in cited if s not in known]
    if missing:
        raise SystemExit(
            f"the eval manifest cites sources the corpus manifest does not "
            f"describe, so their tier and authorship cannot be checked: "
            f"{missing}")

    # A-sanitize before anything reads a corpus file. anchor_manifest reads
    # every cited source, and `_derived` runs before run_gates, so a
    # hand-placed file over the 8 MB limit was read in full before the guard
    # that exists to stop exactly that got its turn. The gate is reused
    # rather than its limit copied: a second size check would drift from the
    # first, and in the direction that makes a corpus easier to accept.
    clean = sanitize.check(args.corpus)
    if not clean.passed:
        print("  the corpus the eval manifest reads, through A-sanitize:")
        _print_verdicts([clean])
        raise SystemExit("the corpus did not pass A-sanitize, so nothing "
                         "should be reading it yet.")

    eval_sources = [known[s] for s in cited]
    # The bundle's own consent record, which is what G1 reads for the
    # bundle's sources. Reaching for a --consent flag that no parser defines
    # meant this always got None, so a T0 source with a perfectly good
    # consent record passed the normal G1 check and was rejected here: the
    # new check made legitimate T0 packaging impossible.
    consent_path = (bundle or {}).get("consent_path")
    consented = consent.check(
        eval_sources, Path(consent_path) if consent_path else None)

    # Printed whenever it has anything to say, not only when it fails. These
    # sources are absent from `bundle.sources`, so the normal G1 verdict
    # cannot carry their warnings: an eval-only source whose authorship is
    # unknown would otherwise pass with nobody told that nothing establishes
    # the words as the subject's own.
    if not consented.passed or consented.warnings:
        print("  the sources the eval manifest rests on, through G1:")
        _print_verdicts([consented])
    if not consented.passed:
        raise SystemExit("the eval manifest rests on sources this policy "
                         "does not allow, so the run it scores cannot "
                         "support the bundle.")

    # The same anchoring `eval --corpus` does, for the same reason, because
    # otherwise the two commands disagree about the same pair: `eval` refuses
    # a manifest whose ground truth is not in the corpus, while `gates` and
    # `package` accepted it and shipped. That is the defect this whole change
    # exists to close, reappearing one level up. The sources go with it, so
    # G2 applies its authorship rule to the ground truth as to any claim.
    verdict = suite.anchor_manifest(manifest, args.corpus, eval_sources)
    if not verdict.passed:
        print("  the eval manifest's ground truth, through G1 and G2:")
        _print_verdicts([verdict])
        raise SystemExit("the ground truth is not anchored in this corpus, "
                         "so the run it scores cannot support the bundle.")
    return reconciled


def cmd_gates(args) -> int:
    """Every gate, without packaging. This is the CI-shaped command."""
    bundle = _load_json(args.bundle)
    if not isinstance(bundle, dict):
        raise SystemExit(f"{args.bundle}: expected a JSON object")

    rendered = package.render.render_all(bundle)
    verdicts = package.run_gates(bundle, Path(args.corpus), rendered,
                                 _derived(args, bundle))
    _print_verdicts(verdicts)

    failed = [v for v in verdicts if not v.passed]
    print(f"\n  {len(verdicts) - len(failed)}/{len(verdicts)} gates passed")
    return 1 if failed else 0


# ── package ─────────────────────────────────────────────

def cmd_package(args) -> int:
    bundle = _load_json(args.bundle)
    if not isinstance(bundle, dict):
        raise SystemExit(f"{args.bundle}: expected a JSON object")

    # The eval pair is checked before packaging starts, and a failure there
    # exits without reaching package.run. That skipped the stale-archive
    # warning, so a run that refused for a bad eval pair left an archive from
    # an earlier run sitting in the output directory with nothing saying it
    # was not this build. The preflight carries the same warning now.
    try:
        derived = _derived(args, bundle)
    except SystemExit as exc:
        stale = package.existing_archive(bundle, Path(args.out))
        if stale is not None:
            print(f"\n  nothing was written, and {stale.name} is still in "
                  f"{args.out} from an earlier run. It is NOT this bundle.")
        raise exc

    zip_path, verdicts, errors = package.run(bundle, args.corpus, args.out,
                                             derived)
    _print_verdicts(verdicts)
    if errors:
        print()
        for e in errors:
            print(f"  {e}")
    if zip_path is None:
        print("\n  nothing was written.")
        return 1
    print(f"\n  wrote {zip_path}")
    return 0


# ── eval ────────────────────────────────────────────────

def cmd_eval(args) -> int:
    """Score a recorded run against an eval manifest.

    This command does not answer anything and does not judge anything. It reads
    two files written outside it and reports what they add up to. A harness that
    produced its own observations would be measuring itself.
    """
    try:
        manifest = evaluation.load_manifest(args.manifest)
        run = evaluation.load_run(args.run)
        reconciled = evaluation.reconcile(manifest, run)
    except evaluation.EvalError as exc:
        raise SystemExit(str(exc))

    # The ground truth goes through G2 first, when a corpus is available. An
    # eval suite whose quotes are not in the corpus is measuring against
    # something nobody can check, and that has to fail before any number is
    # printed rather than after.
    if args.corpus:
        verdict = evaluation.anchor_manifest(manifest, args.corpus)
        print("  ground truth, through G2:")
        _print_verdicts([verdict])
        if not verdict.passed:
            print("\n  the ground truth is not anchored, so no score follows.")
            return 1

    score = holdout.score(reconciled["items"])
    verdict = holdout.check(reconciled["items"])

    out = evaluation.render(score, reconciled, args.subject or "")
    if args.out:
        Path(args.out).write_text(out, encoding="utf-8")
        print(f"  wrote {args.out}")
    else:
        print()
        print(out)

    _print_verdicts([verdict])
    return 0 if verdict.passed else 1


# ── punct ───────────────────────────────────────────────

def cmd_punct(args) -> int:
    return validate_punct.main(args.paths)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="persona-to-skill",
        description="Reconstruct a documented method as an agent skill, with receipts.",
    )
    # required=True so a bare `persona-to-skill` exits non-zero with the usage,
    # rather than exiting 0 having done nothing. A command that succeeds without
    # doing anything is the same failure this file exists because of.
    sub = p.add_subparsers(dest="command", required=True)

    f = sub.add_parser("fetch", help="may this URL be fetched (robots.txt only)")
    f.add_argument("url")
    f.add_argument("--robots", metavar="FILE",
                   help="the site's robots.txt, as a file; omitted means none was found")
    f.set_defaults(func=cmd_fetch)

    i = sub.add_parser("import", help="import records into a corpus directory")
    i.add_argument("file", help="JSON: a list of records, or {records: [...]}")
    i.add_argument("--subject", required=True, metavar="NAME",
                   help="whose method is being reconstructed")
    i.add_argument("--tier", required=True, choices=list(SOURCE_TIERS),
                   help="source tier; depends on the publication, not on the record")
    i.add_argument("--corpus", required=True, metavar="DIR")
    i.set_defaults(func=cmd_import)

    g = sub.add_parser("gates", help="run every gate on a bundle")
    g.add_argument("bundle", help="bundle JSON")
    g.add_argument("--corpus", required=True, metavar="DIR")
    g.add_argument("--eval-manifest", metavar="FILE",
                   help="the eval manifest these holdout observations answer")
    g.add_argument("--eval-run", metavar="FILE",
                   help="the recorded run that produced them; with the "
                        "manifest, B-reconcile requires the bundle to state "
                        "what the harness measured")
    g.set_defaults(func=cmd_gates)

    k = sub.add_parser("package", help="gate, then write the zip if every gate passed")
    k.add_argument("bundle", help="bundle JSON")
    k.add_argument("--corpus", required=True, metavar="DIR")
    k.add_argument("--out", required=True, metavar="DIR")
    k.add_argument("--eval-manifest", metavar="FILE",
                   help="the eval manifest these holdout observations answer")
    k.add_argument("--eval-run", metavar="FILE",
                   help="the recorded run that produced them; with the "
                        "manifest, B-reconcile requires the bundle to state "
                        "what the harness measured")
    k.set_defaults(func=cmd_package)

    e = sub.add_parser("eval", help="score a recorded run against an eval manifest")
    e.add_argument("manifest", help="the question set, with what the subject said")
    e.add_argument("--run", required=True, metavar="FILE",
                   help="the observations, recorded outside this tool")
    e.add_argument("--corpus", metavar="DIR",
                   help="check every ground truth against the corpus, through G2")
    e.add_argument("--subject", metavar="NAME", help="for the report heading")
    e.add_argument("--out", metavar="FILE", help="write the report here instead of stdout")
    e.set_defaults(func=cmd_eval)

    u = sub.add_parser("punct", help="the punctuation gate on Markdown files")
    u.add_argument("paths", nargs="*", metavar="PATH")
    u.set_defaults(func=cmd_punct)

    return p


def main(argv: List[str] | None = None) -> int:
    """argv defaults to sys.argv[1:] so the console script can call main()."""
    force_utf8()
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
