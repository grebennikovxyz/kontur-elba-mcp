"""Local names and tags for Elba bank accounts, scoped to a connection and seller."""
import json
import re
from contextlib import closing

from api import ElbaError
from choices import menu, short
from ledger import connect, local_owner


class ChooseBank(ElbaError):
    def __init__(self, org, rows):
        super().__init__("Уточните расчётный счёт.")
        options = []
        for row in rows:
            bank_name = (row.get("bank") or {}).get("name") or "Банк"
            number = row.get("accountNumber") or ""
            title = short(row["label"] or bank_name, 24) + " · " + number[-4:]
            detail = " · ".join(filter(None, (row["label"], bank_name, number, ", ".join(row["tags"]))))
            options.append((row["id"], title, detail))
        self.choice = dict(menu("bank", str(self), options), organizationId=org)


def decorated(client, org, accounts):
    with closing(connect()) as conn:
        labels = {bank: (label, json.loads(tags)) for bank, label, tags in conn.execute(
            "SELECT bank,label,tags FROM bank_labels WHERE owner=? AND org=?", (local_owner(client), org))}
    rows = []
    for account in accounts:
        label, tags = labels.get(account["id"], ("", []))
        rows.append(dict(account, label=label, tags=tags))
    return rows


def active_accounts(client, org):
    accounts = client.pages("list_bank_accounts", "bankAccounts", organizationId=org)
    return decorated(client, org, (account for account in accounts if not account["closed"]))


def clean(value):
    return " ".join(value.split())


def matches(row, reference):
    value = clean(reference).casefold()
    if value.startswith("#"):
        return value[1:].strip() in {tag.casefold() for tag in row["tags"]}
    suffix = value.removeprefix("…").removeprefix("...").strip()
    if re.fullmatch("[0-9]{1,20}", suffix) and (row.get("accountNumber") or "").endswith(suffix):
        return True
    names = [row["label"], (row.get("bank") or {}).get("name") or "", *row["tags"]]
    return bool(value) and any(value == clean(name).casefold() for name in names)


def select_account(org, rows, bank_id=None, reference=None):
    if reference is not None:
        rows = [row for row in rows if matches(row, reference)]
    if bank_id is not None:
        rows = [row for row in rows if row["id"] == bank_id]
    if not rows:
        raise ElbaError("У выбранной организации нет подходящего действующего счёта. Проверьте название, тег или окончание.")
    if len(rows) > 1:
        raise ChooseBank(org, rows)
    return rows[0]


def change_labels(client, org, bank_id, label=None, add_tags=(), remove_tags=()):
    if label is None and not (add_tags or remove_tags):
        raise ElbaError("Укажите название или теги для изменения.")
    additions = [clean(tag).removeprefix("#").strip() for tag in add_tags]
    removals = {clean(tag).removeprefix("#").strip().casefold() for tag in remove_tags}
    if "" in additions or "" in removals or any(tag.casefold() in removals for tag in additions):
        raise ElbaError("Укажите непустые теги и одно действие для каждого тега.")
    key = (local_owner(client), org, bank_id)
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT label,tags FROM bank_labels WHERE owner=? AND org=? AND bank=?", key).fetchone()
        old_label, old_tags = old or ("", "[]")
        tags = {tag.casefold(): tag for tag in json.loads(old_tags) if tag.casefold() not in removals}
        for tag in additions:
            tags.setdefault(tag.casefold(), tag)
        new_label = old_label if label is None else clean(label)
        new_tags = list(tags.values())
        conn.execute("INSERT OR REPLACE INTO bank_labels(owner,org,bank,label,tags) VALUES (?,?,?,?,?)",
                     (*key, new_label, json.dumps(new_tags, ensure_ascii=False)))
    return {"organizationId": org, "bankAccountId": bank_id, "label": new_label, "tags": new_tags}
