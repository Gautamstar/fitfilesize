import pikepdf
import pytest
from PIL import Image

from fitpdf.engine import analyze, compress_to_target, estimate_floor, lossless_pass
from fitpdf.gs import gs_available
from fitpdf.strategies import PDF_RUNGS, PdfStrategy, page_fit

requires_gs = pytest.mark.skipif(not gs_available(), reason="ghostscript not installed")


def test_analyze_image_pdf(image_pdf):
    a = analyze(image_pdf)
    assert a.pages == 3
    assert not a.encrypted
    assert not a.has_forms
    assert a.image_share > 0.3


def test_analyze_blank_pdf(blank_pdf):
    a = analyze(blank_pdf)
    assert a.pages == 1
    assert a.image_bytes == 0


def test_lossless_output_is_valid(image_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    size = lossless_pass(image_pdf, out)
    assert size > 0
    with pikepdf.open(out) as pdf:
        assert len(pdf.pages) == 3


def test_already_under_target_copies(image_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    original = image_pdf.stat().st_size
    result = compress_to_target(image_pdf, out, original * 10)
    assert result.hit_target
    assert result.method == "none"
    assert out.stat().st_size == original


@requires_gs
def test_hits_target(image_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    original = image_pdf.stat().st_size
    target = int(original * 0.4)
    result = compress_to_target(image_pdf, out, target)
    assert result.hit_target, f"floor was {result.final_bytes} vs target {target}"
    assert result.final_bytes <= target
    assert result.method.startswith("rung:") or result.method == "lossless"
    with pikepdf.open(out) as pdf:
        assert len(pdf.pages) == 3


@requires_gs
def test_progress_callback_reports_rungs(image_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    events = []
    target = int(image_pdf.stat().st_size * 0.4)
    compress_to_target(image_pdf, out, target, on_progress=events.append)
    stages = [e["stage"] for e in events]
    assert "lossless" in stages
    assert "rung_start" in stages
    starts = [e for e in events if e["stage"] == "rung_start"]
    results = [e for e in events if e["stage"] == "rung_result"]
    assert len(starts) == len(results)
    assert all("color_dpi" in e and "jpeg_q" in e for e in starts)
    assert any(e["fits"] for e in results)


@requires_gs
def test_estimate_floor(image_pdf):
    original = image_pdf.stat().st_size
    floor = estimate_floor(image_pdf)
    assert 0 < floor < original


def test_estimate_floor_without_gs(image_pdf, monkeypatch):
    monkeypatch.setattr("fitpdf.strategies.gs_available", lambda: False)
    original = image_pdf.stat().st_size
    floor = estimate_floor(image_pdf)
    assert 0 < floor <= original


@requires_gs
def test_impossible_target_reports_floor(image_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    result = compress_to_target(image_pdf, out, 2_000)
    assert not result.hit_target
    assert result.method == "floor"
    assert out.exists()
    assert result.final_bytes < result.original_bytes
    assert any("floor" in w for w in result.warnings)


def _photo_pdf(path, photo, sizes):
    """One full-page JPEG per (width, height) in points."""
    pdf = pikepdf.new()
    data = photo.read_bytes()
    with Image.open(photo) as im:
        w, h = im.size
    for pw, ph in sizes:
        image = pdf.make_stream(
            data, Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Image, Width=w, Height=h,
            ColorSpace=pikepdf.Name.DeviceRGB, BitsPerComponent=8, Filter=pikepdf.Name.DCTDecode,
        )
        page = pdf.add_blank_page(page_size=(pw, ph))
        page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(I=image))
        page.Contents = pdf.make_stream(f"q {pw} 0 0 {ph} 0 0 cm /I Do Q".encode())
    pdf.save(path)
    return path


def test_page_fit_leaves_paper_sizes_alone(tmp_path, photo_jpg):
    for size in [(595, 842), (612, 1008), (842, 1191), (1191, 842)]:
        assert page_fit(_photo_pdf(tmp_path / "p.pdf", photo_jpg, [size])) == (1.0, 1.0)


def test_page_fit_scales_a_page_as_big_as_its_photo(tmp_path, photo_jpg):
    scale, _ = page_fit(_photo_pdf(tmp_path / "p.pdf", photo_jpg, [(3000, 2000)]))
    assert scale == pytest.approx(842 / 3000)


def test_an_a4_scan_beside_an_oversized_page_keeps_its_own_dpi(tmp_path, photo_jpg):
    mixed = _photo_pdf(tmp_path / "p.pdf", photo_jpg, [(3000, 2000), (595, 842)])
    assert page_fit(mixed) == (1.0, 1.0)


def test_a_large_page_with_fine_detail_starts_gentler(tmp_path):
    photo = tmp_path / "sharp.jpg"
    Image.linear_gradient("L").resize((5000, 3333)).convert("RGB").save(photo)
    poster = PdfStrategy(_photo_pdf(tmp_path / "p.pdf", photo, [(1684, 1123)]))
    # 5000 pixels across 1684 points is 214 dpi, and the ladder starts there.
    assert poster.rungs[0]["color_dpi"] * poster.scale == pytest.approx(5000 * 72 / 1684, abs=1)
    assert poster.rungs[-1] == PDF_RUNGS[-1]
    dpis = [r["color_dpi"] for r in poster.rungs]
    assert dpis == sorted(dpis, reverse=True)


@requires_gs
def test_page_size_does_not_decide_how_small_a_photo_pdf_gets(tmp_path, photo_jpg):
    a4 = _photo_pdf(tmp_path / "a4.pdf", photo_jpg, [(842, 561)])
    big = _photo_pdf(tmp_path / "big.pdf", photo_jpg, [(3000, 2000)])
    small = compress_to_target(a4, tmp_path / "a.pdf", 1000).final_bytes
    same = compress_to_target(big, tmp_path / "b.pdf", 1000).final_bytes
    assert same < small * 1.5
    with pikepdf.open(tmp_path / "b.pdf") as out:
        assert [float(v) for v in out.pages[0].mediabox] == [0, 0, 3000, 2000]
