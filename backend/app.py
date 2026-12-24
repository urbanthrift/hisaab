import os, json, re, time, base64, hmac, hashlib, secrets
from collections import defaultdict, deque
from datetime import datetime, timezone
import httpx
from fastapi import FastAPI, HTTPException, Header, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI()
ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "https://urbanthrift.github.io").split(",")]
app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=["GET", "POST"], allow_headers=["*"])

APP_CODE = os.environ.get("APP_CODE", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
ANTHROPIC_MODEL = os.environ.get("MODEL", "claude-haiku-5-5")
PER_MIN = int(os.environ.get("PER_MINUTE", "20"))
DAILY = int(os.environ.get("DAILY_LIMIT", "800"))
HITS = defaultdict(deque)
DAY = {"d": None, "n": 0}

PROMPTS = {
    "odometer": 'This is a photo of a truck odometer or dashboard. Return only JSON: {"km": <integer, the total distance reading in km, no decimals>}. If you cannot read it, return {"km": null}.',
    "fuel_slip": 'This is a fuel pump slip or receipt. Return only JSON: {"litres": <number or null>, "amount": <total rupees, number or null>, "rate": <rupees per litre or null>, "pump": <string or null>, "date": "<YYYY-MM-DD or null>"}.',
    "bill": 'This is a transport invoice, bill or LR (lorry receipt). Return only JSON: {"invoice_no": <string or null>, "date": "<YYYY-MM-DD or null>", "party": <consignee or buyer name or null>, "material": <string or null>, "weight": <string with unit or null>, "amount": <total rupees, number or null>, "gstin": <string or null>, "eway_bill": <string or null>}.',
}


def limit(ip, bucket="read", per_min=None):
    now = time.time()
    q = HITS[(ip, bucket)]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= (per_min or PER_MIN):
        raise HTTPException(429, "too many requests")
    if bucket == "read":
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        if DAY["d"] != today:
            DAY["d"], DAY["n"] = today, 0
        if DAY["n"] >= DAILY:
            raise HTTPException(429, "daily limit reached")
        DAY["n"] += 1
    q.append(now)


def client_ip(request):
    return (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()


# ---------- accounts, tokens ----------
KINDS = {"veh", "drv", "trip", "ev", "mnt", "exp", "cfg"}
DRV_EV = {"Start", "Fuel", "Loading", "Unloading", "End"}
DRV_TRIP_FIELDS = ("id", "veh", "drv", "from", "to", "start", "date", "end", "endKm")
OWNER_ONLY_TRIP_FIELDS = ("freight", "exc", "prov")
DEV = 10 ** 9


def now_iso():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def secret():
    s = os.environ.get("SECRET", "").encode()
    if len(s) < 16:
        raise HTTPException(500, "server is not configured")
    return s


def sign(p, days=90):
    p = dict(p, exp=int(time.time() + days * 86400))
    b = base64.urlsafe_b64encode(json.dumps(p).encode()).decode().rstrip("=")
    return b + "." + hmac.new(secret(), b.encode(), hashlib.sha256).hexdigest()


def auth(authorization):
    try:
        b, sig = authorization.removeprefix("Bearer ").strip().split(".")
        if not hmac.compare_digest(sig, hmac.new(secret(), b.encode(), hashlib.sha256).hexdigest()):
            raise ValueError
        p = json.loads(base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)))
        if p["exp"] < time.time():
            raise ValueError
        return p
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "please log in again")


def pwhash(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()


# ---------- database (Supabase over HTTPS). Tests replace DB with an in-memory copy ----------
class Supa:
    def __init__(self):
        self.url = os.environ["SUPABASE_URL"].rstrip("/")
        k = os.environ["SUPABASE_SERVICE_KEY"]
        self.h = {"apikey": k}
        if not k.startswith("sb_"):
            self.h["Authorization"] = "Bearer " + k

    async def _req(self, method, path, ok=(), **kw):
        headers = {**self.h, **kw.pop("headers", {})}
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.request(method, self.url + path, headers=headers, **kw)
        if r.status_code >= 300 and r.status_code not in ok:
            raise HTTPException(502, "database error")
        return r

    async def company(self, code):
        j = (await self._req("GET", "/rest/v1/companies", params={"code": "eq." + code, "select": "*"})).json()
        return j[0] if j else None

    async def create_company(self, code, name, salt, h):
        await self._req("POST", "/rest/v1/companies", json={"code": code, "name": name, "pw_salt": salt, "pw_hash": h}, headers={"Prefer": "return=minimal"})

    async def counter(self, code, which):
        return int((await self._req("POST", "/rest/v1/rpc/next_counter", json={"c": code, "which": which})).json())

    async def upsert(self, code, rows):
        body = [{"company": code, "kind": r["kind"], "id": r["id"], "data": r["data"], "deleted": r["deleted"], "updated_at": r["updated_at"]} for r in rows]
        await self._req("POST", "/rest/v1/records", params={"on_conflict": "company,kind,id"}, json=body, headers={"Prefer": "resolution=merge-duplicates,return=minimal"})

    async def get(self, code, kind, id):
        j = (await self._req("GET", "/rest/v1/records", params={"company": "eq." + code, "kind": "eq." + kind, "id": "eq." + str(id), "select": "kind,id,data,deleted,updated_at"})).json()
        return j[0] if j else None

    async def changes(self, code, since):
        p = {"company": "eq." + code, "select": "kind,id,data,deleted,updated_at", "order": "updated_at.asc", "limit": "2000"}
        if since:
            p["updated_at"] = "gt." + since
        return (await self._req("GET", "/rest/v1/records", params=p)).json()

    async def kinds(self, code, kinds):
        p = {"company": "eq." + code, "kind": "in.(" + ",".join(kinds) + ")", "deleted": "eq.false", "select": "kind,id,data,deleted,updated_at"}
        return (await self._req("GET", "/rest/v1/records", params=p)).json()

    async def put_photo(self, path, mime, data):
        await self._req("POST", "/storage/v1/object/photos/" + path, content=data, headers={"Content-Type": mime, "x-upsert": "true"})

    async def get_photo(self, path):
        r = await self._req("GET", "/storage/v1/object/authenticated/photos/" + path, ok=(400, 404))
        return (r.content, r.headers.get("content-type", "image/jpeg")) if r.status_code == 200 else None


DB = None


def db():
    global DB
    if DB is None:
        if not (os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SERVICE_KEY")):
            raise HTTPException(500, "server is not configured")
        DB = Supa()
    return DB


class NewCompany(BaseModel):
    name: str
    password: str


class OwnerLogin(BaseModel):
    code: str
    password: str
    dev: int = 0


class DriverLogin(BaseModel):
    code: str
    id: str
    dev: int = 0


class Change(BaseModel):
    kind: str
    id: int
    data: dict = {}
    deleted: bool = False


class Sync(BaseModel):
    since: str = ""
    changes: list[Change] = []


class Photo(BaseModel):
    id: int
    image: str


@app.post("/company")
async def new_company(b: NewCompany, request: Request):
    limit(client_ip(request), "login", 10)
    if not (1 <= len(b.name.strip()) <= 60) or len(b.password) < 6:
        raise HTTPException(400, "give a company name and a password of at least 6 characters")
    d = db()
    for _ in range(10):
        code = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(6))
        if not await d.company(code):
            break
    else:
        raise HTTPException(500, "could not make a company code")
    salt = secrets.token_hex(16)
    await d.create_company(code, b.name.strip(), salt, pwhash(b.password, salt))
    dev = await d.counter(code, "dev")
    return {"code": code, "dev": dev, "token": sign({"c": code, "r": "owner", "d": dev})}


@app.post("/login/owner")
async def login_owner(b: OwnerLogin, request: Request):
    limit(client_ip(request), "login", 10)
    d = db()
    c = await d.company(b.code.strip().upper())
    if not c or not hmac.compare_digest(c["pw_hash"], pwhash(b.password, c["pw_salt"])):
        raise HTTPException(401, "wrong company code or password")
    dev = b.dev if b.dev > 0 else await d.counter(c["code"], "dev")
    return {"dev": dev, "name": c["name"], "token": sign({"c": c["code"], "r": "owner", "d": dev})}


@app.post("/login/driver")
async def login_driver(b: DriverLogin, request: Request):
    limit(client_ip(request), "login", 10)
    d = db()
    code, ident = b.code.strip().upper(), b.id.strip().upper()
    c = await d.company(code)
    if not c:
        raise HTTPException(401, "wrong company code")
    rows = await d.kinds(code, ["veh", "drv"])
    drvs = {r["id"]: r for r in rows if r["kind"] == "drv"}
    vehs = {r["id"]: r for r in rows if r["kind"] == "veh"}
    drv = next((r for r in drvs.values() if str(r["data"].get("code", "")).upper() == ident), None)
    if drv:
        veh = next((r for r in vehs.values() if r["data"].get("drv") == drv["id"]), None)
        if not veh:
            raise HTTPException(404, "no vehicle is assigned to you yet")
    else:
        veh = next((r for r in vehs.values() if str(r["data"].get("code", "")).upper() == ident), None)
        if not veh:
            raise HTTPException(404, "this ID was not found")
        drv = drvs.get(veh["data"].get("drv"))
        if not drv:
            raise HTTPException(404, "no driver is assigned to this vehicle yet")
    dev = b.dev if b.dev > 0 else await d.counter(code, "dev")
    tok = sign({"c": code, "r": "driver", "d": dev, "drv": drv["id"], "veh": veh["id"]})
    return {"dev": dev, "name": drv["data"].get("name", ""), "drv": drv["id"], "veh": veh["id"], "token": tok}


def row(kind, id, data, deleted, stamp):
    return {"kind": kind, "id": id, "data": data, "deleted": deleted, "updated_at": stamp}


async def driver_row(d, c, p, ch, stamp):
    x = ch.data
    if ch.kind == "trip" and x.get("veh") == p["veh"] and x.get("drv") == p["drv"]:
        ex = await d.get(c, "trip", ch.id)
        merged = dict(ex["data"]) if ex else {}
        merged.update({k: x[k] for k in DRV_TRIP_FIELDS if k in x})
        return row("trip", ch.id, merged, False, stamp)
    if ch.kind == "ev" and x.get("veh") == p["veh"] and x.get("type") in DRV_EV:
        return row("ev", ch.id, x, False, stamp)
    return None


def visible(p, r):
    if p["r"] == "owner":
        return r
    x, k = r["data"], r["kind"]
    if k == "veh" and r["id"] == p["veh"]:
        return r
    if k == "drv" and r["id"] == p["drv"]:
        return r
    if k == "trip" and x.get("veh") == p["veh"]:
        return dict(r, data={a: b for a, b in x.items() if a not in OWNER_ONLY_TRIP_FIELDS})
    if k == "ev" and x.get("veh") == p["veh"] and x.get("type") != "Expense":
        return r
    return None


@app.post("/sync")
async def sync(b: Sync, authorization: str = Header(default="")):
    p = auth(authorization)
    c, d = p["c"], db()
    if len(b.changes) > 500:
        raise HTTPException(413, "too many changes at once")
    if p["r"] == "driver":
        v = await d.get(c, "veh", p["veh"])
        if not v or v["deleted"] or v["data"].get("drv") != p["drv"]:
            raise HTTPException(403, "your vehicle assignment changed, please log in again")
    stamp, rows = now_iso(), []
    for ch in b.changes:
        if ch.kind not in KINDS:
            continue
        r = await driver_row(d, c, p, ch, stamp) if p["r"] == "driver" else row(ch.kind, ch.id, ch.data, ch.deleted, stamp)
        if not r:
            continue
        if r["kind"] == "trip":
            ex = await d.get(c, "trip", r["id"])
            if not r["data"].get("no"):
                r["data"]["no"] = (ex["data"].get("no") if ex else None) or await d.counter(c, "trip")
        rows.append(r)
    if rows:
        await d.upsert(c, rows)
    out = await d.changes(c, b.since)
    seen = [v for v in (visible(p, r) for r in out) if v]
    return {"changes": seen, "cursor": out[-1]["updated_at"] if out else b.since}


def photo_ok(p, id):
    return p["r"] == "owner" or id // DEV == p["d"]


@app.post("/photo")
async def put_photo(b: Photo, authorization: str = Header(default="")):
    p = auth(authorization)
    m = re.match(r"data:(image/(?:jpeg|png|webp));base64,(.+)$", b.image, re.S)
    if not m or len(b.image) > 600_000 or not photo_ok(p, b.id):
        raise HTTPException(400, "bad photo")
    await db().put_photo(f"{p['c']}/{b.id}", m.group(1), base64.b64decode(m.group(2)))
    return {"ok": True}


@app.get("/photo/{pid}")
async def get_photo(pid: int, authorization: str = Header(default="")):
    p = auth(authorization)
    if not photo_ok(p, pid):
        raise HTTPException(403, "not allowed")
    got = await db().get_photo(f"{p['c']}/{pid}")
    if not got:
        raise HTTPException(404, "no photo")
    return Response(content=got[0], media_type=got[1])


class ReadRequest(BaseModel):
    kind: str
    image: str  # data URL, e.g. data:image/jpeg;base64,....


async def ask_gemini(key, mime, data, prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    body = {"contents": [{"parts": [{"inline_data": {"mime_type": mime, "data": data}}, {"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"}}
    async with httpx.AsyncClient(timeout=45) as c:
        r = await c.post(url, json=body, headers={"x-goog-api-key": key})
    if r.status_code == 429:
        raise HTTPException(429, "free limit reached, try again later")
    if r.status_code != 200:
        raise HTTPException(502, "reader error")
    return r.json()["candidates"][0]["content"]["parts"][0]["text"]


async def ask_anthropic(key, mime, data, prompt):
    body = {"model": ANTHROPIC_MODEL, "max_tokens": 400, "messages": [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}},
        {"type": "text", "text": prompt}]}]}
    async with httpx.AsyncClient(timeout=45) as c:
        r = await c.post("https://api.anthropic.com/v1/messages", json=body,
                         headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
    if r.status_code != 200:
        raise HTTPException(502, "reader error")
    return r.json()["content"][0]["text"]


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/read")
async def read(r: ReadRequest, request: Request, x_app_code: str = Header(default="")):
    gkey, akey = os.environ.get("GEMINI_API_KEY"), os.environ.get("ANTHROPIC_API_KEY")
    if not (gkey or akey):
        raise HTTPException(500, "server is not configured")
    if APP_CODE and x_app_code != APP_CODE:
        raise HTTPException(401, "wrong access code")
    if r.kind not in PROMPTS:
        raise HTTPException(400, "unknown kind")
    m = re.match(r"data:(image/(?:jpeg|png|webp));base64,(.+)$", r.image, re.S)
    if not m or len(r.image) > 4_000_000:
        raise HTTPException(400, "bad image")
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()
    limit(ip, "read")
    ask = ask_gemini if gkey else ask_anthropic
    text = await ask(gkey or akey, m.group(1), m.group(2), PROMPTS[r.kind])
    try:
        return json.loads(re.search(r"\{.*\}", text, re.S).group(0))
    except Exception:
        raise HTTPException(502, "could not parse the answer")
