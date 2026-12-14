"""Read-only contractor resolution in Elba, then optionally DaData."""
from contextlib import closing
import http.client
import json
import os
import re
from uuid import UUID

from api import ElbaError, ID, MODELS, expand, obj, validate
from choices import menu, party_options, short
from ledger import digest


CARD = expand(MODELS["CreateContractorRequest"])
QUERY = {**CARD, "required": [], "anyOf": [{"required": ["name"]}, {"required": ["inn"]}]}
RESOLVE_PARTY = obj({"organizationId": ID, "card": QUERY, "selected_contractor_id": ID,
                     "allow_dadata": {"type": "boolean", "default": True,
                                      "description": "Передайте false для поиска только в Эльбе."}},
                    ["organizationId", "card"])
MAX_RESPONSE = 2_000_000


def setup_dadata():
    configured = bool(os.environ.get("DADATA_API_KEY", "").strip())
    instruction = (
        "Переменная DADATA_API_KEY задана. Доступ проверяется при первом поиске через DaData."
        if configured else
        "На главной странице DaData нажмите «Подключиться», зарегистрируйтесь и подтвердите почту. "
        "Откройте личный кабинет и скопируйте ключ API "
        "для подсказок. Сохраните его локально в переменной DADATA_API_KEY окружения процесса MCP. "
        "Перезапустите подключение и снова вызовите setup_dadata. Секретный ключ не нужен. "
        "Не отправляйте ключи в чат.")
    return {"configured": configured, "status": "configured" if configured else "action_required",
            "instruction": instruction,
            "links": [{"label": "Регистрация", "url": "https://dadata.ru/"},
                      {"label": "Ключ API в личном кабинете", "url": "https://dadata.ru/profile/#info"}]}


def normal(value):
    return " ".join((value or "").casefold().replace("«", '"').replace("»", '"').split())


def _check_card(card):
    validate(QUERY, card)
    if ("name" in card and not normal(card["name"])) or not (card.get("name") or card.get("inn")):
        raise ElbaError("Укажите название или ИНН контрагента.")
    inn, kpp = card.get("inn"), card.get("kpp")
    if inn and not re.fullmatch(r"[0-9]{10}|[0-9]{12}", inn):
        raise ElbaError("В ИНН должно быть 10 или 12 цифр.")
    if kpp and not re.fullmatch(r"[0-9]{4}[0-9A-Z]{2}[0-9]{3}", kpp):
        raise ElbaError("Проверьте КПП.")


class ChooseContractor(ElbaError):
    def __init__(self, org, card, rows, source="elba"):
        super().__init__("Уточните, какую карточку контрагента использовать.")
        labels = {"name": "", "inn": "ИНН ", "kpp": "КПП ", "address": "", "ogrn": "ОГРН ", "okpo": "ОКПО "}
        supplied = " · ".join(label + short(card[k], 80) for k, label in labels.items() if card.get(k))
        origin = "Эльбы" if source == "elba" else "DaData"
        question = f"В поручении указано «{supplied}». Какую карточку из {origin} использовать?"
        options = []
        for row, (value, title, detail) in zip(rows, party_options(rows)):
            for key in ("ogrn", "okpo"):
                if card.get(key) and row.get(key):
                    detail += " · " + labels[key] + short(row[key], 16)
            options.append((value, title, detail))
        self.choice = dict(menu("contractor", question, options), organizationId=org, source=source)


def _option_id(org, card, row):
    # Bind each suggestion to its query and content, not its position in a mutable result list.
    fields = [row.get(key) for key in ("name", "shortName", "inn", "kpp", "address", "ogrn", "okpo")]
    return str(UUID(digest(["dadata", org, card, fields])[:32], version=5))


def _same_name(card, row):
    return normal(card.get("name")) in (normal(row.get("name")), normal(row.get("shortName")))


def _conflict(card, row):
    if card.get("name") and not _same_name(card, row):
        return True
    if card.get("kpp") and row.get("kpp") != card["kpp"]:
        return True
    return any(card.get(k) and row.get(k) and normal(card[k]) != normal(row[k])
               for k in ("address", "ogrn", "okpo"))


def _pick(org, card, rows, selected, source):
    if card.get("inn"):
        rows = [r for r in rows if r.get("inn") == card["inn"]]
        if not rows:
            raise ElbaError("Поиск вернул другой ИНН. Проверьте реквизиты.")
    elif source == "elba":
        rows = [r for r in rows if _same_name(card, r)] or rows
    if card.get("kpp"):
        rows = [r for r in rows if r.get("kpp") == card["kpp"]] or rows
    if selected:
        matches = [r for r in rows if r["id"] == selected]
        if not matches and source == "elba":
            # On retry a selected DaData suggestion may already exist in Elba.
            matches = [r for r in rows if _option_id(org, card, r) == selected]
        if not matches:
            raise ElbaError("Выбранная карточка больше не соответствует реквизитам. Обновите поиск.")
        if len(matches) > 1:
            raise ChooseContractor(org, card, matches, source)
        return matches[0]
    if len(rows) != 1 or _conflict(card, rows[0]):
        raise ChooseContractor(org, card, rows, source)
    return rows[0]


def find_elba(client, org, card, selected=None):
    filters = {"inn": card["inn"]} if card.get("inn") else {"name": card["name"]}
    # Consume all pages, including delayed search results, before deciding the search is empty.
    found = {}
    for row in client.search(org, filters):
        if not isinstance(row, dict) or not row.get("id") or not row.get("name"):
            raise ElbaError("Эльба вернула неполную карточку. Обновите поиск.")
        fields = {k: row[k] for k in CARD["properties"] if k != "contacts" and row.get(k) is not None}
        validate(ID, row["id"])
        _check_card(fields)
        found[row["id"]] = dict(fields, id=row["id"])
    if not found:
        return None
    row = _pick(org, card, list(found.values()), selected, "elba")
    identifier = row.pop("id")
    return {"status": "resolved", "source": "elba", "organizationId": org, "id": identifier, "card": row}


def _suggestions(card, key):
    inn = card.get("inn")
    method = "findById" if inn else "suggest"
    query = {"query": inn or card["name"]}
    if inn and card.get("kpp"):
        query["kpp"] = card["kpp"]
    headers = {"Authorization": "Token " + key, "Content-Type": "application/json", "Accept": "application/json"}
    try:
        with closing(http.client.HTTPSConnection("suggestions.dadata.ru", timeout=10)) as conn:
            conn.request("POST", f"/suggestions/api/4_1/rs/{method}/party",
                         json.dumps(query, ensure_ascii=False).encode(), headers)
            response = conn.getresponse()
            if response.status != 200:
                raise ElbaError(f"DaData вернула HTTP {response.status}. Проверьте доступ через setup_dadata.")
            raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise ElbaError("Ответ DaData слишком велик. Уточните ИНН и КПП.")
        result = json.loads(raw)
        if not isinstance(result, dict) or not isinstance(result.get("suggestions"), list):
            raise ElbaError("Неполный ответ DaData. Повторите поиск.")
        return result["suggestions"]
    except ElbaError:
        raise
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise ElbaError("Не удалось получить полный ответ DaData.") from None


def _dadata_cards(org, card, suggestions):
    rows = {}
    try:
        for suggestion in suggestions:
            data = suggestion["data"]
            if (data.get("state") or {}).get("status") != "ACTIVE":
                continue
            names, address = data.get("name") or {}, data.get("address") or {}
            row = {"name": names.get("full_with_opf") or suggestion.get("value"),
                   "shortName": names.get("short_with_opf"),
                   "address": address.get("unrestricted_value") or address.get("value"),
                   **{k: data.get(k) for k in ("inn", "kpp", "ogrn", "okpo")}}
            row = {k: v for k, v in row.items() if v is not None}
            if not row.get("inn") or not row.get("name"):
                raise ValueError()
            _check_card(row)
            option = _option_id(org, card, row)
            rows[option] = dict(row, id=option)
    except (KeyError, ValueError, TypeError, AttributeError):
        raise ElbaError("DaData вернула некорректную карточку. Проверьте реквизиты.") from None
    if suggestions and not rows:
        raise ElbaError("В ответе DaData нет действующих организаций. Проверьте реквизиты.")
    return list(rows.values())


def resolve_party(client, organizationId, card, selected_contractor_id=None, *, allow_dadata=True):
    """No remote writes. A DaData button value is never returned as an Elba id."""
    _check_card(card)
    selected = selected_contractor_id
    existing = find_elba(client, organizationId, card, selected)
    if existing:
        return existing
    key = os.environ.get("DADATA_API_KEY", "").strip() if allow_dadata else ""
    if key and (key == getattr(client, "key", None) or not re.fullmatch(r"[!-~]+", key)):
        raise ElbaError("Проверьте отдельный ключ DaData через setup_dadata.")
    rows = _dadata_cards(organizationId, card, _suggestions(card, key)) if key else []
    if not rows:
        if selected:
            raise ElbaError("Выбранная карточка больше недоступна. Обновите поиск.")
        result = {"organizationId": organizationId, "source": "input", "card": dict(card)}
        if allow_dadata and not key:
            return {**result, "status": "setup_required", "setup": setup_dadata()}
        return {**result, "status": "not_found"}
    row = _pick(organizationId, card, rows, selected, "dadata")
    enriched = {**card, **{k: v for k, v in row.items() if k != "id"}}
    if not card.get("inn"):
        # A spelling variant can miss an existing Elba record. Recheck the newly learned INN.
        try:
            existing = find_elba(client, organizationId, enriched)
        except ChooseContractor as error:
            error.choice["retry_card"] = {k: v for k, v in enriched.items() if k != "contacts"}
            raise
        if existing:
            return existing
    return {"status": "resolved", "source": "dadata", "organizationId": organizationId, "card": enriched}
