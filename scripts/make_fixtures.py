"""Generate the synthetic demo fixtures (all names, GSTINs and amounts are fictional).

Usage: python scripts/make_fixtures.py [out_dir] [only_folder]   (default: fixtures/, all folders)
Needs PyMuPDF + Pillow. A handwriting-style font (Windows "Ink Free") is used when present.
"""
import io
import random
import sys
from pathlib import Path

import fitz
from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "fixtures")
random.seed(7)
HAND_FONTS = ["C:/Windows/Fonts/Inkfree.ttf", "C:/Windows/Fonts/segoesc.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf"]


def hand_font(size):
    for f in HAND_FONTS:
        if Path(f).exists():
            return ImageFont.truetype(f, size)
    return ImageFont.load_default(size)


def money(v):
    s = f"{v:,.2f}"
    whole, frac = s.split(".")
    whole = whole.replace(",", "")
    # Indian digit grouping: 12,34,567.00
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return f"{whole}.{frac}"


def text(page, x, y, s, size=9, bold=False, color=(0, 0, 0)):
    page.insert_text((x, y), s, fontsize=size, fontname="hebo" if bold else "helv", color=color)


def handwriting_png(lines, width=520, height=None, smudge_word=None, color=(20, 40, 160), size=30):
    height = height or 30 + len(lines) * (size + 14)
    img = Image.new("RGB", (width, height), "white")
    d = ImageDraw.Draw(img)
    y = 14
    font = hand_font(size)
    for ln in lines:
        d.text((14 + random.randint(-3, 3), y), ln, font=font, fill=color)
        if smudge_word and smudge_word in ln:
            # blur one word so it is genuinely illegible
            x0 = 14 + d.textlength(ln.split(smudge_word)[0], font=font)
            box = (int(x0) - 4, y - 4, int(x0 + d.textlength(smudge_word, font=font)) + 6, y + size + 10)
            region = img.crop(box).filter(ImageFilter.GaussianBlur(7))
            img.paste(region, box)
        y += size + 14
    img = img.rotate(random.uniform(-2, 2), expand=False, fillcolor="white")
    return img


def png_bytes(img, fmt="PNG"):
    b = io.BytesIO()
    img.save(b, fmt, quality=85)
    return b.getvalue()


def invoice_doc(seller, bill_to, meta, items, totals, title="TAX INVOICE", rows_page1=None,
                notes=(), annotation=None, extra_party=None):
    """Draw an invoice. items: (desc, hsn, qty, unit, rate, amount); None -> blank cell."""
    doc = fitz.open()
    W, H = 595, 842
    cols = [40, 70, 270, 330, 375, 420, 485, 555]  # S.No | Description | HSN | Qty | Unit | Rate | Amount
    heads = ["S.No", "Description", "HSN", "Qty", "Unit", "Rate", "Amount"]
    rows_page1 = rows_page1 or len(items)
    chunks = [items[:rows_page1], items[rows_page1:]] if rows_page1 < len(items) else [items]
    n = 0
    for pi, chunk in enumerate(chunks):
        page = doc.new_page(width=W, height=H)
        if pi == 0:
            text(page, 230, 50, title, 15, True)
            text(page, 40, 80, "Sold By:", 9, True)
            for i, ln in enumerate(seller):
                text(page, 40, 94 + i * 12, ln, 9, i == 0)
            text(page, 320, 80, "Bill To:", 9, True)
            for i, ln in enumerate(bill_to):
                text(page, 320, 94 + i * 12, ln, 9, i == 0)
            y = 94 + max(len(seller), len(bill_to)) * 12 + 10
            if extra_party:
                text(page, 40, y, extra_party[0], 9, True)
                for i, ln in enumerate(extra_party[1:]):
                    text(page, 40, y + 12 + i * 12, ln, 9)
                y += 12 + 12 * len(extra_party[1:]) + 6
            for i, (k, v) in enumerate(meta):
                text(page, 40 + (i % 3) * 180, y + (i // 3) * 13, f"{k}: {v}", 9)
            y += 13 * ((len(meta) + 2) // 3) + 14
        else:
            text(page, 40, 50, f"{title} (continued) - page {pi + 1}", 10, True)
            y = 70
        top = y
        if pi == 0:
            for c, h in zip(cols, heads):
                text(page, c + 3, y + 11, h, 9, True)
            y += 16
        for it in chunk:
            n += 1
            desc, hsn, qty, unit, rate, amt = it
            desc_lines = desc.split("\n")
            vals = [str(n), desc_lines[0], hsn or "", "" if qty is None else f"{qty:g}", unit or "",
                    "" if rate is None else money(rate), "" if amt is None else money(amt)]
            for c, v in zip(cols, vals):
                if v:
                    if c in (cols[5], cols[6]):
                        text(page, (cols[cols.index(c) + 1] - 4) - fitz.get_text_length(v, "helv", 9), y + 11, v, 9)
                    else:
                        text(page, c + 3, y + 11, v, 9)
            for k, extra_line in enumerate(desc_lines[1:]):
                text(page, cols[1] + 3, y + 11 + 11 * (k + 1), extra_line, 8)
            y += 16 + 11 * (len(desc_lines) - 1)
        for c in cols:
            page.draw_line((c, top), (c, y), width=0.5)
        page.draw_line((cols[0], top), (cols[-1], top), width=0.5)
        if pi == 0:
            page.draw_line((cols[0], top + 16), (cols[-1], top + 16), width=0.5)
        page.draw_line((cols[0], y), (cols[-1], y), width=0.5)
        if pi == len(chunks) - 1:
            y += 6
            for label, v in totals:
                y += 14
                text(page, 330, y, label, 9, label.lower().startswith(("grand", "total")))
                vs = money(v)
                text(page, 551 - fitz.get_text_length(vs, "helv", 9), y, vs, 9)
            y += 24
            for ln in notes:
                text(page, 40, y, ln, 8)
                y += 11
            text(page, 400, y + 30, "Authorised Signatory", 9)
            if annotation is not None:
                page.insert_image(fitz.Rect(40, y + 40, 300, y + 40 + 260 * annotation.height / annotation.width),
                                  stream=png_bytes(annotation))
    return doc


def scan(doc, dpi=170, angle=0.6, noise=10):
    """Rasterise pages like a desk scanner: slight skew, grain, JPEG artefacts."""
    imgs = []
    for page in doc:
        pix = page.get_pixmap(dpi=dpi)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        img = img.rotate(angle, expand=False, fillcolor="white", resample=Image.BICUBIC)
        px = img.load()
        for _ in range(img.width * img.height // 60):
            x, y = random.randrange(img.width), random.randrange(img.height)
            g = max(0, 255 - random.randint(0, noise * 8))
            px[x, y] = (g, g, g)
        img = img.filter(ImageFilter.GaussianBlur(0.4))
        imgs.append(img)
    return imgs


def images_to_pdf(imgs, path):
    doc = fitz.open()
    for img in imgs:
        page = doc.new_page(width=595, height=842)
        page.insert_image(page.rect, stream=png_bytes(img, "JPEG"))
    doc.save(path)


def stamp(img, lines, xy, size=34, smudge_word=None):
    note = handwriting_png(lines, size=size, smudge_word=smudge_word)
    note = note.convert("RGBA")
    datas = [(r, g, b, 0) if r > 235 and g > 235 and b > 235 else (r, g, b, 255) for r, g, b, _ in note.getdata()]
    note.putdata(datas)
    img.paste(note, xy, note)
    return img


# ---------------------------------------------------------------- Juniper Transit
JUNIPER = ["Juniper Transit Pvt Ltd", "Plot 22, Transport Nagar, Bengaluru 560076", "GSTIN: 29AAGCJ4410R1ZP"]


def juniper(out):
    out.mkdir(parents=True, exist_ok=True)
    # 1. selectable-text, 2-page steel invoice with a handwritten annotation (mixed page 2)
    items = [
        ("MS steel stock - round bars 16mm\nBatch KS-1142, IS 2062 E250", "7214", 120, "Nos", 845.00, 101400.00),
        ("MS steel stock - flat bars 50x6mm", "7216", 80, "Nos", 512.50, 41000.00),
        ("Steel angle 50x50x5mm", "7216", 60, "Nos", 690.00, 41400.00),
        ("GI sheet 0.8mm (8x4 ft)", "7210", 40, "Nos", 1980.00, 79200.00),
        ("Cutting and handling charges", "9988", None, None, None, 2500.00),
        ("MS steel stock - square tube 40x40", "7306", 50, "Nos", 1104.00, 55200.00),
        ("Binding wire 18G", "7217", 25, "Kg", 92.00, 2300.00),
    ]
    sub = sum(i[5] for i in items)
    note = handwriting_png(["Paid via NEFT 18/11", "ref UTR 5521 - Asha"], size=34)
    d = invoice_doc(
        ["Kaveri Steel Traders", "No. 9, Industrial Suburb, Yeshwanthpur, Bengaluru 560022", "GSTIN: 29AAKFK2231M1Z4",
         "State: Karnataka (29)"],
        JUNIPER,
        [("Invoice No", "KST/2026-27/0418"), ("Invoice Date", "14/11/2026"), ("Currency", "INR"),
         ("Place of Supply", "Karnataka"), ("PO Ref", "JT-PO-7781")],
        items, [("Sub Total", sub), ("CGST @ 9%", sub * 0.09), ("SGST @ 9%", sub * 0.09), ("Grand Total", sub * 1.18)],
        rows_page1=4,
        notes=["Amount in words: Three Lakh Eighty-Three Thousand Five Hundred Ninety-Eight Rupees Only.",
               "Goods once sold will not be taken back. Subject to Bengaluru jurisdiction."],
        annotation=note)
    d.save(out / "kaveri_steel_invoice_text.pdf")

    # 2. scanned timber invoice (PNG) with a handwritten note
    t_items = [
        ("Teak wood planks 2x6 in (Grade A)", "4407", 35, "Cft", 3150.00, 110250.00),
        ("Sal wood battens 2x2 in", "4407", 60, "Cft", 1240.00, 74400.00),
        ("Marine plywood 18mm 8x4", "4412", 20, "Nos", 3890.00, 77800.00),
        ("Transport to site", "9965", None, None, None, 4500.00),
    ]
    tsub = sum(i[5] for i in t_items)
    d = invoice_doc(
        ["Western Ghats Timber Co.", "Survey 41, Puttur Road, Mangaluru 575001", "GSTIN: 29AAKFW5521M1Z8"],
        JUNIPER,
        [("Invoice No", "WGT-1187"), ("Invoice Date", "02/11/2026"), ("Currency", "INR")],
        t_items, [("Sub Total", tsub), ("IGST @ 18%", tsub * 0.18), ("Grand Total", tsub * 1.18)])
    img = scan(d, angle=0.8)[0]
    stamp(img, ["Checked - rate OK", "rcvd 05/11 smudged"], (120, 1500), size=40, smudge_word="smudged")
    img.save(out / "western_ghats_timber_scan.png")

    # 3. scanned PDF: safety shoes invoice whose displayed total does NOT match the rows
    s_items = [
        ("Safety shoes, steel toe (size 7-11)", "6403", 48, "Pairs", 1450.00, 69600.00),
        ("Safety shoes, ESD anti-static", "6403", 12, "Pairs", 2100.00, 25200.00),
        ("Reflective vest Class 2", "6211", 30, "Nos", 240.00, 7200.00),
    ]
    ssub = sum(i[5] for i in s_items)
    d = invoice_doc(
        ["SureStep Safety Gear LLP", "14 Ambattur Industrial Estate, Chennai 600058", "GSTIN: 33ABHFS7788Q1Z2"],
        JUNIPER,
        [("Invoice No", "SS/INV/2291"), ("Invoice Date", "21/10/2026"), ("Currency", "INR")],
        s_items, [("Sub Total", ssub + 1200), ("IGST @ 12%", (ssub + 1200) * 0.12), ("Grand Total", (ssub + 1200) * 1.12)])
    images_to_pdf(scan(d, angle=-0.5), out / "surestep_safety_shoes_scan.pdf")

    # 4. credit note (text)
    c_items = [("Return: MS steel stock - round bars 16mm (bent)", "7214", 10, "Nos", 845.00, 8450.00)]
    d = invoice_doc(
        ["Kaveri Steel Traders", "No. 9, Industrial Suburb, Yeshwanthpur, Bengaluru 560022", "GSTIN: 29AAKFK2231M1Z4"],
        JUNIPER,
        [("Credit Note No", "KST/CN/0057"), ("Date", "20/11/2026"), ("Against Invoice", "KST/2026-27/0418"),
         ("Currency", "INR")],
        c_items, [("Sub Total", 8450.00), ("CGST @ 9%", 760.50), ("SGST @ 9%", 760.50), ("Total Credit", 9971.00)],
        title="CREDIT NOTE")
    d.save(out / "kaveri_credit_note.pdf")


# ---------------------------------------------------------------- Meridian Venue Works
MERIDIAN = ["Meridian Venue Works LLP", "5th Floor, Kalpataru Square, Andheri East, Mumbai 400069",
            "GSTIN: 27AAQFM6620H1Z1"]


def meridian(out):
    out.mkdir(parents=True, exist_ok=True)
    items = [
        ("Structural steel I-beam ISMB 200\nMake: Arcadia Steel Works Limited", "7216", 24, "Nos", 14250.00, 342000.00),
        ("Structural steel channel ISMC 150\nMake: Arcadia Steel Works Limited", "7216", 30, "Nos", 7980.00, 239400.00),
        ("Chequered plate 6mm", "7208", 12, "Nos", 9150.00, 109800.00),
        ("Freight and unloading", "9965", None, None, None, 6500.00),
    ]
    sub = sum(i[5] for i in items)
    d = invoice_doc(
        ["Orion Metals Distribution Pvt Ltd", "Gala 7, Steel Market, Kalamboli, Navi Mumbai 410218",
         "GSTIN: 27AAECO4417K1ZQ", "Authorised distributor"],
        MERIDIAN,
        [("Invoice No", "OMD/7731"), ("Invoice Date", "09/11/2026"), ("Currency", "INR"), ("E-Way Bill", "3410 2287 1190")],
        items, [("Sub Total", sub), ("CGST @ 9%", sub * 0.09), ("SGST @ 9%", sub * 0.09), ("Grand Total", sub * 1.18)],
        notes=["Manufacturer of items 1-2: Arcadia Steel Works Limited, Vapi, Gujarat (mill test certificates attached).",
               "Orion Metals Distribution Pvt Ltd is the seller and supplier of record for this invoice."])
    d.save(out / "orion_metals_steel_invoice.pdf")

    # GST registration certificate of the manufacturer (Form GST REG-06 style)
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    text(page, 170, 60, "Government of India - Form GST REG-06", 12, True)
    text(page, 215, 80, "Registration Certificate", 12, True)
    kv = [("Registration Number", "24AADCA8890P1Z3"), ("Legal Name", "Arcadia Steel Works Limited"),
          ("Trade Name, if any", "Arcadia Steel"), ("Constitution of Business", "Public Limited Company"),
          ("Address of Principal Place of Business", "Plot 14, GIDC Phase II, Vapi, Gujarat 396195"),
          ("Date of Liability", "01/07/2017"), ("Type of Registration", "Regular"),
          ("Nature of Business Activity", "Factory / Manufacturing, Supplier of Goods"),
          ("Date of Validity", "Not Applicable")]
    y = 120
    for i, (k, v) in enumerate(kv, 1):
        text(page, 50, y, f"{i}.", 10)
        text(page, 70, y, k, 10)
        text(page, 300, y, v, 10, True)
        y += 22
    text(page, 50, y + 20, "This is a system generated digitally signed Registration Certificate.", 8)
    doc.save(out / "arcadia_gst_registration.pdf")

    # 173-row vendor register with a near-duplicate distractor ("Arcadia Steel Traders")
    first = ["Apex", "Banyan", "Coastal", "Deccan", "Everest", "Falcon", "Ganga", "Horizon", "Indus", "Jade",
             "Konkan", "Lotus", "Monsoon", "Nilgiri", "Oasis", "Pinnacle", "Quartz", "Raintree", "Saffron", "Tulsi"]
    second = ["Hardware", "Electricals", "Fabricators", "Interiors", "Paints", "Lighting", "Plumbing", "Logistics"]
    states = [("27", "Maharashtra"), ("24", "Gujarat"), ("29", "Karnataka"), ("33", "Tamil Nadu"), ("07", "Delhi")]
    rows = []
    letters = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    for i in range(173):
        name = f"{first[i % 20]} {second[(i * 7) % 8]} {['Pvt Ltd', 'LLP', 'Co.', 'Enterprises'][i % 4]}"
        sc, st = states[i % 5]
        pan = "".join(random.choice(letters) for _ in range(5)) + f"{random.randint(1000, 9999)}" + random.choice(letters)
        rows.append([str(i + 1), name, f"{sc}{pan}1Z{random.choice('123456789')}", st, second[(i * 7) % 8]])
    rows[60] = ["61", "Orion Metals Distribution Pvt Ltd", "27AAECO4417K1ZQ", "Maharashtra", "Steel distributor"]
    rows[96] = ["97", "Arcadia Steel Traders", "27AAFCA1234B1Z9", "Maharashtra", "Steel trading"]
    doc = fitz.open()
    cols = [40, 80, 290, 400, 480, 560]
    per = 40
    for p in range(0, 173, per):
        page = doc.new_page(width=595, height=842)
        text(page, 40, 40, "Meridian Venue Works LLP - Approved Vendor Register FY 2026-27", 11, True)
        y = 60
        for c, h in zip(cols, ["S.No", "Vendor Name", "GSTIN", "State", "Category"]):
            text(page, c + 3, y + 11, h, 9, True)
        y += 16
        for r in rows[p:p + per]:
            for c, v in zip(cols, r):
                text(page, c + 3, y + 11, v, 8)
            y += 18
        for c in cols:
            page.draw_line((c, 60), (c, y), width=0.4)
        for yy in (60, 76, y):
            page.draw_line((cols[0], yy), (cols[-1], yy), width=0.4)
        text(page, 270, 820, f"Page {p // per + 1}", 8)
    doc.save(out / "vendor_register_173_rows.pdf")

    # handwritten site note (JPEG) with one illegible word
    img = handwriting_png(["Site note 11/11 - Meridian", "Steel beams recd from Orion", "2 channels short - follow up",
                           "Signed: R. Iyer  xqzvt"], width=760, size=40, smudge_word="xqzvt")
    img.save(out / "handwritten_site_note.jpg", "JPEG", quality=80)


# ---------------------------------------------------------------- Cedar Fulfilment (other firm)
CLAUSES = {
    "Definitions": [
        "In this Agreement, Shipment means any consignment tendered by the Customer to the Provider.",
        "Temperature-Controlled Shipment means a Shipment which the Customer has designated for carriage within a specified temperature range (2-8 C or -18 C).",
        "Delivery Window means the date and time range for delivery stated in the relevant Booking Confirmation.",
        "Business Day means a day other than a Sunday or a public holiday in Maharashtra.",
    ],
    "Claims Generally": [
        "The Customer shall notify the Provider in writing of any claim for loss, damage or delay to a Shipment within 30 days of the date of delivery or scheduled delivery.",
        "Claims must be accompanied by the consignment note number, a description of the loss and supporting documents.",
        "The Provider shall acknowledge a claim within 5 Business Days of receipt.",
    ],
}
FILLER = [
    "Services", "Booking and Acceptance", "Collection", "Packaging and Labelling", "Dangerous Goods", "Customs",
    "Warehousing", "Charges", "Invoicing and Payment", "Insurance",
    "Liability Caps", "Temperature-Controlled Services", "Data Protection", "Subcontracting", "Force Majeure",
    "Confidentiality", "Term and Termination", "Dispute Resolution", "Notices", "General",
]


def cedar(out):
    out.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    W, H = 595, 842
    # cover
    page = doc.new_page(width=W, height=H)
    text(page, 120, 200, "MASTER LOGISTICS SERVICES AGREEMENT", 16, True)
    text(page, 160, 240, "between Cedar Fulfilment Pvt Ltd (Customer)", 11)
    text(page, 160, 258, "and Polar Route Logistics Ltd (Provider)", 11)
    text(page, 160, 290, "Dated 1 April 2026", 11)
    text(page, 60, 700, "Claims: see clause 2 for the general claims procedure.", 9)
    sections = [("Definitions", CLAUSES["Definitions"]), ("Claims Generally", CLAUSES["Claims Generally"])]
    for name in FILLER:
        paras = [f"The Provider shall perform its obligations under this clause relating to {name.lower()} with reasonable skill and care.",
                 f"Any variation to the arrangements for {name.lower()} must be agreed in writing by both parties.",
                 f"The Customer shall provide accurate information reasonably required in connection with {name.lower()}.",
                 "Each party shall bear its own costs in complying with this clause unless otherwise agreed."]
        if name == "Temperature-Controlled Services":
            paras = [
                "The Provider shall maintain each Temperature-Controlled Shipment within the designated range and keep data-logger records for 12 months.",
                "Data-logger records shall be made available to the Customer on request within 2 Business Days.",
                "Delayed Temperature-Controlled Shipments: notwithstanding clause 2.1, any claim arising from the delayed delivery of a Temperature-Controlled Shipment must be notified to the Provider in writing within 72 hours of the end of the scheduled Delivery Window, failing which the claim shall be deemed waived.",
                "Excursions outside the designated range shall be reported by the Provider within 4 hours of detection.",
            ]
        sections.append((name, paras))
    for si, (name, paras) in enumerate(sections, 1):
        page = doc.new_page(width=W, height=H)
        text(page, 60, 60, "Master Logistics Services Agreement", 8)
        text(page, 480, 60, f"Page {doc.page_count}", 8)
        if name == "Warehousing":  # two-column schedule page
            text(page, 60, 100, f"{si}. {name.upper()}", 12, True)
            left = [f"{si}.{k + 1} Bay {k + 1}: ambient storage, racked, max 1.2 t per pallet." for k in range(6)]
            right = [f"{si}.{k + 7} Chamber {k + 1}: chilled storage at 2-8 C, monitored." for k in range(6)]
            for k, s in enumerate(left):
                page.insert_textbox(fitz.Rect(60, 125 + k * 48, 285, 170 + k * 48), s, fontsize=10)
            for k, s in enumerate(right):
                page.insert_textbox(fitz.Rect(315, 125 + k * 48, 540, 170 + k * 48), s, fontsize=10)
            continue
        text(page, 60, 100, f"{si}. {name.upper()}", 12, True)
        y = 125
        for k, ptxt in enumerate(paras, 1):
            r = fitz.Rect(60, y, 535, y + 90)
            page.insert_textbox(r, f"{si}.{k} {ptxt}", fontsize=10)
            y += 22 + 13 * (len(ptxt) // 85 + 1)
    # signature page with handwritten annotation (mixed page)
    page = doc.new_page(width=W, height=H)
    text(page, 60, 100, "SIGNATURES", 12, True)
    text(page, 60, 140, "Signed for Cedar Fulfilment Pvt Ltd: ____________", 10)
    text(page, 60, 170, "Signed for Polar Route Logistics Ltd: ____________", 10)
    note = handwriting_png(["See cl. 14.3 for reefer delays", "- M.K. 02/04"], size=34)
    page.insert_image(fitz.Rect(60, 220, 330, 220 + 270 * note.height / note.width), stream=png_bytes(note))
    assert doc.page_count == 24, doc.page_count
    doc.save(out / "master_logistics_agreement_24p.pdf")

    # service notice: a different (general) delay deadline that does not amend the agreement
    doc = fitz.open()
    page = doc.new_page(width=W, height=H)
    text(page, 60, 70, "Polar Route Logistics Ltd", 13, True)
    text(page, 60, 95, "SERVICE NOTICE SN-2026-14: Winter Peak Operations", 11, True)
    body = [
        "Issued 1 December 2026 to all contract customers.",
        "1. Cut-off times for collection requests move to 15:00 between 10 December and 10 January.",
        "2. Delayed shipments: customers should raise claims for delayed shipments within 7 days of delivery through the customer portal.",
        "3. This notice is operational guidance only. It does not amend any Master Logistics Services Agreement; where an agreement sets a specific claim period, that period applies.",
        "4. Contact the claims desk at claims@polarroute.example for assistance.",
    ]
    y = 130
    for b in body:
        page.insert_textbox(fitz.Rect(60, y, 535, y + 60), b, fontsize=10)
        y += 26 + 13 * (len(b) // 85)
    doc.save(out / "polar_route_service_notice.pdf")

    # damaged PDF: valid header, garbage body
    (out / "damaged_scan.pdf").write_bytes(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Type /Catalog" + bytes(random.randrange(256) for _ in range(3000)))


def extra(out):
    """A layout unlike the demo invoices: unlabeled issuer header, 'Buyer (Bill to)', 'Particulars/HSN/SAC/Per'
    columns, 'Dated', Rs. amounts and no currency label. Used to check the pipeline is not fitted to the demo."""
    out.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    text(page, 40, 50, "Sahyadri Hardware & Paints", 14, True)
    text(page, 40, 66, "Shop 3, Market Yard, Pune 411037", 9)
    text(page, 40, 78, "GSTIN/UIN: 27AAJFS9902C1Z6", 9)
    text(page, 400, 50, "INVOICE", 14, True)
    text(page, 400, 66, "Bill No.: 88/2026-27", 9)
    text(page, 400, 78, "Dated: 5-Dec-2026", 9)
    text(page, 40, 110, "Buyer (Bill to)", 9, True)
    text(page, 40, 122, "Meridian Venue Works LLP", 9)
    text(page, 40, 134, "Andheri East, Mumbai 400069", 9)
    cols = [40, 65, 250, 320, 380, 450, 490, 555]
    y = 160
    for c, hd in zip(cols, ["Sl", "Particulars", "HSN/SAC", "Quantity", "Rate", "Per", "Amount"]):
        text(page, c + 3, y + 11, hd, 9, True)
    rows = [("1", "Enamel paint, white 20L", "3208", "6", "4,850.00", "Tin", "29,100.00"),
            ("2", "Wall putty 40kg", "3214", "10", "1,120.00", "Bag", "11,200.00"),
            ("3", "Installation labour", "9954", "", "", "", "6,000.00")]
    for r in rows:
        y += 16
        for c, v in zip(cols, r):
            if v:
                text(page, c + 3, y + 11, v, 9)
    y += 30
    for lab, v in [("Taxable Value", "46,300.00"), ("IGST 18%", "8,334.00"), ("Total", "Rs. 54,634.00")]:
        text(page, 380, y, lab, 9, lab == "Total")
        text(page, 551 - fitz.get_text_length(v, "helv", 9), y, v, 9)
        y += 14
    doc.save(out / "sahyadri_unfamiliar_layout.pdf")


if __name__ == "__main__":
    only = sys.argv[2] if len(sys.argv) > 2 else None  # e.g. "extra" to (re)build one folder
    for name, fn in [("juniper_transit", juniper), ("meridian_venue_works", meridian),
                     ("cedar_fulfilment", cedar), ("extra", extra)]:
        if only in (None, name):
            fn(OUT / name)
    for p in sorted(OUT.rglob("*.*")):
        print(p, p.stat().st_size)
