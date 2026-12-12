"""Print model states on the llama.cpp router and probe /models/unload with a bogus name."""
import json, os, urllib.request, urllib.error

U = os.environ["LLAMA_CPP_URL"].rstrip("/")
d = json.load(urllib.request.urlopen(U + "/models", timeout=15))
for m in d["data"]:
    print(f"{m['id']:<45} {m.get('status', {}).get('value')}")

req = urllib.request.Request(U + "/models/unload", data=json.dumps({"model": "does-not-exist"}).encode(),
                             headers={"Content-Type": "application/json"})
try:
    r = urllib.request.urlopen(req, timeout=15)
    print("unload ->", r.status, r.read()[:300])
except urllib.error.HTTPError as e:
    print("unload ->", e.code, e.read()[:300])
