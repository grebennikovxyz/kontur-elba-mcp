"""Read a user-selected page of Elba document links in an ephemeral browser."""
import os
import re
import sys
from datetime import date
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

from playwright.sync_api import Error, TimeoutError, sync_playwright

from api import ID, ElbaError, obj, validate

CABINET = obj({"organizationId": ID}, ["organizationId"])
_HOME = "https://elba.kontur.ru/"
_EDIT = "/business/documents/documentediting/editdocument"
_TYPES = {"bill": "bill", "act": "act", "deliverynote": "delivery_note",
          "universaltransferdocument": "upd", "upd": "upd"}
_MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
_DATE = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4}|\d{1,2}\s+(?:"
                   + "|".join(_MONTHS) + r")\s+\d{4})\b")
_WRONG_ORG = "Не удалось подтвердить организацию. Проверьте выбранную в Эльбе организацию и её ИНН."
_BAD_LIST = ("Не удалось прочитать список. Откройте в Эльбе раздел «Документы» со ссылками, "
             "номерами и датами. Проверьте фильтры и повторите импорт.")

# This form lives in a separate, local about:blank tab. No script, widget or
# credentials are inserted into Elba's pages. Only a manual submit confirms.
_GUIDE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy"
 content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; form-action 'none'">
<title>Импорт документов Эльбы</title>
<style>
body{font:18px/1.55 system-ui;max-width:38rem;margin:7vh auto;padding:1.5rem;color:#183450}
h1{font-size:1.65rem}li{margin:.7em 0}input,button{padding:.7rem;font:inherit;border-radius:.4rem}
input{display:block;margin:.4rem 0 1rem;border:1px solid #658299}
button{color:white;background:#1458ae;border:0;cursor:pointer}
</style>
<h1>Импорт документов Эльбы</h1>
<ol><li>Во второй вкладке войдите в Эльбу и выберите организацию.
<li>Откройте «Документы» и настройте фильтры. Дождитесь загрузки списка.
<li>Вернитесь сюда и введите ИНН выбранной организации. Проверьте, что это ваша организация.</ol>
<form onsubmit="event.preventDefault(); if(event.isTrusted) this.dataset.inn = this.elements.inn.value">
<label>ИНН организации в Эльбе<input name="inn" inputmode="numeric" required
 autocomplete="off" maxlength="12" pattern="[0-9]{10}([0-9]{2})?"></label>
<button>Подтвердить и прочитать список</button></form>
<p>В локальный журнал попадут документы с открытой страницы. В Эльбе ничего не изменится.
Для отмены закройте окно. Время ожидания — 5 минут.</p></html>"""

# Read a single DOM snapshot to avoid mixing rows across a re-render. Use
# visible cells and links only, never page HTML, input values, cookies or storage.
_SNAPSHOT = r"""() => {
    if (location.origin !== 'https://elba.kontur.ru') return null;
    const visible = el => el.getClientRects().length &&
        el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
    const text = el => el?.innerText?.trim().slice(0, 500) || '';
    const links = [...document.querySelectorAll('a[href]')].filter(a =>
        /\/documentediting\/editdocument\/?$/i.test(a.pathname) && visible(a));
    if (links.length > 500) return null;
    const page = {orgs: [], inns: []};
    function checkScope(el, scope) {
        for (const key of ['organization', 'currentOrganization', 'selectedOrganization']) {
            if (el.dataset[key+'Id'] != null) scope.orgs.push(el.dataset[key+'Id']);
            if (el.dataset[key+'Inn'] != null) scope.inns.push(el.dataset[key+'Inn']);
        }
    }
    const rowSelector = 'tr,[role=row],li,[data-document-id],[class*="document-row" i]';
    document.querySelectorAll('body,header,' +
        '[data-current-organization-id],[data-selected-organization-id],' +
        '[data-current-organization-inn],[data-selected-organization-inn]').forEach(el => {
            if (visible(el) && !el.closest(rowSelector)) checkScope(el, page);
        });
    const rows = links.map(a => {
        const row = a.closest(rowSelector) || a;
        const scope = {orgs: [], inns: []};
        for (let el = a; el; el = el.parentElement) checkScope(el, scope);
        const headers = row.closest('table,[role=grid]')?.querySelectorAll('thead th,[role=columnheader]');
        const cells = [...row.querySelectorAll('td,[role=cell],[role=gridcell]')];
        const field = pattern => cells.find((cell, i) => visible(cell) &&
            pattern.test(cell.dataset.field || cell.dataset.column || text(headers?.[i])));
        const party = [...row.querySelectorAll('a[href]')].find(el =>
            /^\/business\/contractors?(\/|$)/i.test(el.pathname) && visible(el));
        return {scope, href:a.href, title:text(a), row:text(row),
            date:text(field(/^(дата( документа)?|date)$/i)),
            number:text(field(/^(номер( документа)?|№|number)$/i)),
            name:text(party || field(/^(контрагент|покупатель|поставщик|contractor)$/i)),
            inn:text(field(/^(инн( контрагента)?|inn)$/i)),
            contractor:party?.href, contractor_id:row.dataset.contractorId || party?.dataset.contractorId};
    });
    return {page, rows};
}"""


def _launch(chromium, *, headless=False):
    # Never let the browser inherit the MCP server's entire environment.
    keep = {"PATH", "LANG", "HOME", "TMP", "TEMP", "TMPDIR", "SYSTEMROOT", "WINDIR",
            "USERPROFILE", "LOCALAPPDATA", "APPDATA", "DISPLAY", "WAYLAND_DISPLAY",
            "XDG_RUNTIME_DIR", "XAUTHORITY"}
    env = {name: os.environ[name] for name in keep if name in os.environ}
    options = dict(headless=headless, env=env, chromium_sandbox=True)
    if sys.platform == "win32":
        try:
            return chromium.launch(channel="msedge", **options)
        except Error:
            pass
    return chromium.launch(**options)


def _url(url, org):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "elba.kontur.ru":
        raise ElbaError("Откройте документы только на https://elba.kontur.ru/ и повторите импорт.")
    params, bound = {}, False
    query = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=64)
    fragment = parse_qsl(parsed.fragment.split("?")[-1], keep_blank_values=True, max_num_fields=64)
    for key, value in query + fragment:
        key = key.lower()
        if key in ("organizationid", "orgid", "companyid"):
            if value.lower() != org:
                raise ElbaError(_WRONG_ORG)
            bound = True
    for key, value in query:
        key = key.lower()
        if key in ("id", "type", "contractorid"):
            if key in params:
                raise ElbaError(_BAD_LIST)
            params[key] = value
    return parsed.path.lower().rstrip("/"), params, bound


def _bound(scope, org, inn):
    if any(value.lower() != org for value in scope["orgs"]) or any(i != inn for i in scope["inns"]):
        raise ElbaError(_WRONG_ORG)
    return bool(scope["orgs"] or scope["inns"])


def _uuid(value):
    uid = UUID(value)
    if not uid.int or str(uid) != value.lower():
        raise ElbaError(_BAD_LIST)
    return str(uid)


def _date(row):
    # A status cell may contain the only date on the row (payment deadline).
    value = row["date"].lower()
    if not value:
        parts = re.split(r"\s+от\s+", row["title"].lower())
        if len(parts) != 2:
            raise ElbaError(_BAD_LIST)
        value = parts[1]
    if not _DATE.fullmatch(value):
        raise ElbaError(_BAD_LIST)
    if "-" in value:
        return date.fromisoformat(value).isoformat()
    day, month, year = value.replace(".", " ").split()
    index = int(month) if month.isdigit() else _MONTHS.index(month) + 1
    return date(int(year), index, int(day)).isoformat()


def _number(row):
    number = row["number"].lstrip("№# ").strip()
    if not number:
        title = re.split(r"\s+от\s+", row["title"], maxsplit=1, flags=re.I)[0]
        if re.search(r"[№#]", title):
            number = re.split(r"[№#]", title, maxsplit=1)[1].strip()
        elif re.search(r"\d", title):
            number = re.sub(r"^(?:сч[её]т|акт|накладная|упд)\s+", "", title, flags=re.I)
    number = " ".join(number.split())
    if not re.fullmatch(r"[\w][\w ./-]{0,79}", number):
        raise ElbaError(_BAD_LIST)
    return number


def _document(row, org, params):
    kind = _TYPES.get(params["type"].lower())
    if not kind:
        return None
    result = {"kind": kind, "document_id": _uuid(params["id"]),
              "date": _date(row), "number": _number(row)}
    ids = {row.get("contractor_id"), params.get("contractorid")}
    if row.get("contractor"):
        _, party, _ = _url(row["contractor"], org)
        ids.update((party.get("id"), party.get("contractorid")))
    ids = {_uuid(value) for value in ids if value}
    if len(ids) > 1:
        raise ElbaError(_BAD_LIST)
    if ids:
        result["contractor_id"] = ids.pop()
    inn = re.search(r"(?<!\w)ИНН\s*[:№]?\s*([0-9]{10}(?:[0-9]{2})?)\b", row["row"], re.I)
    value = row["inn"] or (inn.group(1) if inn else "")
    if re.fullmatch(r"[0-9]{10}(?:[0-9]{2})?", value):
        result["inn"] = value
    name = re.split(r"(?<!\w)ИНН\b", row["name"], flags=re.I)[0].strip()
    if name:
        result["name"] = " ".join(name.split())
    return result


def _read_list(client, page, org, inn, entered):
    if not entered or inn != entered:
        raise ElbaError(_WRONG_ORG)
    url = page.url  # Playwright's main-frame URL, never a string supplied by page text.
    documents, unbound_bills = {}, {}
    try:
        _, _, url_bound = _url(url, org)
        data = page.evaluate(_SNAPSHOT)
        if not data or page.url != url:
            raise ElbaError(_BAD_LIST)
        page_bound = _bound(data["page"], org, inn) or url_bound
        for row in data["rows"]:
            path, params, link_bound = _url(row["href"], org)
            if path != _EDIT:
                raise ElbaError(_BAD_LIST)
            row_bound = _bound(row["scope"], org, inn)
            doc = _document(row, org, params)
            if not doc:
                continue
            if documents.setdefault(doc["document_id"], doc) != doc:
                raise ElbaError(_BAD_LIST)
            if not (page_bound or row_bound or link_bound):
                if doc["kind"] != "bill":
                    raise ElbaError("В Эльбе не видна привязка документа к организации. "
                                    "Проверьте выбранную организацию или отфильтруйте список по счетам.")
                unbound_bills[doc["document_id"]] = doc
    except ElbaError:
        raise
    except (KeyError, ValueError, TypeError, AttributeError):
        raise ElbaError(_BAD_LIST) from None
    if not documents:
        raise ElbaError(_BAD_LIST)
    # Each scoped GET proves ownership of this bill only.
    for bill in unbound_bills.values():
        actual = client.call("get_bills", organizationId=org, billId=bill["document_id"])
        if (actual.get("id", bill["document_id"]) != bill["document_id"] or actual.get("number") != bill["number"]
                or actual.get("date") != bill["date"]):
            raise ElbaError(_WRONG_ORG)
        if actual.get("contractorId"):
            if bill.setdefault("contractor_id", actual["contractorId"]) != actual["contractorId"]:
                raise ElbaError(_BAD_LIST)
    if page.url != url or page.evaluate(_SNAPSHOT) != data or page.url != url:
        raise ElbaError("Страница или организация изменилась. Дождитесь загрузки и повторите импорт.")
    return {"organizationId": org, "documents": list(documents.values())}


def _interactive(client, context, org, inn):
    guide = context.new_page()
    guide.set_content(_GUIDE)
    page = context.new_page()
    page.goto(_HOME, wait_until="commit")
    guide.bring_to_front()
    answer = guide.wait_for_function("() => document.forms[0]?.dataset.inn", timeout=300_000)
    if guide.url != "about:blank" or page.is_closed():
        raise ElbaError("Вкладки изменились. Откройте импорт заново.")
    return _read_list(client, page, org, inn, answer.json_value())


def read_cabinet(client, organizationId):
    validate(CABINET, {"organizationId": organizationId})
    org = organizationId.lower()
    organizations = list(client.pages("list_organizations", "organizations"))
    inn = next((item.get("inn") for item in organizations if item["id"] == org), None)
    if not re.fullmatch(r"[0-9]{10}(?:[0-9]{2})?", inn or ""):
        raise ElbaError(_WRONG_ORG)
    if sum(item.get("inn") == inn for item in organizations) != 1:
        raise ElbaError("Несколько организаций с одним ИНН. Автоматический импорт остановлен.")
    try:
        with sync_playwright() as driver, _launch(driver.chromium) as browser:
            context = browser.new_context(accept_downloads=False, no_viewport=True)
            return _interactive(client, context, org, inn)
    except TimeoutError:
        raise ElbaError("Время ожидания истекло. Запустите импорт заново.") from None
    except Error:
        raise ElbaError("Не удалось открыть или прочитать Эльбу. Проверьте установку Edge "
                        "или Chromium для Playwright и оставьте вкладки открытыми.") from None
