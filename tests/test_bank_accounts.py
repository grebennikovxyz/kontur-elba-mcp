import base64
import json
import os
import tempfile
import unittest
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4
from pypdf import PdfReader

from test_invoice_upgrade import wire
from test_workflow import BANK, BODY, CARD, ORG, SELLER, ExampleElba, run_tool
from api import ElbaError
from bank_accounts import ChooseBank


class BankSelection(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, {"DADATA_API_KEY":"", "LOCALAPPDATA":temp.name}))
        self.client = ExampleElba()
        first = self.client.call("list_bank_accounts")["bankAccounts"][0]
        self.second, self.closed = str(uuid4()), str(uuid4())
        self.rows = [dict(first, accountNumber="1"*16+"0042"),
                     dict(first, id=self.second, accountNumber="2"*16+"1042"),
                     dict(first, id=self.closed, accountNumber="3"*16+"0042", closed=True)]
        original_call = self.client.call
        def call(operation, **args):
            if operation == "list_bank_accounts":
                return {"bankAccounts":self.rows}
            return original_call(operation, **args)
        self.enterContext(patch.object(self.client, "call", side_effect=call))

    def invoke(self, name, **args):
        return run_tool(name, {"organizationId":ORG, **args}, self.client)

    def issue(self, reference, **document):
        return self.invoke("issue_document", kind="bill", request_id=str(uuid4()), contractor_card=CARD,
                           document={**BODY, **document}, seller_name=SELLER, bank_ref=reference)

    def test_tag_edit_and_isolation(self):
        first = self.invoke("label_bank_account", bank_ref="0042", label="Основной", add_tags=["Печать", "#Заказы"])
        self.assertEqual(first["bankAccountId"], BANK)
        changed = self.invoke("label_bank_account", bank_ref="основной", add_tags=["печать","срочно"], remove_tags=["ЗАКАЗЫ"])
        self.assertEqual(changed["tags"], ["Печать","срочно"])
        listed = self.invoke("list_bank_accounts")["bankAccounts"][0]
        self.assertEqual((listed["label"], listed["tags"]), ("Основной", changed["tags"]))
        for override in ({"organizationId":str(uuid4())}, {}):
            with patch.object(self.client,"key",self.client.key if override else "other-local-owner"):
                with self.assertRaises(ElbaError):
                    self.invoke("label_bank_account", bank_ref="#печать", label="Другое", **override)
        self.assertEqual(self.invoke("label_bank_account", bank_ref="#печать", label="")["label"], "")
        self.assertFalse(self.client.writes)

    def test_collisions_and_closed_accounts_before_write(self):
        self.invoke("set_seller_profile", bankAccountId=self.second, seller_name=SELLER)
        for bank in (BANK,self.second):
            self.invoke("label_bank_account", bankAccountId=bank, label="Общий", add_tags=["Общий"])
        for ref in ("042", "#общий", "ОБЩИЙ"):
            with self.assertRaises(ChooseBank) as raised:
                self.issue(ref)
            choice = raised.exception.choice
            ids = {v["value"] for v in choice["pages"][0]["answers"].values()}
            self.assertEqual(ids, {BANK,self.second})
            self.assertEqual(choice["organizationId"],ORG)
        with self.assertRaises(ElbaError):
            self.issue("0042", bankAccountId=self.second)
        with self.assertRaises(ElbaError):
            self.issue("9999")
        with self.assertRaises(ElbaError):
            self.issue("0042", bankAccountId=self.closed)
        self.assertFalse(self.client.writes)
        self.issue("042", bankAccountId=BANK)
        self.assertEqual(self.client.writes[-1][1]["body"]["bankAccountId"],BANK)

    def test_invoice_wizard_default_copy_and_historical_pdf(self):
        self.invoke("set_seller_profile", bankAccountId=self.second, seller_name=SELLER)
        self.invoke("label_bank_account", bank_ref="…0042", label="Тираж", add_tags=["Печать"])
        step = self.invoke("setup_elba", bank_ref="#ПЕЧАТЬ")
        self.assertEqual((step["bankAccountId"],step["label"]), (BANK,"Тираж"))
        self.invoke("set_seller_profile", bank_ref="тираж", seller_name=SELLER)
        self.assertEqual(self.invoke("setup_elba")["bankAccountId"],BANK)
        result = self.issue("1042")
        self.assertEqual(self.client.writes[-1][1]["body"]["bankAccountId"],self.second)
        args = dict(kind="bill", date=BODY["date"], request_id=str(uuid4()), bill_id=result["bill_id"], bank_ref="#печать")
        copy = self.invoke("document_from_bill", **args)
        self.assertEqual(self.client.writes[-1][1]["body"]["bankAccountId"],BANK)
        self.rows[0]["closed"] = True
        pdf = self.invoke("invoice_pdf",bill_id=copy["bill_id"])
        text = PdfReader(BytesIO(base64.b64decode(pdf["blob"]))).pages[0].extract_text()
        self.assertIn(self.rows[0]["accountNumber"],text)
        self.assertNotIn(self.rows[1]["accountNumber"],text)
        with self.assertRaises(ElbaError):
            self.issue("#печать")


class BankLabelsWire(unittest.IsolatedAsyncioTestCase):
    async def test_label_visible_across_process_restart(self):
        with tempfile.TemporaryDirectory() as state:
            async with wire(state) as rpc:
                start = await rpc("tools/call", {"name":"setup_elba","arguments":{}})
                page = json.loads(start["result"]["content"][0]["text"])["pages"][0]
                org = next(iter(page["answers"].values()))["value"]
                result = await rpc("tools/call", {"name":"label_bank_account","arguments":{
                    "organizationId":org,"bank_ref":"000","label":"Основной","add_tags":["Тираж"]}})
                self.assertFalse(result["result"].get("isError"),result)
            async with wire(state) as rpc:
                result = await rpc("tools/call", {"name":"setup_elba","arguments":{"organizationId":org,"bank_ref":"#тираж"}})
                self.assertFalse(result["result"].get("isError"), result)
                data = json.loads(result["result"]["content"][0]["text"])
                self.assertEqual((data["label"], data["tags"], data["account_ending"]),("Основной",["Тираж"],"0000"))
