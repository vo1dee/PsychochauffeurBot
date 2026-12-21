"""Turn the Markdown that language models write into Telegram HTML.

Models write CommonMark (`**bold**`, `*italic*`, `` `code` ``, `[text](url)`),
but Telegram's legacy "Markdown" mode reads `**` and `_` differently, so a reply
with a username like `stinger_xiii` fails to parse and lands as plain text with
raw asterisks. HTML mode only needs `<`, `>` and `&` escaped, so it is the safe
target.
"""

import html
import re

_CODE_BLOCK = re.compile(r"```[^\n`]*\n?(.*?)```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|__(?=\S)(.+?)(?<=\S)__", re.DOTALL)
_ITALIC_STAR = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_ITALIC_UNDERSCORE = re.compile(r"(?<![\w_])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w_])")
_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)
_BULLET = re.compile(r"^(\s*)[-*]\s+", re.MULTILINE)

_TABLE = re.compile(
    r"^[ \t]*(\|?[^\n]*\|[^\n]*)\n"  # header row
    r"[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*\n"  # | --- | :--: |
    r"((?:[ \t]*\|?[^\n]*\|[^\n]*(?:\n|$))*)",  # body rows
    re.MULTILINE,
)
_CELL_SPLIT = re.compile(r"(?<!\\)\|")

_PLACEHOLDER = "\x00{}\x00"


def _table_cells(row: str) -> list[str]:
    row = row.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [cell.strip().replace("\\|", "|") for cell in _CELL_SPLIT.split(row)]


def _bold(cell: str) -> str:
    if not cell or re.fullmatch(r"(\*\*|__).+\1", cell):
        return cell
    return f"**{cell}**"


def _table_to_list(match: re.Match[str]) -> str:
    """Telegram renders no tables, so lay each row out as a list entry instead.

    Two columns become ``• **key** — value``; wider tables become one block per
    row: the first cell in bold, then ``header: value`` for the rest.
    """
    headers = _table_cells(match.group(1))
    rows = [_table_cells(line) for line in match.group(2).splitlines() if line.strip()]
    if not rows:
        return " · ".join(h for h in headers if h) + "\n"

    out: list[str] = []
    if len(headers) <= 2:
        for cells in rows:
            key, value = cells[0], " ".join(c for c in cells[1:] if c)
            key = _bold(key)
            out.append(f"• {key} — {value}" if key and value else f"• {key or value}")
        return "\n".join(out) + "\n"

    for cells in rows:
        block = [_bold(cells[0])] if cells[0] else []
        for header, value in zip(headers[1:], cells[1:], strict=False):
            if value:
                block.append(f"{header}: {value}" if header else value)
        out.append("\n".join(block))
    return "\n\n".join(out) + "\n"


def markdown_to_telegram_html(text: str) -> str:
    """Convert model Markdown to HTML that Telegram's parse_mode="HTML" accepts."""
    if not text:
        return text

    # Code is taken out first so nothing inside it is read as formatting.
    stash: list[str] = []

    def keep(fragment: str) -> str:
        stash.append(fragment)
        return _PLACEHOLDER.format(len(stash) - 1)

    text = _CODE_BLOCK.sub(lambda m: keep(f"<pre>{html.escape(m.group(1).strip(chr(10)))}</pre>"), text)
    text = _INLINE_CODE.sub(lambda m: keep(f"<code>{html.escape(m.group(1))}</code>"), text)
    text = _TABLE.sub(_table_to_list, text)

    text = html.escape(text, quote=False)

    text = _LINK.sub(lambda m: f'<a href="{m.group(2).replace(chr(34), "%22")}">{m.group(1)}</a>', text)
    text = _HEADING.sub(r"<b>\1</b>", text)
    text = _BULLET.sub(r"\1• ", text)
    text = _BOLD.sub(lambda m: f"<b>{m.group(1) or m.group(2)}</b>", text)
    text = _STRIKE.sub(r"<s>\1</s>", text)
    text = _ITALIC_STAR.sub(r"<i>\1</i>", text)
    text = _ITALIC_UNDERSCORE.sub(r"<i>\1</i>", text)

    return re.sub("\x00(\\d+)\x00", lambda m: stash[int(m.group(1))], text)


def strip_markdown(text: str) -> str:
    """Drop Markdown markers, for the plain-text fallback."""
    if not text:
        return text
    text = _CODE_BLOCK.sub(lambda m: m.group(1).strip("\n"), text)
    text = _INLINE_CODE.sub(r"\1", text)
    text = _TABLE.sub(_table_to_list, text)
    text = _LINK.sub(r"\1 (\2)", text)
    text = _HEADING.sub(r"\1", text)
    text = _BULLET.sub(r"\1• ", text)
    text = _BOLD.sub(lambda m: m.group(1) or m.group(2), text)
    text = _STRIKE.sub(r"\1", text)
    text = _ITALIC_STAR.sub(r"\1", text)
    return _ITALIC_UNDERSCORE.sub(r"\1", text)
