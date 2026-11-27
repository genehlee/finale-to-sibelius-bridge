import json
import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

from visual_diff import VisualDiffError, build_html_report, compare_pdfs, compare_scores, main

fitz = pytest.importorskip("pymupdf")
pytest.importorskip("cv2")
pytest.importorskip("skimage")

LETTER = (612, 792)
A4 = (595, 842)
CHANGE_RECT = (300, 450, 560, 760)


def _make_pdf(path: Path, pages: list) -> Path:
    doc = fitz.open()
    for spec in pages:
        width, height = spec.get("size", LETTER)
        page = doc.new_page(width=width, height=height)
        for rect in spec.get("rects", []):
            page.draw_rect(fitz.Rect(*rect), color=(0, 0, 0), fill=(0, 0, 0))
        for line in spec.get("lines", []):
            page.draw_line(fitz.Point(*line[:2]), fitz.Point(*line[2:]), color=(0, 0, 0), width=1.5)
    doc.save(str(path))
    doc.close()
    return path


def _staff_page(extra_rects=()) -> dict:
    lines = [(72, y, 540, y) for y in range(100, 150, 10)]
    lines += [(72, y, 540, y) for y in range(300, 350, 10)]
    return {"lines": lines, "rects": [(100, 95, 110, 105), (200, 315, 210, 325), *extra_rects]}


def _overlaps(box_pt, rect) -> bool:
    x0, y0, x1, y1 = box_pt
    return x0 < rect[2] and x1 > rect[0] and y0 < rect[3] and y1 > rect[1]


@pytest.fixture
def ref_pdf(tmp_path: Path) -> Path:
    return _make_pdf(tmp_path / "ref.pdf", [_staff_page(), _staff_page()])


def test_identical_pdfs_pass_with_no_regions(tmp_path: Path, ref_pdf: Path) -> None:
    report = tmp_path / "out" / "diff.html"
    result = compare_pdfs(ref_pdf, ref_pdf, report, dpi=72)

    assert result["passed"] is True
    assert result["page_count_match"] is True
    assert result["average_ssim"] == 1.0
    assert result["failed_pages"] == []
    assert all(p["status"] == "pass" and p["regions"] == [] for p in result["pages"])
    assert report.is_file()
    assert result["report_path"] == str(report)


def test_localized_change_is_boxed_and_fails_threshold(tmp_path: Path, ref_pdf: Path) -> None:
    changed = _make_pdf(tmp_path / "sib.pdf", [_staff_page(), _staff_page([CHANGE_RECT])])
    result = compare_pdfs(ref_pdf, changed, tmp_path / "diff.html", dpi=72)

    assert result["passed"] is False
    page1, page2 = result["pages"]
    assert page1["passed"] is True and page1["regions"] == []
    assert page2["status"] == "fail"
    assert page2["ssim"] < 0.95
    assert result["failed_pages"] == [2]

    assert len(page2["regions"]) == 1
    region = page2["regions"][0]
    x0, y0, x1, y1 = region["bbox_pt"]
    assert _overlaps(region["bbox_pt"], CHANGE_RECT)
    assert x0 >= CHANGE_RECT[0] - 15 and y0 >= CHANGE_RECT[1] - 15
    assert x1 <= CHANGE_RECT[2] + 15 and y1 <= CHANGE_RECT[3] + 15
    assert (x1 - x0) * (y1 - y0) < 0.25 * LETTER[0] * LETTER[1]
    assert region["mean_ssim"] < 0.95


def test_shifted_system_regions_stay_on_moved_system(tmp_path: Path, ref_pdf: Path) -> None:
    moved = _staff_page()
    moved["lines"] = [(a, b + 30, c, d + 30) if b >= 300 else (a, b, c, d) for a, b, c, d in moved["lines"]]
    moved["rects"] = [moved["rects"][0], (200, 345, 210, 355)]
    changed = _make_pdf(tmp_path / "sib.pdf", [_staff_page(), moved])
    result = compare_pdfs(ref_pdf, changed, dpi=100)
    regions = result["pages"][1]["regions"]

    assert regions
    first_system = (72, 90, 540, 150)
    for region in regions:
        assert not _overlaps(region["bbox_pt"], first_system)
        assert region["bbox_pt"][1] >= 285 and region["bbox_pt"][3] <= 390
    assert result["pages"][0]["regions"] == []


def test_threshold_controls_page_verdict(tmp_path: Path, ref_pdf: Path) -> None:
    small = (300, 500, 306, 506)
    changed = _make_pdf(tmp_path / "sib.pdf", [_staff_page([small]), _staff_page()])
    strict = compare_pdfs(ref_pdf, changed, dpi=72, threshold=0.95)
    page_ssim = strict["pages"][0]["ssim"]
    assert 0.95 <= page_ssim < 1.0
    assert strict["passed"] is True
    assert strict["pages"][0]["regions"], "local SSIM<threshold regions should still be reported"

    stricter = compare_pdfs(ref_pdf, changed, dpi=72, threshold=min(1.0, page_ssim + 0.0001))
    assert stricter["passed"] is False
    assert stricter["failed_pages"] == [1]


def test_page_count_mismatch_reports_missing_pages(tmp_path: Path, ref_pdf: Path) -> None:
    short = _make_pdf(tmp_path / "short.pdf", [_staff_page()])
    report = tmp_path / "diff.html"
    result = compare_pdfs(ref_pdf, short, report, dpi=72)

    assert result["page_count_match"] is False
    assert result["passed"] is False
    assert result["pages"][1]["status"] == "missing_in_sibelius"
    assert result["pages"][1]["ssim"] is None
    assert result["failed_pages"] == [2]
    text = report.read_text(encoding="utf-8")
    assert "Page count mismatch" in text
    assert "Missing page" in text

    reverse = compare_pdfs(short, ref_pdf, dpi=72)
    assert reverse["pages"][1]["status"] == "missing_in_finale"


def test_page_size_mismatch_fails_even_with_blank_pages(tmp_path: Path) -> None:
    letter = _make_pdf(tmp_path / "letter.pdf", [{"size": LETTER}])
    a4 = _make_pdf(tmp_path / "a4.pdf", [{"size": A4}])
    result = compare_pdfs(letter, a4, tmp_path / "diff.html", dpi=72)
    page = result["pages"][0]

    assert page["size_match"] is False
    assert page["passed"] is False
    assert page["finale_size_pt"] == [612.0, 792.0]
    assert page["sibelius_size_pt"] == [595.0, 842.0]
    assert "Page size mismatch" in (tmp_path / "diff.html").read_text(encoding="utf-8")


def test_tiny_pages_do_not_crash(tmp_path: Path) -> None:
    a = _make_pdf(tmp_path / "a.pdf", [{"size": (2, 2)}])
    b = _make_pdf(tmp_path / "b.pdf", [{"size": (2, 2), "rects": [(0, 0, 2, 2)]}])
    same = compare_pdfs(a, a, tmp_path / "same.html", dpi=72)
    assert same["passed"] is True
    diff = compare_pdfs(a, b, tmp_path / "diff.html", dpi=72)
    assert diff["passed"] is False
    assert diff["pages"][0]["regions"]


def test_html_report_is_self_contained_and_escaped(tmp_path: Path, ref_pdf: Path) -> None:
    changed = _make_pdf(tmp_path / "sib.pdf", [_staff_page(), _staff_page([CHANGE_RECT])])
    report = tmp_path / "diff.html"
    result = compare_pdfs(ref_pdf, changed, report, dpi=72)
    text = report.read_text(encoding="utf-8")

    assert text.startswith("<!DOCTYPE html>")
    assert "Content-Security-Policy" in text
    assert text.count("data:image/png;base64,") == 6
    assert 'class="box"' in text
    for forbidden in ("<script", "http://", "https://", "<link", "@import", "url("):
        assert forbidden not in text

    result["finale_pdf"] = '<script>alert("x")</script>&.pdf'
    hostile = build_html_report(result, [{"finale": None, "sibelius": None, "diff": None, "width": 1, "height": 1}] * 2)
    assert "<script>" not in hostile
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;&amp;.pdf" in hostile


def test_compare_scores_keeps_legacy_keys(ref_pdf: Path) -> None:
    result = compare_scores(ref_pdf, ref_pdf)
    for key in ("finale_pages", "sibelius_pages", "page_count_match", "average_ssim", "pages"):
        assert key in result
    assert result["pages"][0]["page"] == 1 and result["pages"][0]["ssim"] == 1.0


def test_input_errors_are_actionable(tmp_path: Path, ref_pdf: Path) -> None:
    with pytest.raises(VisualDiffError, match="Sibelius PDF not found"):
        compare_pdfs(ref_pdf, tmp_path / "nope.pdf")
    bogus = tmp_path / "bogus.pdf"
    bogus.write_text("not a pdf", encoding="utf-8")
    with pytest.raises(VisualDiffError, match="Could not open Finale PDF"):
        compare_pdfs(bogus, ref_pdf)
    with pytest.raises(VisualDiffError, match="overwrite an input"):
        compare_pdfs(ref_pdf, ref_pdf, ref_pdf)
    with pytest.raises(VisualDiffError, match="is a directory"):
        compare_pdfs(ref_pdf, ref_pdf, tmp_path)
    with pytest.raises(VisualDiffError, match="threshold"):
        compare_pdfs(ref_pdf, ref_pdf, threshold=1.5)


def test_main_exit_codes(tmp_path: Path, ref_pdf: Path, capsys) -> None:
    changed = _make_pdf(tmp_path / "sib.pdf", [_staff_page(), _staff_page([CHANGE_RECT])])
    base = ["--finale", str(ref_pdf), "--dpi", "72"]

    assert main([*base, "--sibelius", str(ref_pdf)]) == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True

    json_out = tmp_path / "res.json"
    assert main([*base, "--sibelius", str(changed), "--json", str(json_out)]) == 1
    captured = capsys.readouterr()
    assert "layout divergence" in captured.err and "2" in captured.err
    assert json.loads(json_out.read_text(encoding="utf-8"))["failed_pages"] == [2]

    assert main([*base, "--sibelius", str(changed), "--allow-diff"]) == 0
    capsys.readouterr()

    assert main([*base, "--sibelius", str(tmp_path / "missing.pdf")]) == 2
    assert "Sibelius PDF not found" in capsys.readouterr().err

    assert main([str(ref_pdf), str(ref_pdf), "--dpi", "72"]) == 0
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc:
        main(["--finale", str(ref_pdf)])
    assert exc.value.code == 2
    assert "missing --sibelius" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        main([*base, "--sibelius", str(ref_pdf), "--threshold", "2"])
    assert exc.value.code == 2
    assert "threshold must be in (0, 1]" in capsys.readouterr().err


def test_missing_qa_dependencies_give_install_hint(monkeypatch, ref_pdf: Path, capsys) -> None:
    for name in ("pymupdf", "fitz"):
        monkeypatch.setitem(sys.modules, name, None)
    assert main(["--finale", str(ref_pdf), "--sibelius", str(ref_pdf)]) == 2
    err = capsys.readouterr().err
    assert "pymupdf" in err and "[qa]" in err


def test_engine_modules_import_without_qa_stack() -> None:
    code = (
        "import sys\n"
        "for m in ('cv2','fitz','pymupdf','skimage','numpy'): sys.modules[m] = None\n"
        "import visual_diff, cli\n"
        "print('ok')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


def _console_script() -> str | None:
    name = "f2s-diff.exe" if os.name == "nt" else "f2s-diff"
    candidate = Path(sysconfig.get_path("scripts")) / name
    if candidate.is_file():
        return str(candidate)
    return shutil.which("f2s-diff")


@pytest.mark.parametrize("launcher", ["console_script", "module"])
def test_cli_subprocess(tmp_path: Path, ref_pdf: Path, launcher: str) -> None:
    if launcher == "console_script":
        script = _console_script()
        if script is None:
            pytest.skip("f2s-diff console script is not installed; run pip install -e '.[dev,qa]'")
        cmd = [script]
    else:
        cmd = [sys.executable, "-m", "visual_diff"]

    changed = _make_pdf(tmp_path / "sib.pdf", [_staff_page(), _staff_page([CHANGE_RECT])])
    report = tmp_path / "diff.html"
    proc = subprocess.run(
        [*cmd, "--finale", str(ref_pdf), "--sibelius", str(changed), "--report", str(report), "--dpi", "72"],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 1, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["failed_pages"] == [2]
    assert payload["pages"][1]["regions"]
    assert report.is_file() and 'class="box"' in report.read_text(encoding="utf-8")

    ok = subprocess.run(
        [*cmd, "--finale", str(ref_pdf), "--sibelius", str(ref_pdf), "--dpi", "72"],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert ok.returncode == 0, ok.stderr

    bad = subprocess.run(
        [*cmd, "--finale", str(tmp_path / "nope.pdf"), "--sibelius", str(ref_pdf)],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert bad.returncode == 2
    assert "f2s-diff: error: Finale PDF not found" in bad.stderr
    assert bad.stdout == ""
