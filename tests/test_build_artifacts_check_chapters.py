import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(repo: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/build_artifacts.py"), "--repo-root", str(repo), "--check-chapters"],
        capture_output=True,
        text=True,
    )


def _scaffold(tmp_path: Path) -> Path:
    (tmp_path / "src/chapters").mkdir(parents=True)
    shutil.copy(ROOT / "templates/academic.yml", tmp_path / "academic.yml")
    return tmp_path


def test_no_chapters_is_not_a_failure(tmp_path):
    result = _run(_scaffold(tmp_path))
    assert result.returncode == 0
    assert result.stdout.strip() == "has_chapters=false"


def test_chapter_with_review_header(tmp_path):
    repo = _scaffold(tmp_path)
    (repo / "src/chapters/ch01.tex").write_text(
        "% REVIEW-ID: x.ch01\n% REVIEW-TITLE: t\n% REVIEW-KEYWORDS:\n%   k\n\\documentclass[../main.tex]{subfiles}\n",
        encoding="utf-8",
    )
    result = _run(repo)
    assert result.returncode == 0
    assert result.stdout.strip() == "has_chapters=true"
