"""Local М-2 issuance. Only read verified party and bank data from Elba."""
import base64
import hashlib
import json
import os
import tempfile
from contextlib import ExitStack, closing
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from api import ElbaError, ID, STRING, obj, validate
from ledger import connect, digest, local_owner, record_document, state_dir
from m2_print import render
from workflow import bank_info, issuing_org, normal, org_info, profile


def _text(limit):
    return {**STRING, "maxLength": limit, "pattern": r"\S"}


DATE = {"type": "string", "format": "date"}
PARTY = {"name": _text(300), "inn": {**STRING, "pattern": "^(?:[0-9]{10}|[0-9]{12})$"},
         "kpp": {**STRING, "pattern": "^[0-9]{4}[A-Z0-9]{2}[0-9]{3}$"}}
ADDRESS = {**PARTY, "address": _text(400)}
BANK = obj({"account": {**STRING, "pattern": "^[0-9]{20}$"}, "name": _text(200),
            "bik": {**STRING, "pattern": "^[0-9]{9}$"}}, ["account", "name"])
PERSON = {"name": _text(160), "position": _text(100), "issued_by": _text(300), "issued_on": DATE,
          "passport_series": {**STRING, "pattern": "^[0-9]{2} ?[0-9]{2}$"},
          "passport_number": {**STRING, "pattern": "^[0-9]{6}$"}}
ITEM = obj({"name": _text(600), "unit": _text(32),
            "quantity": {"anyOf": [{"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 10**12},
                                   {**STRING, "pattern": "^[0-9]{1,12}([.,][0-9]{1,6})?$"}]}},
           ["name", "unit", "quantity"])
M2 = obj({
    "request_id": {**ID, "description": "UUID поручения. При изменении данных нужен новый UUID."},
    "date": DATE, "valid_until": DATE, "number": _text(32), "organizationId": ID,
    "issuer": obj({**ADDRESS, "okpo": {**STRING, "pattern": "^(?:[0-9]{8}|[0-9]{10})$"}}),
    "payer": obj(ADDRESS, ["name", "address"]),
    "bank": BANK, "bankAccountId": ID, "bank_ref": _text(120),
    "supplier": obj({**PARTY, "id": ID}, ["name"]),
    "representative": obj(PERSON, PERSON),
    "basis": {**_text(400), "description": "Вид, номер и дата одного документа-основания."},
    "items": {"type": "array", "minItems": 1, "maxItems": 500, "items": ITEM},
    "director": _text(120), "accountant": _text(120),
}, ["request_id", "date", "valid_until", "supplier", "representative", "basis", "items"])


def _clean(value):
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, str):
        value = " ".join(value.split())
        if not value.isprintable():
            raise ElbaError("Уберите управляющие символы из реквизитов М-2.")
    return value


def _checked_party(given, saved):
    for key in ("inn", "kpp", "id"):
        if given.get(key) and given[key] != saved.get(key):
            raise ElbaError("ИНН, КПП или идентификатор не совпадают с карточкой в Эльбе.")
    names = {normal(saved[k]) for k in ("name", "shortName") if saved.get(k)}
    if given.get("name") and names and normal(given["name"]) not in names:
        raise ElbaError("Название в доверенности не совпадает с выбранной карточкой. Уточните реквизиты.")
    return {**{k: saved[k] for k in PARTY if saved.get(k)}, **given}


def _prepare(client, args, bound):
    data = _clean(args)
    if data["valid_until"] < data["date"] or data["representative"]["issued_on"] > data["date"]:
        raise ElbaError("Проверьте дату доверенности, срок её действия и дату выдачи паспорта.")
    for item in data["items"]:
        quantity = Decimal(str(item["quantity"]).replace(",", "."))
        if (not quantity.is_finite() or not 0 < quantity < 10**12
                or quantity.normalize().as_tuple().exponent < -6):
            raise ElbaError("Укажите положительное количество с точностью до шести знаков после запятой.")
        item["quantity"] = format(quantity.normalize(), "f")

    key = str(UUID(data.pop("request_id")))
    issuer = data.get("issuer", {})
    supplier = data["supplier"]
    org = data.get("organizationId")
    bank_id, reference = data.pop("bankAccountId", None), data.pop("bank_ref", None)
    if "bank" in data and (bank_id or reference):
        raise ElbaError("Укажите только один источник реквизитов банка плательщика.")
    if client:
        if bound and org and bound != org:
            raise ElbaError("Этот request_id уже связан с другой организацией.")
        row = issuing_org(client, org or bound, "m2", key)
        org = row["id"]
        saved_name, saved_bank, fields = profile(org)
        issuer = _checked_party(issuer, {**row, "name": saved_name or row.get("name")})
        if fields.get("address"):
            issuer.setdefault("address", fields["address"])
        if fields.get("signer_name"):
            data.setdefault("director", fields["signer_name"])
        if supplier.get("id"):
            card = client.call("get_contractors", organizationId=org, contractorId=supplier["id"])
            data["supplier"] = _checked_party(supplier, card)
        if "bank" not in data:
            payer = data.get("payer")
            if payer and (normal(payer["name"]) != normal(issuer.get("name"))
                          or any(payer.get(k) and payer[k] != issuer.get(k) for k in ("inn", "kpp"))):
                raise ElbaError("Для другого плательщика укажите его банковские реквизиты в bank.")
            account = bank_info(client, org, bank_id or (None if reference else saved_bank), reference=reference)
            bank = account.get("bank") or {}
            data["bank"] = dict(account=account.get("accountNumber"), name=bank.get("name"))
            if bank.get("bik"):
                data["bank"]["bik"] = bank["bik"]
    else:
        if not issuer.get("inn") or "bank" not in data:
            raise ElbaError("Без подключения к Эльбе укажите ИНН доверителя и банк плательщика.")
        # A branch may supply its own КПП or omit it. Numbering belongs to the taxpayer.
        local = str(uuid5(NAMESPACE_URL, "elba-documents/m2/" + issuer["inn"] + "/"))
        if supplier.get("id") or (org and org != local):
            raise ElbaError("Для подтверждения идентификаторов организаций нужно подключение к Эльбе.")
        org = local
    if not issuer.get("name") or not issuer.get("address"):
        raise ElbaError("Укажите наименование и адрес доверителя в issuer или в профиле.")
    data.update(organizationId=org, issuer=issuer)
    data.setdefault("payer", {key: issuer[key] for key in ADDRESS if key in issuer})
    validate(M2, dict(data, request_id=key))
    return _clean(data)


def _schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS m2_numbers (
        owner TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, doc TEXT NOT NULL,
        org TEXT NOT NULL, year TEXT NOT NULL, number TEXT NOT NULL, number_key TEXT NOT NULL,
        PRIMARY KEY(owner,request_id), UNIQUE(org,year,number_key))""")
    db.execute("""CREATE TABLE IF NOT EXISTS m2_copies (
        doc TEXT PRIMARY KEY, request_hash TEXT NOT NULL, pdf_hash TEXT NOT NULL, supplier TEXT NOT NULL)""")


def _reserve(db, owner, key, data, request_hash):
    fingerprint = digest(data)
    existing = db.execute("""SELECT fingerprint, doc, number, pdf_hash, request_hash FROM m2_numbers
                          LEFT JOIN m2_copies USING(doc) WHERE owner=? AND request_id=?""",
                          (owner, key)).fetchone()
    if existing:
        if existing[0] != fingerprint or existing[4] not in (None, request_hash):
            raise ElbaError("Данные изменились. Для новой доверенности нужны новый request_id и номер.")
        return existing[1:4]
    scope = data["organizationId"], data["date"][:4]
    number = data.get("number")
    if number is None:
        highest = db.execute("""SELECT number_key FROM m2_numbers WHERE org=? AND year=?
            AND number_key NOT GLOB '*[^0-9]*' ORDER BY length(number_key) DESC, number_key DESC LIMIT 1""",
                             scope).fetchone()
        number = str(int(highest[0]) + 1 if highest else 1)
    number_key = str(int(number)) if number.isdecimal() else number.casefold()
    doc = str(uuid4())
    if not db.execute("INSERT OR IGNORE INTO m2_numbers VALUES (?,?,?,?,?,?,?,?)",
                      (owner, key, fingerprint, doc, *scope, number, number_key)).rowcount:
        raise ElbaError("Номер доверенности уже использован этой организацией в указанном году.")
    return doc, number, None


def _result(doc, number, day, org, supplier, path, binary):
    return dict(document_id=doc, number=number, date=day, organizationId=org, supplier=supplier,
                file=str(path), uri=path.as_uri(), mimeType="application/pdf",
                blob=base64.b64encode(binary).decode("ascii"))


def _publish(path, binary, rollback):
    if path.exists():
        if path.read_bytes() != binary:
            raise ElbaError("Сохранённый PDF изменён. Проверьте исходную доверенность.")
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as output:
        output.write(binary)
        output.close()
        os.replace(output.name, path)
        rollback.callback(path.unlink, missing_ok=True)


def create_m2(client, **args):
    validate(M2, args)
    owner, key = local_owner(client), str(UUID(args["request_id"]))
    try:
        request_hash = digest(args)
    except ValueError:
        raise ElbaError("Проверьте числовые значения в доверенности.") from None
    folder = state_dir() / "pdf"
    folder.mkdir(mode=0o700, exist_ok=True)
    with closing(connect()) as db:
        _schema(db)
        previous = db.execute("""SELECT org, doc, number, request_hash, pdf_hash, supplier
            FROM m2_numbers LEFT JOIN m2_copies USING(doc) WHERE owner=? AND request_id=?""",
                              (owner, key)).fetchone()
    if previous and previous[3]:
        org, doc, number, original, pdf_hash, supplier = previous
        if original != request_hash:
            raise ElbaError("Данные изменились. Для новой доверенности нужны новый request_id и номер.")
        if client:
            org_info(client, org)
        path = folder / f"m2-{UUID(doc)}.pdf"
        if path.is_file():
            binary = path.read_bytes()
            if hashlib.sha256(binary).hexdigest() != pdf_hash:
                raise ElbaError("Сохранённый PDF изменён. Проверьте исходную доверенность.")
            return _result(doc, number, args["date"], org, json.loads(supplier), path, binary)
    data = _prepare(client, args, previous and previous[0])
    # Serialize numbering and local publication only. All Elba reads have finished.
    with ExitStack() as rollback, closing(connect()) as db:
        _schema(db)
        with db:
            db.execute("BEGIN IMMEDIATE")
            doc, number, expected_hash = _reserve(db, owner, key, data, request_hash)
            binary = render(dict(data, number=number))
            pdf_hash = hashlib.sha256(binary).hexdigest()
            if expected_hash and pdf_hash != expected_hash:
                raise ElbaError("Не удалось восстановить точную копию выданной доверенности.")
            supplier = data["supplier"]
            record_document(db, owner, data["organizationId"], "m2", doc, source="local", number=number,
                            date=data["date"], contractor_id=supplier.get("id"), name=supplier["name"],
                            inn=supplier.get("inn"), seller=data["issuer"]["name"], subject=data["basis"], initial=True)
            db.execute("INSERT OR IGNORE INTO m2_copies VALUES (?,?,?,?)",
                       (doc, request_hash, pdf_hash, json.dumps(supplier)))
            path = folder / f"m2-{UUID(doc)}.pdf"
            _publish(path, binary, rollback)
        rollback.pop_all()
    return _result(doc, number, data["date"], data["organizationId"], supplier, path, binary)
