import base64
import asyncio
import json
import os
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "elba"))
from api import Client, ElbaError, HttpError, OPS
from ledger import once
from server import TOOLS, result_of, run_tool
from workflow import contractor

# Elba returns stable organization and account IDs across stdio process restarts.
ORG = "00000000-0000-4000-8000-000000000010"
BANK = "00000000-0000-4000-8000-000000000011"
BUYER, BILL = str(uuid4()), str(uuid4())
CARD = {"name": "ООО «Б2-принт»", "inn": "7700000000", "kpp": "770001001",
        "address": "Учебная улица, 1"}
SELLER = "ИП Агентов Кодекс Крабович"
BODY = {"date": "2026-12-03", "withNDS": True, "sumsWithNDS": False, "withDiscount": True,
        "warehouseItems": [{"productName": "Печать каталога", "unitName": "шт.", "quantity": 2,
                            "price": 100, "ndsRate": "nds22", "discount": 10}]}


class ExampleElba(Client):
    key = "local-synthetic-example"
    def __init__(self):
        self.cards = []
        self.writes = []
        self.bills = {}
        self.stop_pdf = False

    def call(self, name, **a):
        if name == "list_organizations":
            return {"organizations": [{"id": ORG, "inn": "780000000000"}]}
        if name == "list_bank_accounts":
            return {"bankAccounts": [{"id": BANK, "closed": False, "accountNumber": "0"*20,
                                     "bank": {"name": "Учебный банк", "bik": "0"*9, "corrAccount": "0"*20}}]}
        if name == "search_contractors":
            return {"contractors": self.cards}
        if name == "get_contractors":
            return next(c for c in self.cards if c["id"] == a["contractorId"])
        if name == "get_bills":
            if self.stop_pdf:
                raise HttpError(503)
            return self.bills[a["billId"]]
        if name == "list_document_news":
            return {"news": [{"id": 1, "newsType": "billPaymentNews",
                              "newsContent": {"billStatus":"partiallyPaid","billId": BILL,"billSum":219.60,"relatedPaymentsSum":100}}]}
        self.writes.append((name, deepcopy(a)))
        if name == "create_contractors":
            self.cards.append(dict(a["body"], id=BUYER))
            return {"id": BUYER}
        if name == "create_bills":
            body = deepcopy(a["body"])
            body["sumsWithNds"] = body.pop("sumsWithNDS", False)
            self.bills[BILL] = dict(body, id=BILL, number=body.get("number", "128"), status="notPaid")
            return {"id": BILL}
        return {"id": str(uuid4())}


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"DADATA_API_KEY":"", "LOCALAPPDATA": temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.api = ExampleElba()
        self.args = dict(kind="bill", request_id=str(uuid4()), contractor_card=CARD, seller_name=SELLER,
                         document=deepcopy(BODY), project="Проба")

    def invoke(self, name, args):
        return run_tool(name, args, self.api)

    def test_invoice_to_agent_and_retry(self):
        result = self.invoke("issue_document", self.args)
        self.assertEqual(result["number"], "128")
        self.assertEqual([n for n,_ in self.api.writes], ["create_contractors","create_bills"])
        self.assertNotIn("number", self.api.writes[1][1]["body"])
        self.assertEqual(result_of(result).content[1].resource.mime_type, "application/pdf")
        data = base64.b64decode(result["blob"], validate=True)
        self.assertTrue(data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF"))
        self.assertEqual(data, Path(result["file"]).read_bytes())
        self.invoke("issue_document", self.args)
        self.assertEqual(len(self.api.writes), 2)
        self.args["document"]["number"] = "B-001"
        with self.assertRaises(ElbaError):
            self.invoke("issue_document", self.args)
        self.assertEqual(len(self.api.writes), 2)

    def test_exact_number_and_recover_pdf(self):
        self.args["document"]["number"] = "А/0007"
        self.api.stop_pdf = True
        res = self.invoke("issue_document", self.args)
        self.assertEqual((res["bill_id"], res["pdf_pending"]), (BILL, True))
        self.api.stop_pdf = False
        pdf = self.invoke("invoice_pdf", {"organizationId":ORG,"bill_id":BILL,"seller_name":SELLER})
        self.assertEqual(pdf["number"], "А/0007")
        self.assertEqual(len(self.api.writes), 2)

    def test_all_four_and_report(self):
        self.invoke("issue_document", self.args)
        for kind, op in [("act","create_acts"),("delivery_note","create_delivery_notes"),("upd","create_universal_transfer_documents")]:
            args = {"kind":kind,"bill_id":BILL,"organizationId":ORG,"request_id":str(uuid4()),"date":"2026-12-04"}
            if kind == "upd":
                args["product_types"] = ["service"]
            self.invoke("document_from_bill", args)
            self.assertEqual(self.api.writes[-1][0], op)
            self.assertEqual(self.api.writes[-1][1]["body"]["reasonNumber"], "128")
        self.api.bills[BILL]["status"] = "partiallyPaid"
        report = self.invoke("invoice_report", {"organizationId":ORG, "project":"Проба", "with_balances":True})
        self.assertEqual(report["bills"][0]["outstanding"], "119,60")

    def test_match_by_name_and_conflicting_branches(self):
        self.api.cards = [dict(CARD, id=BUYER)]
        self.assertEqual(contractor(self.api, ORG, {"name":' ООО "Б2-принт" '})["id"], BUYER)
        self.api.cards.append(dict(CARD, id=str(uuid4()), kpp="770001002"))
        self.assertEqual(contractor(self.api, ORG, CARD)["id"], BUYER)
        with self.assertRaises(ElbaError):
            contractor(self.api, ORG, {"name": CARD["name"], "inn": CARD["inn"]})
        self.assertFalse(self.api.writes)

    def test_failed_search_and_invalid_document_never_write(self):
        with patch.object(self.api, "search", side_effect=HttpError(403)), self.assertRaises(HttpError):
            self.invoke("issue_document", self.args)
        self.args["document"]["date"] = "2026-02-31"
        with self.assertRaises(ElbaError):
            self.invoke("issue_document", self.args)
        self.assertEqual(self.api.writes, [])

    def test_async_search_uses_result_before_create(self):
        pending = str(uuid4())
        api = Client.__new__(Client)
        api.call = Mock(side_effect=[{"id":pending}, {"status":"completed","result":{"contractors":[dict(CARD,id=BUYER)]}}])
        self.assertEqual(contractor(api, ORG, CARD)["id"], BUYER)
        self.assertEqual([c.args[0] for c in api.call.call_args_list], ["search_contractors","get_long_running_tasks"])

    def test_uncertain_and_concurrent_writes(self):
        def fail():
            raise HttpError(503)
        with self.assertRaises(HttpError):
            once(ORG, "create", "u", {}, fail)
        with self.assertRaisesRegex(ElbaError, "неизвестен"):
            once(ORG, "create", "u", {}, self.fail)
        start, finish = Event(), Event()
        def slow():
            start.set()
            finish.wait(5)
            return {"id":BILL}
        t = Thread(target=lambda: once(ORG,"create","c",{},slow))
        t.start()
        try:
            self.assertTrue(start.wait(5))
            with self.assertRaisesRegex(ElbaError, "неизвестен"):
                once(ORG,"create","c",{},self.fail)
        finally:
            finish.set()
            t.join()
        self.assertEqual(once(ORG,"create","c",{},self.fail), {"id":BILL})

    def test_catalog_and_input_boundaries(self):
        self.assertEqual(len(OPS), 24)
        self.assertTrue(set(OPS) <= TOOLS.keys())
        with self.assertRaises(ElbaError):
            self.invoke("get_bills", {"organizationId":"https://invalid", "billId":BILL})
        fake = Mock()
        api = Client.__new__(Client)
        api.key = "synthetic"
        with patch("api.http.client.HTTPSConnection", return_value=fake) as transport:
            fake.getresponse.return_value.status = 302
            with self.assertRaises(HttpError):
                api.call("list_organizations")
            transport.assert_called_once_with("elba-api.kontur.ru", timeout=18)
            self.assertEqual(fake.request.call_count, 1)

    def test_multiple_sellers_require_selection_before_any_write(self):
        second = str(uuid4())
        original = self.api.call
        def multi(name, **args):
            if name == "list_organizations":
                return {"organizations": [{"id": ORG, "inn": "780000000000"}, {"id": second, "inn": "7900000000"}]}
            return original(name, **args)
        with patch.object(self.api, "call", side_effect=multi):
            with self.assertRaisesRegex(ElbaError, "от какой организации"):
                self.invoke("issue_document", self.args)
            self.assertFalse(self.api.writes)
            options = self.invoke("list_sellers", {})["organizations"]
            self.assertEqual([o["id"] for o in options], [ORG, second])
            self.args["organizationId"] = options[1]["id"]
            self.invoke("issue_document", self.args)
            self.assertEqual([call["organizationId"] for _, call in self.api.writes], [second, second])

    def test_pdf_attachment_through_stdio(self):
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client
        async def check():
            env = {k:os.environ[k] for k in ("SYSTEMROOT","WINDIR","LOCALAPPDATA","TEMP","TMP") if k in os.environ}
            p = StdioServerParameters(command=sys.executable, args=["-B",__file__,"--fixture-stdio"], env=env)
            async with stdio_client(p) as (r,w), ClientSession(r,w) as session:
                await session.initialize()
                response = await session.call_tool("issue_document", self.args)
                self.assertFalse(response.is_error)
                text, embedded = response.content
                path = Path(json.loads(text.text)["file"])
                self.assertEqual(path.read_bytes(), base64.b64decode(embedded.resource.blob))
                self.assertEqual(embedded.resource.mime_type, "application/pdf")
        asyncio.run(check())


if __name__ == "__main__" and "--fixture-stdio" in sys.argv:
    from server import main
    with patch("server.Client", return_value=ExampleElba()):
        asyncio.run(main())
elif __name__ == "__main__":
    unittest.main()
