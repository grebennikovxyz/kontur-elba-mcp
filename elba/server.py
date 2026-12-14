"""Local stdio entrypoint. Tool arguments are checked before dispatch."""
import asyncio
from plugin_catalog import catalog
import json

from mcp import types
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import (BlobResourceContents, CallToolResult, EmbeddedResource, ListToolsResult,
                       TextContent, Tool, ToolAnnotations)

from api import Client, ElbaError, MissingToken, ID, MODELS, OPS, STRING, expand, obj, validate
from ledger import digest, find_documents, find_invoices, import_cabinet, once, request_seller, save_policy
from cabinet import CABINET, read_cabinet
from m2 import M2, create_m2
from parties import RESOLVE_PARTY, resolve_party, setup_dadata
import card_file
import mcp_tasks
import mcp_skills
from bank_accounts import ChooseBank, change_labels, decorated
from onboarding import seller_menu, setup
from registry import lookup
from workflow import (ChooseContractor, ChooseSeller, KINDS, bank_info, bill_pdf, contractor, from_bill, issue, org_info, portfolio,
                      profile, remember_document, sellers)

CARD = expand(MODELS["CreateContractorRequest"])
KIND = {"type": "string", "enum": list(KINDS)}
ORG = {"organizationId": ID}
TAG = {"type": "string", "minLength": 1, "maxLength": 120}
BANK_REF = {**TAG, "description":"Название счёта, тег или последние цифры номера строкой, включая ведущие нули."}
BANK_SELECTOR = {"bankAccountId": ID, "bank_ref": BANK_REF}
TAGS = {"type":"array", "maxItems":32, "items":TAG}
CONTEXT = {"type":"string", "minLength":1, "maxLength":2000,
           "description":"Краткая рабочая заметка для локального реестра, например заказ и согласованный этап."}
SELLER = {"type": "string", "minLength": 1, "maxLength": 400}
ALLOW_DADATA = {"allow_dadata": {"type":"boolean", "description":"При пустом поиске в Эльбе запросить DaData, если есть ключ."}}
OFFLINE = {"offline": {"type":"boolean", "description":"Только ручные данные и отдельный локальный журнал без подключения к Эльбе."}}
CUSTOM = {
    "setup_dadata": ("Отдельная регистрация в DaData, получение своего ключа и проверка его наличия.", obj({}), False),
    "resolve_party": ("Найти контрагента в Эльбе по ИНН или названию. Только при отсутствии совпадений "
                      "обратиться в DaData за реквизитами. Карточку не создаёт.", RESOLVE_PARTY, False),
    "create_m2": ("Сформировать локальную доверенность М-2 с корешком и перечнем ТМЦ по одному основанию. "
                  "Получатель выдаёт доверенность представителю для получения товаров у поставщика. "
                  "Возвращает PDF для подписания. Повторите тот же request_id при повторной выдаче.",
                  obj({**M2["properties"], **OFFLINE}, M2["required"]), True),
    "find_documents": ("Локальный журнал счетов, актов, накладных, УПД и М-2. Фильтры объединяются. "
                       "Номер точный, имя ищется по фрагменту без учёта регистра.",
                       obj({**ORG, **OFFLINE, "kind":{"enum":[*KINDS,"m2"]}, "document_id":ID,
                            "contractor_id":ID, "inn":{"type":"string","pattern":"^(?:[0-9]{10}|[0-9]{12})$"},
                            "name":SELLER, "number":STRING,"limit":{"type":"integer","minimum":1,"maximum":100},
                            "offset":{"type":"integer","minimum":0}}), False),
    "read_cabinet": ("Открыть отдельный локальный браузер для входа пользователя в Эльбу и импорта видимого "
                     "списка документов в журнал. Просит подтверждение организации. Запускайте по явному поручению.",
                     CABINET, True),
    "label_bank_account": ("Сохранить локальное название и добавить или снять теги расчётного счёта поставщика. "
                           "Пустая строка в label снимает название.",
                           obj({**ORG, **BANK_SELECTOR, "label":{"type":"string","maxLength":120},
                                "add_tags":TAGS, "remove_tags":TAGS}, ["organizationId"]), True),
    "set_seller_policy": ("Назначить организацию по умолчанию или спрашивать поставщика при каждом новом документе. "
                          "Настройка сохраняется локально для этого подключения.",
                          obj({**ORG, "mode":{"enum":["default","ask_each"]}}, ["mode"]), True),
    "find_invoice_context": ("Найти по точному номеру локальные записи всех поставщиков этого подключения. "
                             "Возвращает каждое совпадение с поставщиком, проектом, заметкой и датой проверки.",
                             obj({**ORG,"number":STRING,"limit":{"type":"integer","minimum":1,"maximum":100},
                                  "offset":{"type":"integer","minimum":0}}, ["number"]), False),
    "setup_elba": ("Мастер подключения Эльбы: ссылка на кабинет, путь к ключу, проверка доступа, выбор "
                   "организации и банка по названию, тегу или окончанию, готовность к печати. Если вернулись "
                   "pages, в Telegram вызовите ask_user (OpenClaw) или clarify (Hermes) с параметрами страницы.",
                   obj({**ORG, **BANK_SELECTOR}), False),
    "read_requisites_file": ("Прочитать выбранный PDF или TXT до 1 МиБ. Для доверенности передайте "
                             "purpose=m2 и сверьте предложенные поля с исходным текстом.",
                             obj({"file":card_file.FILE, "purpose":{"enum":["m2"]}},["file"]),False),
    "list_sellers": ("Организации для выбора поставщика с ИНН, КПП и сохранёнными названиями.",
                     obj({}), False),
    "lookup_inn_fns": ("Поиск по ИНН в публичном реестре ФНС. Передаёт только ИНН на egrul.nalog.ru.",
                       obj({"inn": {"type": "string", "pattern": "^(?:[0-9]{10}|[0-9]{12})$"}}, ["inn"]), False),
    "ensure_contractor": ("Найти контрагента по реквизитам. Создать при отсутствии точного совпадения.",
                          obj({**ORG, **ALLOW_DADATA, "card": CARD, "selected_contractor_id": ID}, ["card"]), True),
    "issue_document": ("Создать счёт с PDF, акт, накладную или УПД. Поля document соответствуют типу из document_fields. "
                       "Передайте реквизиты в contractor_card или известный contractorId в document. "
                       "При отсутствии organizationId применяется настроенное правило выбора поставщика.",
                       obj({**ORG, **ALLOW_DADATA, "kind": KIND, "request_id": ID, "contractor_card": CARD,
                            "document": {"type": "object"}, "seller_name": SELLER, "project": TAG,
                            "selected_contractor_id": ID, "work_context":CONTEXT, "bank_ref":BANK_REF},
                           ["kind", "request_id", "document"]), True),
    "document_fields": ("Показать точные поля Эльбы для выбранного документа.",
                        obj({"kind": KIND}, ["kind"]), False),
    "invoice_pdf": ("Вернуть локальный PDF существующего счёта в текущий чат.",
                    obj({**ORG, "bill_id": ID, "seller_name": SELLER}, ["organizationId", "bill_id"]), False),
    "set_seller_profile": ("Сохранить название поставщика и необязательный расчётный счёт для следующих PDF этой организации.",
                           obj({**ORG, "seller_name": SELLER, **BANK_SELECTOR,
                                "print_details": obj({key: {"type":"string","maxLength":400} for key in
                                     ("address","phone","email","website","signer_role","signer_name")})}, ["organizationId", "seller_name"]), True),
    "document_from_bill": ("Повторить счёт с PDF или создать по нему акт, накладную, УПД. Для УПД передать тип каждой позиции.",
                           obj({**ORG, "bill_id": ID, "kind": KIND, "request_id": ID,
                                "date": {"type": "string", "format": "date"}, "number": STRING,
                                "seller_name": SELLER, "project": TAG, "work_context":CONTEXT, **BANK_SELECTOR,
                                "product_types": {"type": "array", "items": {"enum": ["service", "product"]}}},
                               ["organizationId", "bill_id", "kind", "date", "request_id"]), True),
    "track_invoice": ("Добавить или обновить счёт в локальном реестре, назначить проект и рабочую заметку. "
                      "Переданная заметка заменяет предыдущую.",
                      obj({**ORG, "bill_id": ID, "project": TAG, "work_context":CONTEXT}, ["organizationId", "bill_id"]), True),
    "invoice_report": ("Статусы и суммы отслеживаемых счетов. with_balances сверяет остатки с лентой оплат.",
                       obj({**ORG, "project": TAG, "status": {"enum": ["notPaid", "paid", "partiallyPaid", "rejected", "overdue"]},
                            "date_from": {"type":"string","format":"date"}, "date_to": {"type":"string","format":"date"},
                            "number": STRING, "contractor_id": ID, "with_balances":{"type":"boolean"}}, ["organizationId"]), False),
}


def make_tool(name, description, schema, write):
    destructive = name in {"delete_document_links", "update_document_links", "update_products"}
    return Tool(name=name, description=description, input_schema=schema,
                annotations=ToolAnnotations(read_only_hint=not write and name != "invoice_pdf",
                                            destructive_hint=destructive, open_world_hint=name not in ("document_fields","read_requisites_file","find_invoice_context","find_documents","setup_dadata")))


TOOLS = {n: make_tool(n, op.description, op.schema, op.write) for n, op in OPS.items()}
TOOLS.update({n: make_tool(n, *spec) for n, spec in CUSTOM.items()})


def run_tool(name, args, client=None):
    if name not in TOOLS:
        raise ElbaError("Неизвестная операция.")
    validate(TOOLS[name].input_schema, args)
    if name == "setup_elba":
        return setup(client, **args)
    if name == "document_fields":
        return expand(MODELS[KINDS[args["kind"]][1]])
    if name == "read_requisites_file":
        return card_file.read_card(**args)
    if name == "lookup_inn_fns":
        return lookup(args["inn"])
    if name == "setup_dadata":
        return setup_dadata()
    if name in ("find_documents", "create_m2"):
        inputs = dict(args)
        if inputs.pop("offline", False):
            client = None
        elif client is None:
            try:
                client = Client()
            except MissingToken:
                client = None
        if name == "find_documents":
            return find_documents(client, **inputs)
        return create_m2(client, **inputs)
    client = client or Client()
    org = args.get("organizationId")
    if name == "read_cabinet":
        org = org.lower()
        return import_cabinet(client, org, read_cabinet(client, org))
    if name == "resolve_party":
        return resolve_party(client, **args)
    if name == "list_bank_accounts":
        result = client.call(name, **args)
        return {**result, "bankAccounts":decorated(client, org, result["bankAccounts"])}
    if name == "label_bank_account":
        bank = bank_info(client, org, args.get("bankAccountId"), reference=args.get("bank_ref"))
        return change_labels(client, org, bank["id"], args.get("label"), args.get("add_tags", ()), args.get("remove_tags", ()))
    if name == "find_invoice_context":
        return find_invoices(client, **args)
    if name == "set_seller_policy":
        if (args["mode"] == "default") != bool(org):
            raise ElbaError("Для режима default укажите организацию. Режим ask_each применяется ко всем поставщикам.")
        if org:
            org_info(client, org)
        save_policy(client, org)
        return {"saved":True, **args}
    if name == "list_sellers":
        result = sellers(client)
        if result["organizations"] and (len(result["organizations"]) > 1 or result["policy"]["mode"] != "unconfigured"):
            result["choice"] = seller_menu(result["organizations"])
        return result
    if name == "ensure_contractor":
        return contractor(client, org_info(client, org)["id"], args["card"], args.get("selected_contractor_id"),
                          allow_dadata=args.get("allow_dadata", True))
    if name == "issue_document":
        return issue(client, **args)
    if name == "document_from_bill":
        return from_bill(client, args)
    if name == "invoice_pdf":
        return bill_pdf(client, org_info(client, org), args["bill_id"], args.get("seller_name"))
    if name == "set_seller_profile":
        org_info(client, org)
        if not args["seller_name"].strip():
            raise ElbaError("Укажите название поставщика.")
        if "bankAccountId" in args or "bank_ref" in args:
            bank = bank_info(client, org, args.get("bankAccountId"), reference=args.get("bank_ref"))["id"]
        else:
            bank = profile(org)[1]
        profile(org, (args["seller_name"], bank), args.get("print_details"))
        return {"saved": True}
    if name == "track_invoice":
        bill = client.call("get_bills", organizationId=org, billId=args["bill_id"])
        pending = remember_document(client, org, "bill", args["bill_id"], bill, project=args.get("project"),
                                    work_context=args.get("work_context"), seller=profile(org)[0], verified=True)
        return {"tracked": "registry_refresh_pending" not in pending, **pending}
    if name == "invoice_report":
        org_info(client, org)
        return portfolio(client, org, **{k: v for k, v in args.items() if k != "organizationId"})
    op = OPS[name]
    if not op.write:
        return client.call(name, **args)
    data = {k: v for k, v in args.items() if k != "request_id"}
    if name == "create_contractors":
        return contractor(client, org, data["body"], allow_dadata=False)
    if name in {k[0] for k in KINDS.values()}:
        org_info(client, org)
        request_seller(name, args["request_id"], org)
    receipt = once(org, name, args["request_id"], data.get("body") if name in {k[0] for k in KINDS.values()} else data,
                   lambda: client.call(name, **data))
    if name == "create_document_links":
        return {**receipt, **client.call("get_document_links", organizationId=org, linkId=receipt["id"])}
    for kind, (operation, _) in KINDS.items():
        if name == operation:
            receipt.update(remember_document(client, org, kind, receipt["id"], data["body"], initial=True))
            break
    if name == "create_bills":
        try:
            saved = client.call("get_bills", organizationId=org, billId=receipt["id"])
        except ElbaError:
            return {**receipt, "registry_refresh_pending":True}
        receipt.update(remember_document(client, org, "bill", receipt["id"], saved, verified=True))
    return receipt


async def list_tools(ctx, params):
    from browser_pairing import tool_specs
    return ListToolsResult(tools=tool_specs() + catalog.lowlevel_tools() + [tool for name,tool in TOOLS.items()
                           if name != "read_requisites_file" or mcp_tasks.negotiated(ctx, card_file.EXT)])


def result_of(data):
    meta = dict(data)
    blob = meta.pop("blob", None)
    content = [TextContent(type="text", text=json.dumps(meta, ensure_ascii=False, allow_nan=False))]
    if blob:
        content.append(EmbeddedResource(type="resource", resource=BlobResourceContents(
            uri=meta["uri"], mime_type="application/pdf", blob=blob)))
    return CallToolResult(content=content)


async def choose_supplier(ctx, params, args, error):
    caps = ctx.session.client_capabilities
    listing = await asyncio.to_thread(run_tool, "list_sellers", {})
    if not caps or caps.elicitation is None or (caps.elicitation.form is None and ctx.protocol_version != "2025-06-18"):
        if "choice" in listing:
            return result_of(listing["choice"])
        raise error
    options = listing["organizations"]
    choices = [{"const":s["id"], "title":" · ".join(str(s[k]) for k in ("name","inn","kpp") if s.get(k)) or s["id"]}
               for s in options]
    schema = {"type":"object", "properties":{"organizationId":{"type":"string","oneOf":choices}}, "required":["organizationId"]}
    question = types.ElicitRequestFormParams(message="Какая организация выдаёт доверенность?" if params.name == "create_m2" else "От какой организации оформить документ?", requested_schema=schema)
    if ctx.protocol_version in MODERN_PROTOCOL_VERSIONS:
        state = digest([params.name,args,choices])
        if not params.input_responses:
            return types.InputRequiredResult(input_requests={"seller":types.ElicitRequest(params=question)}, request_state=state)
        if state != params.request_state:
            raise ElbaError("Поручение или список организаций изменились. Выберите поставщика повторно.")
        response = params.input_responses.get("seller")
    else:
        if not ctx.session.can_send_request:
            raise error
        response = await ctx.session.elicit_form(question.message, schema, ctx.request_id)
    if not isinstance(response, types.ElicitResult) or response.action != "accept":
        raise ElbaError("Выбор поставщика отменён. Запись не выполнена.")
    selected = (response.content or {}).get("organizationId")
    if selected not in {choice["const"] for choice in choices}:
        raise ElbaError("Выбранная организация недоступна.")
    return result_of(await asyncio.to_thread(run_tool, params.name, dict(args, organizationId=selected)))


async def call_tool(ctx, params):
    if params.name in ("begin_plugin_connection", "finish_plugin_connection"):
        from connect_browser import begin_plugin_connection, session
        args = params.arguments or {}
        if params.name == "begin_plugin_connection" and not args:
            data = await asyncio.to_thread(begin_plugin_connection)
        elif params.name == "finish_plugin_connection" and set(args) == {"code"} and isinstance(args["code"], str):
            data = await asyncio.to_thread(session.finish_plugin_connection, args["code"])
        else:
            return CallToolResult(is_error=True, content=[TextContent(type="text", text="Проверьте параметры подключения.")])
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))])
    if params.name in ("check_plugin_updates", "confirm_installation"):
        try:
            data = await asyncio.to_thread(catalog.dispatch, params.name, params.arguments or {})
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))])
        except Exception:
            return CallToolResult(is_error=True, content=[TextContent(type="text", text="Проверьте параметры и состояние каталога.")])
    args = params.arguments or {}
    try:
        if params.input_responses and params.name in ("issue_document","ensure_contractor","create_m2"):
            return await choose_supplier(ctx, params, args, ChooseSeller("Повторите выбор поставщика."))
        try:
            data = await asyncio.to_thread(run_tool, params.name, args)
        except ChooseSeller as error:
            return await choose_supplier(ctx, params, args, error)
        if (params.name in ("search_contractors", "search_products") and data.get("status") == "inProcess"
                and mcp_tasks.negotiated(ctx, mcp_tasks.TASKS)):
            return await asyncio.to_thread(mcp_tasks.start, Client(), data["id"])
        if params.name == "setup_elba":
            data.update(catalog.notice_fields())
        return result_of(data)
    except (ChooseContractor, ChooseBank) as error:
        return result_of(error.choice)
    except Exception as error:
        msg = str(error) if isinstance(error, ElbaError) else "Не удалось обработать данные. Проверьте реквизиты и состояние операции."
        return CallToolResult(is_error=True, content=[TextContent(type="text", text=msg)])


async def main():
    import os
    from ledger import state_dir
    catalog.record_launch((state_dir() / "receipts.sqlite3").exists() or bool(os.getenv("ELBA_API_TOKEN")))
    catalog.background()
    server = Server("elba-documents", version="0.7.0",
                    instructions="Для подключения или проверки настройки вызовите setup_elba. "
                    "В Telegram показывайте выбор через нативный вопрос текущего шлюза. При choice_required "
                    "передайте ask_user или clarify первой страницы одноимённому инструменту OpenClaw или Hermes. "
                    "Соотнесите ответ с answers текущей страницы. Отмена или тайм-аут останавливают запись. "
                    "При выборе контрагента повторите поручение с его организацией и selected_contractor_id. "
                    "Используйте retry_card при наличии, иначе исходную карточку.",
                    on_list_tools=list_tools, on_call_tool=call_tool,
                    on_list_resources=mcp_skills.resources, on_read_resource=mcp_skills.read)
    mcp_skills.register(server)
    mcp_tasks.register(server)
    server.extensions[card_file.EXT] = {"maxInlineBytes":card_file.LIMIT}
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
