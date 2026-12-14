import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

from test_workflow import BODY, BUYER, BILL, CARD, ExampleElba, ORG, SELLER, run_tool
from api import ElbaError, HttpError
import ledger


class DocumentJournal(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"DADATA_API_KEY":"", "LOCALAPPDATA": state}))
        self.api = ExampleElba()
        self.api.cards = [dict(CARD, id=BUYER)]

    def tool(self, operation, **args):
        return run_tool(operation, args, self.api)

    def test_project_isolation_and_legacy_schema(self):
        with closing(sqlite3.connect(ledger.state_dir() / "receipts.sqlite3")) as db, db:
            db.execute("CREATE TABLE bills(org TEXT,id TEXT,project TEXT,PRIMARY KEY(org,id))")
            db.execute("INSERT INTO bills VALUES (?,?,?)", (ORG, BILL, "А"))
            db.execute("""CREATE TABLE invoice_entries (owner TEXT,org TEXT,id TEXT,number TEXT,
                day TEXT,seller TEXT,buyer_id TEXT,buyer TEXT,subject TEXT,work_context TEXT,
                status TEXT,checked_at TEXT,PRIMARY KEY(owner,org,id))""")
            db.execute("INSERT INTO invoice_entries(owner,org,id,number) VALUES (?,?,?,?)",
                       (ledger.local_owner(self.api), ORG, BILL, "07"))
        other = ExampleElba()
        other.key = "separate-connection"
        ledger.track(ORG, BILL, "Б", owner=ledger.local_owner(other), document={"number": "07"})
        self.assertEqual(ledger.find_invoices(self.api, "07")["bills"][0]["project"], "А")
        self.assertEqual(ledger.find_invoices(other, "07")["bills"][0]["project"], "Б")
        self.assertEqual(self.tool("find_documents", number="07")["documents"][0]["document_id"], BILL)

    def test_documents_across_kinds_by_name_inn_and_id(self):
        bill = self.tool("issue_document", kind="bill", request_id=str(uuid4()), organizationId=ORG,
                         contractor_card=CARD, seller_name=SELLER, document=deepcopy(BODY))
        for kind in ("act", "delivery_note", "upd"):
            extra = {"product_types": ["product"]} if kind == "upd" else {}
            self.tool("document_from_bill", kind=kind, request_id=str(uuid4()), bill_id=bill["bill_id"],
                      organizationId=ORG, date="2026-12-14", number="0007", **extra)
        with patch.object(self.api, "call", side_effect=AssertionError("local search made network request")):
            rows = self.tool("find_documents", inn=CARD["inn"])["documents"]
            self.assertEqual({r["kind"] for r in rows}, {"bill","act","delivery_note","upd"})
            self.assertTrue(all(r["contractor_id"] == BUYER and r["name"] == CARD["name"] for r in rows))
            self.assertEqual(len(self.tool("find_documents", name="б2-ПРИНТ", number="0007")["documents"]), 3)
            self.assertEqual(len(self.tool("find_documents", contractor_id=BUYER, kind="upd")["documents"]), 1)
            self.assertEqual(self.tool("find_documents", document_id=BILL)["documents"][0]["number"], "128")
            self.assertEqual(self.tool("find_documents", limit=2)["next_offset"], 2)
            self.assertEqual(self.tool("find_invoice_context", number="128")["bills"][0]["inn"], CARD["inn"])
            self.api.key = "second-key"
            self.assertFalse(self.tool("find_documents")["documents"])

    def test_raw_create_and_recovery_after_failed_read(self):
        body = dict(deepcopy(BODY), contractorId=BUYER, number="007")
        args = dict(organizationId=ORG, request_id=str(uuid4()), body=body)
        original = self.api.call
        def read_failure(name, **kwargs):
            if name == "get_contractors":
                raise HttpError(503)
            return original(name, **kwargs)
        with patch.object(self.api, "call", side_effect=read_failure):
            created = self.tool("create_acts", **args)
            self.assertEqual(self.tool("find_documents", document_id=created["id"])["documents"][0]["contractor_id"], BUYER)
        self.assertEqual(self.tool("create_acts", **args)["id"], created["id"])
        self.assertEqual(len(self.api.writes), 1)
        self.assertEqual(self.tool("find_documents", inn=CARD["inn"])["documents"][0]["document_id"], created["id"])

    def test_import_does_not_replace_verified_link(self):
        self.tool("issue_document", kind="bill", request_id=str(uuid4()), organizationId=ORG,
                  contractor_card=CARD, seller_name=SELLER, document=deepcopy(BODY))
        row = dict(document_id=BILL, kind="bill", number="other", date="2026-12-14",
                   contractor_id=str(uuid4()), inn="7900000000", name="Иная организация")
        with patch("server.read_cabinet", return_value={"organizationId":ORG, "documents":[row]}):
            with self.assertRaises(ElbaError):
                self.tool("read_cabinet", organizationId=ORG)
        self.assertEqual(self.tool("find_documents", document_id=BILL)["documents"][0]["contractor_id"], BUYER)

    def test_new_counterparty_does_not_inherit_old_details(self):
        for party in (BUYER, str(uuid4())):
            ledger.track(ORG, BILL, owner=ledger.local_owner(self.api),
                         document={"contractorId":party,"number":"007"},
                         buyer=CARD["name"] if party == BUYER else None)
        self.assertIsNone(ledger.find_invoices(self.api,"007")["bills"][0]["buyer"])

    def test_merge_auto_number_into_verified_record_and_rollback_conflict(self):
        ledger.track(ORG, BILL, owner=ledger.local_owner(self.api), kind="act", document={"contractorId": BUYER})
        row = {"kind":"act","document_id":BILL,"contractor_id":BUYER,"number":"024","date":"2026-12-14",
               "name":CARD["name"],"inn":CARD["inn"]}
        ledger.import_cabinet(self.api, ORG, {"organizationId":ORG,"documents":[row]})
        result = self.tool("find_documents",document_id=BILL)["documents"][0]
        self.assertEqual((result["number"],result["inn"],result["source"]),("024",CARD["inn"],"elba"))
        page = [dict(row,document_id=str(uuid4())),dict(row,number="121")]
        with self.assertRaises(ElbaError):
            ledger.import_cabinet(self.api, ORG, {"organizationId":ORG,"documents":page})
        self.assertEqual(len(self.tool("find_documents")["documents"]),1)

    def test_changed_retry_cannot_create_another_buyer(self):
        args = dict(kind="bill", organizationId=ORG, request_id=str(uuid4()), document=deepcopy(BODY),
                    seller_name=SELLER, contractor_card=CARD)
        self.tool("issue_document", **args)
        self.api.cards = []
        with self.assertRaises(ElbaError):
            self.tool("issue_document", **dict(args, contractor_card=dict(CARD,inn="7700000001")))
        self.assertEqual([entry[0] for entry in self.api.writes], ["create_bills"])

    def test_malformed_empty_search_never_creates_a_party(self):
        for rows in ({}, ""):
            with patch.object(self.api,"call",return_value={"contractors":rows}) as call:
                with self.assertRaises(ElbaError):
                    list(self.api.search(ORG, {"inn":CARD["inn"]}))
                self.assertEqual(call.call_count,1)

    def test_replay_uses_bound_buyer_without_lookup_or_creation(self):
        args = dict(kind="act", organizationId=ORG, request_id=str(uuid4()), contractor_card=CARD,
                    document=deepcopy(BODY))
        first = self.tool("issue_document", **args)
        with patch.object(self.api, "search", side_effect=AssertionError("never repeat a resolved search")):
            self.assertEqual(self.tool("issue_document", **args)["document_id"], first["document_id"])
        self.assertEqual(len(self.api.writes), 1)

    def test_invalid_enrichment_does_not_hide_receipt(self):
        original = self.api.call
        def malformed(name, **kwargs):
            return None if name == "get_contractors" else original(name, **kwargs)
        with patch.object(self.api, "call", side_effect=malformed):
            response = self.tool("create_acts", organizationId=ORG, request_id=str(uuid4()),
                                 body=dict(deepcopy(BODY), contractorId=BUYER))
        self.assertTrue(response["id"])
        self.assertTrue(response["party_refresh_pending"])

    def test_verified_removal_clears_all_party_fields(self):
        owner = ledger.local_owner(self.api)
        ledger.track(ORG, BILL, owner=owner, buyer=CARD["name"], inn=CARD["inn"], document={"contractorId":BUYER})
        ledger.track(ORG, BILL, owner=owner, document={"contractorId":None}, verified=True)
        row = self.tool("find_documents",document_id=BILL)["documents"][0]
        self.assertEqual((row["contractor_id"],row["name"],row["inn"]), (None,None,None))

    def test_partial_cabinet_rows_cannot_associate_a_different_party(self):
        ledger.track(ORG, BILL, owner=ledger.local_owner(self.api), kind="act", document={"contractorId":BUYER})
        other = {"kind":"act","document_id":BILL,"number":"17","name":"Другой","inn":"7700000001"}
        ledger.import_cabinet(self.api, ORG, {"organizationId":ORG,"documents":[other]})
        record = self.tool("find_documents", document_id=BILL)["documents"][0]
        self.assertEqual(record["number"], "17")
        self.assertEqual((record["contractor_id"],record["inn"],record["name"]), (BUYER,None,None))
        second = dict(other, document_id=str(uuid4()))
        ledger.import_cabinet(self.api, ORG, {"organizationId":ORG,"documents":[second]})
        sparse = {"kind":"act","document_id":second["document_id"],"contractor_id":BUYER}
        ledger.import_cabinet(self.api, ORG, {"organizationId":ORG,"documents":[sparse]})
        self.assertIsNone(self.tool("find_documents", document_id=second["document_id"])["documents"][0]["contractor_id"])
