"""Read a team roster from Markdown, CSV or a plain list of names."""

import csv
import io
import re
from dataclasses import dataclass

GITHUB_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")
HEADERS = {
    "name": "name",
    "github": "github",
    "githubusername": "github",
    "githublogin": "github",
    "login": "github",
    "role": "role",
    "othernames": "other_names",
    "aliases": "other_names",
    "alias": "other_names",
}


@dataclass(frozen=True)
class PersonRow:
    line: int
    name: str
    github: str | None = None
    role: str | None = None
    other_names: tuple[str, ...] = ()


def normalize_github(value: str) -> str:
    return value.strip().removeprefix("@")


def _columns(cells):
    return [HEADERS.get(re.sub(r"[\s_]", "", cell).casefold()) for cell in cells]


def _markdown_cells(line):
    return [cell.strip() for cell in line.strip().removeprefix("|").removesuffix("|").split("|")]


def _markdown_lines(lines):
    for index, (_, line) in enumerate(lines):
        if "|" not in line:
            continue
        columns = _columns(_markdown_cells(line))
        separator = lines[index + 1][1] if index + 1 < len(lines) else ""
        divided = "|" in separator and all(re.fullmatch(r":?-{3,}:?", cell) for cell in _markdown_cells(separator))
        if divided or any(columns):
            yield lines[index][0], _markdown_cells(line)
            for number, row in lines[index + 1 + divided:]:
                if not row.strip():
                    break
                yield number, _markdown_cells(row)
            return


def _csv_lines(raw):
    reader = csv.reader(io.StringIO(raw), strict=True, skipinitialspace=True)
    while True:
        line = reader.line_num + 1
        try:
            cells = next(reader)
        except StopIteration:
            return
        except csv.Error as exc:
            yield line, str(exc)
            continue
        if any(cell.strip() for cell in cells) or len(cells) > 1:
            yield line, cells


def parse_people(raw: str) -> tuple[list[PersonRow], list[str]]:
    raw = raw.removeprefix("\ufeff")
    lines = list(enumerate(raw.splitlines(), 1))
    records = _csv_lines(raw)
    header = next(records, None)
    if not header or isinstance(header[1], str) or len(header[1]) < 2 or not any(_columns(header[1])):
        records = _markdown_lines(lines)
        header = next(records, None)
    if not header:
        rows = [PersonRow(number, line.strip()) for number, line in lines if line.strip()]
        errors = [f"Line {row.line}: Name is too long (maximum 80 characters)." for row in rows if len(row.name) > 80]
        return rows, errors

    number, cells = header
    if isinstance(cells, str):
        return [], [f"Line {number}: {cells}."]
    columns = _columns(cells)
    if "name" not in columns or None in columns or len(set(columns)) != len(columns):
        return [], [f"Line {number}: Use a Name column and optional GitHub username, Role and Other names columns, each once."]

    rows, errors = [], []
    for number, cells in records:
        if isinstance(cells, str):
            errors.append(f"Line {number}: {cells}.")
            continue
        if len(cells) != len(columns):
            errors.append(f"Line {number}: Expected {len(columns)} columns, found {len(cells)}.")
            continue
        fields = dict(zip(columns, (cell.strip() for cell in cells)))
        name = fields["name"]
        github = fields.get("github")
        aliases = tuple(alias.strip() for alias in fields.get("other_names", "").split(",") if alias.strip())
        if not name or len(name) > 80:
            errors.append(f"Line {number}: Enter a name of up to 80 characters.")
        if github and not GITHUB_LOGIN.fullmatch(normalize_github(github)):
            errors.append(f"Line {number}: Enter a valid GitHub username.")
        if any(len(alias) > 200 for alias in aliases):
            errors.append(f"Line {number}: Other names must be at most 200 characters each.")
        rows.append(PersonRow(number, name, github, fields.get("role"), aliases))
    return rows, errors
