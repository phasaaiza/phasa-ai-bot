Python
import os
from fastapi import FastAPI, Request, Response, HTTPException

app = FastAPI(title="Phasa AI WhatsApp Tutor")

VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "phasa_verify_2026")

@app.get("/")
@app.get("/health")
def health_check():
    return {"status": "online", "service": "Phasa AI CAPS Tutor"}

@app.get("/webhook")
def verify_webhook(request: Request):
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")

    if mode == "subscribe" and token == VERIFY_TOKEN:
        return Response(content=challenge, media_type="text/plain")
    raise HTTPException(status_code=403, detail="Verification token mismatch")

@app.post("/webhook")
async def receive_message(request: Request):
    data = await request.json()
    print("Incoming WhatsApp payload:", data)
    return {"status": "received"}
