"""Print the benefit timing sheet (S5-02): the questions and the timing rules, no answers.

Also writes it to results/benefit/sheet.md (gitignored). Free, no model call.

Usage: uv run python scripts/benefit_sheet.py
"""

from factory_docs.benefit import load_benefit_set, sheet
from factory_docs.config import ROOT, load_config


def main() -> None:
    config = load_config()
    text = sheet(load_benefit_set(ROOT / config.benefit.questions), config.benefit.max_seconds)
    out = ROOT / "results" / "benefit" / "sheet.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(text)
    print(f"(also written to {out.relative_to(ROOT)})")


if __name__ == "__main__":
    main()
