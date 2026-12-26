"""Faux serveur Anthropic local : fait tourner le vrai programme claude sans compte, sans clé et sans forfait."""
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Scenario:
    def __init__(self):
        self.remettre()

    def remettre(self, **k):
        self.u5, self.u7, self.fin7 = 0.10, 0.20, 3.5 * 86400
        self.mode = "ok"              # ok | limite | cle | credits | credits_actifs
        self.modeles_en_panne = ()    # ex. ("opus",)
        self.invalides = 0            # nombre de réponses volontairement fausses
        self.lenteur = 0.0
        self.table = 0                # la table que Claude choisit : la première, ou -1 pour « ne pas s'en servir »
        self.appels = []
        self.verrou = threading.Lock()
        self.__dict__.update(k)


S = Scenario()


def bornes(texte):
    m = re.search(r"(?:Displayed range: |grid from )(\S+(?: \d\d:\d\d UTC)?) to (\S+(?: \d\d:\d\d UTC)?)[.,]", texte)
    if not m:
        return None
    def lire(s):
        s = s.rstrip(".")
        if "UTC" in s:
            from datetime import datetime, timezone
            return datetime.strptime(s, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc).timestamp()
        return float(s.replace(",", ""))
    return lire(m.group(1)), lire(m.group(2)), "UTC" in m.group(1)


def exemple(schema, texte, invalide, cle=""):
    if cle == "percentiles":
        a, b, date = bornes(texte)
        noms = list(schema["properties"])
        vals = [a + (b - a) * (0.25 + 0.5 * i / (len(noms) - 1)) for i in range(len(noms))]
        if invalide:
            vals.reverse()
        if date:
            from datetime import datetime, timezone
            vals = [datetime.fromtimestamp(v, timezone.utc).strftime("%Y-%m-%dT%H:%M") for v in vals]
        return dict(zip(noms, vals))
    if cle == "probabilities":
        noms = list(schema["properties"])
        poids = [i + 1 for i in range(len(noms))]
        return {n: round(p / sum(poids) * (1.4 if invalide else 1), 6) for n, p in zip(noms, poids)}
    t = schema.get("type")
    if t == "object":
        return {k: exemple(v, texte, invalide, k) for k, v in schema.get("properties", {}).items()}
    if t == "array":
        return ["https://exemple.org/source"]
    if "enum" in schema:
        return schema["enum"][S.table]
    if t == "number":
        return 0.37
    return "Analyse factice SECRET-RAISONNEMENT."


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, code, obj, entetes=()):
        b = json.dumps(obj).encode()
        self.send_response(code)
        for k, v in [("content-type", "application/json"), ("content-length", str(len(b)))] + list(entetes):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("content-length", "0")
        self.end_headers()

    def do_GET(self):
        self._json(404, {"type": "error", "error": {"type": "not_found_error", "message": "absent"}})

    def limites(self):
        r5, r7 = int(time.time()) + 7200, int(time.time() + S.fin7)
        etat = "rejected" if S.mode == "limite" else "allowed"
        h = {"status": etat, "reset": r5, "representative-claim": "five_hour", "5h-status": etat, "5h-utilization": 1.0 if S.mode == "limite" else S.u5, "5h-reset": r5,
             "7d-status": "allowed", "7d-utilization": S.u7, "7d-reset": r7, "overage-status": "rejected", "overage-disabled-reason": "org_level_disabled"}
        if S.mode in ("credits", "credits_actifs"):
            h.pop("overage-disabled-reason")
            h.update({"overage-status": "allowed", "overage-reset": r7})
        if S.mode == "credits":
            h.update({"status": "rejected", "5h-status": "rejected", "5h-utilization": 1.0, "overage-in-use": "true"})
        return [("anthropic-ratelimit-unified-" + k, str(v)) for k, v in h.items()]

    def do_POST(self):
        d = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        if "count_tokens" in self.path or "/messages" not in self.path:
            return self._json(200, {"input_tokens": 10})
        texte = json.dumps(d.get("messages", []), ensure_ascii=False)
        outil = next((t for t in d.get("tools", []) if t.get("name") == "StructuredOutput"), None)
        with S.verrou:
            S.appels.append({"modele": d.get("model"), "outils": sorted(t.get("name") for t in d.get("tools", [])), "effort": (d.get("output_config") or {}).get("effort"),
                             "auth": self.headers.get("authorization"), "cle_api": self.headers.get("x-api-key"), "texte": texte, "structure": bool(outil)})
        if S.mode == "cle":
            return self._json(401, {"type": "error", "error": {"type": "authentication_error", "message": "OAuth token has expired."}})
        if S.mode == "limite":
            return self._json(429, {"type": "error", "error": {"type": "rate_limit_error", "message": "limit"}}, self.limites() + [("x-should-retry", "false")])
        if any(m in d.get("model", "") for m in S.modeles_en_panne):
            return self._json(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "modele indisponible"}})
        if outil and S.lenteur:
            time.sleep(S.lenteur)
        deja = "tool_result" in texte
        if outil and not deja:
            with S.verrou:
                invalide = S.invalides > 0
                S.invalides -= invalide
            brut = json.loads(texte)
            demande = "\n".join(b.get("text", "") for m in brut for b in (m["content"] if isinstance(m["content"], list) else [{"text": m["content"]}]) if isinstance(b, dict))
            bloc = {"type": "tool_use", "id": f"toolu_{time.time_ns()}", "name": "StructuredOutput", "input": {}}
            delta, arret = {"type": "input_json_delta", "partial_json": json.dumps(exemple(outil["input_schema"], demande, invalide))}, "tool_use"
        else:
            bloc, delta, arret = {"type": "text", "text": ""}, {"type": "text_delta", "text": "OK"}, "end_turn"
        ev = [{"type": "message_start", "message": {"id": f"msg_{time.time_ns()}", "type": "message", "role": "assistant", "model": d.get("model"), "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1000, "output_tokens": 1}}},
              {"type": "content_block_start", "index": 0, "content_block": bloc}, {"type": "content_block_delta", "index": 0, "delta": delta}, {"type": "content_block_stop", "index": 0},
              {"type": "message_delta", "delta": {"stop_reason": arret, "stop_sequence": None}, "usage": {"output_tokens": 50}}, {"type": "message_stop"}]
        b = "".join(f"event: {x['type']}\ndata: {json.dumps(x)}\n\n" for x in ev).encode()
        try:
            self.send_response(200)
            for k, v in [("content-type", "text/event-stream"), ("content-length", str(len(b)))] + self.limites():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError):
            pass


def demarrer():
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{s.server_port}"
