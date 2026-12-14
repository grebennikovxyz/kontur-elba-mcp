"""The browser fixture serves synthetic Elba pages locally and blocks the network."""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch
from uuid import uuid4

from playwright.sync_api import Error, Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "elba"))
import cabinet
from api import ElbaError, validate


ORG, OTHER, BILL, BUYER = (str(uuid4()) for _ in range(4))
INN = "780000000000"
LIST = "https://elba.kontur.ru/Business/Documents"
EDIT = LIST + "/DocumentEditing/EditDocument"
ROW = f"""<tr>
    <td><a href="{EDIT}?id={BILL}&amp;type=Bill">Счёт № А/0007</a></td>
    <td>14.12.2026</td>
    <td><a href="/Business/Contractors/Edit?id={BUYER}">ООО «Пример»</a>
        <span>ИНН 7700000000</span></td>
    <td>Оплатить до 28.12.2026</td>
</tr>"""


def table(rows, org=ORG):
    return f"""<table data-organization-id="{org}">
        <thead><tr><th>Документ</th><th>Дата</th><th>Контрагент</th><th>Статус</th></tr></thead>
        <tbody>{rows}</tbody></table>"""


def api_client():
    client = Mock()
    client.pages.return_value = [{"id": ORG, "inn": INN}]
    client.call.return_value = {"id": BILL, "date": "2026-12-14", "number": "А/0007"}
    return client


class CabinetSafety(unittest.TestCase):
    def test_only_an_explicit_accessible_organization(self):
        validate(cabinet.CABINET, {"organizationId": ORG})
        for args in [{}, {"organizationId": "not-a-uuid"}] + [
            {"organizationId": ORG, key: "anything"} for key in ("url", "selector", "script", "password")
        ]:
            with self.assertRaises(ElbaError):
                validate(cabinet.CABINET, args)
        with patch.object(cabinet, "sync_playwright") as launch:
            with self.assertRaises(ElbaError):
                cabinet.read_cabinet(api_client(), OTHER)
            duplicate = api_client()
            duplicate.pages.return_value.append({"id": OTHER, "inn": INN})
            with self.assertRaises(ElbaError):
                cabinet.read_cabinet(duplicate, ORG)
            launch.assert_not_called()

    def test_process_is_visible_and_has_no_inherited_secrets(self):
        chromium = Mock()
        with patch.dict(os.environ, {"ELBA_API_TOKEN": "sensitive", "DADATA_API_KEY": "hidden",
                                     "UNRELATED_PASSWORD": "secret"}):
            cabinet._launch(chromium)
        options = chromium.launch.call_args.kwargs
        self.assertFalse(options["headless"])
        self.assertFalse({"ELBA_API_TOKEN", "DADATA_API_KEY", "UNRELATED_PASSWORD"} & options["env"].keys())

    def test_error_does_not_disclose_secrets(self):
        with patch.object(cabinet, "sync_playwright", side_effect=Error("secret")):
            with self.assertRaises(ElbaError) as error:
                cabinet.read_cabinet(api_client(), ORG)
        self.assertNotIn("secret", str(error.exception))


class CabinetBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        driver = cls.enterClassContext(sync_playwright())
        try:
            cls.browser = cabinet._launch(driver.chromium, headless=True)
        except Error as error:
            if "executable doesn't exist" in str(error).lower():
                raise unittest.SkipTest("Для браузерного теста установите Chromium или Edge.") from None
            raise
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.context = self.browser.new_context(offline=True, service_workers="block")
        self.addCleanup(self.context.close)
        self.context.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8",
                                                              body=self.html))
        self.page = self.context.new_page()

    def visit(self, html, url=LIST):
        self.html = html
        self.page.goto(url)

    def test_local_form_and_read_against_simulated_home_page(self):
        self.html = table(ROW)
        wait = Page.wait_for_function

        def confirm(guide, *args, **kwargs):
            self.assertEqual(guide.url, "about:blank")
            self.assertEqual(self.context.pages[-1].url, "https://elba.kontur.ru/")
            guide.get_by_label("ИНН организации в Эльбе").fill(INN)
            guide.get_by_role("button", name="Подтвердить и прочитать список").click()
            return wait(guide, *args, timeout=2_000)

        with patch.object(Page, "wait_for_function", confirm):
            result = cabinet._interactive(api_client(), self.context, ORG, INN)
        self.assertEqual(result["documents"][0]["document_id"], BILL)

    def test_switch_during_verification_aborts_read_even_at_same_url(self):
        self.visit(table(ROW).replace(f'data-organization-id="{ORG}"', ''))
        client = api_client()

        def switched(*args, **kwargs):
            self.visit(table(ROW, OTHER))
            return client.call.return_value

        client.call.side_effect = switched
        with self.assertRaises(ElbaError):
            cabinet._read_list(client, self.page, ORG, INN, INN)

    def test_known_types_visible_rows_and_no_edits(self):
        docs = [(str(uuid4()), "Act", "act"), (str(uuid4()), "DeliveryNote", "delivery_note"),
                (str(uuid4()), "UniversalTransferDocument", "upd")]
        others = "".join(f'<div role="row"><a href="{EDIT}?type={kind}&id={uid}">'
                         f'№ 0{i}-Д от 2026-12-01</a></div>' for i, (uid, kind, _) in enumerate(docs))
        hidden = ROW.replace(BILL, OTHER).replace("<tr>", "<tr style='display:none'>")
        self.visit(table(ROW + hidden + ROW) + others, LIST + "?organizationId=" + ORG)
        before = self.page.content()
        client = api_client()
        result = cabinet._read_list(client, self.page, ORG, INN, INN)
        self.assertEqual(result, {"organizationId": ORG, "documents": [
            {"kind": "bill", "document_id": BILL, "number": "А/0007", "date": "2026-12-14",
             "contractor_id": BUYER, "name": "ООО «Пример»", "inn": "7700000000"},
            *[{"kind": kind, "document_id": uid, "number": f"0{i}-Д", "date": "2026-12-01"}
              for i, (uid, _, kind) in enumerate(docs)]
        ]})
        self.assertEqual(self.page.content(), before)
        client.call.assert_not_called()

    def test_confirmed_inn_alone_or_another_rows_marker_is_insufficient(self):
        client = api_client()
        for kind in ("Act", "DeliveryNote", "UniversalTransferDocument"):
            link = f'<a href="{EDIT}?type={kind}&id={OTHER}">№ 7 от 1.2.2026</a>'
            for prefix in ("", table(ROW), f'<div role="row" aria-selected="true" data-organization-id="{ORG}">Строка</div>'):
                self.visit(prefix + link)
                with self.assertRaises(ElbaError):
                    cabinet._read_list(client, self.page, ORG, INN, INN)
        client.call.assert_not_called()

    def test_verify_every_unbound_bill_without_trusting_an_adjacent_row(self):
        bill = f'<a href="{EDIT}?type=Bill&id={BILL}">Счёт № А/0007 от 14.12.2026</a>'
        self.visit(bill + bill.replace(BILL, OTHER))
        client = api_client()
        with self.assertRaises(ElbaError):
            cabinet._read_list(client, self.page, ORG, INN, INN)
        self.assertEqual(client.call.call_args_list, [
            call("get_bills", organizationId=ORG, billId=BILL),
            call("get_bills", organizationId=ORG, billId=OTHER)])
        client.call.side_effect = [dict(client.call.return_value, id=uid) for uid in (BILL, OTHER)]
        self.assertEqual(len(cabinet._read_list(client, self.page, ORG, INN, INN)["documents"]), 2)

    def test_scoped_act_preserves_number_with_spaces(self):
        link = f'<a href="{EDIT}?type=Act&id={BILL}">Акт № Б 343 от 1.2.2026</a>'
        client = api_client()
        for html in (
            f'<header data-current-organization-inn="{INN}">Выбрано</header>' + link,
            f'<div data-organization-id="{ORG}">{link}</div>',
            link.replace("type=Act", f"type=Act&organizationId={ORG}"),
        ):
            self.visit(html)
            actual = cabinet._read_list(client, self.page, ORG, INN, INN)
            self.assertEqual(actual["documents"], [
                {"kind": "act", "document_id": BILL, "number": "Б 343", "date": "2026-02-01"}])
        client.call.assert_not_called()

    def test_payment_deadline_is_not_the_issue_date(self):
        client = api_client()
        for row in (ROW.replace('14.12.2026', ''), ROW.replace('14.12.2026', 'Оплатить до 14.12.2026'),
                    ROW.replace('14.12.2026', '').replace('А/0007', 'А/0007 оплатить до 14.12.2026')):
            self.visit(table(row))
            with self.assertRaises(ElbaError):
                cabinet._read_list(client, self.page, ORG, INN, INN)
        client.call.assert_not_called()

    def test_wrong_org_in_form_dom_url_or_bill_blocks_everything(self):
        self.visit(table(ROW).replace(f'data-organization-id="{ORG}"', ''))
        for entered in ("", "770000000000"):
            with self.assertRaises(ElbaError):
                cabinet._read_list(api_client(), self.page, ORG, INN, entered)
        bad = api_client()
        bad.call.return_value["id"] = OTHER
        with self.assertRaises(ElbaError):
            cabinet._read_list(bad, self.page, ORG, INN, INN)
        for html, url in [
            (table(ROW, OTHER), LIST),
            (table(ROW), LIST + "?organizationId=" + OTHER),
            (table(ROW), LIST + "#/Documents?organizationId=" + OTHER),
            (table(ROW.replace("type=Bill", f"type=Bill&organizationId={OTHER}")), LIST),
            (f'<header data-current-organization-id="{OTHER}">Выбрано</header>' + table(ROW), LIST),
            ('<header data-organization-inn="7700000000">Выбрано</header>' + table(ROW), LIST),
        ]:
            self.visit(html, url)
            with self.assertRaises(ElbaError):
                cabinet._read_list(api_client(), self.page, ORG, INN, INN)

    def test_origin_and_shape_are_checked_before_any_api_read(self):
        client = api_client()
        for url in ("https://elba.kontur.ru.example.org", "http://elba.kontur.ru",
                    "https://elba.kontur.ru:444", "https://example.org/?elba.kontur.ru"):
            self.visit(f"<h1>{LIST}</h1>" + table(ROW), url)
            with self.assertRaises(ElbaError):
                cabinet._read_list(client, self.page, ORG, INN, INN)
        for data in ["<p>Нет данных</p>", ROW.replace(BILL, "broken"),
                     ROW.replace("14.12", "31.02"), ROW.replace("№ А/0007", ""),
                     ROW.replace("elba.kontur.ru", "example.org"), ROW.replace("type=Bill", "type=Bill&type=Act"),
                     ROW + ROW.replace("А/0007", "А/0008")]:
            self.visit(table(data))
            with self.assertRaises(ElbaError):
                cabinet._read_list(client, self.page, ORG, INN, INN)
        client.call.assert_not_called()

    def test_alternate_visible_document_format(self):
        self.visit(f'<div class="document-row" data-organization-id="{ORG}"><a href="{EDIT}?type=Act&id={BILL}">'
                   f'Акт 15-А от 9 декабря 2026</a></div>')
        result = cabinet._read_list(api_client(), self.page, ORG, INN, INN)
        self.assertEqual(result["documents"][0]["number"], "15-А")
        self.assertEqual(result["documents"][0]["date"], "2026-12-09")
