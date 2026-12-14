import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "elba"))
from api import ElbaError, HttpError, ID, validate
from parties import RESOLVE_PARTY, resolve_party, setup_dadata
from workflow import ChooseContractor, contractor


ORG, PARTY = str(uuid4()), str(uuid4())
NAME = 'ООО «Пример»'
INN, KPP = "7700000000", "770001001"
CARD = {"name": NAME, "inn": INN, "kpp": KPP}


def suggestion(**updates):
    return {"value": NAME, "data": {
        "name": {"full_with_opf": NAME, "short_with_opf": "Пример"},
        "inn": INN, "kpp": KPP, "address": {"value": "Тестовая улица, 1"},
        "state": {"status": "ACTIVE"}, "phones": ["private"], **updates}}


class Parties(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=temp, DADATA_API_KEY="example-token"))
        self.elba = Mock(key="example-elba-key")
        self.elba.search.return_value = []
        self.elba.call.return_value = {"id": PARTY}
        self.https = self.enterContext(patch("http.client.HTTPSConnection"))
        self.conn = self.https.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.reply(suggestion())

    def reply(self, *rows):
        self.response.read.return_value = json.dumps({"suggestions": rows}).encode()

    def test_setup_is_local_and_has_no_secret(self):
        configured = setup_dadata()
        self.assertTrue(configured["configured"])
        self.assertNotIn("example-token", str(configured))
        del os.environ["DADATA_API_KEY"]
        setup = setup_dadata()
        self.assertFalse(setup["configured"])
        self.assertIn("DADATA_API_KEY", setup["instruction"])
        self.assertEqual(setup["links"][0]["url"], "https://dadata.ru/")
        self.assertIn("Подключиться", setup["instruction"])
        self.assertEqual(setup["links"][1]["url"], "https://dadata.ru/profile/#info")
        self.https.assert_not_called()

    def test_elba_only_disables_dadata_for_search_and_creation(self):
        args = {"organizationId": ORG, "card": CARD, "allow_dadata": False}
        validate(RESOLVE_PARTY, args)
        self.assertEqual(resolve_party(self.elba, **args)["status"], "not_found")
        self.assertEqual(contractor(self.elba, ORG, CARD, allow_dadata=False)["id"], PARTY)
        self.elba.call.assert_called_once_with("create_contractors", organizationId=ORG, body=CARD)
        self.https.assert_not_called()

    def test_no_elba_credential_is_accepted_as_a_dadata_key(self):
        os.environ["DADATA_API_KEY"] = self.elba.key
        with self.assertRaises(ElbaError):
            contractor(self.elba, ORG, CARD)
        self.https.assert_not_called()
        self.elba.call.assert_not_called()

    def test_choice_after_enrichment_restarts_directly_from_the_known_inn(self):
        second_id = str(uuid4())
        cards = [dict(CARD, id=PARTY), dict(CARD, id=second_id)]
        self.elba.search.side_effect = [[], cards, cards]
        with self.assertRaises(ChooseContractor) as choice:
            contractor(self.elba, ORG, {"name": NAME, "contacts": [{"emails": ["secret@example.test"]}]})
        retry = choice.exception.choice
        self.assertEqual(retry["retry_card"]["inn"], INN)
        self.assertNotIn("secret@example.test", str(retry))
        self.assertEqual(contractor(self.elba, ORG, retry["retry_card"], second_id)["id"], second_id)
        self.https.assert_called_once()
        self.elba.call.assert_not_called()

    def test_invalid_elba_response_fails_closed(self):
        for row in (dict(CARD, id=PARTY, name=1), dict(CARD, id=PARTY, address={1: 2})):
            self.elba.search.return_value = [row]
            with self.subTest(row=row), self.assertRaises(ElbaError):
                contractor(self.elba, ORG, CARD)
        self.https.assert_not_called()
        self.elba.call.assert_not_called()

    def test_search_rejects_missing_or_invalid_identifiers_before_network(self):
        validate(RESOLVE_PARTY, {"organizationId": ORG, "card": {"inn": INN}})
        for card in ({}, {"name": "  "}, {"inn": "x" * 10}, {"inn": INN, "kpp": "x" * 9},
                     {"inn": INN, "passport": "test"}):
            with self.subTest(card=card), self.assertRaises(ElbaError):
                resolve_party(self.elba, ORG, card)
        self.elba.search.assert_not_called()
        self.https.assert_not_called()

    def test_elba_first_by_inn_only_and_no_dadata_for_matches_or_conflicts(self):
        self.elba.search.return_value = [dict(CARD, id=PARTY, address="Из Эльбы", extra=True)]
        found = resolve_party(self.elba, ORG, {"inn": INN})
        self.assertEqual((found["source"], found["id"]), ("elba", PARTY))
        self.assertEqual(found["card"], dict(CARD, address="Из Эльбы"))
        self.elba.search.assert_called_once_with(ORG, {"inn": INN})
        for fields in ({"name": "Другой"}, {"kpp": "770001002"}, {"address": "Другой адрес"}):
            with self.subTest(fields=fields), self.assertRaises(ChooseContractor):
                contractor(self.elba, ORG, dict(CARD, **fields))
        self.https.assert_not_called()
        self.elba.call.assert_not_called()

    def test_failed_or_incomplete_search_cannot_trigger_fallback(self):
        def pages():
            yield dict(CARD, id=PARTY)
            raise HttpError(503)
        self.elba.search.return_value = pages()
        with self.assertRaises(HttpError):
            contractor(self.elba, ORG, CARD)
        self.https.assert_not_called()
        self.elba.call.assert_not_called()

    def test_empty_elba_sends_only_inn_kpp_and_separate_token(self):
        card = dict(CARD, contacts=[{"emails": ["secret@example.test"]}], postAddress="Склад")
        found = resolve_party(self.elba, ORG, card)
        self.assertEqual((found["source"], found["status"]), ("dadata", "resolved"))
        self.assertNotIn("id", found)
        self.assertEqual(found["card"], dict(card, shortName="Пример", address="Тестовая улица, 1"))
        self.assertEqual(self.https.call_args.args[0], "suggestions.dadata.ru")
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/suggestions/api/4_1/rs/findById/party"))
        self.assertEqual(json.loads(body), {"query": INN, "kpp": KPP})
        self.assertEqual(headers["Authorization"], "Token example-token")
        self.assertNotIn("X-Kontur-ApiKey", headers)
        self.assertNotIn(self.elba.key, str(self.conn.request.call_args))
        self.assertGreater(self.response.read.call_args.args[0], 0)
        self.conn.close.assert_called_once()
        self.elba.call.assert_not_called()

    def test_name_enrichment_rechecks_elba_by_inn_and_finds_existing_card(self):
        self.elba.search.side_effect = [[], [dict(CARD, id=PARTY)]]
        found = contractor(self.elba, ORG, {"name": NAME})
        self.assertEqual((found["source"], found["id"]), ("found", PARTY))
        self.assertEqual(self.elba.search.call_args_list, [call(ORG, {"name": NAME}), call(ORG, {"inn": INN})])
        _, path, body, _ = self.conn.request.call_args.args
        self.assertTrue(path.endswith("/suggest/party"))
        self.assertEqual(json.loads(body), {"query": NAME})
        self.elba.call.assert_not_called()

    def test_failed_recheck_does_not_create(self):
        self.elba.search.side_effect = [[], HttpError(403)]
        with self.assertRaises(HttpError):
            contractor(self.elba, ORG, {"name": NAME})
        self.elba.call.assert_not_called()

    def test_branch_choice_is_revalidated_and_creates_once(self):
        second = suggestion(kpp="770001002")
        self.reply(suggestion(), second)
        card = {"name": NAME, "inn": INN}
        with self.assertRaises(ChooseContractor) as prompt:
            contractor(self.elba, ORG, card)
        choice = prompt.exception.choice
        self.assertEqual(choice["organizationId"], ORG)
        answers = choice["pages"][0]["answers"]
        selected = next(value["value"] for key, value in answers.items() if "770001002" in key)
        validate(ID, selected)
        self.elba.call.assert_not_called()
        self.reply(suggestion())
        with self.assertRaises(ElbaError):
            contractor(self.elba, ORG, card, selected)
        self.elba.call.assert_not_called()
        self.reply(second, suggestion())
        with self.assertRaises(ElbaError):
            contractor(self.elba, str(uuid4()), card, selected)
        self.elba.call.assert_not_called()
        result = contractor(self.elba, ORG, card, selected)
        self.assertEqual((result["source"], result["id"]), ("creation_receipt", PARTY))
        self.assertEqual(result["card"]["kpp"], "770001002")
        self.elba.search.return_value = [dict(result["card"], id=PARTY)]
        self.assertEqual(contractor(self.elba, ORG, card, selected)["id"], PARTY)
        self.elba.call.assert_called_once_with("create_contractors", organizationId=ORG, body=result["card"])

    def test_dadata_name_conflict_requires_explicit_selection(self):
        card = dict(CARD, name="Другое имя")
        with self.assertRaises(ChooseContractor) as choice:
            contractor(self.elba, ORG, card)
        self.elba.call.assert_not_called()
        answers = choice.exception.choice["pages"][0]["answers"]
        self.assertEqual(answers["Отмена"], {"cancel": True})
        selected = next(a["value"] for a in answers.values() if "value" in a)
        result = resolve_party(self.elba, ORG, card, selected)
        self.assertEqual(result["card"]["name"], NAME)
        self.elba.call.assert_not_called()

    def test_dadata_choice_does_not_silently_pick_one_of_two_elba_ids(self):
        card = {"name": "Другое имя", "inn": INN}
        with self.assertRaises(ChooseContractor) as prompt:
            resolve_party(self.elba, ORG, card)
        answers = prompt.exception.choice["pages"][0]["answers"]
        selected = next(a["value"] for a in answers.values() if "value" in a)
        resolved = resolve_party(self.elba, ORG, card, selected)
        other = str(uuid4())
        self.elba.search.return_value = [dict(resolved["card"], id=i) for i in (PARTY, other)]
        with self.assertRaises(ChooseContractor) as repeated:
            contractor(self.elba, ORG, card, selected)
        self.assertEqual(repeated.exception.choice["source"], "elba")
        self.assertEqual(contractor(self.elba, ORG, card, other)["id"], other)
        self.elba.call.assert_not_called()

    def test_conflicting_ogrn_visible_in_both_sides_of_the_choice(self):
        self.reply(suggestion(ogrn="1000000000001"))
        with self.assertRaises(ChooseContractor) as prompt:
            contractor(self.elba, ORG, dict(CARD, ogrn="1000000000002"))
        question = prompt.exception.choice["pages"][0]["clarify"]["questions"][0]["question"]
        self.assertIn("1000000000001", question)
        self.assertIn("1000000000002", question)
        self.elba.call.assert_not_called()

    def test_no_key_and_no_match_are_distinct_and_preserve_local_input(self):
        self.reply()
        empty = resolve_party(self.elba, ORG, CARD)
        self.assertEqual(empty["status"], "not_found")
        self.assertEqual(empty["card"], CARD)
        del os.environ["DADATA_API_KEY"]
        missing = resolve_party(self.elba, ORG, {"inn": INN})
        self.assertEqual(missing["status"], "setup_required")
        self.assertEqual(missing["card"], {"inn": INN})
        self.elba.call.assert_not_called()
        for card in (CARD, {"name": "Другой покупатель"}):
            self.assertEqual(contractor(self.elba, ORG, card)["id"], PARTY)
            self.assertEqual(self.elba.call.call_args.kwargs["body"], card)
        self.assertEqual(self.elba.call.call_count, 2)
        self.https.assert_called_once()

    def test_dadata_failures_never_leak_or_create(self):
        for status, raw in [(302, b""), (401, b"example-token"), (429, b""), (503, b""),
                            (200, b"x" * 8_000_001), (200, b"example-token"), (200, b"{}"),
                            (200, b'{"suggestions":[null]}'), (200, b'{"suggestions":[{"data":{}}]}')]:
            self.response.status, self.response.read.return_value = status, raw
            with self.subTest(status=status, size=len(raw)), self.assertRaises(ElbaError) as caught:
                contractor(self.elba, ORG, CARD)
            self.assertNotIn("example-token", str(caught.exception))
        self.assertEqual(self.https.call_count, 9)
        self.conn.request.side_effect = OSError("example-token")
        with self.assertRaises(ElbaError) as caught:
            contractor(self.elba, ORG, CARD)
        self.assertNotIn("example-token", str(caught.exception))
        self.elba.call.assert_not_called()

    def test_inactive_or_wrong_inn_is_not_an_empty_search(self):
        for row in (suggestion(state={}), suggestion(state={"status": "LIQUIDATED"}), suggestion(inn="7700000001")):
            self.reply(row)
            with self.assertRaises(ElbaError):
                contractor(self.elba, ORG, CARD)
        self.elba.call.assert_not_called()

    def test_duplicate_receipt_rechecks_elba_without_another_dadata_call(self):
        self.elba.search.side_effect = [[], [dict(CARD, id=PARTY)]]
        self.elba.call.side_effect = HttpError(409)
        self.assertEqual(contractor(self.elba, ORG, CARD)["id"], PARTY)
        self.https.assert_called_once()
        self.elba.call.assert_called_once()
