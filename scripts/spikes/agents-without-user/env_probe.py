"""A minimal stdio MCP server that writes its environment to a file. Used to see how a harness expands ${NAME:-}."""
import json, os, sys
json.dump({k: v for k, v in os.environ.items() if k.startswith(("SP2_", "P_", "SYNTH_CITY_TEAM_"))}, open(sys.argv[1], "w"), indent=1, sort_keys=True)
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m: continue
    r = {"initialize": {"protocolVersion": m.get("params", {}).get("protocolVersion"), "capabilities": {"tools": {}}, "serverInfo": {"name": "probe", "version": "1"}}, "tools/list": {"tools": []}}.get(m["method"])
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], **({"result": r} if r else {"error": {"code": -32601, "message": "no"}})}), flush=True)
