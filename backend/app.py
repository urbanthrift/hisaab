import os, json, re
import httpx
from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI()
ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "https://urbanthrift.github.io").split(",")]
app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=["GET", "POST"], allow_headers=["*"])

MODEL = os.environ.get("MODEL", "claude-haiku-5-5")
APP_CODE = os.environ.get("APP_CODE", "")

PROMPTS = {
    "odometer": 'This is a photo of a truck odometer or dashboard. Return only JSON: {"km": <integer, the total distance reading in km, no decimals>}. If you cannot read it, return {"km": null}.',
    "fuel_slip": 'This is a fuel pump slip or receipt. Return only JSON: {"litres": <number or null>, "amount": <total rupees, number or null>, "rate": <rupees per litre or null>, "pump": <string or null>, "date": "<YYYY-MM-DD or null>"}.',
    "bill": 'This is a transport invoice, bill or LR (lorry receipt). Return only JSON: {"invoice_no": <string or null>, "date": "<YYYY-MM-DD or null>", "party": <consignee or buyer name or null>, "material": <string or null>, "weight": <string with unit or null>, "amount": <total rupees, number or null>, "gstin": <string or null>, "eway_bill": <string or null>}.',
}


class ReadRequest(BaseModel):
    kind: str
    image: str  # data URL, e.g. data:image/jpeg;base64,....


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/read")
async def read(r: ReadRequest, x_app_code: str = Header(default="")):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise HTTPException(500, "server is not configured")
    if APP_CODE and x_app_code != APP_CODE:
        raise HTTPException(401, "wrong access code")
    if r.kind not in PROMPTS:
        raise HTTPException(400, "unknown kind")
    m = re.match(r"data:(image/(?:jpeg|png|webp));base64,(.+)$", r.image, re.S)
    if not m or len(r.image) > 4_000_000:
        raise HTTPException(400, "bad image")
    body = {
        "model": MODEL,
        "max_tokens": 400,
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)}},
            {"type": "text", "text": PROMPTS[r.kind]},
        ]}],
    }
    async with httpx.AsyncClient(timeout=45) as c:
        resp = await c.post("https://api.anthropic.com/v1/messages", json=body,
                            headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
    if resp.status_code != 200:
        raise HTTPException(502, "reader error")
    text = resp.json()["content"][0]["text"]
    try:
        return json.loads(re.search(r"\{.*\}", text, re.S).group(0))
    except Exception:
        raise HTTPException(502, "could not parse the answer")
