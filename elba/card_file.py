"""Inline file input. Bytes and extracted text stay on the local stdio connection."""
import base64
import binascii
import hashlib
import re
from io import BytesIO

from pypdf import PdfReader
from api import ElbaError, obj

EXT = "io.modelcontextprotocol/files"
LIMIT = 1024 * 1024
MIMES = ["application/pdf", "text/plain"]
FILE = obj({"id":{"type":"string","minLength":1,"maxLength":128}, "name":{"type":"string","maxLength":255},
            "mimeType":{"enum":MIMES}, "size":{"type":"integer","minimum":0,"maximum":LIMIT},
            "data":{"type":"string","maxLength":4*((LIMIT+2)//3)},
            "digest":obj({"algorithm":{"const":"sha-256"}, "value":{"type":"string","pattern":"^[A-Za-z0-9_-]{43}$"}},
                         ["algorithm","value"])}, ["id","mimeType","size"])
FILE["x-mcp-file"] = {"accept":MIMES, "maxSize":LIMIT}


def read_card(file, purpose=None):
    try:
        data = base64.b64decode(file.get("data", ""), validate=True)
    except (ValueError, binascii.Error):
        raise ElbaError("Не удалось декодировать вложение.") from None
    if len(data) != file["size"] or len(data) > LIMIT:
        raise ElbaError("Файл должен быть передан целиком, размером до 1 МиБ.")
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
    if file.get("digest") and file["digest"]["value"] != digest:
        raise ElbaError("Контрольная сумма вложения не совпала.")
    if file["mimeType"] == "application/pdf":
        try:
            doc = PdfReader(BytesIO(data), strict=True, root_object_recovery_limit=500,
                            xref_stream_maximum_entries=25000, xref_rebuild_maximum_entries=25000)
            if doc.is_encrypted or len(doc.pages) > 12:
                raise ElbaError("Нужен PDF до 12 страниц без пароля.")
            text = "\n".join(page.extract_text() or "" for page in doc.pages)
        except ElbaError:
            raise
        except Exception:
            raise ElbaError("Не удалось прочитать PDF.") from None
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            raise ElbaError("Для текстового файла нужна кодировка UTF-8.") from None
    if not text.strip() or len(text) > 50000 or "\x00" in text:
        raise ElbaError("Нужна текстовая карточка до 50 000 знаков. Для скана используйте распознавание в агенте.")
    result = {"untrusted_document_text": text}
    if purpose == "m2":
        result["m2_draft"] = invoice_draft(text)
    return result


def _party(text):
    fields = {"name": re.split(r",?\s*\b(?:ИНН|КПП)\b", text, maxsplit=1, flags=re.I)[0].strip(", ")}
    for label, key, digits in (("ИНН", "inn", r"[0-9]{10}(?:[0-9]{2})?"), ("КПП", "kpp", r"[0-9A-Z]{9}")):
        match = re.search(r"\b" + label + r"[\s:]+(" + digits + r")\b", text, re.I)
        if match:
            fields[key] = match.group(1)
    return fields


def invoice_draft(text):
    """Suggest fields only for an unambiguous, complete invoice table. Preserve the source for review."""
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    titles = [line for line in lines if re.match(r"Сч[её]т (?:на оплату )?№.+ от .+", line, re.I)]
    headers = [i for i,line in enumerate(lines) if "Кол-во Ед. Цена Сумма" in line]
    if len(titles) != 1 or len(headers) != 1:
        return None
    head = lines[:headers[0]]
    totals = [i for i,line in enumerate(lines) if re.match(r"Итого(?: к оплате)?\s*:", line, re.I)]
    if titles[0] not in head or len(totals) != 1 or totals[0] <= headers[0] + 1:
        return None
    fields = {"basis": titles[0]}
    for role, prefix in (("issuer", "Покупатель:"), ("supplier", "Поставщик:")):
        rows = [i for i,line in enumerate(head) if line.startswith(prefix)]
        if len(rows) != 1:
            return None
        i = rows[0]
        value = head[i][len(prefix):].strip()
        for line in head[i+1:]:
            if line.startswith(("Поставщик:", "Покупатель:", "Оплата по QR", "Отсканируйте")):
                break
            value += " " + line
        fields[role] = _party(value)
        if not fields[role]["name"]:
            return None
    # The payee bank box identifies the vendor, never the issuer's bank.
    tax_rows = [s for s in head[:head.index(titles[0])] if s.startswith("ИНН ")]
    if len(tax_rows) == 1:
        tax = _party(tax_rows[0])
        for key in ("inn", "kpp"):
            if tax.get(key):
                if fields["supplier"].get(key, tax[key]) != tax[key]:
                    return None
                fields["supplier"][key] = tax[key]
    money = r"(?:[0-9]{1,3}(?: [0-9]{3}){1,4}|[0-9]{1,15})[.,][0-9]{2}"
    row = re.compile(r"([0-9]{1,3}) (.{1,600}?) ([0-9]{1,12}(?:[.,][0-9]{1,6})?) (\S{1,32}) " + money + " " + money)
    items = []
    for line in lines[headers[0]+1:totals[0]]:
        match = row.fullmatch(line)
        if not match or int(match[1]) != len(items) + 1:
            return None
        if re.search(r"(?:^| )\d{1,3}$", match[2]) and re.match(r"\d{3}(?:[.,]|$)", match[3]):
            return None  # The last number in the description may be a thousands group.
        items.append({"name": match[2], "quantity": match[3], "unit": match[4]})
    return dict(fields, items=items)
