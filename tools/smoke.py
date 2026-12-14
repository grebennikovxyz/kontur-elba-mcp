"""Exercise the packaged stdio command. With --live only GET requests are made."""
import asyncio
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def check(live):
    root = Path(__file__).resolve().parents[1] / "elba"
    manifest = json.loads((root / "mcp.json").read_bytes())["mcpServers"]["elba-documents"]
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "LOCALAPPDATA", "APPDATA", "USERPROFILE",
                                       "TEMP", "TMP", "UV_CACHE_DIR", "UV_PYTHON", "UV_LINK_MODE") if k in os.environ}
    if live:
        env["ELBA_API_TOKEN"] = os.environ["ELBA_API_TOKEN"]
    args = [a.replace("${PLUGIN_ROOT}", str(root)) for a in manifest["args"]]
    params = StdioServerParameters(command=manifest["command"], args=args, cwd=root, env=env)
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        listing = await session.list_tools()
        required = {"issue_document", "invoice_pdf", "ensure_contractor", "document_fields",
                    "create_m2", "find_documents", "setup_dadata", "resolve_party", "read_cabinet"}
        assert required <= {t.name for t in listing.tools}
        print(f"stdio initialized; {len(listing.tools)} tools")
        local = await session.call_tool("document_fields", {"kind":"bill"})
        assert not local.is_error and "warehouseItems" in local.content[0].text
        if live:
            async def read(name, args):
                result = await session.call_tool(name, args)
                if result.is_error:
                    raise RuntimeError(name + ": " + result.content[0].text)
                return json.loads(result.content[0].text)
            orgs = (await read("list_organizations", {"limit":2}))["organizations"]
            assert orgs
            org = orgs[0]["id"]
            for op, key in [("list_bank_accounts","bankAccounts"),("list_document_templates","documentTemplates")]:
                page = await read(op, {"organizationId":org, "limit":1})
                assert isinstance(page[key], list)
                print(op, "OK")
            print("list_organizations OK")


if __name__ == "__main__":
    asyncio.run(check("--live" in sys.argv))
