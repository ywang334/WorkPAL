"""Small machine-generated PDFs, including selectable text and an image."""
import io

from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)


def table_pdf(pages=2, image=True, border=True, text=True):
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica")}))
    picture = DecodedStreamObject()
    picture.set_data(bytes([255, 0, 0] * 4))
    picture.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                    NameObject("/Width"): NumberObject(2), NameObject("/Height"): NumberObject(2),
                    NameObject("/ColorSpace"): NameObject("/DeviceRGB"), NameObject("/BitsPerComponent"): NumberObject(8)})
    picture_ref = writer._add_object(picture)
    for number in range(pages):
        page = writer.add_blank_page(600, 800)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
            NameObject("/XObject"): DictionaryObject({NameObject("/Im1"): picture_ref})})
        lines = []
        if border:
            for x in (50, 200, 350, 500):
                lines.append(f"{x} 590 m {x} 710 l S")
            for y in (590, 620, 650, 680, 710):
                lines.append(f"50 {y} m 500 {y} l S")
        if text:
            for row, values in enumerate((("Name", "Value", "Code"), (f"Pump-{number+1}", "2", "0012"),
                                          ("Valve", "3", "=1+1"), ("Motor", "4", "2026-12-10"))):
                for col, value in enumerate(values):
                    lines.append(f"BT /F1 12 Tf {60+150*col} {690-30*row} Td ({value}) Tj ET")
        if image:
            lines.append("q 20 0 0 20 50 500 cm /Im1 Do Q")
        stream = DecodedStreamObject()
        stream.set_data("\n".join(lines).encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    raw = io.BytesIO()
    writer.write(raw)
    return raw.getvalue()
