# payments/utils.py
import io
import hashlib
import hmac

from django.conf import settings
from django.template.loader import get_template
from xhtml2pdf import pisa
from pypdf import PdfReader, PdfWriter
from reportlab.lib.colors import HexColor
from reportlab.pdfgen import canvas

def render_to_pdf(template_src, context_dict=None):
    context_dict = context_dict or {}
    template = get_template(template_src)
    html = template.render(context_dict)
    result = io.BytesIO()
    pdf = pisa.pisaDocument(io.BytesIO(html.encode("utf-8")), result)
    if not pdf.err:
        return result.getvalue()
    return None


def receipt_verification_code(payment):
    """Return a keyed code that binds the receipt to its paid transaction."""
    signed_fields = "|".join((
        str(payment.pk),
        payment.transaction_id,
        format(payment.amount, ".2f"),
        payment.payment_date.isoformat(),
        str(payment.bought_by_id),
        str(payment.project_id),
    ))
    digest = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        signed_fields.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:32].upper()


def add_pdf_watermark(pdf_bytes, watermark_text="abdelsaleem233"):
    """Overlay a light, diagonal watermark on every PDF page."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    writer = PdfWriter()

    for page in reader.pages:
        width = float(page.mediabox.width)
        height = float(page.mediabox.height)
        overlay_buffer = io.BytesIO()
        overlay = canvas.Canvas(overlay_buffer, pagesize=(width, height))
        overlay.saveState()
        overlay.setFillColor(HexColor("#26756f"))
        overlay.setFillAlpha(0.10)
        overlay.setFont("Helvetica-Bold", min(width, height) * 0.052)
        overlay.translate(width / 2, height / 2)
        overlay.rotate(35)
        overlay.drawCentredString(0, 0, watermark_text)
        overlay.restoreState()
        overlay.save()
        overlay_buffer.seek(0)

        page.merge_page(PdfReader(overlay_buffer).pages[0])
        writer.add_page(page)

    watermarked_pdf = io.BytesIO()
    writer.write(watermarked_pdf)
    return watermarked_pdf.getvalue()


