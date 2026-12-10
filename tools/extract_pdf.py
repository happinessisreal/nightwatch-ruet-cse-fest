"""Extract text from the Night Watch PDFs into plain-text files.

Read-only with respect to the problem_set inputs: it only writes the derived
text files under docs/.
"""

from __future__ import annotations

import pathlib
import sys

import fitz  # PyMuPDF

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROBLEM_SET = ROOT / "problem_set"
DOCS = ROOT / "docs"

SOURCES = {
    "Night_Watch_Problem_Statement.pdf": "SPEC_problem_statement.txt",
    "Night_Watch_Rule_Language.pdf": "SPEC_rule_language.txt",
}


def extract(pdf_path: pathlib.Path) -> str:
    doc = fitz.open(pdf_path)
    chunks = []
    for index, page in enumerate(doc):
        chunks.append(f"\n===== PAGE {index + 1} =====\n")
        chunks.append(page.get_text("text"))
    doc.close()
    return "".join(chunks)


def main() -> int:
    DOCS.mkdir(parents=True, exist_ok=True)
    for pdf_name, out_name in SOURCES.items():
        pdf_path = PROBLEM_SET / pdf_name
        if not pdf_path.exists():
            print(f"MISSING: {pdf_path}", file=sys.stderr)
            return 1
        text = extract(pdf_path)
        out_path = DOCS / out_name
        out_path.write_text(text, encoding="utf-8")
        print(f"{pdf_name} -> {out_path} ({len(text)} chars)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
