import base64
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "elba"))
from api import Client, ElbaError
from ledger import connect, find_documents, state_dir
from m2 import create_m2
from workflow import profile


def example():
    return dict(
        request_id=str(uuid4()), date="2026-12-14", valid_until="2026-12-28",
        issuer=dict(name="ИП Агентов Кодекс Крабович", inn="780000000000", okpo="0000000000",
                    address="г. Москва, ул. Учебная, д. 1"),
        bank=dict(name="Учебный банк", account="0" * 20, bik="0" * 9),
        supplier=dict(name="ООО «Б2-принт»", inn="7700000000", kpp="770001001"),
        basis="Счёт № 128 от 10.12.2026",
        representative=dict(name="Агентов Кодекс Крабович", position="Предприниматель",
                            passport_series="00 00", passport_number="000000",
                            issued_by="Учебный отдел по выдаче паспортов", issued_on="2022-02-12"),
        items=[dict(name="Бумага мелованная, А2, 200 г/м²", unit="лист", quantity=100),
               dict(name="Плёнка для ламинирования", unit="м", quantity="21,25"),
               dict(name="Картон переплётный", unit="кг", quantity=2.1)],
        director="Агентов К. К.")


class ExampleClient(Client):
    key = "m2-example"
    org = str(uuid4())
    bank = str(uuid4())
    contractor = str(uuid4())

    def __init__(self):
        self.calls = []

    def call(self, name, **kw):
        self.calls.append((name, kw))
        if name == "list_organizations":
            return {"organizations": [dict(id=self.org, inn="780000000000")]}
        if name == "list_bank_accounts" and kw["organizationId"] == self.org:
            return {"bankAccounts": [dict(id=self.bank, closed=False, accountNumber="0" * 20,
                                          bank=dict(name="Учебный банк", bik="0" * 9))]}
        if name == "get_contractors" and kw == dict(organizationId=self.org, contractorId=self.contractor):
            return dict(example()["supplier"], id=self.contractor)
        raise AssertionError(name)


class M2Test(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"LOCALAPPDATA": temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.args = example()

    def pages(self, result):
        binary = base64.b64decode(result["blob"])
        self.assertEqual(binary, Path(result["file"]).read_bytes())
        self.assertEqual(result["uri"], Path(result["file"]).as_uri())
        self.assertEqual(result["mimeType"], "application/pdf")
        return [" ".join(p.extract_text().split()) for p in PdfReader(BytesIO(binary)).pages]

    def test_manual_front_back_and_payer(self):
        payer = dict(name="ООО «Б2-принт»", address="Адрес плательщика")
        result = create_m2(None, **self.args, payer=payer, number="Т-17")
        UUID(result["document_id"])
        UUID(result["organizationId"])
        self.assertEqual((result["number"], result["date"]), ("Т-17", self.args["date"]))
        self.assertEqual(result["supplier"], self.args["supplier"])
        front, back = self.pages(result)
        for word in ("М-2", "0315001", "корешок", "Т-17", "14.12.2026", "28.12.2026",
                     "ИП Агентов Кодекс Крабович", "Адрес плательщика", "Учебный банк", "0" * 20,
                     "ООО «Б2-принт»", "Счёт № 128", "Учебный отдел", "12.02.2022", "ОКПО"):
            self.assertIn(word, front)
        for word in ("Бумага мелованная", "лист", "Сто", "Двадцать одна целая двадцать пять сотых",
                     "Две целых одна десятая", "Подпись", "Руководитель", "Главный бухгалтер"):
            self.assertIn(word, back)

    def test_retry_does_not_store_passport(self):
        self.args["representative"]["passport_number"] = "963714"
        first = create_m2(None, **self.args)
        repeated = create_m2(None, **self.args)
        self.assertEqual(first, repeated)
        self.assertIn("963714", self.pages(first)[0])
        self.assertNotIn("963714", json.dumps({k: v for k, v in first.items() if k != "blob"}))
        self.assertNotIn(b"963714", (state_dir() / "receipts.sqlite3").read_bytes())
        records = find_documents(None, kind="m2", inn=self.args["supplier"]["inn"])["documents"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["source"], "local")
        self.assertEqual(records[0]["subject"], self.args["basis"])
        self.assertIsNone(records[0]["contractor_id"])
        self.assertNotIn("963714", repr(records))
        self.args["representative"]["passport_number"] = "987654"
        with self.assertRaisesRegex(ElbaError, "request_id"):
            create_m2(None, **self.args)

    def test_save_failure_rolls_back_journal_and_number(self):
        with patch("m2.os.replace", side_effect=OSError()), self.assertRaises(OSError):
            create_m2(None, **self.args)
        self.assertFalse(find_documents(None)["documents"])
        self.assertFalse(list((state_dir() / "pdf").iterdir()))
        self.assertEqual(create_m2(None, **dict(self.args, request_id=str(uuid4())))["number"], "1")

    def test_missing_copy_is_restored_only_if_identical(self):
        first = create_m2(None, **self.args)
        path = Path(first["file"])
        path.unlink()
        with patch("m2.render", return_value=b"%PDF-different"), self.assertRaises(ElbaError):
            create_m2(None, **self.args)
        self.assertFalse(path.exists())
        self.assertEqual(create_m2(None, **self.args), first)

    def test_failed_commit_removes_only_new_pdf(self):
        first = create_m2(None, **self.args)

        def fail_commit():
            db = connect()
            def authorize(action, statement, *rest):
                if action == sqlite3.SQLITE_TRANSACTION and statement == "COMMIT":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)
            return db

        with patch("m2.connect", side_effect=fail_commit):
            with self.assertRaises(sqlite3.DatabaseError):
                create_m2(None, **dict(self.args, request_id=str(uuid4())))
        self.assertEqual(list((state_dir() / "pdf").iterdir()), [Path(first["file"])])
        self.assertEqual(len(find_documents(None)["documents"]), 1)
        self.assertEqual(create_m2(None, **dict(self.args, request_id=str(uuid4())))["number"], "2")

    def test_retry_uses_original_after_profile_change_but_checks_access_and_request(self):
        client = ExampleClient()
        issuer = self.args.pop("issuer")
        self.args.pop("bank")
        self.args["supplier"] = dict(name=self.args["supplier"]["name"], id=client.contractor)
        profile(client.org, (issuer["name"], client.bank), {"address": issuer["address"]})
        original = create_m2(client, **self.args)
        profile(client.org, ("Другое название", str(uuid4())), {"address": "Новый адрес"})
        with patch("m2.os.replace", side_effect=AssertionError("PDF should not be rewritten")):
            self.assertEqual(create_m2(client, **self.args), original)
        with self.assertRaisesRegex(ElbaError, "request_id"):
            create_m2(client, **self.args, organizationId=client.org)
        with patch.object(client, "pages", return_value=iter(())), self.assertRaises(ElbaError):
            create_m2(client, **self.args)
        Path(original["file"]).write_bytes(b"%PDF-mismatch")
        with self.assertRaises(ElbaError):
            create_m2(client, **self.args)
        self.assertEqual(Path(original["file"]).read_bytes(), b"%PDF-mismatch")

    def test_manual_offline_org_is_stable_with_or_without_kpp(self):
        self.args["issuer"]["inn"] = "7800000000"
        first = create_m2(None, **self.args)
        for expected, kpp in (("2", "780001001"), ("3", "780101001")):
            self.args["issuer"]["kpp"] = kpp
            current = create_m2(None, **dict(self.args, request_id=str(uuid4())))
            self.assertEqual(current["organizationId"], first["organizationId"])
            self.assertEqual(current["number"], expected)

    def test_number_is_unique_within_year_and_organization(self):
        def new(**kw):
            return create_m2(None, **dict(self.args, request_id=str(uuid4()), **kw))["number"]
        self.assertEqual(new(), "1")
        self.assertEqual(new(number="8"), "8")
        self.assertEqual(new(), "9")
        with self.assertRaisesRegex(ElbaError, "номер|Номер"):
            new(number="8")
        self.assertEqual(new(date="2027-01-01", valid_until="2027-01-07"), "1")
        self.assertEqual(new(issuer=dict(self.args["issuer"], inn="780000000001")), "1")

    def test_parallel_issuance_and_retries(self):
        ids = [str(uuid4()) for _ in range(4)] * 2
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda key: create_m2(None, **dict(self.args, request_id=key)), ids))
        self.assertEqual({r["number"] for r in results}, {"1", "2", "3", "4"})
        self.assertEqual(results[:4], results[4:])

    def test_long_list_and_exact_small_fraction(self):
        self.args["items"] = [dict(name=f"Позиция-{i:03d} " + "наименование " * 6,
                                   unit="кг", quantity=0.000002) for i in range(115)]
        pages = self.pages(create_m2(None, **self.args))
        self.assertGreater(len(pages), 3)
        rendered = " ".join(pages[1:])
        self.assertIn("Ноль целых две миллионных", rendered)
        for i in range(115):
            self.assertEqual(rendered.count(f"Позиция-{i:03d}"), 1)
        self.assertTrue(all("Количество" in page for page in pages[1:]))
        self.assertIn("Главный бухгалтер", pages[-1])

    def test_private_data_never_sent_to_elba_or_saved_in_profile(self):
        client = ExampleClient()
        issuer = self.args.pop("issuer")
        self.args.pop("bank")
        self.args["supplier"]["id"] = client.contractor
        profile(client.org, (issuer["name"], client.bank), {"address": issuer["address"]})
        result = create_m2(client, **self.args)
        self.assertEqual(result["organizationId"], client.org)
        self.assertEqual(result["supplier"]["id"], client.contractor)
        record, = find_documents(client, contractor_id=client.contractor)["documents"]
        self.assertEqual(record["name"], self.args["supplier"]["name"])
        self.assertEqual(record["document_id"], result["document_id"])
        self.assertEqual(record["seller"], issuer["name"])
        self.assertFalse(find_documents(None)["documents"])
        self.assertIn("Учебный банк", self.pages(result)[0])
        self.assertNotIn("passport", repr(client.calls))
        self.assertNotIn("passport", repr(profile(client.org)))
        with self.assertRaises(ElbaError):
            create_m2(client, **dict(self.args, request_id=str(uuid4()), issuer={"inn": "780000000001"}))
        self.args["supplier"]["inn"] = "7700000001"
        with self.assertRaises(ElbaError):
            create_m2(client, **dict(self.args, request_id=str(uuid4())))

    def test_invalid_fields_do_not_consume_a_number_or_echo_values(self):
        for change in (dict(valid_until="2026-12-13"), dict(basis=" "), dict(basis=["Счёт № 1"]),
                       dict(bank_ref="0000"), dict(issuer={"name": "ИП"}), dict(items=[]),
                       dict(representative=dict(self.args["representative"], issued_on="2027-01-01")),
                       dict(representative=dict(self.args["representative"], passport_number="SECRET")),
                       *(dict(items=[dict(self.args["items"][0], quantity=q)])
                         for q in (0, -1, "0", 0.0000001, "NaN", float("inf")))):
            with self.subTest(change=change), self.assertRaises(ElbaError) as failed:
                create_m2(None, **dict(deepcopy(self.args), **change))
            self.assertNotIn("SECRET", str(failed.exception))
        self.assertEqual(create_m2(None, **self.args)["number"], "1")
