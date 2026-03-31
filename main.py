"""
Bertha — Railway Webhook Server
================================
Receives Terrakotta call events and syncs to HubSpot in real time.

Events handled:
  - completed    → create/update contact, associate to property
  - recorded     → attach recording URL to contact note
  - voicemail    → same as completed with Voicemail Dropped disposition

Environment variables required (set in Railway dashboard):
  HUBSPOT_API_KEY
  ANTHROPIC_API_KEY
  JACK_OWNER_ID
  RE_PROPERTY_OBJECT_TYPE   (default: 2-224646036)
  WEBHOOK_SECRET            (optional but recommended)
"""

import json
import logging
import os
import re
import time
from datetime import datetime

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ─── CONFIG ───────────────────────────────────────────────────────────────────

HUBSPOT_API_KEY        = os.environ.get("HUBSPOT_API_KEY", "")
ANTHROPIC_API_KEY      = os.environ.get("ANTHROPIC_API_KEY", "")
JACK_OWNER_ID          = os.environ.get("JACK_OWNER_ID", "")
RE_PROPERTY_OBJECT_TYPE = os.environ.get("RE_PROPERTY_OBJECT_TYPE", "2-224646036")
WEBHOOK_SECRET         = os.environ.get("WEBHOOK_SECRET", "")

HUBSPOT_BASE = "https://api.hubapi.com"
HS_HEADERS = {
    "Authorization": f"Bearer {HUBSPOT_API_KEY}",
    "Content-Type": "application/json",
}

# In-memory store: callUuid → {contact_id, property_id}
# Railway keeps this alive between requests in the same process
pending_recordings = {}

# ─── CONSTANTS ────────────────────────────────────────────────────────────────

ENTITY_KEYWORDS = [
    "trust", "llc", "inc", "corp", "lp", "ltd", "enterprise", "co.",
    "company", "partners", "properties", "investments", "holdings",
    "manufacturing", "equipment", "supply", "construction", "services",
    "district", "capital", "gears", "cabinets", "technology", "broadband",
    "battery", "trucking", "audio", "temple", "investors",
]

EXCLUDE_DISPOSITIONS = {"bad number", "do not call", "canceled", "wrong number"}

CADENCE_MAP = {
    "hot lead 2x/week":  "HOT LEAD 2x/Week",
    "hot lead":          "HOT LEAD 2x/Week",
    "30 day":            "30 Day",
    "interested":        "30 Day",
    "confirmed contact": "30 Day",
    "90 day":            "90 Day",
    "vm - schedule follow": "90 Day",
    "voicemail dropped": "90 Day",
    "180 day":           "180 Day",
    "1 year":            "1 Year",
    "not interested":    "1 Year",
    "call ended":        "90 Day",
}

GRADE_ORDER = {"a+": 0, "a": 1, "b+": 2, "b": 3, "c+": 4, "c": 5, "d": 6, "f": 7, "": 8}

# ─── HELPERS ──────────────────────────────────────────────────────────────────

def normalize_address(addr):
    """Normalize address for fuzzy matching."""
    if not addr:
        return ""
    addr = addr.upper().strip()
    # Strip city/state/zip — HubSpot property names are street only
    addr = re.sub(r",.*$", "", addr).strip()
    replacements = [
        (r"\bST\b", "STREET"), (r"\bAVE\b", "AVENUE"), (r"\bBLVD\b", "BOULEVARD"),
        (r"\bDR\b", "DRIVE"), (r"\bLN\b", "LANE"), (r"\bRD\b", "ROAD"),
        (r"\bCT\b", "COURT"), (r"\bPL\b", "PLACE"), (r"\bCIR\b", "CIRCLE"),
        (r"\bN\b", "NORTH"), (r"\bS\b", "SOUTH"), (r"\bE\b", "EAST"), (r"\bW\b", "WEST"),
    ]
    for pattern, replacement in replacements:
        addr = re.sub(pattern, replacement, addr)
    addr = re.sub(r"[^\w\s]", "", addr)
    return re.sub(r"\s+", " ", addr).strip()

def is_entity(name):
    name_lower = name.lower()
    return any(kw in name_lower for kw in ENTITY_KEYWORDS)

def parse_name(first, last):
    """
    Parse first/last from Terrakotta webhook calledLead fields.
    Terrakotta sends First and Last separately — much cleaner than CSV parsing.
    """
    first = (first or "").strip()
    last = (last or "").strip()

    # Remove middle initials from last name (e.g. "B Vandyke" → "Vandyke")
    last = re.sub(r"^\s*[A-Z]\s+", "", last).strip()

    # If combined name looks like an entity
    full = f"{first} {last}".strip()
    if is_entity(full):
        return "", full, full  # first, last, company

    return first, last, ""

def determine_cadence(disposition, tags=None):
    """Pick follow cadence from disposition and tags."""
    tags = tags or []
    # Check tags first (higher priority)
    for tag in tags:
        mapped = CADENCE_MAP.get(tag.lower())
        if mapped:
            return mapped
    # Fall back to disposition
    return CADENCE_MAP.get((disposition or "").lower(), "")

def timestamp_note(text):
    ts = datetime.now().strftime("%b %d, %Y %I:%M%p")
    return f"[Bertha {ts}] {text}"

# ─── HUBSPOT API ──────────────────────────────────────────────────────────────

def hs_get(path, params=None):
    time.sleep(0.1)
    r = requests.get(f"{HUBSPOT_BASE}{path}", headers=HS_HEADERS, params=params)
    r.raise_for_status()
    return r.json()

def hs_post(path, payload):
    time.sleep(0.1)
    r = requests.post(f"{HUBSPOT_BASE}{path}", headers=HS_HEADERS, json=payload)
    r.raise_for_status()
    return r.json()

def hs_patch(path, payload):
    time.sleep(0.1)
    r = requests.patch(f"{HUBSPOT_BASE}{path}", headers=HS_HEADERS, json=payload)
    r.raise_for_status()
    return r.json()

def find_property_by_address(address):
    """Search HubSpot Real Estate Properties by address."""
    norm = normalize_address(address)
    if not norm:
        return None

    # Search by property name (which equals street address)
    try:
        result = hs_post(f"/crm/v3/objects/{RE_PROPERTY_OBJECT_TYPE}/search", {
            "filterGroups": [{"filters": [
                {"propertyName": "name", "operator": "CONTAINS_TOKEN", "value": norm.split()[0]}
            ]}],
            "properties": ["name", "hs_object_id"],
            "limit": 10
        })
        candidates = result.get("results", [])
        # Find best match
        for c in candidates:
            if normalize_address(c["properties"].get("name", "")) == norm:
                return c["id"]
        # Fuzzy: first number match
        street_num = norm.split()[0]
        for c in candidates:
            cname = normalize_address(c["properties"].get("name", ""))
            if cname.startswith(street_num):
                return c["id"]
    except Exception as e:
        log.error(f"Property search failed: {e}")
    return None

def find_contact(phone, first, last):
    """Find existing HubSpot contact by phone or name."""
    clean_phone = re.sub(r"\D", "", phone or "")

    # Search by phone
    if clean_phone:
        try:
            result = hs_post("/crm/v3/objects/contacts/search", {
                "filterGroups": [{"filters": [
                    {"propertyName": "phone", "operator": "EQ", "value": clean_phone}
                ]}],
                "properties": ["firstname", "lastname", "phone", "contact_note_1", "terrakotta_tags"],
                "limit": 1
            })
            if result.get("total", 0) > 0:
                return result["results"][0]
        except Exception as e:
            log.error(f"Contact phone search failed: {e}")

    # Search by name
    if last:
        try:
            result = hs_post("/crm/v3/objects/contacts/search", {
                "filterGroups": [{"filters": [
                    {"propertyName": "lastname", "operator": "EQ", "value": last}
                ]}],
                "properties": ["firstname", "lastname", "phone", "contact_note_1", "terrakotta_tags"],
                "limit": 5
            })
            for c in result.get("results", []):
                if c["properties"].get("firstname", "").lower() == first.lower():
                    return c
        except Exception as e:
            log.error(f"Contact name search failed: {e}")

    return None

def create_contact(props):
    return hs_post("/crm/v3/objects/contacts", {"properties": props})

def update_contact(contact_id, props):
    return hs_patch(f"/crm/v3/objects/contacts/{contact_id}", {"properties": props})

def associate_contact_to_property(contact_id, property_id):
    try:
        hs_post(
            f"/crm/v4/objects/contacts/{contact_id}/associations/{RE_PROPERTY_OBJECT_TYPE}/{property_id}",
            [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 1}]
        )
    except Exception as e:
        log.error(f"Association failed: {e}")

def append_note(existing_note, new_note):
    if existing_note:
        return existing_note + "\n" + new_note
    return new_note

# ─── TRANSCRIPT EXTRACTION ────────────────────────────────────────────────────

def extract_from_transcript(recording_url, contact_name):
    """
    Use Claude to analyze call recording/transcript if available.
    For now logs the URL — full transcription requires audio processing.
    Returns a note string.
    """
    return f"Recording: {recording_url}"

# ─── EVENT HANDLERS ───────────────────────────────────────────────────────────

def handle_call_completed(data):
    """Process a completed or voicemail call event."""
    call_uuid    = data.get("callUuid", "")
    disposition  = data.get("disposition", "")
    talk_time    = data.get("talkTimeSeconds", 0)
    answered_at  = data.get("answeredAt", "")
    called_lead  = data.get("calledLead", {})

    phone   = called_lead.get("*Phone Number", "") or data.get("to", "")
    first   = called_lead.get("First", "")
    last    = called_lead.get("Last", "")
    address = called_lead.get("Address", "")

    # Parse source metadata
    src_raw = called_lead.get("*src", "{}")
    try:
        src = json.loads(src_raw) if isinstance(src_raw, str) else src_raw
    except Exception:
        src = {}
    list_name = src.get("listName", "")

    log.info(f"Call completed: {first} {last} | {address} | {disposition} | {phone}")

    # Skip hard excludes
    if disposition.lower() in EXCLUDE_DISPOSITIONS:
        log.info(f"Skipping excluded disposition: {disposition}")
        return {"status": "skipped", "reason": disposition}

    # Parse name
    parsed_first, parsed_last, company = parse_name(first, last)

    # Find HubSpot property
    property_id = find_property_by_address(address)
    if not property_id:
        log.warning(f"No property found for address: {address}")

    # Build note
    note_parts = [f"Disposition: {disposition}"]
    if talk_time:
        note_parts.append(f"Talk time: {talk_time}s")
    if list_name:
        note_parts.append(f"List: {list_name}")
    if answered_at:
        note_parts.append(f"Called: {answered_at}")
    new_note = timestamp_note(" | ".join(note_parts))

    # Determine cadence
    cadence = determine_cadence(disposition)

    # Build HubSpot properties
    clean_phone = re.sub(r"\D", "", phone)
    props = {
        "phone": clean_phone,
        "hubspot_owner_id": JACK_OWNER_ID,
    }
    if parsed_first:
        props["firstname"] = parsed_first
    if parsed_last:
        props["lastname"] = parsed_last
    if company:
        props["company"] = company
    if cadence:
        props["follow_cadence"] = cadence
    if disposition:
        props["terrakotta_tags"] = disposition

    # Find or create contact
    existing = find_contact(phone, parsed_first, parsed_last)

    if existing:
        contact_id = existing["id"]
        existing_note = existing["properties"].get("contact_note_1", "") or ""
        existing_tags = existing["properties"].get("terrakotta_tags", "") or ""

        props["contact_note_1"] = append_note(existing_note, new_note)
        # Append tags rather than overwrite
        if disposition and disposition not in existing_tags:
            props["terrakotta_tags"] = f"{existing_tags}; {disposition}".strip("; ")

        update_contact(contact_id, props)
        log.info(f"Updated contact {contact_id}: {parsed_first} {parsed_last}")
        action = "updated"
    else:
        props["contact_note_1"] = new_note
        new_contact = create_contact(props)
        contact_id = new_contact["id"]
        log.info(f"Created contact {contact_id}: {parsed_first} {parsed_last}")
        action = "created"

    # Associate to property
    if property_id:
        associate_contact_to_property(contact_id, property_id)
        log.info(f"Associated contact {contact_id} to property {property_id}")

    # Store for when recording arrives
    if call_uuid:
        pending_recordings[call_uuid] = {
            "contact_id": contact_id,
            "property_id": property_id,
        }

    return {
        "status": "ok",
        "action": action,
        "contact_id": contact_id,
        "property_id": property_id,
    }

def handle_call_recorded(data):
    """Attach recording URL to the contact from the completed event."""
    call_uuid     = data.get("callUuid", "")
    recording_url = data.get("recordingUrl", "")

    if not call_uuid or not recording_url:
        return {"status": "skipped", "reason": "missing callUuid or recordingUrl"}

    # Look up contact from completed event
    stored = pending_recordings.get(call_uuid)
    if not stored:
        log.warning(f"No pending contact for callUuid: {call_uuid}")
        return {"status": "skipped", "reason": "no matching completed event"}

    contact_id = stored["contact_id"]

    # Fetch current note and append recording link
    try:
        contact = hs_get(f"/crm/v3/objects/contacts/{contact_id}",
                         params={"properties": "contact_note_1"})
        existing_note = contact["properties"].get("contact_note_1", "") or ""
        recording_note = timestamp_note(f"Recording: {recording_url}")
        update_contact(contact_id, {
            "contact_note_1": append_note(existing_note, recording_note)
        })
        log.info(f"Recording attached to contact {contact_id}")
        # Clean up memory
        del pending_recordings[call_uuid]
    except Exception as e:
        log.error(f"Failed to attach recording: {e}")
        return {"status": "error", "error": str(e)}

    return {"status": "ok", "contact_id": contact_id, "recording_url": recording_url}

# ─── ROUTES ───────────────────────────────────────────────────────────────────

@app.route("/", methods=["GET"])
def health():
    """Health check — Railway uses this to confirm the server is running."""
    return jsonify({"status": "Bertha is running", "time": datetime.now().isoformat()})

@app.route("/webhook/terrakotta", methods=["POST"])
def terrakotta_webhook():
    """Main webhook endpoint — paste this URL into Terrakotta."""
    # Optional secret validation
    if WEBHOOK_SECRET:
        incoming_secret = request.headers.get("X-Webhook-Secret", "")
        if incoming_secret != WEBHOOK_SECRET:
            log.warning("Invalid webhook secret")
            return jsonify({"error": "unauthorized"}), 401

    try:
        data = request.get_json(force=True)
    except Exception:
        return jsonify({"error": "invalid JSON"}), 400

    if not data:
        return jsonify({"error": "empty payload"}), 400

    event_type = data.get("type", "")
    log.info(f"Received event: {event_type} | callUuid: {data.get('callUuid', '')}")

    try:
        if event_type == "completed":
            result = handle_call_completed(data)
        elif event_type == "recorded":
            result = handle_call_recorded(data)
        else:
            result = {"status": "ignored", "type": event_type}

        return jsonify(result), 200

    except Exception as e:
        log.error(f"Webhook processing error: {e}", exc_info=True)
        # Always return 200 to Terrakotta so it doesn't retry endlessly
        return jsonify({"status": "error", "error": str(e)}), 200

# ─── ENTRY POINT ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
