from fastapi.testclient import TestClient

from nodepulse import providers
from nodepulse.inventory import Inventory
from nodepulse.server import create_app, load_token


def _client():
    app = create_app(Inventory(), port=7310, allowed_hosts={"testserver"})
    return TestClient(app)


def test_guards_and_node_api(np_home):
    with _client() as c:
        token = load_token()
        page = c.get("/")
        assert page.status_code == 200 and token in page.text

        assert c.get("/api/state", headers={"host": "evil.example"}).status_code == 421
        assert c.post("/api/jobs", json={"command": "id"}).status_code == 403

        auth = {"x-nodepulse-token": token}
        kinds = {k["kind"]: k["available"] for k in c.get("/api/providers").json()}
        assert kinds["ssh"] and kinds["local"] and kinds["slurm"] is False

        r = c.post("/api/nodes", json={"name": "hpc", "host": "login.example", "kind": "slurm"}, headers=auth)
        assert r.status_code == 400 and "reserved" in r.json()["detail"]

        r = c.post("/api/nodes", json={"name": "gone", "host": "127.0.0.1", "port": 1}, headers=auth)
        assert r.status_code == 200
        body = r.json()
        assert body["added"] and not body["connected"] and "error" in body
        assert "gone" in [n["name"] for n in c.get("/api/nodes").json()]
        assert "gone" in Inventory().nodes  # persisted for the CLI too

        assert c.delete("/api/nodes/gone", headers=auth).status_code == 200
        assert "gone" not in Inventory().nodes


def test_plugin_registration(np_home):
    class Fake:
        def __init__(self, node):
            self.node = node

    providers.register("fake", lambda node, pool, pw: Fake(node), "test provider")
    try:
        from nodepulse.inventory import Node
        from nodepulse.transport import Pool

        inv = Inventory()
        inv.add(Node(name="f1", kind="fake", host="x"))
        t = Pool(inv).transport("f1")
        assert isinstance(t, Fake) and t.node.name == "f1"
    finally:
        providers._registry.pop("fake", None)
