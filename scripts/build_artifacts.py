#!/usr/bin/env python3
"""Build every publishable artefact for one course repository.

    python3 scripts/build_artifacts.py --repo-root ../logic-notes

Produces, under the repo's `output_dir` (default `dist/`):

    latest.pdf              the compiled document
    latest.md               the whole document as Markdown
    sections/chNN-MM.md     retrieval-sized pieces with front matter
    review-manifest.json    PDF page ⇄ Markdown ⇄ TeX index
    build.log               the LaTeX log, kept for debugging

This is the single entry point used by both local runs and CI, so that a green
CI run means the same thing as a green local run.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from acinfra.build import build_pdf, chapters_in_main, chapters_included, stage_pdf
from acinfra.config import CourseConfig, load_course_config
from acinfra.manifest import build_manifest, write_manifest
from acinfra.markdown import convert_to_markdown
from acinfra.pages import read_chapter_pages, resolve_page_range
from acinfra.review_id import ReviewHeader, collect_review_headers
from acinfra.sections import Section, split_chapter


def _parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path.cwd(),
        help="科目リポジトリのルート (academic.yml のある場所)",
    )
    parser.add_argument(
        "--repository",
        default="",
        help="owner/name 形式のリポジトリ名。CI では GITHUB_REPOSITORY を渡す",
    )
    parser.add_argument(
        "--skip-pdf",
        action="store_true",
        help="LaTeX ビルドを飛ばし、Markdown と manifest だけ生成する",
    )
    parser.add_argument(
        "--check-chapters",
        action="store_true",
        help="ビルドせず、REVIEW-ID 付きの章があるかだけを判定し has_chapters=true|false を出力する"
        "（CI が章の無い新規科目リポジトリで失敗せずスキップするため）",
    )
    return parser.parse_args()


def _write_sections(sections: list[Section], output_dir: Path) -> None:
    sections_dir = output_dir / "sections"
    if sections_dir.exists():
        # Stale files would linger after a heading is removed and keep being
        # served to the knowledge base as if they were current.
        shutil.rmtree(sections_dir)
    sections_dir.mkdir(parents=True)
    for section in sections:
        (sections_dir / section.file_name).write_text(section.body, encoding="utf-8")


def _write_latest_markdown(config: CourseConfig, chapter_markdown: list[str], repository: str) -> Path:
    destination = config.output_dir / "latest.md"
    header = f"# {config.course_name}\n\n"
    if repository != "unknown":
        header += (
            f"> 添削結果をIssue化: https://github.com/{repository}/issues/new?labels=review,needs-decision\n\n"
        )
    destination.write_text(header + "\n\n---\n\n".join(chapter_markdown) + "\n", encoding="utf-8")
    return destination


def main() -> int:
    arguments = _parse_arguments()
    repo_root = arguments.repo_root.resolve()

    try:
        config = load_course_config(repo_root / "academic.yml")
    except (FileNotFoundError, ValueError) as error:
        print(f"設定エラー: {error}", file=sys.stderr)
        return 1

    headers = collect_review_headers(config.chapters_dir, repo_root)
    if arguments.check_chapters:
        # GITHUB_OUTPUT 形式（key=value）。章が無いのは新規科目リポジトリの正常な初期状態。
        print(f"has_chapters={'true' if headers else 'false'}")
        return 0
    if not headers:
        print(
            f"エラー: {config.chapters_dir} に REVIEW-ID ヘッダを持つ .tex がありません。",
            file=sys.stderr,
        )
        return 1

    repository = arguments.repository or "unknown"
    pages: dict[str, int] = {}
    total_pages = 0

    # main.tex may have lost a \subfile in a merge; supply it for the build only.
    with chapters_included(config.main_tex, [repo_root / h.source_file for h in headers]) as added:
        if added:
            print(f"通知: main.tex に無い章を自動で \\subfile してビルドします: {', '.join(added)}")
        included = chapters_in_main(config.main_tex)
        if not arguments.skip_pdf:
            try:
                result = build_pdf(config)
            except RuntimeError as error:
                print(f"ビルドエラー: {error}", file=sys.stderr)
                return 1
            stage_pdf(result, config)
            pages = read_chapter_pages(result.aux)
            total_pages = result.total_pages
            shutil.copy2(result.log, config.output_dir / "build.log")

    config.output_dir.mkdir(parents=True, exist_ok=True)
    all_sections: list[Section] = []
    chapter_markdown: list[str] = []
    manifest_rows: list[tuple[ReviewHeader, list[Section], int | None, int | None, bool]] = []

    for header in headers:
        stem = header.source_file.stem
        try:
            markdown = convert_to_markdown(
                (repo_root / header.source_file).read_text(encoding="utf-8")
            )
        except RuntimeError as error:
            print(f"Markdown 変換エラー ({header.source_file}): {error}", file=sys.stderr)
            return 1

        sections = split_chapter(markdown, header, repository)
        all_sections.extend(sections)
        chapter_markdown.append(markdown)

        is_included = stem in included
        page_start, page_end = (
            resolve_page_range(stem, included, pages, total_pages) if is_included else (None, None)
        )
        manifest_rows.append((header, sections, page_start, page_end, is_included))

        if not is_included:
            print(f"警告: {header.source_file} は main.tex に \\subfile されておらず PDF に載りません。")

    _write_sections(all_sections, config.output_dir)
    _write_latest_markdown(config, chapter_markdown, repository)
    manifest = build_manifest(
        config,
        repository=repository,
        chapters=manifest_rows,
        total_pages=total_pages,
    )
    write_manifest(manifest, config.output_dir)

    print(
        f"完了: {len(headers)} 章 / {len(all_sections)} セクション / {total_pages} ページ"
        f" → {config.output_dir}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
