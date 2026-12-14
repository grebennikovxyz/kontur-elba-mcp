import json
import os
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_workflow import BANK, BILL, BODY, BUYER, CARD, ORG, SELLER, ExampleElba, run_tool
from test_invoice_upgrade import wire
from api import ElbaError, HttpError
from choices import menu
from onboarding import CABINET
from workflow import ChooseContractor


class TelegramChoices(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {"DADATA_API_KEY":"", "LOCALAPPDATA": tmp.name}))
        self.api = ExampleElba()

    def setup_step(self, **args):
        return run_tool("setup_elba", args, self.api)

    def test_missing_key_rejected_key_and_network(self):
        with patch.dict(os.environ, {}, clear=True):
            result = run_tool("setup_elba", {})
            self.assertEqual(result["links"][0]["url"], CABINET)
            self.assertEqual(result["step"], "connect")
            self.assertIn("Выпустить ключ", result["instruction"])
        with patch.object(self.api, "call", side_effect=HttpError(401)):
            self.assertEqual(self.setup_step()["step"], "connect")
        with patch.object(self.api, "call", side_effect=HttpError(503)), self.assertRaises(HttpError):
            self.setup_step()

    def test_wizard_select_bank_save_resume_and_stale_choice(self):
        other = str(uuid4())
        first = self.api.call("list_bank_accounts")["bankAccounts"][0]
        banks = [first, dict(first, id=other, accountNumber="1"*20)]
        original = self.api.call
        def two_banks(operation, **args):
            return {"bankAccounts": banks} if operation == "list_bank_accounts" else original(operation, **args)
        with patch.object(self.api, "call", side_effect=two_banks):
            choice = self.setup_step()
            self.assertEqual(choice["field"], "bank")
            page = choice["pages"][0]
            selected = list(page["answers"].values())[1]["value"]
            self.assertEqual(selected, other)
            selection = {"organizationId": ORG, "bankAccountId": selected}
            self.assertEqual(self.setup_step(**selection)["step"], "seller_profile")
            run_tool("set_seller_profile", dict(selection, seller_name=SELLER), self.api)
            self.assertEqual(self.setup_step()["status"], "ready")
            self.assertEqual(self.setup_step()["account_ending"], "1111")
            banks.pop()
            with self.assertRaises(ElbaError):
                self.setup_step(**selection)
            self.assertEqual(self.setup_step()["step"], "seller_profile")
            banks.clear()
            result = self.setup_step()
            self.assertEqual(result["step"], "bank_details")
            self.assertIn("Добавить расчётный счёт", result["instruction"])
        self.assertFalse(self.api.writes)

    def test_pagination_and_both_gateways(self):
        for count in range(1, 14):
            options = [(str(i), "Одинаковое название", "КПП " + str(i)) for i in range(count)]
            pages = menu("contractor", "Кого выбрать?", options)["pages"]
            values = []
            for n, page in enumerate(pages, 1):
                labels = list(page["answers"])
                self.assertTrue(2 <= len(labels) <= 4)
                self.assertEqual([entry["label"] for entry in page["ask_user"]["questions"][0]["options"]], labels)
                self.assertEqual(page["clarify"]["questions"][0]["choices"], labels)
                self.assertEqual([row[0]["text"] for row in page["reply_markup"]["keyboard"]], labels)
                if n > 1:
                    self.assertEqual(page["answers"]["Назад"], {"page": n-1})
                if n < len(pages):
                    self.assertEqual(page["answers"]["Дальше"], {"page": n+1})
                values.extend(entry["value"] for entry in page["answers"].values() if "value" in entry)
            self.assertEqual(values, [str(i) for i in range(count)])

    def test_branch_selection_bound_to_card_before_write(self):
        second = str(uuid4())
        self.api.cards = [dict(CARD, id=BUYER), dict(CARD, id=second, kpp="770001002")]
        card = dict(CARD)
        del card["kpp"]
        args = dict(kind="bill", organizationId=ORG, document=BODY, seller_name=SELLER,
                    contractor_card=card, request_id=str(uuid4()))
        with self.assertRaises(ChooseContractor) as caught:
            run_tool("issue_document", args, self.api)
        choice = caught.exception.choice
        self.assertEqual(choice["organizationId"], ORG)
        self.assertFalse(self.api.writes)
        answers = choice["pages"][0]["answers"]
        label = next(label for label in answers if "770001002" in label)
        chosen = dict(args, selected_contractor_id=answers[label]["value"])
        result = run_tool("issue_document", chosen, self.api)
        self.assertEqual(result["bill_id"], BILL)
        self.assertEqual(self.api.writes[0][1]["body"]["contractorId"], second)
        self.api.cards.clear()
        with self.assertRaises(ElbaError):
            run_tool("issue_document", chosen, self.api)
        self.assertEqual(len(self.api.writes), 1)

    def test_conflicting_name_or_missing_kpp_requires_choice(self):
        args = {"organizationId": ORG, "card": CARD}
        for fields in ({"name":"Другое название"}, {"kpp":None}):
            self.api.cards = [{**CARD, "id":BUYER, **fields}]
            with self.assertRaises(ChooseContractor) as caught:
                run_tool("ensure_contractor", args, self.api)
            self.assertEqual(caught.exception.choice["pages"][0]["answers"]["Отмена"], {"cancel":True})
            self.assertEqual(run_tool("ensure_contractor", dict(args, selected_contractor_id=BUYER), self.api)["id"], BUYER)
            self.assertFalse(self.api.writes)


class TelegramWire(unittest.IsolatedAsyncioTestCase):
    async def test_setup_and_issue_via_host_choices_without_elicitation(self):
        with tempfile.TemporaryDirectory() as state:
            async with wire(state) as rpc:
                async def call(name, args):
                    result = (await rpc("tools/call", {"name":name, "arguments":args}))["result"]
                    self.assertFalse(result.get("isError"), result)
                    return json.loads(result["content"][0]["text"])
                start = await call("setup_elba", {})
                seller_page = start["pages"][0]
                label = seller_page["clarify"]["questions"][0]["choices"][1]
                org = seller_page["answers"][label]["value"]
                step = await call("setup_elba", {"organizationId":org})
                self.assertEqual(step["step"], "seller_profile")
                await call("set_seller_profile", {"organizationId":org,"seller_name":SELLER,"bankAccountId":step["bankAccountId"]})
                self.assertEqual((await call("setup_elba", {"organizationId":org}))["status"], "ready")
                args = {"kind":"bill", "document":BODY, "contractor_card":CARD, "request_id":str(uuid4())}
                self.assertEqual((await call("issue_document", args))["field"], "organization")
                await call("ensure_contractor", {"organizationId":org,"card":dict(CARD, name="Другое имя")})
                args["organizationId"] = org
                page = (await call("issue_document", args))["pages"][0]
                selected = page["ask_user"]["questions"][0]["options"][0]["label"]
                final = await call("issue_document", dict(args, selected_contractor_id=page["answers"][selected]["value"]))
                self.assertEqual(final["mimeType"], "application/pdf")
