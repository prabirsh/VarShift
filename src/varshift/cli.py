"""The varshift command."""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import shutil
import sqlite3
import sys
from pathlib import Path

from . import __version__, schedule
from .advanced import ACCEPT, ALIAS, DATABASES, DOWNLOAD, OWN_FILE, get_database
from .annotate import Annotator
from .answer import Answer, choice_table, decide, error_line, render_answer, render_choices, summary_line
from .batch import annotate_lines, annotate_list, annotate_vcf, split_queries, vcf_columns
from .builds import parse_build
from .commandline import COMMANDS, Values, parse, render_help
from .config import data_dir_and_source, default_data_dir, forget_setting, is_windows_mount, load_settings, resolve_data_dir, save_setting
from .errors import DataError, InputError, OutsideSlice, ReferenceMismatch, ResolveError, SetupError, VarShiftError
from .examples import render_examples
from .output import ReportContext, ReportFolder, ScreenSink, default_folder, format_of, open_file_sink, render_card
from .pipeline import runlog
from .progress import Progress
from .quickstart import FINISH, follows, named, pending, slices
from .session import Session
from .store import DataStore
from .suggest import Option, Question, apply_choice, option_texts, suggest, typo_note, typo_question
from .term import SETTINGS, Terminal
from .updates import check_in_background, clear_applied, event_lines, finish_in_background, notice_lines, read_status, update_in_background
from .vcf import looks_like_vcf

log = logging.getLogger("varshift")
_OUT_OF_MEMORY = (
    "The system ran out of free memory. Close other large programs and run the same command again: finished steps are kept. "
    "In WSL, this happens when reading a Windows drive under /mnt, so keep the data on the Linux disk, or use PowerShell."
)
_PARALLEL_FROM = 1024 * 1024


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # A Windows console can't show every character. Replace those rather than stop.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    try:
        arguments = sys.argv[1:] if argv is None else argv
        if not arguments and _at_a_terminal():
            return _start(Values("start"))
        values = parse(arguments)
        return HANDLERS[values.command](values)
    except VarShiftError as exc:
        _report(exc)
        return 1
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        if exc.errno == errno.ENOMEM:
            print(_OUT_OF_MEMORY, file=sys.stderr)
        _point_to_log(exc)
        return 1
    except Exception as exc:
        # Something unforeseen in a setup, update or add: its log has the traceback, so point to that.
        if getattr(exc, "log_path", None) is None:
            raise
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        _point_to_log(exc)
        return 1


def _report(exc: VarShiftError) -> None:
    print(f"error: {exc}", file=sys.stderr)
    for line in getattr(exc, "tried", []):
        print(f"  tried {line}", file=sys.stderr)
    _point_to_log(exc)


def _point_to_log(exc: BaseException) -> None:
    """After an error in a logged run: one next step chosen by the kind of error, then the log's path."""
    from .pipeline.fetch import NoSpace, Unreachable
    from .pipeline.lock import LockHeld

    path = getattr(exc, "log_path", None)
    if path is None:
        return
    if isinstance(exc, Unreachable):
        step = "Check the internet connection, then run the same command again. It carries on where it stopped."
    elif isinstance(exc, NoSpace) or getattr(exc, "errno", None) == errno.ENOSPC:
        step = "Free some space, or move the data folder to a disk with more room and give it with data=."
    elif isinstance(exc, (LockHeld, DataError)):
        step = ""  # their message says what to do
    else:
        step = "If it happens again, please report it, with the log file below."
    if step:
        print(step, file=sys.stderr)
    print(f"The full log is in {path}", file=sys.stderr)


def _help(values: Values) -> int:
    print(render_help(values.positional))
    return 0


def _version(values: Values) -> int:
    print(f"VarShift {__version__}")
    return 0


def _examples(values: Values) -> int:
    term = _terminal(values)
    term.write(render_examples(term))
    return 0


def _at_a_terminal() -> bool:
    """For varshift with nothing after it: open the guided start only when a person is there."""
    try:
        return _terminal(Values("start")).interactive
    except InputError:
        return False  # a bad saved colour; the command list still shows, and start would say what to fix


def _start(values: Values) -> int:
    term = _terminal(values)
    if not term.interactive:
        print("varshift start needs a terminal. For scripts and pipes, use: varshift annotate", file=sys.stderr)
        return 1
    mode = _mode(values)
    build = parse_build(values.get("build")) if values.get("build") else None
    data_dir = resolve_data_dir(values.get("data"))
    try:
        store = DataStore(data_dir)
    except DataError:
        pass  # the session offers the demo data or setup
    else:
        try:
            for line in notice_lines(data_dir, store.manifest):
                term.write(line + "\n")
            check_in_background(data_dir, store.manifest)
        finally:
            store.close()
    session = Session(
        # Opened again after setup, which may have chosen another folder.
        lambda: DataStore(resolve_data_dir(values.get("data"))),
        term,
        Path.cwd(),
        build=build,
        mode=mode,
        setup=lambda: _setup(Values("setup")),
    )
    code = session.run()
    # The folder again: setup during the session may have chosen another.
    update_in_background(resolve_data_dir(values.get("data")))
    return code


# annotate
def _annotate(values: Values) -> int:
    source = values.positional
    mode = _mode(values)
    for name in ("show", "links"):
        if values.get(name) not in (None, "all"):
            raise InputError(f"{name}= takes all, not {values.get(name)!r}")
    term = _terminal(values)
    data_dir = resolve_data_dir(values.get("data"))
    store = DataStore(data_dir)
    try:
        notices = notice_lines(data_dir, store.manifest)
        for line in notices:
            print(line, file=sys.stderr)
        check_in_background(data_dir, store.manifest)
        context = ReportContext(
            input_name=Path(source).name if Path(source).is_file() else source,
            installed=store.installed(),
            versions=store.versions(),
            notices=[line.strip() for line in notices],
        )
        annotator = Annotator(store, all_transcripts=values.get("transcripts") == "all")
        build, gene = values.get("build"), values.get("gene") or ""
        if looks_like_vcf(source):
            context.prefix = vcf_columns(Path(source))
            workers = _worker_count(values, source)  # a bad workers= stops here, before any output starts
            sink = _sink_for_file(source, values, context)
            return _fill(sink, lambda: annotate_vcf(annotator, Path(source), sink, build, workers, mode))
        if Path(source).is_file():
            sink = _sink_for_file(source, values, context)
            return _fill(sink, lambda: annotate_list(annotator, Path(source), sink, build, gene, mode))
        on_screen = not values.get("out") and (values.get("format") or "card") == "card"
        queries = split_queries(source)
        if len(queries) > 1 and on_screen:
            return _show_queries(annotator, queries, values, mode, term)
        if len(queries) > 1:
            # Several queries are handled as a list file with these lines, so one failing doesn't stop the rest.
            sink = _sink_for_single(values, context)
            return _fill(sink, lambda: annotate_lines(annotator, enumerate(queries, 1), sink, build, gene, mode, label="query"))
        text = queries[0] if queries else source
        try:
            records = annotator.annotate_text(text, build, gene, mode)
        except (InputError, ResolveError, ReferenceMismatch) as exc:
            records = _suggest_instead(annotator, text, exc, values, mode, term, on_screen)
            if records is None:
                return 1
        if on_screen and term.interactive:
            records = _ask_about_typo(annotator, text, records, values, mode, term)
            if records is None:
                return 1
        if on_screen:
            return _show_answer(records, values, mode, term)
        sink = _sink_for_single(values, context)
        for record in records:
            sink.write(record)
        sink.close()
        if hasattr(sink, "final_path"):
            print(f"Wrote {len(records)} result(s) to {sink.final_path}", file=sys.stderr)
        return 0
    finally:
        store.close()
        # Only now, with the results written: anything new is fetched and built while you get on.
        update_in_background(data_dir)


_MODES = {"tumour": "tumour", "tumor": "tumour", "inherited": "inherited", "none": None}


def _mode(values: Values) -> str | None:
    """mode=, else the saved setting. None when there is no mode."""
    if values.get("mode"):
        return _mode_named(values.get("mode"))
    saved = load_settings().get("mode") or "none"
    try:
        return _mode_named(saved)
    except InputError:
        raise InputError(f"the saved mode {saved!r} isn't tumour, inherited or none; to clear it: varshift config mode=none") from None


def _mode_named(word: str) -> str | None:
    if word.lower() not in _MODES:
        raise InputError(f"mode must be tumour, inherited or none, not {word!r}")
    return _MODES[word.lower()]


def _terminal(values: Values) -> Terminal:
    """The screen VarShift writes to, and asks on only when a person is there. Tests patch this."""
    given = values.get("color")
    setting = given or load_settings().get("color") or "auto"
    try:
        return Terminal.detect(setting)
    except ValueError:
        if given:
            raise InputError(f"color must be auto, yes or no, not {setting!r}") from None
        raise InputError(f"the saved colour {setting!r} isn't auto, yes or no; to reset it: varshift config color=auto") from None


FORMAT_HINT = "Not sure of the format? See: varshift examples"


def _suggest_instead(annotator: Annotator, text: str, error: VarShiftError, values: Values, mode, term: Terminal, on_screen: bool):
    """A description failed. Offer what it probably meant: ask when someone can answer, else say it.

    Returns the records of the chosen suggestion, or None when nothing was annotated (the reason is printed).
    """
    build, gene = values.get("build"), values.get("gene") or ""
    question = suggest(annotator.store, text, error, build, gene=gene)
    if not (on_screen and term.interactive and question is not None and question.options):
        _report(error)
        if question is not None and question.options:
            print(f"Did you mean: {', '.join(option_texts(question)[:5])}", file=sys.stderr)
        else:
            print(question.text if question is not None else FORMAT_HINT, file=sys.stderr)
        return None
    option = _choose_option(term, question)
    if option is None:
        return None
    # Annotated once, as if it had been typed. If it fails too, that error is shown as it is.
    return apply_choice(annotator.annotate_text(option.text, option.build or build, gene, mode), text, option)


def _ask_about_typo(annotator: Annotator, text: str, records: list[dict], values: Values, mode, term: Terminal):
    """It fitted only a transcript other than the default, which is often a typo: ask which was meant.

    Returns the records to show, or None when the question was cancelled.
    """
    question = typo_question(records)
    if question is None:
        return records
    option = _choose_option(term, question)
    if option is None:
        return None
    if option.keep:
        return records
    return apply_choice(annotator.annotate_text(option.text, values.get("build"), values.get("gene") or "", mode), text, option)


def _choose_option(term: Terminal, question: Question) -> Option | None:
    """A numbered question at the terminal. The chosen option, or None, with a message, when cancelled."""
    width = max(len(option.label) for option in question.options)
    picked = term.choose(term.style(question.text, "strong"), [f"{o.label:<{width}}  {o.detail}" for o in question.options])
    if picked is None:
        print("Nothing annotated.", file=sys.stderr)
        return None
    return question.options[picked[0]]


def _show_answer(records: list[dict], values: Values, mode: str | None, term: Terminal) -> int:
    """One description on the screen: the best match's card, or a choice."""
    if values.get("show") == "all":
        for record in records:
            term.write(render_card(record) + "\n")
        return 0
    answer = decide(records)
    links_all = values.get("links") == "all"
    if answer.kind != "choice":
        term.write(render_answer(answer, term, mode, links_all))
        return 0
    if not term.interactive:
        term.write(render_choices(answer, term))
        term.write("Each is a different variant. To see all in full: show=all\n")
        if typo_note(records):
            term.write(typo_note(records) + "\n")
        return 0
    heading, rows = choice_table(answer, term)
    if len(rows) < len(answer.records):
        heading += f"\n(the first {len(rows)} of {len(answer.records)}; a more specific description narrows them)"
    picked = term.choose(heading, rows, allow_all=True)
    if picked is None:
        print("Nothing chosen.", file=sys.stderr)
        return 1
    for index in picked:
        record = answer.records[index]
        chosen = Answer(answer.raw, answer.read_as, "single", [record], best=record)
        term.write("\n" + render_answer(chosen, term, mode, links_all))
    return 0


def _show_queries(annotator: Annotator, queries: list[str], values: Values, mode: str | None, term: Terminal) -> int:
    """Several descriptions on the screen: one numbered line each, then how to see one in full."""
    build, gene = values.get("build"), values.get("gene") or ""
    width = min(max(len(query) for query in queries), 30)
    example = None
    for number, text in enumerate(queries, 1):
        try:
            records = annotator.annotate_text(text, build, gene, mode)
        except VarShiftError as exc:
            texts = option_texts(suggest(annotator.store, text, exc, build, fast_only=True, gene=gene))
            message = f"did you mean {texts[0]}? ({exc})" if texts else str(exc)
            term.write(error_line(number, text, message, term, width) + "\n")
            continue
        example = example or text
        term.write(summary_line(number, decide(records), term, width) + "\n")
        if typo_note(records):
            term.write(f"     {typo_note(records)}\n")
    words = "".join(f" {name}={values.get(name)}" for name in ("build", "gene", "mode") if values.get(name))
    term.write(f'To see one in full: varshift annotate "{example or queries[0]}"{words}\n')
    term.write("To save them all, with every link: add out=results.xlsx\n")
    return 0


def _worker_count(values: Values, source: str) -> int:
    if values.get("workers"):
        return max(_whole_number(values, "workers", 1), 1)
    # Starting processes takes a moment, so a small file is quicker in just one.
    return 1 if Path(source).stat().st_size < _PARALLEL_FROM else min(os.cpu_count() or 1, 4)


def _sink_for_single(values: Values, context: ReportContext):
    out = values.get("out")
    if out:
        _check_out(out)
        if format_of(out) is None:
            return ReportFolder(out, context, values.has("replace"))
        return open_file_sink(out, context, values.has("replace"))
    return ScreenSink(_screen_format(values), context)


# Endings that name a kind of file, so out= with one of them was meant as a file, not as a folder.
_FILE_ENDINGS = {".csv", ".xls", ".xlsm", ".ods", ".vcf", ".gz", ".bgz", ".pdf", ".doc", ".docx", ".htm", ".md", ".xml", ".zip"}


def _check_out(out: str, source: str | None = None) -> None:
    """Refuse an out= that would lose work or surprise: the input itself, or a file ending VarShift doesn't write."""
    target = Path(out)
    if source is not None and target.resolve() == Path(source).resolve():
        raise InputError(f"out= names the input file {source}; choose another name, or the input would be overwritten")
    if format_of(out) is None and target.suffix.lower() in _FILE_ENDINGS and not target.is_dir():
        raise InputError(
            f"VarShift can't write {target.suffix} files; use out=NAME.tsv (opens in Excel too), .xlsx, .html, .json or .jsonl, "
            "or a folder name for all three reports"
        )


def _fill(sink, work) -> int:
    """Run work into sink. If VarShift stops it with an error, the half-written files go too.

    A run stopped with Ctrl+C keeps its .incomplete files, as the docs promise, so it can't pass for finished.
    """
    try:
        counts = work()
        return _finish_file(sink, counts)
    except Exception:
        if hasattr(sink, "abandon"):
            sink.abandon()
        raise


def _screen_format(values: Values) -> str:
    fmt = values.get("format") or "card"
    if fmt not in ("card", "json", "jsonl", "tsv"):
        raise InputError(f"format must be card, json, jsonl or tsv, not {fmt!r}")
    return fmt


def _sink_for_file(source: str, values: Values, context: ReportContext):
    out = values.get("out")
    if values.get("format"):
        if out:
            raise InputError("use out= or format=, not both")
        return ScreenSink(_screen_format(values), context)
    if out:
        _check_out(out, source)
    if out and format_of(out) is not None:
        return open_file_sink(out, context, values.has("replace"))
    return ReportFolder(out or default_folder(source), context, values.has("replace"))


def _finish_file(sink, counts) -> int:
    sink.close()
    summary = ", ".join(f"{name.replace('_', ' ')}: {value:,}" for name, value in counts.items())
    print(summary, file=sys.stderr)
    if isinstance(sink, ReportFolder):
        print(f"Open this to explore the results: {sink.paths[0]}", file=sys.stderr)
        for path in sink.paths[1:]:
            print(f"Also written: {path}", file=sys.stderr)
    elif hasattr(sink, "final_path"):
        print(f"Wrote {sink.final_path}", file=sys.stderr)
    return 0


# setup
_BUILD_CHOICES = {"1": "hg19", "2": "hg38", "3": "both", "hg19": "hg19", "hg38": "hg38", "both": "both"}
_CORE_NEEDS = {
    "hg19": ("about 1.7 GB", "about 5 GB", "about 15 GB", "about 45 minutes"),
    "hg38": ("about 1.9 GB", "about 5 GB", "about 15 GB", "about 45 minutes"),
    "both": ("about 3.0 GB", "about 10 GB", "about 25 GB", "about 1.5 hours"),
}


def _ask(question: str, default: str = "") -> str:
    prompt = f"{question} [{default}] " if default else f"{question} "
    try:
        answer = input(prompt).strip()
    except EOFError:
        return default
    return answer or default


def _ask_build() -> str:
    print("\nWhich genome build do you work with?")
    print("  1  hg19 (GRCh37)")
    print("  2  hg38 (GRCh38)")
    print("  3  Both. Results then always show the position on both builds")
    while True:
        answer = _ask("Your choice, 1, 2 or 3:", "3").lower()
        if answer in _BUILD_CHOICES:
            return _BUILD_CHOICES[answer]
        print("Please type 1, 2 or 3.")


def _ask_advanced() -> list[str]:
    choices = [db for db in DATABASES.values() if db.access in (DOWNLOAD, ACCEPT)]
    print("\nAdvanced databases are optional, and can be added any time later.")
    for number, database in enumerate(choices, 1):
        print(f"  {number:>2}  {database.title:<34} {database.transfer}")
    print("Databases that need your own account (COSMIC, OMIM, SpliceAI, PrimateAI) are added later: varshift databases")
    answer = _ask("Numbers to add now, separated by commas, or press Enter for none:")
    picked = []
    for item in answer.split(","):
        item = item.strip()
        if not item:
            continue
        if item.isdigit() and 1 <= int(item) <= len(choices):
            picked.append(choices[int(item) - 1].name)
        else:
            print(f"Skipping {item!r}: not one of the numbers shown.")
    return picked


def _refuse_windows_drive(values: Values, data_dir: Path, instead: str) -> None:
    """Setup, update and add build databases, which from WSL on a Windows drive can run out of memory."""
    if is_windows_mount(data_dir) and not values.has("windowsdrive"):
        raise InputError(
            f"{data_dir} is a Windows drive seen from WSL. Building databases there can stop with 'Cannot allocate memory', "
            f"and measured about 30 times slower. {instead} To build here anyway, add the word windowsdrive"
        )


def _setup(values: Values) -> int:
    from .pipeline.manager import DataManager, SetupIncomplete

    interactive = sys.stdin.isatty() and not values.has("yes")
    print("VarShift setup")
    build = values.get("build")
    if build is None:
        build = _ask_build() if interactive else "both"
    build = _BUILD_CHOICES.get(build.lower())
    if build is None:
        raise InputError("build must be hg19, hg38 or both")
    origin = values.get("from")
    if origin is not None and origin.lower() not in ("pack", "sources"):
        raise InputError(f"from= takes pack or sources, not {origin!r}")
    origin = origin and origin.lower()
    if origin == "pack" and values.has("rebuild"):
        raise InputError("rebuild builds every database here from its sources, so leave out from=pack, or leave out rebuild")
    data_text = values.get("data")
    if data_text is None and interactive:
        data_text = _ask("\nWhere should the data go?", str(resolve_data_dir()))
    data_dir = resolve_data_dir(data_text)
    _refuse_windows_drive(
        values,
        data_dir,
        f"Use a folder on the Linux disk, such as data={default_data_dir()}, or run setup from PowerShell, after which WSL can read the same folder.",
    )
    with_names = values.items("with")
    if interactive and not with_names:
        with_names = _ask_advanced()
    accepted = set(values.items("accept"))
    for name in with_names:
        database = get_database(name)
        if database is None:
            raise InputError(f"no advanced database named {name}; see: varshift databases")
        if database.access == OWN_FILE:
            raise InputError(f"{database.title} needs your own file. After setup, run: varshift add {database.name} file=PATH accept")
        if database.access == ACCEPT and database.name not in accepted:
            print(f"\n{database.title}: {database.license}")
            if interactive and _ask("Does that fit your use? yes or no:", "no").lower() in ("y", "yes"):
                accepted.add(database.name)
            else:
                raise InputError(f"{database.title} needs you to accept its terms; add accept={database.name} if they fit your use")
    builds = ["hg19", "hg38"] if build == "both" else [build]
    manager = DataManager(data_dir)
    # With nothing left to install there is nothing to ask GitHub about.
    packs = {} if origin == "sources" or values.has("rebuild") or manager.is_set_up(builds) else _packs_for(manager, builds)
    print(f"\nThis will install: {' and '.join(builds)} into {data_dir}")
    if with_names:
        print(f"  Advanced   {', '.join(with_names)}")
    if packs:
        needs = manager.pack_needs(builds, packs)
        _print_pack_needs(needs)
        question = _pack_question(list(packs), needs) if needs.now or needs.later else "Start? [Y/n]"
        if interactive and origin is None and _ask(question).lower() not in ("", "y", "yes"):
            packs = {}
            _print_source_needs(build)
            if _ask("Build it here from the original servers instead? yes or no:", "no").lower() not in ("y", "yes"):
                print("Nothing was changed.")
                return 1
    else:
        _print_source_needs(build)
        if interactive and _ask("Start? yes or no:", "yes").lower() not in ("y", "yes"):
            print("Nothing was changed.")
            return 1
    # Saved first, so that running setup again after an interruption offers this same folder.
    save_setting("data_dir", str(data_dir))
    declined = []

    def confirm(problems: dict) -> bool:
        print("\nThese servers did not answer, so what needs them would fail:")
        for problem in problems.values():
            print(f"  {problem}")
        if _ask("Carry on with the rest? yes or no:", "yes").lower() in ("y", "yes"):
            return True
        declined.append(problems)
        return False

    # The command that finishes a setup that built only part of what it should.
    chosen = [f"from={origin}"] if origin else []
    again = " ".join(["varshift setup", f"build={build}", *chosen, *(f"with={name}" for name in with_names), *(f"accept={name}" for name in sorted(accepted))])
    with Progress.for_terminal(), runlog.run_log(data_dir, "setup") as log_path:
        try:
            manager.setup(builds, {}, values.has("rebuild"), confirm=confirm if interactive else None, packs=packs)
        except SetupIncomplete as incomplete:
            unfinished = incomplete
            runlog.note(unfinished.summary(again))
        else:
            unfinished = None
            if not declined:
                if pending(data_dir) and any(manager.needs_genome(get_database(name).name) for name in with_names):
                    manager.finish_packs()
                for name in with_names:
                    manager.add(name, {"accepted": True})
    if declined:
        print("Nothing was installed. Run varshift setup again once the servers answer.")
        return 1
    if unfinished is not None:
        # The advanced databases and the check with known variants wait for the core to be whole.
        print(f"\n{unfinished.summary(again)}", file=sys.stderr)
        if log_path is not None:
            print(f"The full log is in {log_path}", file=sys.stderr)
        return 1
    print(f"\nInstalled into {data_dir}. Checking it with known variants.", file=sys.stderr)
    values.options["data"] = str(data_dir)
    code = _selftest(values)
    if coming := pending(data_dir):
        rest = f"The rest of the genome ({_size_text(sum(item['size'] for item in coming.values()))})"
        if finish_in_background(data_dir):
            rest += " is downloading in the background; varshift status shows how far it has got."
        else:
            rest += f" downloads after your next run, or now with: {FINISH}"
        print(f"\n{'Ready: you can annotate now. ' if code == 0 else ''}{rest}")
    return code


def _packs_for(manager, builds: list[str]) -> dict[str, dict]:
    """The ready-built data there is for these builds. For a build without any, says why."""
    packs, problems = manager.read_packs(builds)
    for build, problem in problems.items():
        print(f"\nNo ready-built {build} data: {str(problem).rstrip('.')}")
        print(f"{build} is built here from the original servers instead.")
    return packs


def _print_source_needs(build: str) -> None:
    transfer, kept, free, duration = _CORE_NEEDS[build]
    print(f"  Download   {transfer}")
    print(f"  Disk       {kept} kept, and keep {free} free during setup")
    print(f"  Time       {duration} on a 2 MB/s connection. If it stops, run it again and it carries on")


def _print_pack_needs(needs) -> None:
    """The sizes are the pack's own, from its list of files."""
    if needs.now:
        minutes = _build_time_text(needs.now / (2 * 1024**2))
        print(f"  Download   {_size_text(needs.now)} to start" + (f", then {_size_text(needs.later)} in the background" if needs.later else ""))
        print(f"  Time       {minutes} on a 2 MB/s connection, and then you can annotate. If it stops, run it again and it carries on")
    elif needs.later:
        print(f"  Download   {_size_text(needs.later)} in the background")
    if needs.disk:
        print(f"  Disk       {_size_text(needs.disk)} more, once everything is here")
    if needs.built_here:
        print(f"  Built here {', '.join(needs.built_here)}, from the original servers")


def _pack_question(builds: list[str], needs) -> str:
    """Download ready-built hg19 data from GitHub: 506 MB to start, then 905 MB in the background? [Y/n]"""
    parts = [f"{_size_text(needs.now)} to start"] if needs.now else []
    parts += [f"{'then ' if parts else ''}{_size_text(needs.later)} in the background"] if needs.later else []
    return f"Download ready-built {' and '.join(builds)} data from GitHub: {', '.join(parts)}? [Y/n]"


def _add(values: Values) -> int:
    from .pipeline.manager import DataManager

    data_dir = resolve_data_dir(values.get("data"))
    database = get_database(values.positional)
    if database is None:
        raise InputError(f"no advanced database named {values.positional}; see: varshift databases")
    if database.access == ALIAS:
        print(f"{database.title}: {database.provides}.")
        print(f"To get it, run: varshift add {database.alias_of}")
        return 0
    _refuse_windows_drive(values, data_dir, f"Run varshift add {database.name} from PowerShell instead, which uses the same folder.")
    accepted = values.has("accept")
    if database.access in (ACCEPT, OWN_FILE) and not accepted and sys.stdin.isatty():
        print(f"{database.title}: {database.license}")
        accepted = _ask("Does that fit your use? yes or no:", "no").lower() in ("y", "yes")
    if database.access == DOWNLOAD and sys.stdin.isatty() and not values.has("yes"):
        print(f"{database.title}: {database.provides}")
        print(f"  Transfer  {database.transfer}\n  Kept      {database.kept}")
        if _ask("Start? yes or no:", "yes").lower() not in ("y", "yes"):
            print("Nothing was changed.")
            return 1
    options = {"accepted": accepted, "file": values.get("file"), "scope": values.get("scope"), "chrom": values.items("chrom"), "build": values.get("build")}
    with Progress.for_terminal(), runlog.run_log(data_dir, "add"):
        done = DataManager(data_dir).add(database.name, options)
    for item in done:
        print(f"{item['artifact']}: {item['stats'].get('rows', 'installed')} rows, {item['seconds']} s")
    return 0


def _remove(values: Values) -> int:
    from .pipeline.manager import DataManager

    gone = DataManager(resolve_data_dir(values.get("data"))).remove(values.positional)
    print("Removed: " + ", ".join(gone))
    return 0


def _databases(values: Values) -> int:
    data_dir = resolve_data_dir(values.get("data"))
    installed: list[str] = []
    try:
        store = DataStore(data_dir)
        installed = store.installed()
        store.close()
    except VarShiftError:
        print(f"Nothing is installed in {data_dir} yet. Start with: varshift setup\n")
    print("Core databases, installed by setup: UCSC reference, RefSeq, GENCODE, MANE, ClinVar, HGNC, UniProt, Pfam, CIViC,")
    print("ClinGen gene curation, gnomAD gene constraint, HPO, and, when both builds are set up, the hg19 to hg38 mapping.\n")
    print("Advanced databases, optional:\n")
    for database in DATABASES.values():
        have = any(a == database.name or a.startswith(f"{database.name}.") for a in installed)
        if database.access == ALIAS:
            status = f"comes with {database.alias_of}"
        else:
            status = "INSTALLED" if have else "not installed"
        print(f"{database.title} ({database.name}): {status}")
        print(f"  {database.provides}")
        print(f"  Transfer: {database.transfer}.  Kept: {database.kept}")
        print(f"  Licence: {database.license}")
        if database.access == OWN_FILE:
            print(f"  How to get it: {database.get_it}")
            print(f"  Then run: varshift add {database.name} file=PATH accept")
        elif database.access == ACCEPT:
            print(f"  To add: varshift add {database.name} accept")
        elif database.access == DOWNLOAD:
            print(f"  To add: varshift add {database.name}")
        print()
    return 0


# update and rollback
def _update(values: Values) -> int:
    from .pipeline.manager import DataManager

    data_dir = resolve_data_dir(values.get("data"))
    if values.has("background"):
        # Started by updates.py after a run, with no one to answer: it records what happened instead.
        from .pipeline import background

        return background.run_background(data_dir)
    if not values.has("check"):
        _refuse_windows_drive(
            values, data_dir, "Run varshift update from PowerShell instead, which uses the same folder. varshift update check works here, as it changes nothing."
        )
    manager = DataManager(data_dir)
    declined = []

    def confirm(due: list) -> bool:
        print("To update: " + ", ".join(item.artifact for item in due))
        if _ask(_update_question(due)).lower() in ("", "y", "yes"):
            return True
        declined.append(due)
        return False

    asking = sys.stdin.isatty() and not values.has("yes") and not values.has("check")
    # A check changes nothing and shows all it finds, so only a real update keeps a log.
    logged = contextlib.nullcontext() if values.has("check") else runlog.run_log(data_dir, "update")
    coming = {} if values.has("check") else pending(data_dir)
    with Progress.for_terminal(), logged as log_path:
        # The rest of a setup from the ready-built data comes first: ClinVar, for one, is built with the whole genome.
        finished, missing = manager.finish_packs() if coming else ([], {})
        items = manager.update(values.items("approve"), check_only=values.has("check"), confirm=confirm if asking else None)
    if finished:
        print(f"{_capital(named(finished))} {'are' if named(finished).endswith('s') else 'is'} here now.")
    for name, reason in missing.items():
        print(f"{_capital(named([name]))} is still to come: {reason}")
    failed = bool(missing)
    updated = 0
    waiting = 0
    for item in items:
        label = {"none": "up to date", "updated": "UPDATED", "failed": "FAILED", "available": "new version"}.get(item.action, item.action.replace("_", " "))
        detail = item.detail if item.action != "none" else ""
        if item.action in ("available", "needs_approval") and item.sizes:
            detail = f"{_update_cost(item)}; {detail}"
        print(f"{item.artifact:24} {label:16} {detail}")
        failed = failed or item.action in ("failed", "error")
        updated += item.action == "updated"
        waiting += item.action in ("needs_approval", "available", "prepared")
    clear_applied(data_dir, [item.artifact for item in items if item.action in ("updated", "none")])
    if declined:
        print("\nNothing was changed.")
        return 1
    if values.has("check"):
        print(f"\n{waiting} new, nothing changed.")
    else:
        print(f"\n{updated} updated, {waiting} waiting for you.")
    if failed and log_path is not None:
        print(f"The full log is in {log_path}")
    return 1 if failed else 0


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def _size_text(size: int) -> str:
    from .progress import size_text

    return size_text(size)


def _download_text(items: list) -> str:
    from .pipeline.manager import download_total

    total, complete = download_total(items)
    if not total:
        return "files of unknown size"
    return _size_text(total) if complete else f"at least {_size_text(total)}"


def _build_time_text(seconds: float) -> str:
    from .progress import duration_label

    return "under a minute" if seconds < 60 else f"about {duration_label(seconds)}"


def _update_cost(item) -> str:
    """What one update costs, as `varshift update check` shows it: 412 MB, about 10 min to build."""
    text = _download_text([item])
    if item.build_seconds is not None:
        text += f", {_build_time_text(item.build_seconds)} to build"
    return text


def _update_question(due: list) -> str:
    """Download 412 MB and build for about 35 min? The time is from each database's last build."""
    question = f"Download {_download_text(due)} and build"
    if all(item.build_seconds is not None for item in due):
        question += f" for {_build_time_text(sum(item.build_seconds for item in due))}"
    return question + "? [Y/n]"


def _rollback(values: Values) -> int:
    from .pipeline.manager import DataManager

    restored = DataManager(resolve_data_dir(values.get("data"))).rollback(values.get("to"))
    print("Restored: " + ", ".join(restored))
    return 0


CHANGES_SHOWN = 10


def _changes(values: Values) -> int:
    from .pipeline.changes import latest_summaries, state_of, summary_lines
    from .pipeline.manager import REPORT_DIR, DataManager

    data_dir = resolve_data_dir(values.get("data"))
    reports = data_dir / REPORT_DIR
    summaries = latest_summaries(reports, CHANGES_SHOWN)
    if not summaries:
        print("No changes recorded yet. Each update that installs a new version of a database records what changed in it.")
        return 0
    manifest = DataManager(data_dir).load_manifest()
    print("What the latest updates changed, newest first:")
    for summary in summaries:
        print()
        for line in summary_lines(summary, state_of(summary, manifest), reports):
            print(line)
    older = len(list(reports.glob("changes-*.json"))) - len(summaries)
    if older > 0:
        print(f"\n{older} older summaries are in {reports}")
    return 0


# information
def _status(values: Values) -> int:
    data_dir = resolve_data_dir(values.get("data"))
    store = DataStore(data_dir)
    try:
        manifest = store.manifest
        print(f"Data folder   {data_dir}")
        print(f"Builds        {', '.join(manifest.get('builds', []))}")
        if started := slices(manifest):
            print(f"Genome        {' and '.join(started)} quick start: genes and ClinVar positions. {follows(data_dir, manifest)}")
        print(f"Last updated  {manifest.get('updated')}")
        print(f"Update check  {read_status(data_dir).get('checked_at', 'not run yet')}")
        print(schedule.status_line(data_dir))
        # The one-time news stays for the next run; the list below has it anyway.
        for line in notice_lines(data_dir, manifest, news=False):
            print(line)
        print()
        for line in event_lines(data_dir):
            print(line)
        print(f"\n{'Database':24} {'Version':12} {'Updates':10} {'Size':>10}")
        for name, entry in sorted(manifest.get("files", {}).items()):
            # An entry may come from a newer VarShift, or a hand edit, so nothing in it is taken for granted.
            size = sum(item.get("size") for item in entry.get("files", {}).values() if isinstance(item.get("size"), int))
            version = str((entry.get("source") or {}).get("version") or "unknown")
            print(f"{name:24} {version:12} {str(entry.get('policy') or ''):10} {size / 1024**2:>7,.0f} MB")
    finally:
        store.close()
    return 0


def _doctor(values: Values) -> int:
    data_dir = resolve_data_dir(values.get("data"))
    problems = 0
    version = sys.version_info
    python_ok = version >= (3, 10)
    problems += not python_ok
    print(f"{'ok' if python_ok else 'PROBLEM':8} Python {version.major}.{version.minor}.{version.micro} (3.10 or newer needed)")
    print(f"{'ok':8} SQLite {sqlite3.sqlite_version}")
    print(f"{'ok':8} Data folder {data_dir}")
    if is_windows_mount(data_dir):
        print("WARNING  This is a Windows drive seen from WSL, so lookups will be much slower than on the Linux disk")
    probe = data_dir if data_dir.exists() else data_dir.parent
    if probe.exists():
        free = shutil.disk_usage(probe).free / 1024**3
        print(f"{'ok' if free > 30 else 'WARNING':8} {free:.1f} GB free (a first setup of both builds needs about 25 GB)")
    if not (data_dir / "manifest.json").is_file():
        print("Not yet  No data installed. To install: varshift setup")
        return 1 if problems else 0
    from .pipeline.manager import DataManager

    manager = DataManager(data_dir)
    manifest = manager.load_manifest()
    print(f"{'ok':8} Installed builds: {', '.join(manifest.get('builds', []))}")
    if started := slices(manifest):
        whole = _capital(named(f"genome.{build}" for build in started))
        print(f"{'Not yet':8} {whole}: only the quick start is here, which covers genes and ClinVar positions. {follows(data_dir, manifest)}")
    for name, entry in sorted(manifest.get("files", {}).items()):
        for target in manager._artifact_paths(name, entry):
            if not target.is_file():
                print(f"PROBLEM  {target} is missing")
                problems += 1
    if values.has("verify"):
        for file_name, passed, detail in manager.verify():
            label = "PROBLEM" if not passed else ("ok" if detail == "ok" else "unchecked")
            print(f"{label:9} {file_name}: {detail}")
            problems += not passed
    for line in _updates_section(data_dir):
        print(line)
    return 1 if problems else 0


# Doctor's Updates section: what each update outcome is called, in the order they are listed.
_OUTCOMES = {
    "updated": "updated",
    "prepared": "prepared",
    "failed": "failed",
    "error": "failed",
    "needs_approval": "waiting",
    "available": "waiting",
    "held": "held back",
    "skipped": "skipped",
    "none": "up to date",
}


def _updates_section(data_dir: Path) -> list[str]:
    """The last check, run and failure, the schedule, and who holds the lock, if anyone."""
    from .pipeline.lock import DataLock
    from .updates import last_failure, local_time

    def row(label: str, text: str) -> str:
        return f"  {label:<14}{text}"

    lines = ["", "Updates"]
    status = read_status(data_dir)
    if status.get("checked_at"):
        waiting = len(status.get("items", []))
        found = f"{waiting} new version{'' if waiting == 1 else 's'} waiting" if waiting else "nothing new"
        lines.append(row("Last check", f"{local_time(status['checked_at'])}, {found}"))
    else:
        lines.append(row("Last check", "not run yet"))
    lines.append(row("Last run", _last_run(data_dir)))
    lines.append(row("Last failure", last_failure(data_dir) or "none in the last 30 days"))
    lines.append(row("Schedule", schedule.describe(data_dir) or "none"))
    holder = DataLock.holder(data_dir / ".lock")
    if holder is None:
        lock = "free"
    elif not isinstance(holder.get("pid"), int):
        lock = "held, by a run still writing its name" if holder["active"] else f"a lock no run holds; the next setup or update clears it ({data_dir / '.lock'})"
    else:
        who = f"process {holder['pid']}" + (f" on {holder['system']}" if holder.get("system") else "") + (f", since {holder['since']}" if holder.get("since") else "")
        lock = f"held by {who}" if holder["active"] else f"left by {who}, which has ended; the next setup or update clears it"
    lines.append(row("Lock", lock))
    return lines


def _last_run(data_dir: Path) -> str:
    """When the last update ran, what came of it, and its log. A check, which changes nothing, doesn't count."""
    from .updates import local_time

    for report in sorted((data_dir / "reports").glob("update-*.json"), reverse=True):
        try:
            body = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(body, dict) or body.get("check_only"):
            continue
        counts: dict[str, int] = {}
        for item in body.get("items", []):
            word = _OUTCOMES.get(item.get("action") if isinstance(item, dict) else None, "other")
            counts[word] = counts.get(word, 0) + 1
        order = [*dict.fromkeys(_OUTCOMES.values()), "other"]
        outcome = ", ".join(f"{counts[word]} {word}" for word in order if word in counts) or "nothing to update"
        text = f"{local_time(str(body.get('time', '')))}, {outcome}"
        log = body.get("log")
        # The run's own log, named in its report; gone once 20 newer runs have kept theirs.
        return f"{text}. Log: {log}" if isinstance(log, str) and Path(log).is_file() else text
    return "none yet"


def _selftest(values: Values) -> int:
    from .pipeline.selftest import run_selftest

    store = DataStore(resolve_data_dir(values.get("data")))
    try:
        results = run_selftest(store)
    finally:
        store.close()
    failed = 0
    for result in results:
        print(f"{'ok' if result['passed'] else 'FAIL':5} {result['name']}: {result['detail']}")
        failed += not result["passed"]
    print(f"{len(results) - failed} of {len(results)} known variants passed")
    return 1 if failed or not results else 0


def _validate(values: Values) -> int:
    from .pipeline.validate import render_report, run_validation

    store = DataStore(resolve_data_dir(values.get("data")))
    try:
        builds = [values.get("build")] if values.get("build") else store.builds
        results = run_validation(store, builds, _whole_number(values, "sample", 20000))
    finally:
        store.close()
    report = render_report(results)
    if values.get("report"):
        Path(values.get("report")).write_text(report, encoding="utf-8")
        print(f"Wrote {values.get('report')}", file=sys.stderr)
    else:
        print(report)
    return 0


def _whole_number(values: Values, name: str, default: int) -> int:
    text = values.get(name)
    if text is None:
        return default
    if not text.isdigit():
        raise InputError(f"{name} must be a whole number, not {text!r}")
    return int(text)


def _explain(values: Values) -> int:
    from .explain import run_explain

    mode = _mode(values)
    data_dir = resolve_data_dir(values.get("data"))
    store = DataStore(data_dir)
    try:
        return run_explain(store, values.positional, values.get("build"), values.get("gene") or "", mode)
    except OutsideSlice as exc:
        raise OutsideSlice(exc.place, follows(data_dir, store.manifest)) from None
    finally:
        store.close()


def _benchmark(values: Values) -> int:
    from .pipeline.benchmark import run_benchmark

    report = run_benchmark(resolve_data_dir(values.get("data")), _whole_number(values, "records", 3000))
    if values.get("report"):
        Path(values.get("report")).write_text(report, encoding="utf-8")
        print(f"Wrote {values.get('report')}", file=sys.stderr)
    print(report)
    return 0


def _demo(values: Values) -> int:
    from .pipeline.demo import run_demo

    return run_demo(values.get("demodir"), Path(values.get("out") or "demo_output"), values.has("replace"))


def _config(values: Values) -> int:
    # Every value is checked before any is saved, so a mistake changes nothing.
    updates, mode, color = values.get("updates"), values.get("mode"), values.get("color")
    if updates is not None and updates not in ("on", "check", "off"):
        raise InputError("updates must be on, check or off")
    mode_word = _mode_named(mode) if mode is not None else None
    if color is not None and color.lower() not in SETTINGS:
        raise InputError(f"color must be auto, yes or no, not {color!r}")
    data = resolve_data_dir(values.get("data")) if values.get("data") else None
    data_dir_and_source()  # a VARSHIFT_DATA that can't be used is reported here, before anything is saved
    autoupdate = values.get("autoupdate")
    if autoupdate is not None and autoupdate not in ("weekly", "daily", "off"):
        raise InputError("autoupdate must be weekly, daily or off")
    scheduled = resolve_data_dir(values.get("data")) if autoupdate in ("weekly", "daily") else None
    if scheduled is not None:
        schedule.check(schedule.system_kind(), scheduled)
    if updates is not None:
        save_setting("updates", updates)
    if data is not None:
        save_setting("data_dir", str(data))
    if mode is not None:
        if mode_word is None:
            forget_setting("mode")
        else:
            save_setting("mode", mode_word)
    if color is not None:
        save_setting("color", color.lower())
    # Last, as it changes the computer's schedule: everything else is saved even if this fails.
    if scheduled is not None:
        print(schedule.register(scheduled, autoupdate))
    elif autoupdate == "off":
        print(schedule.remove())
    settings = load_settings()
    _print_data_folder(settings.get("data_dir"))
    print(f"Updates                {settings.get('updates', 'on')}")
    saved = settings.get(schedule.SETTING)
    print(f"Schedule               {saved.get('frequency', 'off') if isinstance(saved, dict) else 'off'}")
    print(f"Mode                   {settings.get('mode') or 'none'}")
    print(f"Colour                 {settings.get('color') or 'auto'}")
    return 0


def _print_data_folder(saved: str | None) -> None:
    """The folder commands really use: VARSHIFT_DATA, when set, wins over the saved setting."""
    folder, source = data_dir_and_source()
    note = {"VARSHIFT_DATA": "  (from VARSHIFT_DATA)", "default": "  (the default; none saved)"}.get(source, "")
    print(f"Data folder            {folder}{note}")
    if source == "VARSHIFT_DATA" and saved and Path(saved).expanduser().resolve() != folder:
        print(f"Saved data folder      {saved}  (not used while VARSHIFT_DATA is set)")


HANDLERS = {
    "annotate": _annotate,
    "start": _start,
    "examples": _examples,
    "setup": _setup,
    "databases": _databases,
    "add": _add,
    "remove": _remove,
    "update": _update,
    "rollback": _rollback,
    "changes": _changes,
    "status": _status,
    "doctor": _doctor,
    "explain": _explain,
    "selftest": _selftest,
    "validate": _validate,
    "benchmark": _benchmark,
    "demo": _demo,
    "config": _config,
    "help": _help,
    "version": _version,
}
if set(HANDLERS) != set(COMMANDS):
    raise SetupError("every command needs a handler")
