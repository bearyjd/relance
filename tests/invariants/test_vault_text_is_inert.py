"""Text from other people reaches the vault as plain words, inside the vault, and nothing else."""

import os
import re
from pathlib import Path
from uuid import UUID

import pytest
from markdown_it import MarkdownIt

from relance.knowledge.vault import Note, open_vault, render, write_note

ID = UUID("00000000-0000-4000-8000-000000000042")
OTHER = "00000000-0000-4000-8000-000000000043"
HOSTILE = [
    "![[Private note]] and [[Private note|link]]",
    "![track](https://example.invalid/pixel.png)",
    "[click](javascript:alert(1)) <https://example.invalid> https://example.invalid/a",
    "[ref]\n\n[ref]: https://example.invalid 'title'",
    "<img src=x onerror=alert(1)><script>alert(1)</script><!-- x -->",
    "<div onclick=alert(1)>\nblock\n</div>",
    "&lt;script&gt; &#60;b&#62;",
    "```dataviewjs\napp.vault.delete()\n```",
    "~~~js\ncode\n~~~",
    "    indented code",
    "\t```dataview",
    "`= this.file.name` `$= dv.current()`",
    "<% tp.system.prompt() %> <%* code %>",
    "---\nrelance_id: " + OTHER + "\ncssclass: x\n---",
    "\nrelance_id: " + OTHER + "\n",
    "%%hidden%% ==mark== ~~gone~~ **bold** _it_ $$x$$ #tag ^block",
    "key:: value [key:: value]",
    "| a | b |\n|---|---|\n| c | d |",
    "> [!danger]- Callout\n> text",
    "# Heading\nSetext\n===",
    "- [ ] task",
    "one\r```js\rtwo\x0b```js\x0c```js\x85```js\u2028```js\u2029```js",
    "\\![[x]] \\\\<b>",
    "\u202egnp.exe\u202c \x00 \x1b[31m",
]
PLAIN = {"text", "softbreak"}
BLOCKS = {
    f"{name}_{end}"
    for name in ("blockquote", "paragraph", "bullet_list", "ordered_list", "list_item")
    for end in ("open", "close")
} | {"inline", "hr", "heading_open", "heading_close"}


def body_of(text: str) -> str:
    prefix = f"---\nrelance_id: {ID}\n---\n\n# "
    assert text.startswith(prefix)
    return text[len(prefix) - 2 :]


@pytest.mark.parametrize("hostile", HOSTILE)
@pytest.mark.parametrize("place", ["subject", "body"])
def test_hostile_text_has_no_active_markup(hostile: str, place: str) -> None:
    note = Note(ID, False, *((hostile, "Fixture") if place == "subject" else ("Title", hostile)))
    text = body_of(render(note))
    parser = MarkdownIt("gfm-like", {"html": True, "linkify": False})
    # test_the_parser_check_can_fail shows that the raw text does produce the other token types.
    for token in parser.parse(text):
        assert token.type in BLOCKS, token.type
        for child in token.children or []:
            assert child.type in PLAIN | {"text_special"}, child.type
    # Plugins match the raw file, so nothing they look for may appear even in an escaped form.
    title, _, quote = text.partition("\n")
    assert not re.search(r"[!\[\]<>`~$%=:|^{}*_\\@]", title.removeprefix("# "))
    for line in quote.strip("\n").splitlines():
        assert line.startswith(">")
        assert not re.search(r"[!\[\]<>`~$%=:|^{}*_\\@]", line[1:])
        assert not re.search(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e]", line)
        assert not re.search(r"(^|\s)#", line)


def test_the_parser_check_can_fail() -> None:
    parser = MarkdownIt("gfm-like", {"html": True, "linkify": False})
    found = {
        token.type
        for text in HOSTILE
        for block in parser.parse(text)
        for token in [block, *(block.children or [])]
    }
    assert {"image", "link_open", "html_inline", "html_block", "fence", "code_inline"} <= found
    assert {"code_block", "table_open"} <= found


def test_the_reader_still_sees_the_original_words() -> None:
    line = "Ask <Sam> about [plan] & 50% of #3: `x`!"
    html = MarkdownIt().render(body_of(render(Note(ID, False, "Title", line))))
    assert "Ask &lt;Sam&gt; about [plan] &amp; 50% of #3: `x`!" in html


@pytest.mark.parametrize(
    "subject",
    ["../../etc/passwd", "/etc/passwd", "..", ".", "a/../../b", "..\\..\\b", "\x00", "%2e%2e%2f"],
)
def test_a_title_cannot_choose_a_path(subject: str, tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    with open_vault(root) as vault:
        write_note(vault, Note(ID, False, subject, "Fixture"))
    found = [Path(folder) / name for folder, _, names in os.walk(tmp_path) for name in names]
    assert [path.parent for path in found] == [root / "topics"]
    assert re.fullmatch(rf"[a-z0-9-]+-{ID}\.md", found[0].name)
