import os

from api import Client, ElbaError
from browser_pairing import Pairing
from plugin_catalog import catalog


def apply(db, context, fields):
    if os.environ.get("ELBA_API_TOKEN"):
        raise ElbaError("Подключение задано через ELBA_API_TOKEN. Измените его в настройках процесса.")
    token = fields["token"]
    if not token.isascii() or not token.isprintable() or not token.strip():
        raise ElbaError("Проверьте API-ключ Эльбы.")
    Client(token).call("list_organizations")
    session.save(db, {"token":token})


session = Pairing(catalog, apply)


def begin_plugin_connection():
    if os.environ.get("ELBA_API_TOKEN"):
        return {"status":"environment_managed","message":"Ключ задан через ELBA_API_TOKEN. Измените его в настройках процесса."}
    return session.begin()
