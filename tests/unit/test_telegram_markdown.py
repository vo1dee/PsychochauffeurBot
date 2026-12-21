"""Markdown tables, which Telegram cannot render, come out as lists."""

from modules.telegram_markdown import markdown_to_telegram_html, strip_markdown

TWO_COLUMN = """| Країна | Вартість |
|---|---:|
| 🇺🇦 Україна | 117,89 грн ([джерело](https://example.com/ua)) |
| 🇳🇱 Нідерланди | €7,11 |

Примітка внизу."""


def test_two_column_table_becomes_bulleted_list() -> None:
    result = markdown_to_telegram_html(TWO_COLUMN)

    assert "|" not in result
    assert "---" not in result
    assert '• <b>🇺🇦 Україна</b> — 117,89 грн (<a href="https://example.com/ua">джерело</a>)' in result
    assert "• <b>🇳🇱 Нідерланди</b> — €7,11" in result
    assert result.endswith("\n\nПримітка внизу.")


def test_wide_table_becomes_one_block_per_row() -> None:
    text = "| Name | Price | Note |\n|:--|--|--|\n| **Tea** | 2 | hot |\n| Coffee |  | strong |"

    result = markdown_to_telegram_html(text)

    assert result == "<b>Tea</b>\nPrice: 2\nNote: hot\n\n<b>Coffee</b>\nNote: strong\n"


def test_pipe_inside_inline_code_does_not_split_cell() -> None:
    result = markdown_to_telegram_html("| Cmd | Use |\n|---|---|\n| `a|b` | pipe |")

    assert result == "• <b><code>a|b</code></b> — pipe\n"


def test_table_inside_code_block_is_left_alone() -> None:
    result = markdown_to_telegram_html("```\n| a | b |\n|---|---|\n| 1 | 2 |\n```")

    assert result == "<pre>| a | b |\n|---|---|\n| 1 | 2 |</pre>"


def test_plain_text_fallback_also_flattens_table() -> None:
    result = strip_markdown(TWO_COLUMN)

    assert "• 🇺🇦 Україна — 117,89 грн (джерело (https://example.com/ua))" in result
    assert "|" not in result


def test_text_with_pipes_but_no_separator_is_unchanged() -> None:
    assert markdown_to_telegram_html("a | b") == "a | b"
