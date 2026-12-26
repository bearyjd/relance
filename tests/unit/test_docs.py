"""P5-10 and P5-11, as far as a machine can tell: the documents name things that exist.

Checked: settings, file paths, relative links and anchors, named tests, the database revision, and
that every criterion in docs/prp/ is ticked with a named test or gives a reason. Not checked:
whether the prose is true, whether a named test proves its criterion, whether a reason is a good
one, external links, and the website in docs/index.html. Outside its section a criterion is
recognised only by a checkbox or its number. The review reports in docs/reviews/ are left out,
because they describe the code of their day.
"""

import re
from ast import Constant, parse, walk
from functools import cache
from itertools import product
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parents[2]
STATUS = "docs/STATUS.md"
STEPS = "docs/HUMAN_STEPS.md"
DESIGN = "docs/DESIGN.md"
P5 = "docs/prp/P5-hardening.md"
WAIVERS = "docs/reviews/WAIVERS.md"
Texts = dict[str, str]

# Names are read to their end, whatever they end in: a cut name could pass as the old one.
SETTING = re.compile(r"\b(?:RELANCE_\w+|POSTGRES_PASSWORD\w*)")
# Settings that no owner sets and Compose does not pass, each with its reason.
INTERNAL = {"RELANCE_HOST_NETNS": "the launcher of the isolated CLI worker sets it itself"}
# Ticked criteria that no single test can stand for, each with its reason.
NO_NAMED_TEST = {"P1-01": "it is about `make check` as a whole, which runs this file too"}

# Files that a documented command writes and git ignores, each with its source.
WRITTEN = {"eval/report.json": "`make eval`"}

TOP = r"relance|tests|scripts|ci|docs|tools|eval|\.github"
FILES = re.compile(
    rf"(?<![\w./-])(?:\./)?(?:(?:{TOP})/[\w./{{}},-]*"  # a path below one of our directories
    r"|(?:compose(?:\.[\w-]+)?\.yaml|demo\.sh|Containerfile(?:\.llm)?|Makefile|\.env\.example)\w*"
    r"|[A-Z][\w-]+\.(?:md|sql)\w*)"
)
MODULE = re.compile(r"python3? -m (relance(?:\.[\w-]+)*)")
CRITERION = re.compile(r"- \[([ x])\] (P\d-\d\d) \S")
SECTION = "## Acceptance criteria"
INTRO = "A ticked criterion names the test on `main` that proves it. An open one gives the reason."
# A checkbox, or a line that begins with the number of a criterion: only a criterion may have one.
LOOKS_LIKE_ONE = re.compile(r"\[[ xX]?\](?!\()|^\W*(?:\d+\W+)?P\d-\d+\b")


@cache
def documents() -> Texts:
    paths = [ROOT / "README.md", *(ROOT / "docs").rglob("*.md")]
    names = [path.relative_to(ROOT).as_posix() for path in paths]
    return {
        name: (ROOT / name).read_text()
        for name in names
        if not name.startswith("docs/reviews/") or name == WAIVERS
    }


@cache
def compose() -> str:
    text = "\n".join(path.read_text() for path in sorted(ROOT.glob("compose*.yaml")))
    return re.sub(r"(?m)^\s*#.*$", "", text)


@cache
def settings_read() -> frozenset[str]:
    """Return the settings the code names as a whole string, so not those in a message."""
    return frozenset(
        node.value
        for path in (ROOT / "relance").rglob("*.py")
        for node in walk(parse(path.read_text()))
        if isinstance(node, Constant)
        and isinstance(node.value, str)
        and SETTING.fullmatch(node.value)
    )


@cache
def functions() -> dict[str, frozenset[str]]:
    define = re.compile(r"(?m)^(?:async )?def (test_\w+)\(")
    return {
        path.relative_to(ROOT).as_posix(): frozenset(define.findall(path.read_text()))
        for path in (ROOT / "tests").rglob("*.py")
    }


def setting_problems(texts: Texts, composed: str, read: frozenset[str]) -> list[str]:
    owner = set(re.findall(r"\$\{(\w+)", composed))
    passed = set(re.findall(r"(?m)^\s+(RELANCE_\w+):", composed))
    named = {name: set(SETTING.findall(text)) for name, text in texts.items()}
    named[".env.example"] = set(SETTING.findall((ROOT / ".env.example").read_text()))
    found = [
        f"{document} names {setting}, which nothing uses"
        for document, settings in named.items()
        for setting in settings
        # RELANCE_LLM_* stands for every setting that begins that way.
        if not any(
            known == setting or setting.endswith("_") and known.startswith(setting)
            for known in owner | read
        )
    ]
    found += [f"{name} is not in {STEPS}" for name in owner - named[STEPS]]
    found += [f"Compose passes {name}, which no code reads" for name in passed - read]
    unset = read - passed - owner - set(INTERNAL)
    found += [f"{name} is documented nowhere" for name in unset - named[STEPS] - named[DESIGN]]
    return sorted(found)


def expand(path: str) -> list[str]:
    """Expand a/{b,c} like a shell."""
    parts = re.split(r"\{([^}]*)\}", path)
    choices = [part.split(",") if index % 2 else [part] for index, part in enumerate(parts)]
    return ["".join(choice) for choice in product(*choices)]


def path_problems(texts: Texts) -> list[str]:
    found = []
    for document, text in texts.items():
        for match in set(FILES.findall(text)):
            for path in expand(match.removeprefix("./").rstrip(".,-")):
                # A bare name such as EVAL.md may stand for the document in docs/ or docs/prp/.
                places = (ROOT / path, ROOT / "docs" / path, ROOT / "docs/prp" / path)
                if path not in WRITTEN and not any(place.exists() for place in places):
                    found.append(f"{document} names {path}, which does not exist")
        for module in set(MODULE.findall(text)):
            path = ROOT / module.replace(".", "/")
            if not path.with_suffix(".py").is_file() and not (path / "__main__.py").is_file():
                found.append(f"{document} runs {module}, which does not exist")
    return sorted(found)


@cache
def outline(text: str) -> tuple[list[str], frozenset[str]]:
    """Return the link targets of a document and its anchors, named as GitHub names them."""
    links: list[str] = []
    titles: list[str] = []
    anchors: list[str] = []
    tokens = MarkdownIt("commonmark").enable("table").parse(text)
    for before, token in zip([None, *tokens], tokens, strict=False):
        children = token.children or []
        links += [str(child.attrs["href"]) for child in children if child.type == "link_open"]
        if before is not None and before.type == "heading_open":
            title = "".join(child.content for child in children)
            slug = re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
            repeats = titles.count(slug)
            titles.append(slug)
            anchors.append(f"{slug}-{repeats}" if repeats else slug)
    return links, frozenset(anchors)


def link_problems(texts: Texts) -> list[str]:
    found = []
    for document, text in texts.items():
        for link in outline(text)[0]:
            if re.match(r"[a-z]+:", link):
                continue
            path, _, anchor = link.partition("#")
            target = ((ROOT / document).parent / path).resolve() if path else ROOT / document
            name = target.relative_to(ROOT).as_posix()
            if not target.exists():
                found.append(f"{document} links to {link}, which does not exist")
            elif anchor and anchor not in outline(texts.get(name, ""))[1]:
                found.append(f"{document} links to {link}, which has no such heading")
    return found


def named_test_problems(texts: Texts, tests: dict[str, frozenset[str]]) -> list[str]:
    """In docs/prp/ each test must be in the file named before it. Elsewhere, in any file."""
    found = []
    anywhere = frozenset[str]().union(*tests.values())
    for document, text in texts.items():
        strict = document.startswith("docs/prp/")
        for line in text.splitlines():
            defined: frozenset[str] = frozenset() if strict else anywhere
            for file, test in re.findall(r"`(?:(tests/[\w/]+\.py)|(test_\w+))`", line):
                if file and strict:
                    defined = tests.get(file, frozenset())
                elif test and test not in defined:
                    found.append(f"{document} names {test}, which is not where it says")
    return found


def criteria(text: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Return each criterion with its indented note, and the lines that are neither."""
    entries: list[tuple[str, str]] = []
    stray: list[str] = []
    inside = False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line == SECTION
        elif inside and line.startswith(("- ", "* ", "+ ")):
            entries.append((line, ""))
            continue
        elif inside and line not in ("", INTRO) and not (entries and line.startswith("  ")):
            stray.append(line)
            continue
        if LOOKS_LIKE_ONE.search(line):
            stray.append(line)
        elif inside and entries:
            head, note = entries[-1]
            entries[-1] = head, f"{note}{line}\n"
    return entries, stray


def criterion_problems(texts: Texts) -> list[str]:
    found = []
    for document, text in texts.items():
        phase = re.match(r"docs/prp/(P\d)", document)
        if phase is None:
            if document.startswith("docs/prp/"):
                found.append(f"{document} is not named after a phase")
            continue
        entries, stray = criteria(text)
        found += [f"{document}: not a criterion in its place: {line}" for line in stray]
        done: list[str] = []
        left: list[str] = []
        for head, note in entries:
            match = CRITERION.match(head)
            if match is None or not match[2].startswith(phase[1]):
                found.append(f"{document}: not a criterion: {head}")
                continue
            ticked, name = match[1] == "x", match[2]
            (done if ticked else left).append(name)
            named = re.search(r"`(?:test_\w+|tests/smoke/check_\w+\.sh)`", note)
            if ticked and not (note.startswith("  - Test") and named or name in NO_NAMED_TEST):
                found.append(f"{name} is ticked without a named test")
            if not ticked and not re.match(r"  - Open: \S", note):
                found.append(f"{name} is open without a reason")
        expected = [f"{phase[1]}-{number:02}" for number in range(1, len(done + left) + 1)]
        if not done or sorted(done + left) != expected:
            found.append(f"{document}: the criteria are not numbered from 01 without gaps")
        row = re.search(
            rf"(?m)^\| \[{phase[1]} [^|]*\| (\d+) of (\d+) \| ([^|]*)\|$", texts[STATUS]
        )
        if row is None or (int(row[1]), int(row[2])) != (len(done), len(done + left)):
            found.append(
                f"{STATUS} does not count {len(done)} of {len(done + left)} for {document}"
            )
        elif re.findall(r"P\d-\d+", row[3]) != sorted(left):
            found.append(f"{STATUS} does not list the open criteria of {document}")
    return found


def revision_problems(texts: Texts) -> list[str]:
    head = ScriptDirectory(str(ROOT / "relance/db/migrations")).get_current_head()
    places = {STATUS: r"`main` is now at (\w+)", STEPS: r"\) to revision (\w+):"}
    return [
        f"{document} does not say that the newest revision is {head}"
        for document, pattern in places.items()
        if re.findall(pattern, texts[document]) != [head]
    ]


def problems(
    texts: Texts,
    composed: str | None = None,
    read: frozenset[str] | None = None,
    tests: dict[str, frozenset[str]] | None = None,
) -> list[str]:
    return [
        *setting_problems(texts, composed or compose(), read or settings_read()),
        *path_problems(texts),
        *link_problems(texts),
        *named_test_problems(texts, tests or functions()),
        *criterion_problems(texts),
        *revision_problems(texts),
    ]


def test_the_documents_match_the_code() -> None:
    assert problems(documents()) == []


@pytest.mark.parametrize(
    "document,old,new,problem",
    [
        # A setting renamed in the documents, or one the owner can set left out of the steps.
        (STEPS, "RELANCE_RETENTION_DAYS", "RELANCE_BODY_DAYS", "RELANCE_BODY_DAYS, which nothing"),
        (STEPS, "RELANCE_RETENTION_DAYS", "RELANCE_RETENTION_DAYS2", "DAYS2, which nothing"),
        (STEPS, "RELANCE_RETENTION_DAYS", "RELANCE_RETENTION_DAYSx", "DAYSx, which nothing"),
        (STEPS, "POSTGRES_PASSWORD", "POSTGRES_PASSWORD2", "PASSWORD2, which nothing"),
        (STEPS, "RELANCE_RETENTION_DAYS", "it", "RELANCE_RETENTION_DAYS is not in"),
        (DESIGN, "RELANCE_LLM_BASE_URL", "RELANCE_LLM_URL", "RELANCE_LLM_BASE_URL is documented"),
        # Broken files, modules, links and anchors.
        (STEPS, "tests/integration/test_signal_contract.py", "tests/contract.py", "contract.py"),
        (DESIGN, "{ingest,extraction,", "{ingest,extract,", "relance/extract,"),
        (STEPS, "-m relance.web.auth", "-m relance.web.login", "relance.web.login"),
        (STEPS, "-m relance.web.auth", "-m relance.web.auth-2", "relance.web.auth-2"),
        (STEPS, "compose.yaml", "compose.yaml2", "compose.yaml2, which"),
        (STEPS, "./demo.sh", "./demo.sh2", "demo.sh2, which"),
        ("README.md", "./demo.sh", "./scripts/demo.sh", "scripts/demo.sh, which"),
        ("docs/BUILD_BRIEF.md", "P5-hardening.md", "P5-hardened.md", "P5-hardened.md, which"),
        (STEPS, "](STATUS.md)", "](STATE.md)", "links to STATE.md"),
        (STATUS, "](#known-defects-on-main)", "](#defects)", "#defects, which has no such"),
        (DESIGN, "\n## Q5. Identity\n", "\n## STATUS.md\n[x](#q5-identity)\n", "#q5-identity"),
        # Named tests, and the file they are said to be in.
        (WAIVERS, "`test_a_planted_type_", "`test_the_planted_type_", "test_the_planted_type_"),
        (P5, "test_purge_db.py", "test_backup_db.py", "test_an_interrupted_purge_completes"),
        # Criteria without evidence or a reason.
        (P5, "\n## PRs\n", "\n- [ ] P5-12 New.\n\n## PRs\n", "P5-12 is open without a reason"),
        (P5, "\n## PRs\n", "\n- [x] P5-12 New.\n\n## PRs\n", "P5-12 is ticked without"),
        (P5, "\n## PRs\n", "\n* New.\n\n## PRs\n", "not a criterion: * New."),
        # Criteria written in another form or place, which must not pass unread.
        (P5, "\n## PRs\n", "1. [ ] P5-12 New.\n\n## PRs\n", "in its place: 1. [ ] P5-12"),
        (P5, "\n## PRs\n", "  - [ ] P5-12 New.\n\n## PRs\n", "in its place:   - [ ] P5-12"),
        (P5, "\n## PRs\n", "  - P5-12 New.\n\n## PRs\n", "in its place:   - P5-12"),
        (P5, "\n## PRs\n", "\nNew, not done.\n\n## PRs\n", "in its place: New, not done."),
        (P5, "\n## PRs\n", "\n## PRs\n- [ ] P5-12 New.\n", "in its place: - [ ] P5-12"),
        (P5, "\n## PRs\n", "\n## More criteria\n- [ ] New.\n\n## PRs\n", "in its place: - [ ]"),
        (P5, "\n## PRs\n", "\n## PRs\nP5-12 New, not done.\n", "in its place: P5-12 New"),
        (P5, "\n## PRs\n", "\n## PRs\n| **P5-12** | New |\n", "in its place: | **P5-12**"),
        (P5, "\n## PRs\n", "\n## PRs\nP5-123 New, not done.\n", "in its place: P5-123"),
        (P5, "  - Open: ", "  - Open:\n", "P5-11 is open without a reason"),
        (P5, "- [ ] P5-10", "- [x] P5-10", "does not count 10 of 11"),
        (P5, "- [x] P5-09", "- [x] P5-08", "not numbered from 01"),
        (STATUS, "| P5-10, P5-11 |", "| P5-10 |", "does not list the open criteria"),
        (STATUS, "| P5-10, P5-11 |", "| P5-101, P5-11 |", "does not list the open criteria"),
        # The revision.
        (STATUS, "` is now at 00", "` is now at 100", "newest revision"),
        (STATUS, "`main` is now at 00", "`main` is now at 10", "newest revision"),
        (STEPS, ") to revision 00", ") to revision 10", "newest revision"),
    ],
)
def test_a_wrong_document_is_caught(document: str, old: str, new: str, problem: str) -> None:
    assert old in documents()[document]
    changed = documents() | {document: documents()[document].replace(old, new)}
    assert any(problem in found for found in problems(changed))


def test_a_plan_outside_the_phases_is_caught() -> None:
    changed = documents() | {"docs/prp/extra.md": "- [ ] New.\n"}
    assert problems(changed) == ["docs/prp/extra.md is not named after a phase"]


@pytest.mark.parametrize(
    "other", ["RELANCE_BODY_DAYS", "RELANCE_RETENTION_DAYS2", "RELANCE_RETENTION_DAYSx"]
)
def test_a_setting_renamed_in_the_code_is_caught(other: str) -> None:
    name = "RELANCE_RETENTION_DAYS"
    renamed = settings_read() - {name} | {other}
    composed = compose().replace(name, other)
    for each in (
        problems(documents(), read=renamed),
        problems(documents(), composed=composed),
        problems(documents(), composed=composed, read=renamed),
    ):
        assert any(name in found or other in found for found in each)


@pytest.mark.parametrize("name", ["RELANCE_PORT", "RELANCE_NTFY_TOPIC_URL"])
@pytest.mark.parametrize("end", ["2", "x", "_NEW"])
def test_a_setting_renamed_only_in_env_is_caught(name: str, end: str) -> None:
    composed = compose().replace(f"${{{name}", f"${{{name}{end}")
    assert composed != compose()
    assert f"{name}{end} is not in {STEPS}" in problems(documents(), composed=composed)


def test_a_removed_test_is_caught() -> None:
    file = "tests/integration/test_purge_db.py"
    test = "test_an_interrupted_purge_completes_after_a_restart"
    removed = functions() | {file: functions()[file] - {test}}
    assert problems(documents(), tests=removed) == [
        f"docs/prp/P5-hardening.md names {test}, which is not where it says"
    ]


def test_every_exception_is_still_needed() -> None:
    assert set(INTERNAL) <= settings_read() - set(re.findall(r"RELANCE_\w+", compose()))
    everything = "\n".join(documents().values())
    assert all(path in everything and not path.startswith("docs/") for path in WRITTEN)
    prps = [text for name, text in documents().items() if name.startswith("docs/prp/")]
    for name in NO_NAMED_TEST:
        (entry,) = re.findall(rf"(?m)^- \[x\] {name} .*\n(.*)$", "\n".join(prps))
        assert "`test_" not in entry
