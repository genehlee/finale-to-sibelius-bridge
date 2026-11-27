import argparse
import base64
import html
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

DEFAULT_THRESHOLD = 0.95
DEFAULT_DPI = 150
MIN_SSIM_SIDE = 7
MAX_RENDER_SIDE_PX = 8000
SIZE_TOLERANCE_PT = 0.5
DEFAULT_MAX_REGIONS = 50
MIN_REGION_PIXELS = 4
INK_DELTA = 48
QA_INSTALL_HINT = (
    'install the optional QA extra: python -m pip install -e ".[qa]" '
    '(from core-engine/) or python -m pip install "f2s-engine[qa]"'
)

EXIT_OK = 0
EXIT_DIVERGED = 1
EXIT_ERROR = 2


class VisualDiffError(Exception):
    pass


class MissingQADependencyError(VisualDiffError):
    pass


def _load_qa() -> SimpleNamespace:
    missing = []
    np = cv2 = fitz = ssim = None
    try:
        import numpy as np
    except ImportError:
        missing.append("numpy")
    try:
        import cv2
    except ImportError:
        missing.append("opencv-python-headless")
    try:
        import pymupdf as fitz
    except ImportError:
        try:
            import fitz
        except ImportError:
            missing.append("pymupdf")
    try:
        from skimage.metrics import structural_similarity as ssim
    except ImportError:
        missing.append("scikit-image")
    if missing:
        raise MissingQADependencyError(
            f"Visual diff requires missing package(s): {', '.join(missing)}; {QA_INSTALL_HINT}"
        )
    return SimpleNamespace(np=np, cv2=cv2, fitz=fitz, ssim=ssim)


def _open_pdf(pdf_path: Path, label: str, fitz: Any) -> Any:
    path = Path(pdf_path)
    if not path.exists():
        raise VisualDiffError(f"{label} PDF not found: {path}")
    if not path.is_file():
        raise VisualDiffError(f"{label} PDF path is not a file: {path}")
    try:
        doc = fitz.open(str(path), filetype="pdf")
    except Exception as exc:
        raise VisualDiffError(
            f"Could not open {label} PDF {path}: {exc}. Check that it is a valid, fully written PDF export."
        ) from exc
    if doc.needs_pass:
        doc.close()
        raise VisualDiffError(f"{label} PDF {path} is password-protected; export an unencrypted PDF.")
    if doc.page_count == 0:
        doc.close()
        raise VisualDiffError(f"{label} PDF {path} contains no pages.")
    return doc


def _render_page(page: Any, zoom: float, qa: SimpleNamespace) -> Any:
    np = qa.np
    pix = page.get_pixmap(matrix=qa.fitz.Matrix(zoom, zoom), colorspace=qa.fitz.csGRAY, alpha=False)
    if pix.width <= 0 or pix.height <= 0:
        return np.full((1, 1), 255, dtype=np.uint8)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, : pix.width]
    return arr.copy()


def render_pdf_pages(pdf_path: Path, dpi: int = 200) -> List[Any]:
    qa = _load_qa()
    doc = _open_pdf(pdf_path, "Input", qa.fitz)
    try:
        zoom = dpi / 72.0
        return [_render_page(page, zoom, qa) for page in doc]
    finally:
        doc.close()


def _zoom_for(rects: Sequence[Any], dpi: float) -> float:
    zoom = dpi / 72.0
    longest = max((max(r.width, r.height) for r in rects), default=0.0)
    if longest > 0 and longest * zoom > MAX_RENDER_SIDE_PX:
        zoom = MAX_RENDER_SIDE_PX / longest
    return zoom


def _pad(img: Any, height: int, width: int, np: Any) -> Any:
    canvas = np.full((height, width), 255, dtype=np.uint8)
    h = min(img.shape[0], height)
    w = min(img.shape[1], width)
    canvas[:h, :w] = img[:h, :w]
    return canvas


def _find_regions(
    ssim_map: Any, threshold: float, zoom: float, qa: SimpleNamespace, max_regions: int
) -> tuple:
    np, cv2 = qa.np, qa.cv2
    mask = (ssim_map < threshold).astype(np.uint8)
    if not mask.any():
        return [], False
    kernel_side = max(3, int(round(zoom * 72.0 / 20.0)) | 1)
    half = kernel_side // 2
    dilated = cv2.dilate(mask, np.ones((kernel_side, kernel_side), dtype=np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(dilated, connectivity=8)
    height, width = mask.shape
    regions = []
    for label in range(1, count):
        x, y, w, h, _ = (int(v) for v in stats[label])
        x0 = min(max(x + half, 0), width - 1)
        y0 = min(max(y + half, 0), height - 1)
        x1 = max(min(x + w - half, width), x0 + 1)
        y1 = max(min(y + h - half, height), y0 + 1)
        raw = int(mask[y0:y1, x0:x1].sum())
        if raw < MIN_REGION_PIXELS:
            continue
        local = ssim_map[y0:y1, x0:x1]
        regions.append(
            {
                "x": x0,
                "y": y0,
                "width": x1 - x0,
                "height": y1 - y0,
                "area_px": raw,
                "bbox_pt": [round(v / zoom, 2) for v in (x0, y0, x1, y1)],
                "mean_ssim": round(float(local.mean()), 4),
                "min_ssim": round(float(local.min()), 4),
            }
        )
    regions.sort(key=lambda r: r["area_px"], reverse=True)
    truncated = len(regions) > max_regions
    regions = regions[:max_regions]
    regions.sort(key=lambda r: (r["y"], r["x"]))
    return regions, truncated


def _encode_png(img: Any, qa: SimpleNamespace) -> str:
    ok, buf = qa.cv2.imencode(".png", img)
    if not ok:
        raise VisualDiffError("Failed to encode page image for the HTML report.")
    return base64.b64encode(buf.tobytes()).decode("ascii")


def _diff_image(ref: Any, tst: Any, qa: SimpleNamespace) -> Any:
    np = qa.np
    faded = (255 - (255 - ref.astype(np.float32)) * 0.3).astype(np.uint8)
    out = np.dstack([faded, faded, faded])
    delta = tst.astype(np.int16) - ref.astype(np.int16)
    out[delta > INK_DELTA] = (255, 0, 255)
    out[delta < -INK_DELTA] = (0, 150, 0)
    return out


def _validate_report_path(report_path: Path, inputs: Sequence[Path]) -> Path:
    report = Path(report_path)
    if report.exists() and report.is_dir():
        raise VisualDiffError(f"Report path is a directory, expected an .html file path: {report}")
    resolved = report.resolve()
    for src in inputs:
        if Path(src).exists() and Path(src).resolve() == resolved:
            raise VisualDiffError(f"Report path would overwrite an input PDF: {report}")
    return report


def _write_text(path: Path, text: str, what: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        raise VisualDiffError(f"Could not write {what} to {path}: {exc}") from exc


def compare_pdfs(
    finale_pdf: Path,
    sibelius_pdf: Path,
    report_path: Optional[Path] = None,
    *,
    threshold: float = DEFAULT_THRESHOLD,
    dpi: float = DEFAULT_DPI,
    max_regions: int = DEFAULT_MAX_REGIONS,
) -> Dict:
    if not 0.0 < threshold <= 1.0:
        raise VisualDiffError(f"SSIM threshold must be in (0, 1], got {threshold}")
    if dpi <= 0:
        raise VisualDiffError(f"DPI must be positive, got {dpi}")
    if max_regions < 1:
        raise VisualDiffError(f"max_regions must be at least 1, got {max_regions}")
    report = _validate_report_path(report_path, [finale_pdf, sibelius_pdf]) if report_path else None

    qa = _load_qa()
    ref_doc = _open_pdf(finale_pdf, "Finale", qa.fitz)
    try:
        test_doc = _open_pdf(sibelius_pdf, "Sibelius", qa.fitz)
    except VisualDiffError:
        ref_doc.close()
        raise

    pages: List[Dict] = []
    images: List[Dict] = []
    scores: List[float] = []
    try:
        n_ref, n_test = ref_doc.page_count, test_doc.page_count
        for idx in range(max(n_ref, n_test)):
            ref_page = ref_doc.load_page(idx) if idx < n_ref else None
            test_page = test_doc.load_page(idx) if idx < n_test else None
            present = [p.rect for p in (ref_page, test_page) if p is not None]
            zoom = _zoom_for(present, dpi)
            entry: Dict[str, Any] = {
                "page": idx + 1,
                "status": "",
                "passed": False,
                "ssim": None,
                "size_match": False,
                "finale_size_pt": [round(ref_page.rect.width, 2), round(ref_page.rect.height, 2)] if ref_page else None,
                "sibelius_size_pt": [round(test_page.rect.width, 2), round(test_page.rect.height, 2)] if test_page else None,
                "effective_dpi": round(zoom * 72.0, 2),
                "regions": [],
                "regions_truncated": False,
            }
            ref_img = _render_page(ref_page, zoom, qa) if ref_page else None
            test_img = _render_page(test_page, zoom, qa) if test_page else None
            page_images: Dict[str, Any] = {"finale": None, "sibelius": None, "diff": None}

            if ref_img is not None and test_img is not None:
                entry["size_match"] = (
                    abs(ref_page.rect.width - test_page.rect.width) <= SIZE_TOLERANCE_PT
                    and abs(ref_page.rect.height - test_page.rect.height) <= SIZE_TOLERANCE_PT
                )
                height = max(ref_img.shape[0], test_img.shape[0], MIN_SSIM_SIDE)
                width = max(ref_img.shape[1], test_img.shape[1], MIN_SSIM_SIDE)
                ref_c = _pad(ref_img, height, width, qa.np)
                test_c = _pad(test_img, height, width, qa.np)
                score, ssim_map = qa.ssim(ref_c, test_c, full=True, data_range=255)
                score = float(score)
                scores.append(score)
                entry["ssim"] = round(score, 4)
                entry["regions"], entry["regions_truncated"] = _find_regions(
                    ssim_map, threshold, zoom, qa, max_regions
                )
                entry["passed"] = score >= threshold and entry["size_match"]
                entry["status"] = "pass" if entry["passed"] else "fail"
                if report:
                    page_images = {
                        "finale": _encode_png(ref_c, qa),
                        "sibelius": _encode_png(test_c, qa),
                        "diff": _encode_png(_diff_image(ref_c, test_c, qa), qa),
                    }
            else:
                entry["status"] = "missing_in_sibelius" if test_img is None else "missing_in_finale"
                only = ref_img if ref_img is not None else test_img
                height = max(only.shape[0], MIN_SSIM_SIDE)
                width = max(only.shape[1], MIN_SSIM_SIDE)
                if report:
                    key = "finale" if ref_img is not None else "sibelius"
                    page_images[key] = _encode_png(_pad(only, height, width, qa.np), qa)
            page_images["width"], page_images["height"] = width, height
            pages.append(entry)
            images.append(page_images)
    finally:
        ref_doc.close()
        test_doc.close()

    failed = [p["page"] for p in pages if not p["passed"]]
    result = {
        "finale_pdf": str(finale_pdf),
        "sibelius_pdf": str(sibelius_pdf),
        "threshold": threshold,
        "dpi": dpi,
        "finale_pages": n_ref,
        "sibelius_pages": n_test,
        "page_count_match": n_ref == n_test,
        "pages_compared": len(scores),
        "average_ssim": round(sum(scores) / len(scores), 4) if scores else 0.0,
        "min_ssim": round(min(scores), 4) if scores else 0.0,
        "failed_pages": failed,
        "passed": not failed and n_ref == n_test,
        "pages": pages,
        "report_path": str(report) if report else None,
    }
    if report:
        _write_text(report, build_html_report(result, images), "HTML report")
    return result


def compare_scores(finale_pdf: Path, sibelius_pdf: Path) -> Dict:
    return compare_pdfs(finale_pdf, sibelius_pdf, dpi=200)


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _pct(value: float, total: float) -> str:
    return f"{(100.0 * value / total) if total else 0.0:.4f}%"


def _figure(caption: str, b64: Optional[str], regions: List[Dict], dims: Dict, missing_text: str) -> str:
    if b64 is None:
        return f'<figure><figcaption>{_e(caption)}</figcaption><div class="missing">{_e(missing_text)}</div></figure>'
    boxes = "".join(
        '<div class="box" style="left:{};top:{};width:{};height:{}" title="{}"></div>'.format(
            _pct(r["x"], dims["width"]),
            _pct(r["y"], dims["height"]),
            _pct(r["width"], dims["width"]),
            _pct(r["height"], dims["height"]),
            _e(f"Region {i}: mean SSIM {r['mean_ssim']}"),
        )
        for i, r in enumerate(regions, start=1)
    )
    return (
        f'<figure><figcaption>{_e(caption)}</figcaption><div class="frame">'
        f'<img src="data:image/png;base64,{b64}" alt="{_e(caption)}">{boxes}</div></figure>'
    )


def _page_section(page: Dict, imgs: Dict, threshold: float) -> str:
    status = page["status"]
    ssim_text = "n/a" if page["ssim"] is None else f"{page['ssim']:.4f}"
    notes = []
    if status == "missing_in_sibelius":
        notes.append("Page exists in the Finale reference but not in the Sibelius output.")
    elif status == "missing_in_finale":
        notes.append("Page exists in the Sibelius output but not in the Finale reference.")
    else:
        if not page["size_match"]:
            notes.append(
                f"Page size mismatch: Finale {page['finale_size_pt']} pt vs Sibelius {page['sibelius_size_pt']} pt."
            )
        if page["ssim"] is not None and page["ssim"] < threshold:
            notes.append(f"Page SSIM {ssim_text} is below threshold {threshold}.")
        if page["regions_truncated"]:
            notes.append(f"Only the {len(page['regions'])} largest divergent regions are shown.")
    regions = page["regions"]
    figures = (
        _figure("Finale (reference)", imgs.get("finale"), regions, imgs, "Missing page")
        + _figure("Sibelius (patched)", imgs.get("sibelius"), regions, imgs, "Missing page")
        + _figure("Difference (magenta: missing in Sibelius, green: extra)", imgs.get("diff"), regions, imgs, "No comparison")
    )
    rows = "".join(
        "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
            i, *(_e(f"{v:.2f}") for v in r["bbox_pt"]), _e(r["mean_ssim"]), _e(r["min_ssim"])
        )
        for i, r in enumerate(regions, start=1)
    )
    table = (
        "<table><thead><tr><th>#</th><th>x0 pt</th><th>y0 pt</th><th>x1 pt</th><th>y1 pt</th>"
        f"<th>mean SSIM</th><th>min SSIM</th></tr></thead><tbody>{rows}</tbody></table>"
        if regions
        else '<p class="ok">No regions below the SSIM threshold.</p>'
        if page["ssim"] is not None
        else ""
    )
    note_html = "".join(f"<p class=\"note\">{_e(n)}</p>" for n in notes)
    return (
        f'<section class="page {_e("pass" if page["passed"] else "fail")}" id="page-{page["page"]}">'
        f'<h2>Page {page["page"]} &mdash; {_e(status.replace("_", " ").upper())} &mdash; SSIM {_e(ssim_text)}</h2>'
        f'{note_html}<div class="grid">{figures}</div>{table}</section>'
    )


def build_html_report(result: Dict, page_images: Sequence[Dict]) -> str:
    verdict = "PASS" if result["passed"] else "FAIL"
    summary_rows = [
        ("Finale PDF (reference)", result["finale_pdf"]),
        ("Sibelius PDF (patched)", result["sibelius_pdf"]),
        ("SSIM threshold", result["threshold"]),
        ("Render DPI", result["dpi"]),
        ("Pages (Finale / Sibelius)", f"{result['finale_pages']} / {result['sibelius_pages']}"),
        ("Average SSIM", result["average_ssim"]),
        ("Minimum SSIM", result["min_ssim"]),
        ("Failed pages", ", ".join(str(p) for p in result["failed_pages"]) or "none"),
    ]
    summary = "".join(f"<tr><th>{_e(k)}</th><td>{_e(v)}</td></tr>" for k, v in summary_rows)
    count_note = (
        ""
        if result["page_count_match"]
        else '<p class="note">Page count mismatch between Finale and Sibelius PDFs.</p>'
    )
    sections = "".join(
        _page_section(page, imgs, result["threshold"]) for page, imgs in zip(result["pages"], page_images)
    )
    style = (
        "body{font-family:system-ui,sans-serif;margin:1.5rem;color:#222;background:#fafafa}"
        "table{border-collapse:collapse;margin:.5rem 0}th,td{border:1px solid #ccc;padding:.25rem .5rem;text-align:left}"
        ".verdict{font-weight:bold}.verdict.pass,.page.pass h2{color:#17752d}.verdict.fail,.page.fail h2{color:#b00020}"
        ".page{background:#fff;border:1px solid #ddd;border-radius:6px;padding:1rem;margin:1rem 0}"
        ".grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1rem}"
        "figure{margin:0}figcaption{font-size:.9rem;margin-bottom:.25rem}"
        ".frame{position:relative;border:1px solid #999;line-height:0}"
        ".frame img{display:block;width:100%;height:auto;image-rendering:pixelated}"
        ".box{position:absolute;box-sizing:border-box;border:2px solid #e00;background:rgba(255,0,0,.12);min-width:2px;min-height:2px}"
        ".missing{border:2px dashed #b00020;padding:2rem;text-align:center;color:#b00020}"
        ".note{color:#8a4b00}.ok{color:#17752d}"
    )
    return (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; img-src data:; style-src 'unsafe-inline'\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>f2s visual diff &mdash; {_e(verdict)}</title><style>{style}</style></head><body>"
        f"<h1>Finale vs Sibelius visual diff: <span class=\"verdict {_e(verdict.lower())}\">{_e(verdict)}</span></h1>"
        f"<table>{summary}</table>{count_note}{sections}</body></html>\n"
    )


def _threshold_arg(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid threshold {value!r}; use a number such as 0.95")
    if not 0.0 < parsed <= 1.0:
        raise argparse.ArgumentTypeError(f"threshold must be in (0, 1], got {value}")
    return parsed


def _dpi_arg(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid DPI {value!r}; use a number such as 150")
    if not 18 <= parsed <= 1200:
        raise argparse.ArgumentTypeError(f"DPI must be between 18 and 1200, got {value}")
    return parsed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="f2s-diff",
        description="Visual SSIM diff between a ground-truth Finale PDF and a patched Sibelius PDF.",
        epilog="Exit codes: 0 = within threshold, 1 = layout divergence detected, 2 = usage or input error.",
    )
    parser.add_argument("finale_pos", nargs="?", type=Path, metavar="FINALE_PDF", help=argparse.SUPPRESS)
    parser.add_argument("sibelius_pos", nargs="?", type=Path, metavar="SIBELIUS_PDF", help=argparse.SUPPRESS)
    parser.add_argument("--finale", type=Path, help="Ground-truth PDF exported from Finale")
    parser.add_argument("--sibelius", type=Path, help="PDF exported from Sibelius after patching")
    parser.add_argument("--report", type=Path, help="Write a self-contained side-by-side HTML report here")
    parser.add_argument("--json", dest="json_path", type=Path, help="Also write the JSON result to this file")
    parser.add_argument("--threshold", type=_threshold_arg, default=DEFAULT_THRESHOLD, help="SSIM pass threshold (default 0.95)")
    parser.add_argument("--dpi", type=_dpi_arg, default=DEFAULT_DPI, help=f"Render resolution (default {DEFAULT_DPI})")
    parser.add_argument("--max-regions", type=int, default=DEFAULT_MAX_REGIONS, help="Max highlighted regions per page")
    parser.add_argument("--allow-diff", action="store_true", help="Exit 0 even when divergence is detected")
    return parser


def _pick(parser: argparse.ArgumentParser, flag: Optional[Path], positional: Optional[Path], name: str) -> Path:
    if flag is not None and positional is not None and flag != positional:
        parser.error(f"{name} PDF given both positionally and via --{name.lower()}; use one")
    chosen = flag if flag is not None else positional
    if chosen is None:
        parser.error(f"missing --{name.lower()} PDF (example: f2s-diff --finale ref.pdf --sibelius out.pdf --report diff.html)")
    return chosen


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    finale = _pick(parser, args.finale, args.finale_pos, "Finale")
    sibelius = _pick(parser, args.sibelius, args.sibelius_pos, "Sibelius")
    if args.max_regions < 1:
        parser.error("--max-regions must be at least 1")

    try:
        result = compare_pdfs(
            finale,
            sibelius,
            args.report,
            threshold=args.threshold,
            dpi=args.dpi,
            max_regions=args.max_regions,
        )
        payload = json.dumps(result, indent=2)
        if args.json_path:
            _write_text(args.json_path, payload + "\n", "JSON result")
    except VisualDiffError as exc:
        print(f"f2s-diff: error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    print(payload)
    if not result["passed"]:
        reasons = []
        if not result["page_count_match"]:
            reasons.append(f"page count {result['finale_pages']} vs {result['sibelius_pages']}")
        if result["failed_pages"]:
            reasons.append(f"failed page(s) {', '.join(str(p) for p in result['failed_pages'])}")
        print(
            f"f2s-diff: layout divergence (SSIM threshold {result['threshold']}): {'; '.join(reasons)}",
            file=sys.stderr,
        )
        return EXIT_OK if args.allow_diff else EXIT_DIVERGED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
