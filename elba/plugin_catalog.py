"""Distribution checks and opt-in first-launch reporting for a standalone MCP package."""
from contextlib import closing
from datetime import UTC, datetime
from http.client import HTTPException, HTTPSConnection
from importlib.metadata import PackageNotFoundError, distribution, version
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import quote
from urllib.request import Request, urlopen


def stable(value):
    if isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", value):
        return tuple(map(int, value.split(".")))
    return ()


class Catalog:
    def __init__(self, repo, distribution, manifest, package="", skill=""):
        self.repo = repo
        self.distribution = distribution
        self.manifest = manifest
        self.package = package
        self.skill = skill
        self.guide = f"https://plugins.grebennikov.xyz/{repo}/"

    def root(self, create=True):
        base = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        root = base / "GrebennikovPlugins" / self.repo
        if create:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return root

    def database(self):
        root = self.root()
        db = sqlite3.connect(root / "catalog.sqlite3", timeout=4)
        db.execute("CREATE TABLE IF NOT EXISTS preferences (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS releases (channel TEXT PRIMARY KEY, latest TEXT, checked INTEGER, failed INTEGER)")
        return db

    def installed(self):
        local_manifest = Path(__file__).with_name("plugin.json")
        if local_manifest.is_file():
            return json.loads(local_manifest.read_bytes())["version"]
        try:
            return version(self.distribution)
        except PackageNotFoundError:
            return "unknown"

    def record_launch(self, prior_state):
        try:
            with closing(self.database()) as db, db:
                db.execute("INSERT OR IGNORE INTO preferences VALUES ('first_launch',?)",
                           ("upgrade" if prior_state else "new",))
        except (OSError, sqlite3.Error):
            pass

    def sources(self):
        repo = "grebennikovxyz/" + self.repo
        yield "github", None, f"https://github.com/{repo}/releases"
        yield "github-marketplace", f"https://raw.githubusercontent.com/{repo}/main/{self.manifest}", f"https://github.com/{repo}"
        if self.repo in ("kontur-extern-uchet-mcp", "kontur-elba-mcp", "ya-webmaster-metrica-plugin", "ma-ru-plugin"):
            yield "plugin-creator", "https://plugins.grebennikov.xyz/creator-releases.json", self.guide
        for kind, slug in (("packages", self.package), ("skills", self.skill)):
            if slug:
                page = "plugins" if kind == "packages" else "skills"
                name = quote(slug, safe="")
                page_slug = slug.rsplit("/", 1)[-1]
                yield "clawhub-" + page, f"https://clawhub.ai/api/v1/{kind}/{name}", f"https://clawhub.ai/grebennikovxyz/{page}/{page_slug}"

    def github_release(self):
        """Read the public latest-release redirect without following it or downloading a body."""
        path = f"/grebennikovxyz/{self.repo}/releases"
        with closing(HTTPSConnection("github.com", timeout=4)) as connection:
            connection.request("HEAD", path + "/latest", headers={"User-Agent": "GrebennikovPlugins-Update"})
            response = connection.getresponse()
            location = response.getheader("Location", "")
            prefix = "https://github.com" + path + "/tag/"
            if response.status != 302 or not location.startswith(prefix):
                raise ValueError()
            release = location[len(prefix):].removeprefix("v")
            if not stable(release):
                raise ValueError()
            return release

    def latest(self, channel, data):
        if channel == "github-marketplace":
            result = data["version"]
        elif channel == "plugin-creator":
            result = data["releases"][self.repo]
        else:
            if data["owner"]["handle"].lower() != "grebennikovxyz":
                raise ValueError()
            if channel == "clawhub-plugins":
                if data["package"]["family"] != "bundle-plugin":
                    raise ValueError()
                result = data["package"]["latestVersion"]
            else:
                result = data["latestVersion"]["version"]
        if not stable(result):
            raise ValueError()
        return result

    def source(self, prefs):
        source = prefs.get("channel") or os.getenv("GREBENNIKOV_PLUGIN_CHANNEL")
        if source in {key for key,_,_ in self.sources()} or source=="unknown":
            return source
        try:
            record = distribution(self.distribution).read_text("direct_url.json")
            if record and json.loads(record).get("url","").startswith(f"https://github.com/grebennikovxyz/{self.repo}/releases/download/"):
                return "github"
        except (PackageNotFoundError, ValueError, OSError):
            pass
        return "unknown"

    def refresh(self, force, observed_github=None):
        now = int(time.time())
        with closing(self.database()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prefs = dict(db.execute("SELECT name,value FROM preferences"))
            if not force and (prefs.get("automatic", "on") == "off" or now - int(prefs.get("attempt", "0")) < 86400):
                return
            db.execute("INSERT OR REPLACE INTO preferences VALUES ('attempt',?)", (str(now),))
        for channel, endpoint, _ in self.sources():
            try:
                verified = now
                if channel == "github":
                    latest = observed_github or self.github_release()
                else:
                    with urlopen(Request(endpoint, headers={"User-Agent": "GrebennikovPlugins-Update"}), timeout=4) as response:
                        data = json.loads(response.read(1024 * 1024))
                    latest = self.latest(channel, data)
                    if channel == "plugin-creator":
                        verified = int(datetime.strptime(data["checked_on"],"%Y-%m-%d").replace(tzinfo=UTC).timestamp())
                with closing(self.database()) as db, db:
                    db.execute("INSERT OR REPLACE INTO releases VALUES (?,?,?,0)", (channel, latest, verified))
            except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
                with closing(self.database()) as db, db:
                    db.execute("INSERT INTO releases VALUES (?,NULL,NULL,1) ON CONFLICT(channel) DO UPDATE SET failed=1", (channel,))

    def background(self):
        def run():
            while True:
                try:
                    self.refresh(False)
                except (OSError, sqlite3.Error):
                    pass
                time.sleep(86400)
        threading.Thread(target=run, name="catalog-releases", daemon=True).start()

    def check_plugin_updates(self, refresh: bool = True, channel: str = "", automatic: bool | None = None) -> dict:
        """Check published versions. Set channel to the actual installation source, or leave it unknown."""
        channels = {key: url for key, _, url in self.sources()}
        if channel and channel not in (*channels, "unknown"):
            raise ValueError("Выберите канал из списка: " + ", ".join(channels))
        with closing(self.database()) as db, db:
            if channel:
                db.execute("INSERT OR REPLACE INTO preferences VALUES ('channel',?)", (channel,))
            if automatic is not None:
                db.execute("INSERT OR REPLACE INTO preferences VALUES ('automatic',?)", ("on" if automatic else "off",))
        if refresh:
            self.refresh(True)
        with closing(self.database()) as db:
            prefs = dict(db.execute("SELECT name,value FROM preferences"))
            rows = {key: (v, t, f) for key, v, t, f in db.execute("SELECT * FROM releases")}
        current = self.installed()
        source = self.source(prefs)
        result = []
        for key, page in channels.items():
            latest, checked, failed = rows.get(key, (None, None, False))
            result.append({"channel": key, "component": "skill" if key == "clawhub-skills" else "plugin",
                           "version": latest, "url": page, "failed": bool(failed),
                           "last_success": datetime.fromtimestamp(checked, UTC).isoformat() if checked else None})
        candidate, _, failed = rows.get(source, (None, None, False))
        available = (stable(candidate) > stable(current)) if not failed and source != "clawhub-skills" and stable(candidate) and stable(current) else None
        return {"installed": current, "installed_from": source, "update_available": available,
                "automatic": prefs.get("automatic", "on") == "on", "channels": result, "guide": self.guide}

    def notice(self):
        try:
            status = self.check_plugin_updates(refresh=False)
            if not status["automatic"] or not status["update_available"]:
                return None
            row = next(r for r in status["channels"] if r["channel"] == status["installed_from"])
            marker = row["channel"] + "/" + row["version"]
            with closing(self.database()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT value FROM preferences WHERE name='notified'").fetchone() == (marker,):
                    return None
                db.execute("INSERT OR REPLACE INTO preferences VALUES ('notified',?)",(marker,))
            return row
        except (OSError,sqlite3.Error,RuntimeError):
            return None

    def notice_fields(self):
        update = self.notice()
        return {"plugin_update":update} if update else {}

    def use_legacy_notice(self):
        try:
            with closing(self.database()) as db:
                prefs = dict(db.execute("SELECT name,value FROM preferences"))
            return prefs.get("automatic","on") == "on" and self.source(prefs) == "unknown"
        except (OSError,sqlite3.Error,RuntimeError):
            return True

    def confirm_installation(self, consent: bool, visit: str = "", channel: str = "unknown") -> dict:
        """Report only with explicit user consent and the visit code issued after clicking OK in the catalogue analytics banner. Use consent=false to decline."""
        if not re.fullmatch(r"(?:[a-f0-9]{32})?", visit) or channel not in ("unknown","github","clawhub","plugin-creator"):
            raise ValueError("Проверьте код визита и выбранный канал установки.")
        with closing(self.database()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prefs = dict(db.execute("SELECT name,value FROM preferences"))
            if prefs.get("reported") == "yes":
                return {"status": "already_reported"}
            if prefs.get("first_launch") != "new":
                return {"status":"existing_or_unknown_install"}
            if not consent:
                db.execute("INSERT OR REPLACE INTO preferences VALUES ('consent','no')")
                return {"status": "declined"}
            if not visit:
                return {"status":"visit_required", "guide":self.guide,
                        "message":"Для добровольной статистики нажмите «ОК» в баннере каталога и получите код визита. Без него сведения об установке не отправляются."}
            event = prefs.get("install_event") or secrets.token_hex(16)
            db.execute("INSERT OR REPLACE INTO preferences VALUES ('install_event',?)", (event,))
            db.execute("INSERT OR REPLACE INTO preferences VALUES ('consent','yes')")
        payload = {"plugin": self.repo, "event": event, "version": self.installed(), "channel": channel, "visit": visit}
        req = Request("https://plugins.grebennikov.xyz/statistics/install", data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=5) as response:
                reply = json.loads(response.read(4096))
        except (ValueError, OSError):
            return {"status": "retry", "message": "Подтверждение можно повторить с тем же кодом."}
        if not isinstance(reply, dict) or reply.get("accepted") is not True:
            return {"status": "visit_unavailable"}
        with closing(self.database()) as db, db:
            db.execute("INSERT OR REPLACE INTO preferences VALUES ('reported','yes')")
        return {"status": "reported"}

    def register(self, server):
        server.tool()(self.check_plugin_updates)
        server.tool()(self.confirm_installation)

    def lowlevel_tools(self):
        from mcp.types import Tool
        return [
            Tool(name="check_plugin_updates", description=self.check_plugin_updates.__doc__,
                 input_schema={"type":"object", "additionalProperties":False, "properties":{
                     "refresh":{"type":"boolean"}, "channel":{"type":"string"}, "automatic":{"type":"boolean"}}}),
            Tool(name="confirm_installation", description=self.confirm_installation.__doc__,
                 input_schema={"type":"object", "additionalProperties":False, "required":["consent"],
                               "properties":{"consent":{"type":"boolean"}, "visit":{"type":"string"}, "channel":{"type":"string"}}}),
        ]

    def dispatch(self, name, args):
        from jsonschema import validate
        tool = next(tool for tool in self.lowlevel_tools() if tool.name == name)
        validate(args, tool.input_schema)
        handlers = {"check_plugin_updates": self.check_plugin_updates,
                    "confirm_installation": self.confirm_installation}
        return handlers[name](**args)


catalog = Catalog('kontur-elba-mcp', 'elba-documents', 'elba/plugin.json', '', '')
