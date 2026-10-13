import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from acinfra.build import chapters_in_main, chapters_included, inject_missing_subfiles

MAIN = (
    "\\begin{document}\n"
    "\\subfile{chapters/ch01.tex}\n"
    "\\subfile{chapters/ch02.tex}\n"
    "\n\\end{document}\n"
)


def _paths(main_dir: Path, *stems: str) -> list[Path]:
    return [main_dir / "chapters" / f"{stem}.tex" for stem in stems]


def test_appends_missing_chapter_after_last(tmp_path):
    result = inject_missing_subfiles(MAIN, tmp_path, _paths(tmp_path, "ch01", "ch02", "ch03"))
    assert result.index("ch03") > result.index("ch02")
    assert result.index("ch03") < result.index("\\end{document}")


def test_inserts_in_numeric_order(tmp_path):
    source = MAIN.replace("ch02", "ch03")
    result = inject_missing_subfiles(source, tmp_path, _paths(tmp_path, "ch01", "ch02", "ch03"))
    assert result.index("ch02") < result.index("ch03")


def test_noop_when_all_included(tmp_path):
    assert inject_missing_subfiles(MAIN, tmp_path, _paths(tmp_path, "ch01", "ch02")) == MAIN


def test_context_manager_restores_original(tmp_path):
    main = tmp_path / "main.tex"
    main.write_text(MAIN, encoding="utf-8")
    with chapters_included(main, _paths(tmp_path, "ch01", "ch02", "ch03")) as added:
        assert added == ["ch03"]
        assert "ch03" in chapters_in_main(main)
    assert main.read_text(encoding="utf-8") == MAIN
