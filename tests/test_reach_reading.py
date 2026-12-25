"""What `harness reach` takes for a place, and what stands in it: the same as the parsers of the two languages, however it is
written, and in a time that grows with the file and no faster."""

import ast
import re
import time
from pathlib import Path

import pytest

from harness_core import reach

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


def names(path: str, text: str) -> list[tuple[str, int, int]]:
    """The places, with the first and the last line of each part."""
    found = reach.read(path, text).places
    return [(one.name, *at) for one, some in found for at in some]


def words(path: str, text: str) -> dict[str, frozenset[str]]:
    return {one.name: one.names for one, _ in reach.read(path, text).places}


def test_what_a_place_is_in_python() -> None:
    text = (
        "import os\n\nLIMIT: int = 3\nTABLE = {\n    'a': 1,\n}\nif LIMIT == 3:\n    pass\n\n"
        "@cached\n@other(\n    1,\n)\ndef first():\n    def inside():\n        pass\n\n"
        "class Shelf(Base):\n    size = 1\n\n    @property\n    def width(self):\n        return 1\n\n"
        "@other(\n    1,\n)\ndef last(): ...\n"
    )
    assert names("a.py", text) == [
        ("LIMIT", 3, 3),
        ("TABLE", 4, 6),
        ("first", 10, 16),
        ("Shelf", 18, 19),
        ("Shelf.width", 21, 23),
        ("last", 25, 28),
    ]


def test_what_a_place_is_in_typescript() -> None:
    text = (
        "import { a } from 'b';\nexport const LIMIT = 3;\nexport default async function Page() {\n  const inner = 1;\n"
        "  return inner;\n}\ninterface Row {\n  id: string;\n}\nconst Card = ({ id }: Row) => {\n  return id;\n};\nstart();\n"
    )
    assert names("a.tsx", text) == [
        ("LIMIT", 2, 2),
        ("Page", 3, 6),
        ("Row", 7, 9),
        ("Card", 10, 12),
    ]


@pytest.mark.parametrize("path", ["a.py", "a.ts"])
def test_a_file_without_a_place_has_none(path: str) -> None:
    assert names(path, "") == names(path, "\n\n") == []


def places_of_the_parser(text: str) -> set[tuple[str, int, int]]:
    found: set[tuple[str, int, int]] = set()

    def add(nodes: list[ast.stmt], inside: str = "") -> None:
        for one in nodes:
            if isinstance(one, (ast.FunctionDef, ast.AsyncFunctionDef)):
                first = min([one.lineno, *(d.lineno for d in one.decorator_list)])
                found.add((inside + one.name, first, one.end_lineno or 0))
            elif isinstance(one, ast.ClassDef) and not inside:
                add(one.body, one.name + ".")

    add(ast.parse(text).body)
    return found


@pytest.mark.parametrize(
    "file",
    ["routes", "context_pack", "coordination/engine", "coordination/view", "receipts"],
)
def test_the_places_are_those_of_pythons_own_parser(file: str) -> None:
    """On files with many long texts, some of which speak of quotes themselves."""
    text = (Path(reach.__file__).parent / f"{file}.py").read_text()
    want = places_of_the_parser(text)
    assert len(want) > 5
    assert not want - {*names("a.py", text)}


@pytest.mark.parametrize(
    "rest",
    [
        '""", one)\n',
        '""".strip())\n',
        '""", (one,), more="""\nmore\n""")\n',
        '"""\n        )\n',
    ],
)
def test_a_long_text_does_not_cut_its_place_in_two(rest: str) -> None:
    text = (
        'class Desk:\n    def pay(self):\n        run("""\nSELECT held_bills\n\nFROM x\n'
        + rest
        + "        ask_both(self)\n\n    def close(self):\n        return self.title\n"
    )
    found = words("a.py", text)
    assert [*found] == ["Desk", "Desk.pay", "Desk.close"]
    assert {"held_bills", "ask_both"} <= found["Desk.pay"]


def test_the_last_lines_of_a_text_belong_to_its_place() -> None:
    text = 'QUERY = """\nSELECT one\n\nFROM held_bills\n"""\n\nNEXT = 1\n'
    assert names("a.py", text) == [("QUERY", 1, 5), ("NEXT", 7, 7)]


def test_a_quote_in_a_remark_or_in_a_text_begins_nothing_in_python() -> None:
    text = r'''def first():
    # we don't call ask_both here, nor """
    return one in ('"""', "\'\'\'", '#', "it's", 'a\'b') # "

def second():
    return second_thing
'''
    found = words("a.py", text)
    assert [*found] == ["first", "second"]
    assert "ask_both" not in found["first"]
    assert "second_thing" in found["second"]


def test_a_quote_in_a_remark_or_in_a_text_begins_nothing_in_typescript() -> None:
    text = r"""function first() {
  // it isn't asking askBoth `here`
  return /["'`]/.test(one) || '//' || one.match(/[/"]/);
}
function second() {
  return secondThing;
}
"""
    found = words("a.ts", text)
    assert [*found] == ["first", "second"]
    assert "askBoth" not in found["first"]
    assert "secondThing" in found["second"]


def test_words_in_a_sentence_do_not_count_but_a_table_in_a_query_does() -> None:
    text = (
        'def read():\n    """Although nobody reads this, held_bills is named."""\n    # neither remarks_here\n'
        "    say('Nobody has done that yet')\n    ask(\"SELECT money FROM payment_shares\")\n    return row['ledger']\n"
    )
    ((one, _),) = reach.read("a.py", text).places
    assert {"payment_shares", "ledger", "held_bills", "return"} <= one.names
    assert not {"Although", "remarks_here", "Nobody", "done", "SELECT"} & one.names
    # What stands only in texts is known as that.
    assert one.told == {"payment_shares", "ledger", "held_bills"}


def test_remarks_in_typescript_do_not_count_and_an_address_stays() -> None:
    text = "const link = `https://example.org/${pathOf(row)}`; // wordsHere\n/* longWords\n */\nconst next = 1;\n"
    link, following = (one for one, _ in reach.read("a.ts", text).places)
    assert "pathOf" in link.names
    assert not {"wordsHere", "longWords"} & link.names
    assert following.line == 4


def test_other_ways_to_write_python_are_read_as_well() -> None:
    tabs = (
        "\ufeffclass Desk:\n\ttitle = 1\n\n\tdef pay(self):\n\t\task_both(self)\n\n\tdef close(self):\n\t\treturn 1\n\n"
        "\tsize = first_size\n"
    )
    for text in (tabs, tabs.replace("\t", "  "), tabs.replace("\n", "\r\n")):
        found = words("a.py", text)
        assert [*found] == ["Desk", "Desk.pay", "Desk.close"]
        assert "ask_both" in found["Desk.pay"]
        # What stands below a method belongs to the class again.
        assert "first_size" in found["Desk"]
    block = (
        "if one:\n    def pay():\n        return first_way\nelse:\n    def pay():\n        return second_way\n"
        "else_value = 1\n"
    )
    assert names("a.py", block) == [
        ("pay", 2, 3),
        ("pay", 5, 6),
        ("else_value", 7, 7),
    ]
    assert names("a.py", "try: x = 1\nexcept E: x = 2\n") == []


def test_places_with_one_name_are_one_place() -> None:
    text = (
        "class Bill:\n    @property\n    def settled(self):\n        return lock_payment_bills(self)\n\n"
        "    @settled.setter\n    def settled(self, value):\n        self._value = value\n"
    )
    found = words("a.py", text)
    assert [*found] == ["Bill", "Bill.settled"]
    assert {"lock_payment_bills", "_value"} <= found["Bill.settled"]


def test_other_ways_to_write_typescript_are_read_as_well() -> None:
    text = """@Controller('/bills')
export class Desk {
  pay() {
    return askBoth<Bill>(this);
  }
}
export default function (one: Row) {
  return `
SELECT held_bills ${ofBill(one)}
`.trim() + lateThing;
}
router.post('/bills/:id/pay', async (one) => {
  payNow(one);
});
const META: Record<
  Kind
> = {
  tone: toneOf,
};
"""
    want = [
        ("Desk", 1, 6),
        ("default", 7, 11),
        ("router.post /bills/:id/pay", 12, 14),
        ("META", 15, 19),
    ]
    assert names("a.ts", text) == want
    assert {"held_bills", "ofBill", "lateThing"} <= words("a.ts", text)["default"]
    # A file from Windows, where an empty line isn't quite empty.
    assert names("a.ts", text.replace("\n", "\r\n")) == want
    gap = "function pay() {\r\n  one;\r\n\r\n  two;\r\n}\r\n"
    assert names("a.ts", gap) == [("pay", 1, 5)]


@pytest.mark.parametrize("path", ["a.py", "a.ts"])
@pytest.mark.parametrize(
    "line",
    [
        "#" * 400_000 + '"',
        "//" * 200_000 + '"',
        'x = " ' + "a" * 400_000 + '"',
        "a" * 400_000,
        "a<" * 200_000,
        "'" * 400_001,
        '"""' * 133_333 + '"',
        "`${" * 133_333,
        "/*" * 200_000,
        "=/[" * 133_333,
        "\\" * 400_001,
        "Depends( " * 50_000,
        "`${{a}" * 66_666,
        "=/a" * 133_333,
        "=> " * 133_333,
        "=" + " " * 400_000,
    ],
    ids=lambda line: line[:9].strip(),
)
def test_a_long_line_is_read_once(path: str, line: str) -> None:
    """Some of these took minutes when a pattern began anew at every sign, and hours with a line five times as long."""
    began = time.process_time()
    reach.read(path, line + "\n")
    re.findall(reach._CALL, line)  # pyright: ignore[reportPrivateUsage]
    assert time.process_time() - began < 5


def test_a_table_of_tests_is_left_out_like_the_tests() -> None:
    files = "".join(f"    'tests/test_{n}_thing.py',\n" for n in ("one", "two", "six"))
    text = f"SUITES = (\n{files})\nTEST_FLAG = test_flag\n"
    assert [*words("a.py", text)] == ["TEST_FLAG"]


def test_tests_and_made_files_are_left_out() -> None:
    left = (
        "tests/a.py",
        "src/test_a.py",
        "a_test.py",
        "web/a.test.tsx",
        "dist/a.js",
        "a.d.ts",
        "conftest.py",
        "a.sql",
        "a",
    )
    taken = (
        "a.py",
        "latest/a.py",
        "contest.py",
        "web/a.tsx",
        "web/testing-page.ts",
        "a.mjs",
    )
    assert not any(map(reach.is_code, left))
    assert all(map(reach.is_code, taken))


@pytest.mark.parametrize(
    "line",
    [
        "const isQuote = (s: string) => /[`]/.test(s);",
        "const BAD =\n  /[`<>]/;",
        "const BAD = (one)\n  ? /`/\n  : /'`/;",
        'const text = `first ${x.replace("`", "")}\n  second`;',
        "const text = `first ${rows.map((one) => `<li>${one.name}</li>`).join('`')} last`;",
        "const text = `first ${pick({ one: 1 })} $5 ${{ a: '`' }.a}`;",
        "const half = one / two / three; // `",
        "const Page = () => <a b={one} />; /* ` */",
        "const Page = () => <p>{/* a/b ` */}</p>;",
    ],
)
def test_a_backtick_inside_something_else_opens_no_text(line: str) -> None:
    text = f"{line}\nfunction pay() {{\n  return askBoth(this);\n}}\n"
    found = words("a.tsx", text)
    assert [*found][-1] == "pay"
    assert "askBoth" in found["pay"]


@pytest.mark.parametrize(
    "head",
    [
        "class Desk(\n        BaseDesk,\n        MoreDesk,\n):\n",
        "class Desk(BaseDesk,\n           metaclass=MoreDesk):\n",
        'class Desk: """one\n    two"""\n',
        'class Desk:\n    """one\n  two"""\n',
    ],
)
def test_a_head_over_several_lines_hides_no_method(head: str) -> None:
    found = words("a.py", head + "    def pay(self):\n        return ask_both(self)\n")
    assert [*found] == ["Desk", "Desk.pay"]


def test_a_block_with_a_long_condition_hides_no_function() -> None:
    text = "if (\n        one\n        and two\n):\n    def pay():\n        return 1\n\nLIMIT = 1\n"
    assert names("a.py", text) == [("pay", 5, 6), ("LIMIT", 8, 8)]
    # Brackets that nobody closes end with the next line that isn't indented.
    assert [*words("a.py", "class Desk(\n    one\nLIMIT = 1\n")] == ["Desk", "LIMIT"]
