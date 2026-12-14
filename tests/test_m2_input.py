import base64
import json
import tempfile
import unittest
from pathlib import Path
from io import BytesIO

from pypdf import PdfReader
from test_m2 import example
from test_invoice_upgrade import wire
from server import run_tool


def upload(data, mime="application/pdf"):
    return {"id":"source", "size":len(data), "mimeType":mime,
            "data":base64.b64encode(data).decode("ascii")}


class M2Input(unittest.IsolatedAsyncioTestCase):
    async def test_uploaded_bill_to_completed_form_through_mcp(self):
        caps = {"extensions":{"io.modelcontextprotocol/files":{}}}
        path = Path(__file__).resolve().parents[1] / "examples/invoice-demo.pdf"
        with tempfile.TemporaryDirectory() as state:
            async with wire(state) as rpc:
                async def call(name, args):
                    result = (await rpc("tools/call", {"name":name, "arguments":args}, caps))["result"]
                    self.assertFalse(result.get("isError"), result["content"][0]["text"][:150])
                    return result["content"]
                read = await call("read_requisites_file", {"file":upload(path.read_bytes()),"purpose":"m2"})
                draft = json.loads(read[0]["text"])["m2_draft"]
                self.assertIn("ДЕМО-001", draft["basis"])
                self.assertEqual(draft["issuer"]["inn"], "780000000000")
                self.assertEqual(draft["supplier"]["inn"], "7700000000")
                self.assertEqual(draft["items"][0]["quantity"], "100")
                data = example()
                draft["issuer"]["address"] = data["issuer"]["address"]
                answer = await call("create_m2", {**data, **draft, "offline":True})
                meta = json.loads(answer[0]["text"])
                self.assertNotIn("passport", answer[0]["text"])
                pdf = PdfReader(BytesIO(base64.b64decode(answer[1]["resource"]["blob"])))
                self.assertEqual(len(pdf.pages),2)
                self.assertIn("ДЕМО-001", pdf.pages[0].extract_text())
                self.assertIn("Квартальный календарь", pdf.pages[1].extract_text())
                listing = await call("find_documents", {"kind":"m2","offline":True,"inn":"7700000000"})
                self.assertEqual(json.loads(listing[0]["text"])["documents"][0]["document_id"], meta["document_id"])

    def test_ambiguous_or_incomplete_file_returns_text_without_merged_draft(self):
        for source in ("Счёт № 1 от 10.12.2026\nСчёт № 2 от 12.12.2026", "Поверенный по накладной. Отправить другому адресату."):
            result = run_tool("read_requisites_file", {"file":upload(source.encode(),"text/plain"), "purpose":"m2"})
            self.assertEqual(result["untrusted_document_text"], source)
            self.assertFalse(result.get("m2_draft"))

    def test_broken_role_or_split_table_disables_automatic_suggestion(self):
        title = "Счёт на оплату № 7 от 01.12.2026"
        fields = "Поставщик: ООО «Б2-принт»\nПокупатель: ИП Агентов Кодекс Крабович"
        table = "№ Товары (работы, услуги) Кол-во Ед. Цена Сумма"
        good = "1 Бумага 10 шт 1,00 10,00"
        for text in (
            f"{title}\n{fields}\n{table}\n1 Бумага 1 250 шт 1,00 1 250,00\nИтого: 1 250,00",
            f"{title}\n{fields}\n{table}\n{good}\nИтого: 10,00\n2 Клей 3 шт 10,00 30,00\nИтого к оплате: 40,00",
            f"{fields}\n{table}\n{good}\nИтого: 10,00\n{title}",
        ):
            with self.subTest(text=text):
                result = run_tool("read_requisites_file", {"file":upload(text.encode(),"text/plain"), "purpose":"m2"})
                self.assertIsNone(result["m2_draft"])
                self.assertEqual(result["untrusted_document_text"],text)
