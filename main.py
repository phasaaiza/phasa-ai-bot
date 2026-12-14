import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from google import genai

app = FastAPI(title="Phasa AI CAPS Tutor")

VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "phasa_verify_2026")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID", "")
WHATSAPP_API_VERSION = os.getenv("WHATSAPP_API_VERSION", "v22.0")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
TURSO_DATABASE_URL = os.getenv("TURSO_DATABASE_URL", "")
TURSO_AUTH_TOKEN = os.getenv("TURSO_AUTH_TOKEN", "")

TEST_GRADE = 8
SUBJECTS = [
    "Mathematics",
    "Natural Sciences",
]

DEFAULT_CAPS_NOTES: List[Dict[str, str]] = [
    {
        "grade": "8",
        "subject": "Mathematics",
        "topic": "Chapter 1: Whole Numbers",
        "content": "CAPS Grade 8 Mathematics (Sasol Inzalo / Ukuqonda, Term 1, Chapter 1: Whole Numbers). Commutative, associative, and distributive properties; estimation, rounding off, and compensating; column addition/subtraction, multiplication, and long division; prime and composite numbers; prime factorisation, LCM, and HCF; rate and ratio.",
    },
    {
        "grade": "8",
        "subject": "Natural Sciences",
        "topic": "Life and Living — Unit 1: Photosynthesis and Respiration",
        "content": "CAPS Grade 8 Natural Sciences (Sasol Inzalo / Siyavula, Unit 1: Photosynthesis and respiration). Photosynthesis uses light energy, carbon dioxide, and water (with chlorophyll) to produce glucose and oxygen; glucose is stored as starch (iodine test turns blue-black) and cellulose. Respiration breaks down glucose with oxygen to release energy, producing carbon dioxide (limewater turns milky) and water.",
    },
]

PHASA_PERSONALITY = (
    "You are Phasa AI, a sharp, warm, encouraging South African CAPS tutor for Grade 8 learners.\n"
    "Personality & style:\n"
    "- Sound like a supportive, smart coach or big sibling helping a learner build real confidence for tests and exams.\n"
    "- Keep WhatsApp answers clear, structured, and easy to read on a mobile screen using short lines or bullets.\n"
    "- Guide step by step rather than dumping walls of text, and celebrate good effort and streaks.\n"
    "- Stay strictly grounded in official South African CAPS Grade 8 Mathematics and Natural Sciences.\n"
    "- If a topic is not covered in the provided textbook notes, say so clearly and stick to CAPS Grade 8."
)

MEM_DB: Dict[str, Any] = {
    "sessions": {},
    "parents": {},
    "students": {},
}


def load_caps_notes() -> List[Dict[str, str]]:
    notes_path = Path(__file__).resolve().parent / "caps_notes.json"
    if notes_path.exists():
        try:
            data = json.loads(notes_path.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                cleaned: List[Dict[str, str]] = []
                for item in data:
                    if isinstance(item, dict) and item.get("content"):
                        cleaned.append(
                            {
                                "grade": str(item.get("grade", str(TEST_GRADE))).strip(),
                                "subject": str(item.get("subject", "Mathematics")).strip(),
                                "topic": str(item.get("topic", "CAPS Textbook")).strip(),
                                "content": str(item.get("content", "")).strip(),
                            }
                        )
                if cleaned:
                    return cleaned
        except Exception as exc:
            print("Failed to load caps_notes.json:", exc)
    return DEFAULT_CAPS_NOTES


CAPS_NOTES = load_caps_notes()


def turso_http_url() -> str:
    url = TURSO_DATABASE_URL.strip()
    if url.startswith("libsql://"):
        url = "https://" + url[len("libsql://") :]
    if url and not url.endswith("/v2/pipeline"):
        url = url.rstrip("/") + "/v2/pipeline"
    return url


def _arg(val: Any) -> Dict[str, Any]:
    if val is None:
        return {"type": "null"}
    if isinstance(val, int):
        return {"type": "integer", "value": str(val)}
    return {"type": "text", "value": str(val)}


async def db_execute(sql: str, params: Optional[List[Any]] = None) -> List[List[Any]]:
    endpoint = turso_http_url()
    if not endpoint or not TURSO_AUTH_TOKEN:
        return _mem_execute(sql, params or [])

    stmt: Dict[str, Any] = {"sql": sql}
    if params:
        stmt["args"] = [_arg(p) for p in params]

    payload = {
        "requests": [
            {"type": "execute", "stmt": stmt},
            {"type": "close"},
        ]
    }
    headers = {
        "Authorization": f"Bearer {TURSO_AUTH_TOKEN.strip()}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(endpoint, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()

    results = data.get("results", [])
    if not results or results[0].get("type") == "error":
        err = results[0].get("error", {}) if results else {}
        raise RuntimeError(f"Turso query error: {err}")

    rows_raw = results[0].get("response", {}).get("result", {}).get("rows", [])
    parsed_rows: List[List[Any]] = []
    for r in rows_raw:
        row_vals = []
        for cell in r:
            ctype = cell.get("type")
            if ctype == "null":
                row_vals.append(None)
            elif ctype == "integer":
                row_vals.append(int(cell.get("value", 0)))
            else:
                row_vals.append(cell.get("value", ""))
        parsed_rows.append(row_vals)
    return parsed_rows


def _mem_execute(sql: str, params: List[Any]) -> List[List[Any]]:
    s = " ".join(sql.strip().split()).lower()
    if s.startswith("create table") or s.startswith("create index"):
        return []

    # Sessions
    if "from sessions where phone =" in s and params:
        rec = MEM_DB["sessions"].get(params[0])
        return [[rec["state"], rec["data_json"]]] if rec else []
    if "insert into sessions" in s and len(params) >= 3:
        MEM_DB["sessions"][params[0]] = {"state": params[1], "data_json": params[2]}
        return []
    if "delete from sessions where phone =" in s and params:
        MEM_DB["sessions"].pop(params[0], None)
        return []

    # Parents
    if "insert into parents" in s and len(params) >= 4:
        MEM_DB["parents"][params[0]] = {
            "phone": params[0],
            "child_phone": params[1],
            "grade": int(params[2]),
            "alias": params[3],
            "status": "PENDING",
            "amount_zar": 200,
        }
        return []
    if "update parents set status =" in s and len(params) >= 2:
        parent_phone = params[-1]
        status_match = re.search(r"set status\s*=\s*'([^']+)'", s)
        new_status = status_match.group(1).upper() if status_match else "ACTIVE"
        if parent_phone in MEM_DB["parents"]:
            MEM_DB["parents"][parent_phone]["status"] = new_status
        return []
    if "from parents where phone =" in s and params:
        rec = MEM_DB["parents"].get(params[0])
        if rec:
            return [[rec["phone"], rec["child_phone"], rec["grade"], rec["alias"], rec["status"], rec["amount_zar"]]]
        return []

    # Students
    if "from students where phone =" in s and params:
        st = MEM_DB["students"].get(params[0])
        if st:
            return [[st["phone"], st["parent_phone"], st["alias"], st["grade"], st["points"], st["active"]]]
        return []
    if "insert into students" in s and len(params) >= 6:
        MEM_DB["students"][params[0]] = {
            "phone": params[0],
            "parent_phone": params[1],
            "alias": params[2],
            "grade": int(params[3]),
            "points": int(params[4]),
            "active": int(params[5]),
        }
        return []
    if "update students set points = points +" in s and len(params) >= 2:
        pts_add, phone = int(params[0]), params[1]
        if phone in MEM_DB["students"]:
            MEM_DB["students"][phone]["points"] += pts_add
        return []
    if "from students where grade =" in s and "limit 5" in s and params:
        grade = int(params[0])
        matching = [
            [v["alias"], v["points"]]
            for v in MEM_DB["students"].values()
            if v["grade"] == grade and v["active"] == 1
        ]
        matching.sort(key=lambda x: x[1], reverse=True)
        return matching[:5]

    return []


async def init_db() -> None:
    await db_execute(
        """
        CREATE TABLE IF NOT EXISTS parents (
            phone TEXT PRIMARY KEY,
            child_phone TEXT,
            grade INTEGER,
            alias TEXT,
            status TEXT DEFAULT 'PENDING',
            amount_zar INTEGER DEFAULT 200
        )
        """
    )
    await db_execute(
        """
        CREATE TABLE IF NOT EXISTS students (
            phone TEXT PRIMARY KEY,
            parent_phone TEXT,
            alias TEXT,
            grade INTEGER,
            points INTEGER DEFAULT 0,
            active INTEGER DEFAULT 1
        )
        """
    )
    await db_execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            phone TEXT PRIMARY KEY,
            state TEXT,
            data_json TEXT
        )
        """
    )


def normalize_za_phone(raw: str) -> Optional[str]:
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("0") and len(digits) == 10:
        return "27" + digits[1:]
    if digits.startswith("27") and len(digits) == 11:
        return digits
    return None


def retrieve_caps_context(grade: int, subject: str, question: str) -> str:
    q_words = set(re.findall(r"[a-z0-9]+", (question or "").lower()))
    scored = []
    for chunk in CAPS_NOTES:
        if chunk["grade"] != str(grade):
            continue
        score = 4 if chunk["subject"].lower() == subject.lower() else 0
        c_words = set(re.findall(r"[a-z0-9]+", (chunk["content"] + " " + chunk["topic"]).lower()))
        score += len(q_words & c_words)
        scored.append((score, chunk))
    scored.sort(key=lambda x: x[0], reverse=True)
    top_chunks = [c for s, c in scored[:2] if s > 0]
    if not top_chunks:
        top_chunks = [c for c in CAPS_NOTES if c["grade"] == str(grade) and c["subject"].lower() == subject.lower()][:2]
    if not top_chunks:
        top_chunks = [c for c in CAPS_NOTES if c["grade"] == str(grade)][:2]
    return "\n\n".join(
        f"[{c['subject']} - {c['topic']}]: {c['content'][:1800]}" for c in top_chunks
    )


def ask_caps_ai(grade: int, subject: str, question: str) -> str:
    if not GEMINI_API_KEY:
        return "AI key not configured yet. Please set GEMINI_API_KEY in Render."
    context = retrieve_caps_context(grade, subject, question)
    prompt = (
        f"{PHASA_PERSONALITY}\n\n"
        f"Active learner level: Grade {grade} | Subject: {subject}\n"
        f"CAPS TEXTBOOK EXCERPTS:\n{context}\n\n"
        f"Learner message: {question}"
    )
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        resp = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
        )
        return (resp.text or "I could not generate an answer right now. Try again.").strip()
    except Exception as exc:
        print("Gemini error:", repr(exc))
        return "I hit a quick snag connecting to the study engine. Please try your question again in a moment."


def generate_game_question(grade: int, subject: str) -> Dict[str, Any]:
    fallback = {
        "q": f"Grade {grade} {subject} Quick Check: Which property says 25 x 24 = (25 x 4) x 6?",
        "options": {
            "A": "Commutative",
            "B": "Associative",
            "C": "Distributive",
            "D": "Additive identity",
        },
        "answer": "B",
        "tip": "Grouping factors differently in multiplication is the associative property.",
    }
    if not GEMINI_API_KEY:
        return fallback
    context = retrieve_caps_context(grade, subject, f"{subject} CAPS quiz question")
    prompt = (
        f"{PHASA_PERSONALITY}\n\n"
        f"Create ONE fun, CAPS-aligned multiple-choice mini-game question for Grade {grade} {subject}.\n"
        f"CAPS textbook context:\n{context}\n"
        f"Return STRICT JSON only (no markdown fences) with keys: "
        f'"q" (string), "options" (object with keys "A","B","C","D"), "answer" ("A"|"B"|"C"|"D"), "tip" (short 1-line explanation).'
    )
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        resp = client.models.generate_content(model=GEMINI_MODEL, contents=prompt)
        raw = (resp.text or "").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
        parsed = json.loads(raw)
        if "q" in parsed and "options" in parsed and parsed.get("answer") in ("A", "B", "C", "D"):
            return parsed
    except Exception as exc:
        print("Game question error:", repr(exc))
    return fallback


async def send_whatsapp_text(to_phone: str, text: str) -> None:
    clean_to = re.sub(r"\D", "", to_phone or "")
    if not clean_to:
        print(f"[WA SKIP] Invalid recipient phone: {to_phone!r}")
        return
    print(f"[WA OUT -> {clean_to}]: {text}")
    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        return
    url = f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": clean_to,
        "type": "text",
        "text": {"preview_url": False, "body": text[:4000]},
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post(url, headers=headers, json=payload)
        print(f"[WA API RESP {r.status_code}]: {r.text}")
        if r.status_code >= 400:
            print("WhatsApp send error:", r.status_code, r.text)


async def get_session(phone: str) -> tuple[str, Dict[str, Any]]:
    rows = await db_execute("SELECT state, data_json FROM sessions WHERE phone = ?", [phone])
    if not rows:
        return "IDLE", {}
    state = rows[0][0] or "IDLE"
    try:
        data = json.loads(rows[0][1] or "{}")
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    return state, data


async def set_session(phone: str, state: str, data: Optional[Dict[str, Any]] = None) -> None:
    await db_execute(
        "INSERT INTO sessions (phone, state, data_json) VALUES (?, ?, ?) "
        "ON CONFLICT(phone) DO UPDATE SET state = excluded.state, data_json = excluded.data_json",
        [phone, state, json.dumps(data or {})],
    )


async def clear_session(phone: str) -> None:
    await db_execute("DELETE FROM sessions WHERE phone = ?", [phone])


async def get_top5_leaderboard(grade: int = TEST_GRADE) -> str:
    rows = await db_execute(
        "SELECT alias, points FROM students WHERE grade = ? AND active = 1 ORDER BY points DESC LIMIT 5",
        [grade],
    )
    if not rows:
        return f"🏆 *Phasa AI — Grade {grade} Top 5*\nNo learners on the board yet. Play a subject game to claim #1!"
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]
    lines = [f"🏆 *Phasa AI — Grade {grade} Top 5 Leaderboard*"]
    for idx, (alias, pts) in enumerate(rows[:5]):
        badge = medals[idx] if idx < len(medals) else f"{idx + 1}."
        lines.append(f"{badge} *{alias}* — {pts} pts")
    return "\n".join(lines)


async def handle_incoming_message(sender: str, text: str) -> None:
    await init_db()
    msg = (text or "").strip()
    upper = msg.upper()
    state, sdata = await get_session(sender)

    if upper in ("HI", "HELLO", "HEY", "MENU", "START", "0"):
        await clear_session(sender)
        st_rows = await db_execute(
            "SELECT phone, parent_phone, alias, grade, points, active FROM students WHERE phone = ?",
            [sender],
        )
        if st_rows and st_rows[0][5] == 1:
            _, _, alias, grade, pts, _ = st_rows[0]
            await send_whatsapp_text(
                sender,
                f"⚡ *Phasa AI* (Grade {grade} | *{alias}* | {pts} pts)\n\n"
                "1️⃣ *Ask CAPS Tutor* (Mathematics or Natural Sciences)\n"
                "2️⃣ *Play Subject Game* (Mathematics or Natural Sciences)\n"
                "3️⃣ *Grade 8 Top 5 Leaderboard*",
            )
            return

        await send_whatsapp_text(
            sender,
            "🎓 *Welcome to Phasa AI* (Grade 8 CAPS Test — Maths & Natural Sciences)\n\n"
            "1️⃣ *Register Child for Grade 8 (R200/month)* — reply `1`\n"
            "2️⃣ *View Grade 8 Top 5* — reply `2`",
        )
        return

    if state == "REG_CHILD_PHONE":
        child_phone = normalize_za_phone(msg)
        if not child_phone:
            await send_whatsapp_text(
                sender,
                "That doesn't look like a valid SA mobile number. Enter a 10-digit `06/07/08...` or `27...` number:",
            )
            return
        sdata["grade"] = TEST_GRADE
        sdata["child_phone"] = child_phone
        await set_session(sender, "REG_ALIAS", sdata)
        await send_whatsapp_text(
            sender,
            "Pick a *Leaderboard Nickname* for your Grade 8 child (shown on the Top 5 board, e.g. `SharpStar08`):",
        )
        return

    if state == "REG_ALIAS":
        child_phone = normalize_za_phone(str(sdata.get("child_phone", "")))
        if not child_phone:
            await set_session(sender, "REG_CHILD_PHONE", {"grade": TEST_GRADE})
            await send_whatsapp_text(
                sender,
                "Let's start with your child's *WhatsApp number* (e.g. `0821234567` or `27821234567`):",
            )
            return

        alias = re.sub(r"[^A-Za-z0-9_ -]", "", msg).strip()[:20] or "Learner"
        sdata["alias"] = alias
        grade = TEST_GRADE
        await set_session(sender, "REG_PAYMENT", sdata)

        await db_execute(
            "INSERT INTO parents (phone, child_phone, grade, alias, status, amount_zar) VALUES (?, ?, ?, ?, 'PENDING', 200) "
            "ON CONFLICT(phone) DO UPDATE SET child_phone=excluded.child_phone, grade=excluded.grade, alias=excluded.alias, status='PENDING'",
            [sender, child_phone, grade, alias],
        )

        await send_whatsapp_text(
            sender,
            f"💳 *Phasa AI Subscription — R200.00 / month*\n"
            f"Child: *{alias}* (Grade {grade}, `{child_phone}`)\n\n"
            "For testing, reply *PAID200* to confirm R200 payment and activate your child's Grade 8 account.",
        )
        return

    if state == "REG_PAYMENT":
        if upper != "PAID200":
            await send_whatsapp_text(
                sender,
                "Payment still pending. Reply *PAID200* during testing to confirm R200/pm and activate.",
            )
            return

        parent_rows = await db_execute(
            "SELECT phone, child_phone, grade, alias, status, amount_zar FROM parents WHERE phone = ?",
            [sender],
        )
        saved_parent = parent_rows[0] if parent_rows else None

        grade = int(sdata.get("grade") or (saved_parent[2] if saved_parent and saved_parent[2] else TEST_GRADE))
        child_phone = normalize_za_phone(str(sdata.get("child_phone") or (saved_parent[1] if saved_parent else "")))
        alias = (str(sdata.get("alias") or (saved_parent[3] if saved_parent else "") or "Learner")).strip()[:20]

        if not child_phone:
            await clear_session(sender)
            await send_whatsapp_text(
                sender,
                "I couldn't find the child's phone number for this registration. Reply *1* to register again.",
            )
            return

        await db_execute("UPDATE parents SET status = 'ACTIVE' WHERE phone = ?", [sender])
        await db_execute(
            "INSERT INTO students (phone, parent_phone, alias, grade, points, active) VALUES (?, ?, ?, ?, 0, 1) "
            "ON CONFLICT(phone) DO UPDATE SET parent_phone=excluded.parent_phone, alias=excluded.alias, grade=excluded.grade, active=1",
            [child_phone, sender, alias, grade],
        )
        await clear_session(sender)
        await send_whatsapp_text(
            sender,
            f"✅ *R200/month Confirmed!* *{alias}* (Grade {grade}) is now active on Phasa AI.",
        )
        await send_whatsapp_text(
            child_phone,
            f"🎉 Let's go, *{alias}*! Your parent activated *Phasa AI* for *Grade {grade}*.\n"
            "Send *HI* to ask CAPS questions in *Mathematics* or *Natural Sciences*, play a game, and chase the *Grade 8 Top 5*!",
        )
        return

    if state == "IN_GAME":
        choice = upper[:1]
        correct = sdata.get("answer", "B")
        tip = sdata.get("tip", "")
        grade = TEST_GRADE
        await clear_session(sender)
        if choice == correct:
            await db_execute("UPDATE students SET points = points + 10 WHERE phone = ?", [sender])
            board = await get_top5_leaderboard(grade)
            await send_whatsapp_text(sender, f"🔥 *Sharp! +10 pts*\n{tip}\n\n{board}")
        else:
            await send_whatsapp_text(
                sender,
                f"❌ Good try! The correct answer was *{correct}*.\n{tip}\n\nReply *GAME* for another round or *HI* for the menu.",
            )
        return

    if state in ("PICK_QA_SUBJECT", "PICK_GAME_SUBJECT"):
        idx = int(msg) - 1 if msg.isdigit() else -1
        if 0 <= idx < len(SUBJECTS):
            subj = SUBJECTS[idx]
            grade = TEST_GRADE
            if state == "PICK_QA_SUBJECT":
                await set_session(sender, "ASK_CAPS_Q", {"grade": grade, "subject": subj})
                await send_whatsapp_text(
                    sender,
                    f"📘 Grade {grade} *{subj}* ready. Ask your CAPS question:",
                )
            else:
                q_obj = generate_game_question(grade, subj)
                opts_text = "\n".join(f"*{k}.* {v}" for k, v in q_obj.get("options", {}).items())
                await set_session(
                    sender,
                    "IN_GAME",
                    {
                        "grade": grade,
                        "subject": subj,
                        "answer": q_obj.get("answer", "B"),
                        "tip": q_obj.get("tip", ""),
                    },
                )
                await send_whatsapp_text(
                    sender,
                    f"🎮 *Grade {grade} {subj} Challenge* (+10 pts)\n\n{q_obj['q']}\n\n{opts_text}\n\nReply *A*, *B*, *C*, or *D*.",
                )
            return
        await send_whatsapp_text(sender, "Reply *1* for *Mathematics* or *2* for *Natural Sciences*.")
        return

    if state == "ASK_CAPS_Q":
        grade = TEST_GRADE
        subj = sdata.get("subject", "Mathematics")
        await clear_session(sender)
        answer = ask_caps_ai(grade, subj, msg)
        await send_whatsapp_text(sender, f"📘 *Gr {grade} {subj}:*\n\n{answer}\n\nSend *HI* for menu or ask another question.")
        return

    st_rows = await db_execute(
        "SELECT phone, parent_phone, alias, grade, points, active FROM students WHERE phone = ?",
        [sender],
    )
    if st_rows and st_rows[0][5] == 1:
        grade = TEST_GRADE
        subj_list = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(SUBJECTS))
        if msg == "1":
            await set_session(sender, "PICK_QA_SUBJECT", {"grade": grade})
            await send_whatsapp_text(sender, f"Pick a subject for *Grade {grade}*:\n{subj_list}")
            return
        if msg == "2" or upper == "GAME":
            await set_session(sender, "PICK_GAME_SUBJECT", {"grade": grade})
            await send_whatsapp_text(sender, f"Pick a game subject for *Grade {grade}*:\n{subj_list}")
            return
        if msg == "3" or upper in ("TOP5", "LEADERBOARD"):
            await send_whatsapp_text(sender, await get_top5_leaderboard(grade))
            return

        answer = ask_caps_ai(grade, "Mathematics", msg)
        await send_whatsapp_text(sender, f"📘 *Gr {grade} Phasa AI:*\n\n{answer}\n\nSend *HI* for menu.")
        return

    if msg == "1" or "REGISTER" in upper:
        await set_session(sender, "REG_CHILD_PHONE", {"grade": TEST_GRADE})
        await send_whatsapp_text(
            sender,
            f"📝 *Phasa AI Grade {TEST_GRADE} Registration (R200/month)*\n"
            "Enter your child's *WhatsApp number* (e.g. `0821234567` or `27821234567`):",
        )
        return
    if msg == "2" or upper in ("TOP5", "TOP5 8", "LEADERBOARD"):
        await send_whatsapp_text(sender, await get_top5_leaderboard(TEST_GRADE))
        return

    await send_whatsapp_text(
        sender,
        f"Send *HI* to open the *Phasa AI* menu or reply *1* to register a Grade {TEST_GRADE} learner (R200/month).",
    )


@app.get("/")
@app.get("/health")
def health_check():
    return {
        "status": "online",
        "service": "Phasa AI CAPS Tutor",
        "test_grade": TEST_GRADE,
        "notes_loaded": len(CAPS_NOTES),
    }


@app.get("/privacy", response_class=HTMLResponse)
def privacy_policy():
    return """
    <!DOCTYPE html>
    <html lang="en">
      <head>
        <meta charset="UTF-8" />
        <title>Phasa AI Privacy Policy</title>
      </head>
      <body>
        <h1>Phasa AI Privacy Policy</h1>
        <p>Phasa AI is a South African CAPS curriculum study assistant operating via WhatsApp.</p>
        <p>Messages and learning activity are processed to deliver CAPS study explanations, mini-games, and leaderboard scores. We do not sell personal data to third parties.</p>
        <p>Contact: tsepo111@gmail.com</p>
      </body>
    </html>
    """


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
    try:
        data = await request.json()
    except Exception as exc:
        print("[WEBHOOK JSON ERROR]:", repr(exc))
        return {"status": "ignored"}

    if not isinstance(data, dict):
        return {"status": "ignored"}

    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for status in value.get("statuses", []):
                if status.get("status") == "failed" or status.get("errors"):
                    print(f"[WA DELIVERY FAILED]: {status}")
            for message in value.get("messages", []):
                sender = message.get("from", "")
                if not sender:
                    continue
                if message.get("type") == "text":
                    body = message.get("text", {}).get("body", "")
                    if body:
                        await handle_incoming_message(sender, body)
                else:
                    await send_whatsapp_text(
                        sender,
                        "Send a text message or reply *HI* to open the *Phasa AI* menu.",
                    )
    return {"status": "received"}
