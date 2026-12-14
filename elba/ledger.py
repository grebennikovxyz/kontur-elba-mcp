"""Local request receipts. A committed reservation precedes every remote write."""
import hashlib
import hmac
import json
import os
from contextlib import closing
from pathlib import Path
import sqlite3

from api import ElbaError, HttpError


def state_dir():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "state")
    root = base / "ElbaDocuments"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def connect():
    conn = sqlite3.connect(state_dir() / "receipts.sqlite3", timeout=12)
    conn.execute("""CREATE TABLE IF NOT EXISTS receipts (
        org TEXT, operation TEXT, key TEXT, digest TEXT NOT NULL, result TEXT,
        PRIMARY KEY (org,operation,key))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS bills (
        org TEXT, id TEXT, project TEXT, PRIMARY KEY(org,id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS seller_policy (
        owner TEXT PRIMARY KEY, org TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS bank_labels (
        owner TEXT, org TEXT, bank TEXT, label TEXT NOT NULL, tags TEXT NOT NULL,
        PRIMARY KEY(owner,org,bank))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS request_sellers (
        operation TEXT, key TEXT, org TEXT NOT NULL, PRIMARY KEY(operation,key))""")
    initialize_documents(conn)
    return conn


def local_owner(client):
    if client is None:
        return "manual"
    return hmac.digest(client.key.encode(), b"elba-documents/local-registry", "sha256").hex()


def seller_policy(client):
    with closing(connect()) as conn:
        row = conn.execute("SELECT org FROM seller_policy WHERE owner=?", (local_owner(client),)).fetchone()
    if row is None:
        return {"mode": "unconfigured"}
    return {"mode": "default", "organizationId": row[0]} if row[0] else {"mode": "ask_each"}


def save_policy(client, org):
    with closing(connect()) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO seller_policy(owner,org) VALUES (?,?)", (local_owner(client), org))


def request_seller(operation, key, org=None):
    """Resolve old receipts too. Reserve a seller before any dependent write."""
    with closing(connect()) as conn, conn:
        if org is not None:
            conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("""SELECT org FROM request_sellers WHERE operation=? AND key=?
            UNION SELECT org FROM receipts WHERE operation=? AND key=?""", (operation,key,operation,key)).fetchall()
        if len(rows) > 1 or (rows and org is not None and org != rows[0][0]):
            raise ElbaError("Поручение уже связано с другим поставщиком. Проверьте исходный документ.")
        if rows:
            return rows[0][0]
        if org is not None:
            conn.execute("INSERT INTO request_sellers VALUES (?,?,?)", (operation,key,org))
        return org


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def _checked_result(row, fingerprint):
    previous, result = row
    if previous != fingerprint:
        raise ElbaError("Этот request_id уже использован с другими параметрами.")
    if result is None:
        raise ElbaError("Запись уже начата, результат пока неизвестен. Сверьте с Эльбой до новой попытки.")
    return json.loads(result)


def previous_buyer(org, operation, key, intent):
    """Old/direct document receipts lack a buyer reservation. Never create on their replay."""
    with closing(connect()) as conn:
        rows = {op: (fingerprint, result) for op, fingerprint, result in conn.execute(
            "SELECT operation,digest,result FROM receipts WHERE org=? AND operation IN (?,?) AND key=?",
            (org,operation,operation + ":buyer",key))}
    if operation + ":buyer" in rows:
        return _checked_result(rows[operation + ":buyer"], digest(intent))["id"], False
    return None, operation in rows


def once(org, operation, key, data, write):
    fingerprint = digest(data)
    with closing(connect()) as conn:
        with conn:
            inserted = conn.execute("INSERT OR IGNORE INTO receipts VALUES (?,?,?,?,NULL)",
                                    (org, operation, key, fingerprint)).rowcount
            if not inserted:
                row = conn.execute("SELECT digest,result FROM receipts WHERE org=? AND operation=? AND key=?",
                                   (org, operation, key)).fetchone()
                return _checked_result(row, fingerprint)
        try:
            response = write()
        except HttpError as error:
            if error.status in (400, 401, 402, 403, 404, 409, 422, 429):
                with conn:
                    conn.execute("DELETE FROM receipts WHERE org=? AND operation=? AND key=?", (org, operation, key))
            raise
        receipt = {k: v for k, v in response.items() if k in ("id", "status", "type")}
        with conn:
            conn.execute("UPDATE receipts SET result=? WHERE org=? AND operation=? AND key=?",
                         (json.dumps(receipt), org, operation, key))
            if operation == "create_bills" and receipt.get("id"):
                conn.execute("INSERT OR IGNORE INTO bills(org,id) VALUES (?,?)", (org, receipt["id"]))
        return receipt


def initialize_documents(conn):
    """Migrate the per-key invoice index once, retaining the legacy tables."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'").fetchone():
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'").fetchone():
            return
        conn.execute("""CREATE TABLE documents (
            owner TEXT NOT NULL, org TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL,
            source TEXT NOT NULL, number TEXT, day TEXT, seller TEXT, buyer_id TEXT, buyer TEXT,
            inn TEXT, project TEXT, subject TEXT, work_context TEXT, status TEXT, checked_at TEXT,
            PRIMARY KEY(owner,org,kind,id))""")
        conn.execute("CREATE INDEX document_numbers ON documents(owner,number,org)")
        conn.execute("CREATE INDEX document_inn ON documents(owner,inn,org)")
        conn.execute("CREATE INDEX document_parties ON documents(owner,buyer_id,org)")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='invoice_entries'").fetchone():
            # A shared legacy project is attributable only when a single key tracked this bill.
            conn.execute("""INSERT INTO documents
                SELECT e.owner,e.org,'bill',e.id,'elba',e.number,e.day,e.seller,e.buyer_id,e.buyer,
                NULL,CASE WHEN NOT EXISTS (SELECT 1 FROM invoice_entries other
                    WHERE other.org=e.org AND other.id=e.id AND other.owner!=e.owner)
                    THEN b.project END,e.subject,e.work_context,e.status,e.checked_at
                FROM invoice_entries e LEFT JOIN bills b ON b.org=e.org AND b.id=e.id""")


def record_document(conn, owner, org, kind, document_id, *, source="elba", number=None, date=None,
                    contractor_id=None, name=None, inn=None, project=None, seller=None, subject=None,
                    work_context=None, status=None, verified=False, initial=False):
    key = (owner, org, kind, document_id)
    old = conn.execute("""SELECT source,number,day,buyer_id,inn,buyer FROM documents
        WHERE owner=? AND org=? AND kind=? AND id=?""", key).fetchone()
    if old and source == "cabinet":
        if any(a and b and a != b for a,b in zip(old[1:5], (number,date,contractor_id,inn))):
            raise ElbaError("Реквизиты строки в кабинете расходятся с журналом. Проверьте организацию и документ.")
        # A document number proves no relationship between two incomplete party snapshots.
        if any(old[3:]) and not ((old[3] and old[3] == contractor_id) or (old[4] and old[4] == inn)):
            contractor_id = name = inn = None
        conn.execute("""UPDATE documents SET number=COALESCE(number,?),day=COALESCE(day,?),
            buyer_id=COALESCE(buyer_id,?),buyer=COALESCE(buyer,?),inn=COALESCE(inn,?)
            WHERE owner=? AND org=? AND kind=? AND id=?""", (number,date,contractor_id,name,inn,*key))
        return
    if old and initial:
        # Replay can fill a missing card, but must preserve later edits to the document.
        conn.execute("""UPDATE documents SET buyer=COALESCE(buyer,?),inn=COALESCE(inn,?)
            WHERE owner=? AND org=? AND kind=? AND id=? AND buyer_id=?""",
            (name,inn,*key,contractor_id))
        return
    conn.execute("""INSERT INTO documents
        (owner,org,kind,id,source,number,day,seller,buyer_id,buyer,inn,project,subject,work_context,status,checked_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CASE WHEN ? THEN CURRENT_TIMESTAMP END)
        ON CONFLICT(owner,org,kind,id) DO UPDATE SET
          source=excluded.source,number=COALESCE(excluded.number,documents.number),
          day=COALESCE(excluded.day,documents.day),seller=COALESCE(excluded.seller,documents.seller),
          buyer_id=COALESCE(excluded.buyer_id,documents.buyer_id),
          buyer=CASE WHEN excluded.buyer_id IS NOT NULL AND excluded.buyer_id IS NOT documents.buyer_id
              THEN excluded.buyer ELSE COALESCE(excluded.buyer,documents.buyer) END,
          inn=CASE WHEN excluded.buyer_id IS NOT NULL AND excluded.buyer_id IS NOT documents.buyer_id
              THEN excluded.inn ELSE COALESCE(excluded.inn,documents.inn) END,
          project=COALESCE(excluded.project,documents.project),subject=COALESCE(excluded.subject,documents.subject),
          work_context=COALESCE(excluded.work_context,documents.work_context),
          status=COALESCE(excluded.status,documents.status),checked_at=COALESCE(excluded.checked_at,documents.checked_at)""",
        (*key,source,number,date,seller,contractor_id,name,inn,project,subject,work_context,status,verified))


def track(org, bill, project=None, *, owner, document=None, seller=None, buyer=None, inn=None,
          work_context=None, verified=False, initial=False, kind="bill"):
    doc = document or {}
    items = doc.get("warehouseItems") or []
    subject = ", ".join(str(row.get("productName") or "") for row in items[:3])[:300] or None
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if verified and "contractorId" in doc and doc["contractorId"] is None:
            conn.execute("""UPDATE documents SET buyer_id=NULL,buyer=NULL,inn=NULL
                WHERE owner=? AND org=? AND kind=? AND id=?""", (owner,org,kind,bill))
            buyer = inn = None
        record_document(conn, owner, org, kind, bill, number=doc.get("number"), date=doc.get("date"),
                        seller=seller, contractor_id=doc.get("contractorId"), name=buyer, inn=inn,
                        project=project, subject=subject, work_context=work_context, status=doc.get("status"),
                        verified=verified, initial=initial)



def import_cabinet(client, org, result):
    """Commit the confirmed page as one unit. Never replace an API-verified association."""
    if result["organizationId"] != org:
        raise ElbaError("Для импорта требуется список выбранной организации.")
    owner = local_owner(client)
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for row in result["documents"]:
            record_document(db, owner, org, row["kind"], row["document_id"], source="cabinet",
                            number=row.get("number"), date=row.get("date"), contractor_id=row.get("contractor_id"),
                            name=row.get("name"), inn=row.get("inn"))
    return result


def find_documents(client, *, organizationId=None, kind=None, number=None, document_id=None,
                   contractor_id=None, inn=None, name=None, limit=50, offset=0):
    clauses = ["owner=?"]
    params = [local_owner(client)]
    for column, value in (("org",organizationId), ("kind",kind), ("number",number), ("id",document_id),
                          ("buyer_id",contractor_id), ("inn",inn)):
        if value is not None:
            clauses.append(column + "=?")
            params.append(value)
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        if name is not None:
            conn.create_function("fold", 1, lambda s: (s or "").casefold())
            clauses.append("instr(fold(buyer),?)>0")
            params.append(name.casefold())
        rows = conn.execute("""SELECT org AS organizationId,kind,id AS document_id,source,number,day AS date,
            seller,buyer_id AS contractor_id,buyer AS name,inn,project,subject,work_context,status,checked_at
            FROM documents WHERE """ + " AND ".join(clauses) + " ORDER BY day DESC,org,kind,id LIMIT ? OFFSET ?",
            (*params,limit+1,offset)).fetchall()
    return {"documents":[dict(row) for row in rows[:limit]], "next_offset":offset+limit if len(rows)>limit else None}


def find_invoices(client, number, organizationId=None, limit=50, offset=0):
    result = find_documents(client, organizationId=organizationId, kind="bill", number=number, limit=limit, offset=offset)
    for row in result["documents"]:
        row["bill_id"] = row.pop("document_id")
        row["buyer"] = row.pop("name")
    return {"bills":result["documents"], "next_offset":result["next_offset"]}


def tracked(org, project=None, *, owner):
    with closing(connect()) as conn:
        return conn.execute("""SELECT id,project FROM documents WHERE owner=? AND org=? AND kind='bill'
            AND (? IS NULL OR project=?)
            UNION ALL SELECT b.id,b.project FROM bills b WHERE b.org=? AND (? IS NULL OR b.project=?)
            AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.org=b.org AND d.kind='bill' AND d.id=b.id)""",
            (owner,org,project,project,org,project,project)).fetchall()
