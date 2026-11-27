import argparse
import json
from pathlib import Path
from typing import List, Dict

import cv2
import fitz  # PyMuPDF
import numpy as np
from skimage.metrics import structural_similarity as ssim


def render_pdf_pages(pdf_path: Path, dpi: int = 200) -> List[np.ndarray]:
    doc = fitz.open(str(pdf_path))
    pages = []
    zoom = dpi / 72.0
    mat = fitz.Matrix(zoom, zoom)
    for page in doc:
        pix = page.get_pixmap(matrix=mat, colorspace=fitz.csGRAY)
        img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
        pages.append(img)
    return pages


def compare_scores(finale_pdf: Path, sibelius_pdf: Path) -> Dict:
    ref_pages = render_pdf_pages(finale_pdf)
    test_pages = render_pdf_pages(sibelius_pdf)

    page_count = min(len(ref_pages), len(test_pages))
    results = []

    for idx in range(page_count):
        ref = ref_pages[idx]
        tst = cv2.resize(test_pages[idx], (ref.shape[1], ref.shape[0]))
        score, _ = ssim(ref, tst, full=True)
        results.append({"page": idx + 1, "ssim": round(float(score), 4)})

    avg_ssim = round(sum(r["ssim"] for r in results) / len(results), 4) if results else 0.0
    return {
        "finale_pages": len(ref_pages),
        "sibelius_pages": len(test_pages),
        "page_count_match": len(ref_pages) == len(test_pages),
        "average_ssim": avg_ssim,
        "pages": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Visual SSIM diff between Finale and Sibelius PDFs")
    parser.add_argument("finale_pdf", type=Path)
    parser.add_argument("sibelius_pdf", type=Path)
    args = parser.parse_args()

    report = compare_scores(args.finale_pdf, args.sibelius_pdf)
    print(json.dumps(report, indent=2))
