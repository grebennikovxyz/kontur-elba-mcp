"""Fixed-origin Elba client and tool schemas derived from the vendor contract."""
from __future__ import annotations

import http.client
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID

from jsonschema import Draft7Validator, FormatChecker

SPEC = json.loads((Path(__file__).parent / "data" / "requests.json").read_bytes())
MODELS = SPEC["components"]["schemas"]
ID = {"type": "string", "format": "uuid"}
STRING = {"type": "string", "minLength": 1}


def obj(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def expand(node):
    if isinstance(node, list):
        return [expand(item) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        return expand(MODELS[node["$ref"].rsplit("/", 1)[1]])
    result = {key: expand(val) for key, val in node.items()
              if key not in {"example", "nullable", "x-enum-varnames", "x-enum-descriptions"}}
    if node.get("nullable"):
        return {"anyOf": [result, {"type": "null"}]}
    return result


class ElbaError(ValueError):
    pass


class MissingToken(ElbaError):
    pass


class HttpError(ElbaError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Эльба вернула HTTP {status}.")


def validate(schema, value):
    err = next(Draft7Validator(schema, format_checker=FormatChecker()).iter_errors(value), None)
    if err:
        path = ".".join(map(str, err.absolute_path)) or "параметры"
        raise ElbaError(f"Проверьте {path} (правило {err.validator}).")


@dataclass(frozen=True)
class Operation:
    method: str
    path: str
    description: str
    schema: dict
    write: bool


def operations():
    catalog = {}
    for template, methods in SPEC["paths"].items():
        path = template.replace("{version}", "1")
        last = path.rsplit("/", 1)[1]
        for method, definition in methods.items():
            write = method != "get" and last != "search"
            params = {p["name"]: expand(p["schema"]) for p in definition["parameters"]
                      if p["in"] in ("path", "query") and p["name"] != "version"}
            required = [p["name"] for p in definition["parameters"]
                        if p.get("required") and p["name"] in params]
            if "requestBody" in definition:
                params["body"] = expand(definition["requestBody"]["content"]["application/json"]["schema"])
                required.append("body")
            if write:
                params["request_id"] = {**ID, "description": "Один UUID для всех попыток одного поручения."}
                required.append("request_id")
            resource = next(s for s in reversed(path.split("/")) if s not in ("search", "update", "subscription") and not s.startswith("{"))
            verb = {"post": "create", "get": "list", "put": "update", "delete": "delete"}[method]
            if last in ("search", "update", "subscription"):
                verb = {"search": "search", "update": "update", "subscription": "subscribe"}[last]
            elif method == "get" and last.startswith("{"):
                verb = "get"
            name = verb + "_" + resource.replace("-", "_")
            catalog[name] = Operation(method.upper(), path, definition.get("summary", name),
                                      obj(params, required), write)
    return catalog


OPS = operations()


class Client:
    def __init__(self, token=None):
        self.key = token or os.environ.get("ELBA_API_TOKEN")
        if not self.key:
            from connect_browser import session
            self.key = (session.stored() or {}).get("token")
        if not self.key:
            raise MissingToken("Для подключения откройте мастер setup_elba.")

    def call(self, name, **args):
        op = OPS[name]
        path = op.path
        query = {}
        for field, value in args.items():
            if "{" + field + "}" in path:
                path = path.replace("{" + field + "}", str(UUID(value)))
            elif field in ("limit", "offset"):
                query[field] = int(value)
        if "{" in path:
            raise ElbaError("Не указан идентификатор ресурса.")
        if query:
            path += "?" + urlencode(query)
        body = json.dumps(args["body"], ensure_ascii=False, allow_nan=False).encode() if "body" in args else None
        conn = http.client.HTTPSConnection("elba-api.kontur.ru", timeout=18)
        try:
            conn.request(op.method, path, body, {"X-Kontur-ApiKey": self.key, "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status not in (200, 201, 202, 204):
                raise HttpError(response.status)
            raw = response.read(8_000_001)
            if len(raw) > 8_000_000:
                raise ElbaError("Ответ Эльбы слишком велик. Уменьшите размер страницы.")
            return json.loads(raw) if raw else {}
        except (OSError, http.client.HTTPException, UnicodeError, json.JSONDecodeError):
            raise ElbaError("Не удалось получить полный ответ Эльбы.") from None
        finally:
            conn.close()

    def search(self, organization, filters):
        offset = 0
        while True:
            page = self.call("search_contractors", organizationId=organization,
                             body={"filter": filters, "offset": offset, "limit": 100})
            if "contractors" not in page:
                task = page["id"]
                for attempt in range(15):
                    state = self.call("get_long_running_tasks", taskId=task)
                    if state["status"] == "completed":
                        page = state["result"]
                        break
                    if state["status"] != "inProcess":
                        raise ElbaError("Поиск контрагента завершился ошибкой.")
                    time.sleep(min(0.25 * (attempt + 1), 1.5))
                else:
                    raise ElbaError("Эльба ещё выполняет поиск. Повторите поиск позже.")
            rows = page.get("contractors")
            if not isinstance(rows, list):
                raise ElbaError("Эльба вернула некорректный список контрагентов. Повторите поиск.")
            yield from rows
            if len(rows) < 100:
                return
            offset += len(rows)

    def pages(self, name, field, **args):
        offset = 0
        while True:
            rows = self.call(name, **args, offset=offset, limit=100)[field]
            yield from rows
            if len(rows) < 100:
                return
            offset += len(rows)
