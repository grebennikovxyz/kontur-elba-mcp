from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_workflow import BODY, BUYER, CARD, ORG, SELLER, ExampleElba, run_tool
from api import ElbaError
from ledger import connect, once, request_seller
from workflow import ChooseSeller
from test_invoice_upgrade import wire


class Companies(ExampleElba):
    def __init__(self):
        super().__init__()
        self.other = str(uuid4())
        self.organizations = [ORG, self.other]

    def call(self, name, **args):
        if name == "list_organizations":
            details = {ORG: {"inn":"780000000000"}, self.other: {"inn":CARD["inn"], "kpp":CARD["kpp"]}}
            return {"organizations":[{"id":org, **details[org]} for org in self.organizations]}
        return super().call(name, **args)


class InvoiceRegistry(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {"DADATA_API_KEY":"", "LOCALAPPDATA":tmp.name}))
        self.api = Companies()
        customer = {"name":"ООО «Заказчик»","inn":"7700000001","kpp":"770001001"}
        self.args = {"kind":"bill","request_id":str(uuid4()),"contractor_card":customer,"document":dict(deepcopy(BODY),number="А/007"),
                     "seller_name":SELLER,"project":"Переплёт","work_context":"Пробный тираж согласован"}

    def tool(self, name, **args):
        return run_tool(name, args, self.api)

    def test_default_override_retry_switch_and_stale_default(self):
        self.tool("set_seller_policy", mode="default", organizationId=ORG)
        self.assertEqual(self.tool("issue_document", **self.args)["organizationId"], ORG)
        self.tool("set_seller_policy", mode="default", organizationId=self.api.other)
        self.assertEqual(self.tool("issue_document", **self.args)["organizationId"], ORG)
        with self.assertRaises(ElbaError):
            self.tool("issue_document", **dict(self.args, organizationId=self.api.other))
        fresh = dict(self.args, request_id=str(uuid4()), seller_name=CARD["name"])
        self.assertEqual(self.tool("issue_document", **fresh)["organizationId"], self.api.other)
        self.assertEqual(self.tool("issue_document", **dict(self.args, request_id=str(uuid4()),organizationId=ORG))["organizationId"], ORG)
        self.api.organizations = [ORG]
        with self.assertRaises(ChooseSeller):
            self.tool("issue_document", **dict(fresh, request_id=str(uuid4())))
        self.tool("set_seller_policy", mode="ask_each")
        with self.assertRaises(ChooseSeller):
            self.tool("issue_document", **dict(fresh, request_id=str(uuid4())))
        self.assertIn("choice", self.tool("list_sellers"))

    def test_same_number_and_offline_context_after_reopen(self):
        self.tool("issue_document", **dict(self.args,organizationId=ORG))
        second = dict(self.args, organizationId=self.api.other, request_id=str(uuid4()),project="Каталог",
                      seller_name=CARD["name"], work_context="Второй поставщик")
        result = self.tool("issue_document", **second)
        self.tool("track_invoice", organizationId=self.api.other, bill_id=result["bill_id"], work_context="Тираж готов")
        self.tool("issue_document", **second)
        with patch.object(self.api, "call", side_effect=AssertionError("registry must be local")):
            records = self.tool("find_invoice_context", number="А/007")["bills"]
            self.assertEqual({r["organizationId"] for r in records},{ORG,self.api.other})
            found = self.tool("find_invoice_context", number="А/007", organizationId=self.api.other)["bills"][0]
            self.assertEqual((found["project"],found["work_context"],found["buyer"]),("Каталог","Тираж готов",self.args["contractor_card"]["name"]))
            page = self.tool("find_invoice_context", number="А/007", limit=1)
            self.assertEqual(page["next_offset"],1)
            self.assertFalse(self.tool("find_invoice_context", number="7")["bills"])
            self.api.key = "independent-test-key"
            self.assertFalse(self.tool("find_invoice_context", number="А/007")["bills"])

    def test_request_waiting_for_print_details_keeps_supplier(self):
        self.tool("set_seller_policy", mode="default", organizationId=ORG)
        args = dict(self.args)
        del args["seller_name"]
        with self.assertRaisesRegex(ElbaError,"название поставщика"):
            self.tool("issue_document", **args)
        self.assertFalse(self.api.writes)
        self.tool("set_seller_policy", mode="default", organizationId=self.api.other)
        self.assertEqual(self.tool("issue_document", **self.args)["organizationId"],ORG)

    def test_legacy_database_and_receipts(self):
        root = Path(os.environ["LOCALAPPDATA"])/"ElbaDocuments"
        root.mkdir()
        with closing(sqlite3.connect(root/"receipts.sqlite3")) as conn, conn:
            conn.execute("CREATE TABLE bills(org TEXT,id TEXT,project TEXT,PRIMARY KEY(org,id))")
            conn.execute("INSERT INTO bills VALUES (?,?,?)",(ORG,BUYER,"Старый проект"))
        self.api.bills[BUYER] = dict(BODY, id=BUYER, number="0005", status="paid",contractorId=BUYER)
        self.assertFalse(self.tool("find_invoice_context", number="0005")["bills"])
        self.tool("invoice_report", organizationId=ORG)
        row = self.tool("find_invoice_context", number="0005")["bills"][0]
        self.assertEqual((row["bill_id"],row["project"],row["status"]),(BUYER,"Старый проект","paid"))
        once(ORG,"create_bills",self.args["request_id"],{},lambda:{"id":BUYER})
        self.assertEqual(request_seller("create_bills",self.args["request_id"]), ORG)

    def test_parallel_assignments(self):
        orgs = [ORG,self.api.other]
        key = str(uuid4())
        def bind(org):
            try:
                return request_seller("create_bills",key,org)
            except ElbaError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(bind,orgs))
            self.assertEqual(len([r for r in results if r]),1)
            self.assertEqual(list(pool.map(lambda org: request_seller("create_bills",str(uuid4()),org),orgs)), orgs)
        with closing(connect()) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM request_sellers").fetchone()[0],3)

    def test_automatic_number_and_recover_after_read_failure(self):
        args = dict(self.args, document=deepcopy(BODY), organizationId=ORG)
        self.api.stop_pdf = True
        pending = self.tool("issue_document", **args)
        self.assertTrue(pending["pdf_pending"])
        self.assertFalse(self.tool("find_invoice_context",number="128")["bills"])
        self.api.stop_pdf = False
        self.tool("invoice_pdf", organizationId=ORG, bill_id=pending["bill_id"], seller_name=SELLER)
        row = self.tool("find_invoice_context",number="128")["bills"][0]
        self.assertEqual((row["project"],row["work_context"]),("Переплёт","Пробный тираж согласован"))
        self.assertEqual([name for name,_ in self.api.writes].count("create_bills"),1)


class OutstandingSellerQuestion(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_after_default_changes_cannot_issue(self):
        import json
        caps = {"elicitation":{"form":{}}}
        with tempfile.TemporaryDirectory() as state:
            async with wire(state) as rpc:
                args = {"kind":"bill","request_id":str(uuid4()),"document":BODY,"contractor_card":CARD,"seller_name":SELLER}
                call = {"name":"issue_document","arguments":args}
                form = (await rpc("tools/call",call,caps))["result"]
                org = form["inputRequests"]["seller"]["params"]["requestedSchema"]["properties"]["organizationId"]["oneOf"][0]["const"]
                await rpc("tools/call",{"name":"set_seller_policy","arguments":{"mode":"default","organizationId":org}},caps)
                decline = dict(call, requestState=form["requestState"], inputResponses={"seller":{"action":"decline"}})
                self.assertTrue((await rpc("tools/call",decline,caps))["result"]["isError"])
                lookup = await rpc("tools/call",{"name":"find_invoice_context","arguments":{"number":"128"}},caps)
                self.assertFalse(json.loads(lookup["result"]["content"][0]["text"])["bills"])
