"""Short-lived encrypted envelopes. Each independently shipped plugin owns its key store."""
import base64
import hashlib
import json
import os
import re
import secrets
import time
import webbrowser
from getpass import getpass
from contextlib import closing
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet


def encode(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode(value):
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def tool_specs():
    from mcp.types import Tool
    return [
        Tool(name="begin_plugin_connection", description="Открыть персональную форму подключения.",
             input_schema={"type":"object","additionalProperties":False,"properties":{}}),
        Tool(name="finish_plugin_connection", description="Принять зашифрованный код GP1 из формы.",
             input_schema={"type":"object","additionalProperties":False,"properties":{"code":{"type":"string","maxLength":26000}},"required":["code"]}),
    ]


class Pairing:
    def __init__(self, catalog, apply):
        self.catalog = catalog
        self.apply = apply

    def cipher(self, create):
        root = self.catalog.root()
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Для подключения нужен личный каталог службы с правами 0700.")
        path = root / "connection.key"
        if create and not path.exists():
            with NamedTemporaryFile(dir=root, delete=False) as stream:
                tmp = Path(stream.name)
                stream.write(Fernet.generate_key())
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
            finally:
                tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("Проверьте права на файл ключа службы.")
            return Fernet(stream.read(64))

    def protect(self, data):
        if os.name == "nt":
            import win32crypt
            return win32crypt.CryptProtectData(data, self.catalog.repo, None, None, None, 1)
        return self.cipher(True).encrypt(data)

    def unprotect(self, data):
        if os.name == "nt":
            import win32crypt
            return win32crypt.CryptUnprotectData(data,None,None,None,1)[1]
        return self.cipher(False).decrypt(data)

    def stored(self):
        try:
            path = self.catalog.root(False) / "catalog.sqlite3"
        except RuntimeError:
            return None  # A process without a user home can still use environment credentials.
        if not path.exists():
            return None
        with closing(self.database()) as db:
            row = db.execute("SELECT sealed FROM credential WHERE id=1").fetchone()
        return json.loads(self.unprotect(row[0])) if row else None

    def save(self, db, fields):
        db.execute("INSERT OR REPLACE INTO credential VALUES (1,?)", (self.protect(json.dumps(fields).encode()),))

    def database(self):
        db = self.catalog.database()
        db.execute("PRAGMA secure_delete=ON")
        db.execute("CREATE TABLE IF NOT EXISTS pairing (id TEXT PRIMARY KEY, expires INTEGER, private BLOB, context BLOB)")
        db.execute("CREATE TABLE IF NOT EXISTS completed (digest TEXT PRIMARY KEY, expires INTEGER)")
        db.execute("CREATE TABLE IF NOT EXISTS credential (id INTEGER PRIMARY KEY CHECK(id=1), sealed BLOB)")
        return db

    def begin(self, context=None, oauth_url=""):
        ticket = secrets.token_hex(16)
        now = int(time.time())
        with closing(self.database()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM pairing WHERE expires<=?", (now,))
            db.execute("DELETE FROM completed WHERE expires<=?", (now,))
            if db.execute("SELECT count(*) FROM pairing").fetchone()[0] >= 16:
                raise ValueError("Открыто 16 форм. Завершите подключение или дождитесь истечения ссылки.")
            key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
            raw = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            db.execute("INSERT INTO pairing VALUES (?,?,?,?)", (ticket, now+600, self.protect(raw),
                       self.protect(json.dumps(context or {}).encode())))
        public = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        fragment = {"id": ticket, "key": encode(public), "repo": self.catalog.repo}
        if oauth_url:
            fragment["oauth"] = oauth_url
        return {"status":"key_required", "guide":self.catalog.guide,
                "url":f"https://connect.plugins.grebennikov.xyz/{self.catalog.repo}/#" + encode(json.dumps(fragment).encode()),
                "expires_in_seconds":600, "next_tool":"finish_plugin_connection",
                "next":"Откройте ссылку из личного чата. Верните зашифрованный код в исходный чат."}

    def finish(self, code: str):
        match = re.fullmatch(r"GP1\.([a-f0-9]{32})\.([A-Za-z0-9_-]{512})\.([A-Za-z0-9_-]{38,25000})", code)
        if not match:
            raise ValueError("Нужен полный код GP1, полученный в персональной форме.")
        ticket, wrapped, encrypted = match.groups()
        digest = hashlib.sha256(code.encode()).hexdigest()
        label = f"{self.catalog.repo}/1:{ticket}".encode()
        with closing(self.database()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            if db.execute("SELECT 1 FROM completed WHERE digest=? AND expires>?", (digest, now)).fetchone():
                return {"status":"connected"}
            row = db.execute("SELECT private,context FROM pairing WHERE id=? AND expires>?", (ticket,now)).fetchone()
            if not row:
                raise ValueError("Ссылка истекла или принадлежит другой установке. Запросите новую.")
            try:
                private = serialization.load_der_private_key(self.unprotect(row[0]), password=None)
                key = private.decrypt(decode(wrapped), padding.OAEP(padding.MGF1(hashes.SHA256()), hashes.SHA256(), label))
                data = decode(encrypted)
                fields = json.loads(AESGCM(key).decrypt(data[:12], data[12:], label))
                if not isinstance(fields, dict) or not all(isinstance(v,str) and len(v)<=4096 for v in fields.values()):
                    raise ValueError()
            except (InvalidTag, ValueError, TypeError):
                raise ValueError("Код повреждён. Скопируйте его из исходной формы.") from None
            # A failed provider check rolls the transaction back and preserves the ticket.
            self.apply(db, json.loads(self.unprotect(row[1])), fields)
            db.execute("DELETE FROM pairing WHERE id=?", (ticket,))
            db.execute("INSERT INTO completed VALUES (?,?)", (digest, now+600))
        return {"status":"connected"}

    def finish_plugin_connection(self, code: str) -> dict:
        """Accept the encrypted GP1 code from this session's personal form."""
        try:
            return self.finish(code)
        except Exception:
            return {"status":"connection_failed", "next":"Проверьте исходную установку, срок ссылки, права и хранилище. При временном сбое повторите с тем же кодом."}

    def interactive(self, begin=None):
        print("Инструкция:", self.catalog.guide)
        webbrowser.open(self.catalog.guide)
        input("Подготовьте кабинет провайдера, затем нажмите Enter для короткого сеанса. ")
        result = (begin or self.begin)()
        if "url" not in result:
            print(result.get("message", result.get("command", result["status"])))
            return
        print("Персональная ссылка:", result["url"])
        webbrowser.open(result["url"])
        code = getpass("Зашифрованный код GP1 из формы: ").strip()
        print(self.finish_plugin_connection(code)["status"])
