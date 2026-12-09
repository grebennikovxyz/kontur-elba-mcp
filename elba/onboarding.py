"""Read-only walkthrough. Only an explicit seller-profile tool saves preferences."""
from api import Client, ElbaError, HttpError, MissingToken
from choices import menu, party_options
from bank_accounts import ChooseBank, active_accounts, select_account
from invoice import font
from payment import bank_fields
from workflow import profile, sellers


CABINET = "https://elba.kontur.ru/"
BANK_HELP = "https://support.kontur.ru/elba/80757-integraciya_s_bankami"
SELLER_HELP = "https://support.kontur.ru/elba/55307-start"


def action(step, instruction, help_url=None):
    links = [{"label": "Открыть Эльбу", "url": CABINET}]
    if help_url:
        links.append({"label": "Инструкция Контура", "url": help_url})
    return {"status": "action_required", "step": step, "instruction": instruction, "links": links}


def seller_menu(rows):
    return menu("organization", "От какой организации выставляем документы?", party_options(rows))


def bank_action(instruction):
    return action("bank_details", instruction + " В Эльбе нажмите на название организации или ФИО ИП "
                  "в правом верхнем углу и откройте «Банковские счета». Для нового счёта выберите "
                  "«Добавить расчётный счёт». Затем повторите проверку.", BANK_HELP)


def setup(client=None, organizationId=None, bankAccountId=None, bank_ref=None):
    try:
        client = client or Client()
        listing = sellers(client)
        rows = listing["organizations"]
        if not rows:
            return action("no_organizations", "Для ключа нет доступных организаций. Проверьте организацию "
                          "и доступ в личном кабинете, затем повторите проверку.", SELLER_HELP)
        if len(rows) > 1 and not organizationId:
            return seller_menu(rows)
        org = next((row for row in rows if organizationId in (None, row["id"])), None)
        if org is None:
            raise ElbaError("Организация больше недоступна. Откройте мастер заново.")
        accounts = active_accounts(client, org["id"])
    except (MissingToken, HttpError) as error:
        if isinstance(error, HttpError) and error.status not in (401, 403):
            raise
        instruction = ("Сохраните действующий ключ" if isinstance(error, MissingToken)
                       else "Эльба отклонила доступ. Проверьте действующий ключ и права")
        response = action("connect", instruction + " в локальном хранилище секретов клиента или в окружении "
                      "процесса MCP под именем ELBA_API_TOKEN. Для выпуска ключа откройте Эльбу → "
                      "«Настройки и оплата» → «Настройки сервиса» → «API» → «Выпустить ключ». "
                      "Эльба покажет ключ один раз. Перезапустите подключение MCP и нажмите «Проверить подключение».")
        response["guide"] = "https://plugins.grebennikov.xyz/kontur-elba-mcp/"
        response["next_tool"] = "begin_plugin_connection"
        return response
    if not accounts:
        return bank_action("У выбранной организации нет действующего расчётного счёта.")
    name, saved_bank, _ = profile(org["id"])
    selected = bankAccountId
    if selected is None and bank_ref is None and any(b["id"] == saved_bank for b in accounts):
        selected = saved_bank
    try:
        bank = select_account(org["id"], accounts, selected, bank_ref)
    except ChooseBank as choice:
        return choice.choice
    try:
        bank_fields("Получатель", {**bank, "bank": bank.get("bank") or {}})
    except ElbaError as error:
        return bank_action(str(error))
    context = {"organizationId": org["id"], "inn": org.get("inn"), "bankAccountId": bank["id"],
               "account_ending": bank["accountNumber"][-4:], "label":bank["label"], "tags":bank["tags"]}
    if name:
        context["seller_name"] = name
        try:
            bank_fields(name, bank)
        except ElbaError as error:
            return {**action("seller_profile", str(error) + " Укажите название получателя для профиля.", SELLER_HELP),
                    **context}
    if not name or (bank["id"] != saved_bank and (len(accounts) > 1 or saved_bank)):
        return {**action("seller_profile", "Сохраните официальное название и выбранный счёт через "
                         "set_seller_profile. Название можно посмотреть в реквизитах, нажав на имя организации "
                         "или ФИО ИП справа вверху.", SELLER_HELP), **context}
    font()
    return {"status": "ready", **context, "policy": listing["policy"],
            "policy_choice": menu("seller_policy", "Как выбирать поставщика для новых документов?",
                [("default","Использовать эту организацию","Назначить выбранную организацию по умолчанию"),
                 ("ask_each","Спрашивать каждый раз","Выбирать поставщика для каждого нового поручения")])}
