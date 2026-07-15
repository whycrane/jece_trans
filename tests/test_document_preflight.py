import fitz

from core.document_preflight import inspect_pdf


def _pdf(path, *, text="", full_page_image=False):
    doc = fitz.open()
    page = doc.new_page(width=600, height=800)
    if text:
        page.insert_textbox(fitz.Rect(40, 40, 560, 740), text, fontsize=11)
    if full_page_image:
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 300, 400), False)
        pix.clear_with(255)
        page.insert_image(page.rect, stream=pix.tobytes("png"))
    doc.save(path)
    doc.close()


def test_preflight_distinguishes_native_and_scanned_pages(tmp_path):
    native = tmp_path / "native.pdf"
    scan = tmp_path / "scan.pdf"
    _pdf(native, text="Process description " * 80)
    _pdf(scan, full_page_image=True)

    assert inspect_pdf(native).pages[0].kind == "native_text"
    assert inspect_pdf(scan).pages[0].kind == "scan"


def test_preflight_records_large_page_and_table_signals(tmp_path):
    path = tmp_path / "drawing.pdf"
    doc = fitz.open()
    page = doc.new_page(width=2400, height=1600)
    page.draw_rect(fitz.Rect(100, 100, 900, 500))
    page.draw_line((100, 250), (900, 250))
    page.draw_line((500, 100), (500, 500))
    doc.save(path)
    doc.close()

    profile = inspect_pdf(path).pages[0]

    assert "oversized" in profile.signals
    assert "ruled_table" in profile.signals


def test_preflight_rejects_password_protected_pdf(tmp_path):
    path = tmp_path / "protected.pdf"
    doc = fitz.open()
    doc.new_page()
    doc.save(
        path,
        encryption=fitz.PDF_ENCRYPT_AES_256,
        owner_pw="owner",
        user_pw="user",
    )
    doc.close()

    try:
        inspect_pdf(path)
    except ValueError as error:
        assert "密码保护" in str(error)
    else:
        raise AssertionError("密码保护的PDF必须被拒绝")
