import os, json, re, time
from collections import defaultdict, deque
import httpx
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI()
ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "https://urbanthrift.github.io").split(",")]
app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=["GET", "POST"], allow_headers=["*"])

APP_CODE = os.environ.get("APP_CODE", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
ANTHROPIC_MODEL = os.environ.get("MODEL", "claude-haiku-5-5")

PROMPTS = {
    "odometer": 'This is a photo of a truck odometer or dashboard. Return only JSON: {"km": <integer, the total distance reading in km, no decimals>}. If you cannot read it, return {"km": null}.',
    "fuel_slip": 'This is a fuel pump slip or receipt. Return only JSON: {"litres": <number or null>, "amount": <total rupees, number or null>, "rate": <rupees per litre or null>, "pump": <string or null>, "date": "<YYYY-MM-DD or null>"}.',
    "bill": 'This is a transport invoice, bill or LR (lorry receipt). Return only JSON: {"invoice_no": <string or null>, "date": "<YYYY-MM-DD or null>", "party": <consignee or buyer name or null>, "material": <string or null>, "weight": <string with unit or null>, "amount": <total rupees, number or null>, "gstin": <string or null>, "eway_bill": <string or null>}.',
}


PER_MIN = int(os.environ.get("PER_MINUTE", "20"))
DAILY = int(os.environ.get("DAILY_LIMIT", "800"))
HITS = defaultdict(deque)
DAY = {"d": None, "n": 0}


def limit(ip):
    now = time.time()
    q = HITS[ip]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= PER_MIN:
        raise HTTPException(429, "too many requests")
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    if DAY["d"] != today:
        DAY["d"], DAY["n"] = today, 0
    if DAY["n"] >= DAILY:
        raise HTTPException(429, "daily limit reached")
    q.append(now)
    DAY["n"] += 1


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
    limit(ip)
    ask = ask_gemini if gkey else ask_anthropic
    text = await ask(gkey or akey, m.group(1), m.group(2), PROMPTS[r.kind])
    try:
        return json.loads(re.search(r"\{.*\}", text, re.S).group(0))
    except Exception:
        raise HTTPException(502, "could not parse the answer")
