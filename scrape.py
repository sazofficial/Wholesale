import os, re, sys, json, zipfile, hashlib, asyncio, shutil, time, traceback
import urllib.request
import html as _html
import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo
from PIL import Image
from telethon import TelegramClient
from telethon.sessions import StringSession
import boto3
from botocore.config import Config

R2_PUBLIC = os.environ.get("R2_PUBLIC_URL", "").rstrip("/")
R2_BUCKET = os.environ.get("R2_BUCKET", "saz-images")
_r2 = None

def get_r2():
    global _r2
    if _r2 is None:
        _r2 = boto3.client(
            service_name="s3",
            endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
            region_name="auto",
            config=Config(signature_version="s3v4"),
        )
    return _r2

def r2_upload_file(local_path, key, content_type="image/jpeg"):
    try:
        get_r2().upload_file(
            str(local_path), R2_BUCKET, key,
            ExtraArgs={"ContentType": content_type, "CacheControl": "public, max-age=31536000, immutable"}
        )
        return True
    except Exception as e:
        print(f"R2 upload failed: {key}: {e}", flush=True)
        return False

def r2_url(path):
    if not path or path.startswith("http"):
        return path
    if not R2_PUBLIC:
        return path
    return f"{R2_PUBLIC}/{path}"

def r2_upload_file(local_path, key, content_type="image/jpeg"):
    try:
        try:
            get_r2().head_object(Bucket=R2_BUCKET, Key=key)
            return True
        except Exception:
            pass
        get_r2().upload_file(
            str(local_path), R2_BUCKET, key,
            ExtraArgs={"ContentType": content_type, "CacheControl": "public, max-age=31536000, immutable"}
        )
        return True
    except Exception as e:
        print(f"R2 upload failed: {key}: {e}", flush=True)
        return False


def migrate_products_to_r2():
    if not R2_PUBLIC:
        return
    flag = STORE / ".r2_migrated.flag"
    if flag.exists():
        return
    print("R2 migration: scanning files", flush=True)
    all_files = {}
    for f in PRODS.glob("*.json"):
        try:
            arr = json.loads(f.read_text(encoding="utf-8"))
            for p in arr:
                for field in ("images", "videos"):
                    if field not in p:
                        continue
                    ct = "video/mp4" if field == "videos" else "image/jpeg"
                    for item in p[field]:
                        if item.startswith("http"):
                            continue
                        if item not in all_files:
                            local = STORE / item
                            if local.exists():
                                all_files[item] = (local, ct)
        except Exception as e:
            print(f"R2 migrate scan fail {f.name}: {e}", flush=True)
    print(f"R2 migration: {len(all_files)} unique files to upload", flush=True)
    if len(all_files) == 0:
        flag.write_text("1")
        print("R2 migration: nothing to upload", flush=True)
        return
    uploaded, skipped, failed = 0, 0, 0
    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=20) as ex:
        futures = {ex.submit(r2_upload_file, local, key, ct): key for key, (local, ct) in all_files.items()}
        for i, fut in enumerate(as_completed(futures)):
            try:
                ok = fut.result()
                if ok:
                    uploaded += 1
                else:
                    failed += 1
            except Exception:
                failed += 1
            if (i + 1) % 100 == 0:
                print(f"R2 migration: {i + 1}/{len(all_files)} processed", flush=True)
    print(f"R2 migration: {uploaded} uploaded, {failed} failed", flush=True)
    for f in PRODS.glob("*.json"):
        try:
            arr = json.loads(f.read_text(encoding="utf-8"))
            changed = False
            for p in arr:
                for field in ("images", "videos"):
                    if field not in p:
                        continue
                    new_list = []
                    for item in p[field]:
                        if item.startswith("http"):
                            new_list.append(item)
                        else:
                            new_list.append(r2_url(item))
                            changed = True
                    p[field] = new_list
            if changed:
                f.write_text(json.dumps(arr, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            print(f"R2 migrate update fail {f.name}: {e}", flush=True)
    flag.write_text("1")
    print("R2 migration: complete", flush=True)

IST = ZoneInfo("Asia/Kolkata")
SETTINGS = json.loads(Path("settings.json").read_text(encoding="utf-8"))
DAYS = int(SETTINGS.get("days", 15))
SLABS = sorted(SETTINGS["slabs"], key=lambda s: s["upto"])
PENDING_GAP = 900
TIME_WINDOW = 120
MAX_VIDEO = 50 * 1024 * 1024
CHUNK = 1024 * 1024
BUDGET = 28 * 60
DL_BUDGET = 15 * 60
DL_DEADLINE = None
DEADLINE = None
WORK, OUT = Path("work"), Path("public")
STORE = Path("store")
ZIPS = STORE / "zips"
PRODS = STORE / "products"
STATE_F = STORE / "state.json"
CHANGED = STORE / "changed.flag"
IMG_DIR = STORE / "images"
VID_DIR = STORE / "videos"

# Libas public Store API
LIBAS_API = "https://thelibas.com/wp-json/wc/store/v1/products"
LIBAS_PAGES = 20
LIBAS_TIME_LIMIT = 1200


class OutOfTime(Exception):
    pass


LINE_RE = re.compile(r"^\[?(\d{1,2}/\d{1,2}/\d{2,4}),?\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm])?)\]?\s*-?\s*([^:]{1,60}?):\s?(.*)$")
ATT_RE = re.compile(r"([\w\-\. ]+?\.(?:jpe?g|png|webp|mp4|3gp|mov|opus|pdf))\s*\(file attached\)", re.I)
MEDIA_OMIT = re.compile(r"<?media omitted>?|(?:image|video|sticker|audio|gif) omitted|This message was deleted|<This message was edited>", re.I)
STRIKE_RE = re.compile(r"~[^~\n]*~")
BLOCK_LINE = re.compile(r"(^WITH MIYANI$|^\W*WITH ALL ACCESSORIES|SINGLES\s*&|MULTIPLE|LOOK LIKE|WITH ALL ACCESSORIES|NOTE\s*:|\bLESS\b|^\W*\d+\s*LESS|\bBOOK FAST|READY TO SHIP|\bDEAL OF THE\b|\bSELL\b|\bFINAL RATE\b|NO ANY LESS|LAUNCH|PRESENTING|ALHUMDULILAH|NEW DESIGNS?|STOCK|READY|NEW COLOUR|COLOUR & DESIGN|PRESEND|PRESENT|BEAUTIFUL COLOURS|BEAUTIFUL DESIGN|SUPERHIT|RESTOCK|@|https?:|www\.|whatsapp|\+?\d[\d\s-]{8,}\d|\baddress\b|\bstock (in|out|over)\b|community members|changed\. Tap)", re.I)
HDR_RE = re.compile(r"^(SIZES?|FABRICS?|NOTE|QTY|DUPATTA|SINGLES?|NOW SINGLES?|ACTUAL RATE|NETT RATE)\s*[:\-]*\s*$", re.I)
PRICE_NOW = re.compile(r"now\s+singles?\s*[:@\-=]*\s*(?:₹|rs\.?)?\s*(\d[\d,]{2,6})", re.I)
PRICE_SGL = re.compile(r"(?<!now )singles?\s*[:@\-=]*\s*(?:₹|rs\.?)?\s*(\d[\d,]{2,6})", re.I)
SIZE_LINE = re.compile(r"^(3XL|4XL|5XL|XXL|XL|XS|S|M|L)\s*\(\s*\d{2,3}\s*\)$", re.I)
SIZE_ORDER = ["XS", "S", "M", "L", "XL", "XXL", "3XL", "4XL", "5XL"]
SIZE_TOK = re.compile(r"\b(3XL|4XL|5XL|XXL|XL|XS|S|M|L)\b(?:\s*\(\s*\d{2,3}\s*\))?", re.I)
LABEL_BOLD = re.compile(r"^(FABRICS?|SIZES?|SINGLES?|NOTE|BOOK|READY|NO GST|SELL|DEAL|NEW DESIGNS|LOOK LIKE|PRESENTING|ALHUMDULILAH|FULL STOCK|RESTOCK|SUPERHIT DESIGNS|LENTH|DUPATTA|SHOP|ASSALAM|HIT DESIGN|SINGLES & MULTIPLE)", re.I)
MARKETING = re.compile(r"LAUNCHING|BEAUTIFUL DESIGN|PRESENTING|ALHUMDULILAH|NEW LAUNCH|NO GST|BOOK FAST|READY TO SHIP|NOTE\s*:|WITH ALL ACCESSORIES|WITH MIYANI|SIZES? AVL|MENTION ON PIC", re.I)
VARIANT_RE = re.compile(r"^([A-Z0-9][A-Z0-9.\-& ]{0,19}?)\s*:+\s*-?\s*(\d{3,5})\s*/?-?\s*$", re.I)
PRODUCT_LIKE = re.compile(r"fabric|sizes?\b|singles?|rate|mention on pic|book fast|ready to ship|d\s*no", re.I)
EMOJI_RE = re.compile("[\U0001F000-\U0001FFFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d\u2122\u00A9\u00AE]")
RATE_RE = re.compile(r"\brate\s*[:\-=]*\s*(?:₹|rs\.?)?\s*-?\s*(\d[\d,]{2,6})", re.I)
SIZE_ALIAS = {"XXXL": "3XL", "XXXXL": "4XL"}
PRICE_EXPLICIT = re.compile(
    r"(?:single\s*pc(?:ece)?\s*(?:price)?|price|colour|color|black|set)"
    r"[\s:.\-\u2014\u2013]*(?:[\w\s]{0,40}?[\s:.\-\u2014\u2013]+)?(?:₹|rs\.?|inr)?\s*(\d[\d,]{2,6})\s*/?-?",
    re.I
)
PRICE_SIZE = re.compile(
    r"(?:\d+\s*)?size[\s:.\-\u2014\u2013]*(?:₹|rs\.?|inr)?\s*(\d[\d,]{2,6})\s*/?-?",
    re.I
)
PROMO_TITLE = re.compile(
    r"NEW ARRIVAL|WINTER EDITION|NEW MODEST DROP|ZOOM HANDWORK|LASER CUTWORK|LAYERED MODEST|NEW COLLECTION|NEW DESIGN|RESELLERS|WHOLESALE BUYERS|DM TO|BOOK YOUR|^PRODUCT\s*NAME$|^PRICE$|^COLOUR$|^COLOR$",
    re.I
)

PRICE_LINE = re.compile(
    r"₹|\brs\b\.?\s*\d|\d\s*(?:rs\b|/\s*-)|\bprice\b|\brates?\b"
    r"|\bsingle\b.*\d{3}|\d{2}\s*size\s*[—–:=\-]+\s*\d{3}"
    r"|[—–:=@.\-]\s*\d{3,5}\s*(?:only)?\W*$|^\W*\d{3,5}\W*$", re.I)
JUNK_LINE = re.compile(
    r"\bshop\s*(?:no\b|\d)|ring\s*road|\bmarket\b|\baddress\b|superhit|\d{10}|\d{5}[\s\-]\d{5}|\+91|https?:|www\.|@|whats\s*app|broadcast|join our|latest updates|send your|contact"
    r"|libas|wholesale|resell|\bdm\b|book (?:your|now|fast)|order now|place your order|to your collection"
    r"|limited|\bstock\b|sells? out|best price|cheapest|price drop|\bdeal\b|premium collection"
    r"|shipping|courier|new\s*arrival|winter edition|new modest drop|\bmoq\b|set to set|\bgst\b"
    r"|photographic lighting|monitor settings|colou?r\s*&\s*design variation"
    r"|^\W*(?:brand|d\.?\s*no|code|details|description|product\s*(?:name|details)?)\b\W*(?:[A-Za-z]{0,4}\s?\d+)?\W*$", re.I)
KEEP_HEADER = re.compile(r"^(?:top|bottom|dupatta|inner|colou?rs?|sizes?|fabric|work)\b[^:]{0,15}:$", re.I)


def clean_description(text):
    """Supplier ka price, promo, number aur brand hatao; baaki product detail waisi hi rakho."""
    out = []
    for line in (text or "").splitlines():
        s = EMOJI_RE.sub("", line)
        s = re.sub(r"[*_~`✦✨•◆★⸻═━]+", " ", s)
        s = re.sub(r"\s+", " ", s).strip(" |")
        if not re.search(r"[A-Za-z0-9]", s):
            continue
        if JUNK_LINE.search(s):
            continue
        if PRICE_LINE.search(s):
            if re.search(r"optional.*inner|inner.*(?:optional|available)", s, re.I):
                out.append("Optional Inner Available")
            continue
        s = re.sub(r"\b(?:chanel|fogg|LV)\b(?:[\s\-]*(?:brand|style)\b)?\s*", "", s, flags=re.I)
        s = re.sub(r"\bpur\b", "Pure", s, flags=re.I)
        s = re.sub(r"\bmaslin\b", "Muslin", s, flags=re.I)
        s = re.sub(r"\s+EDIT$", "", s).strip(" -—–")
        if not s or (s.endswith(":") and not KEEP_HEADER.match(s)):
            continue
        out.append(s)
    while out and out[-1].endswith(":"):
        out.pop()
    return "\n".join(out)


def parse_dt(d, t):
    s = re.sub(r"\s+", " ", f"{d} {t}").strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%y %H:%M:%S", "%d/%m/%y %H:%M",
                "%m/%d/%y %I:%M %p", "%m/%d/%y %I:%M:%S %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M", "%m/%d/%y %H:%M"):
        try:
            return dt.datetime.strptime(s, fmt).replace(tzinfo=IST)
        except ValueError:
            pass
    return None


def parse_chat(text):
    msgs = []
    for raw in text.splitlines():
        line = raw.replace("\u200e", "").replace("\u202f", " ").replace("\u00a0", " ")
        m = LINE_RE.match(line)
        when = parse_dt(m.group(1), m.group(2)) if m else None
        if m and when:
            msgs.append({"time": when, "sender": m.group(3).strip(), "text": m.group(4)})
        elif msgs:
            msgs[-1]["text"] += "\n" + line
    return msgs


def clean_text(t):
    files = [(m.group(1) or m.group(2) or "").strip() for m in ATT_RE.finditer(t)]
    t = ATT_RE.sub("", t)
    t = MEDIA_OMIT.sub("", t)
    t = STRIKE_RE.sub("", t)
    return files, t


def lines_of(t):
    out = []
    for l in t.splitlines():
        s = l.replace("*", "").replace("_", "").strip()
        if not s or BLOCK_LINE.search(s):
            continue
        out.append(s)
    return out


def clean_line(l):
    return EMOJI_RE.sub("", l).replace("*", "").replace("_", "").strip(" -–:|")


def parse_size(text):
    if re.search(r"free\s*size", text, re.I):
        return ["FREE SIZE"]
    found = set()
    rng = re.search(r"\b(XS|S|M|L|XL)\s*(?:TO|-|–)\s*(3XL|XXL|XL|4XL|5XL)\b", text, re.I)
    if rng:
        a, b = rng.group(1).upper(), rng.group(2).upper()
        for k in SIZE_ORDER[SIZE_ORDER.index(a):SIZE_ORDER.index(b) + 1]:
            found.add(k)
    lines = text.splitlines()
    for i, l in enumerate(lines):
        if re.search(r"size", l, re.I):
            chunk = [l]
            for nxt in lines[i + 1:i + 4]:
                if not nxt.strip():
                    break
                chunk.append(nxt)
            for c in chunk:
                for m in SIZE_TOK.finditer(c.upper()):
                    found.add(m.group(1).upper())
    if not found:
        return []
    return sorted(found, key=lambda s: SIZE_ORDER.index(s))


# ---------- Variant patterns ----------
BULK_ONLY = re.compile(r"set\s*to\s*set|(?:full\s*)?set\s*only|only\s*(?:full\s*)?set|no\s*singles?|bulk\s*only|\bMOQ\b", re.I)
_P = r"\s*[:\-=@]+\s*(?:₹|rs\.?)?\s*(\d[\d,]{2,6})\s*(?:/-?)?\s*$"
COLOUR_VAR = re.compile(r"^(black|white|colou?rs?|maroon|red|blue|green|pink|beige|navy|wine)(?:\s*colou?r)?" + _P, re.I)
SIZE_VAR = re.compile(r"^(?:size\s*[:\-]?\s*(XS|S|M|L|XL|XXL|3XL|4XL|5XL|\d{2})|(XS|S|M|L|XL|XXL|3XL|4XL|5XL))" + _P, re.I)
NORMAL_SPECIAL = re.compile(r"^(normal|special|regular|plus)(?:\s*size)?" + _P, re.I)
NOT_A_CODE = re.compile(r"rate|price|single|\bpc|piece|only|net|final|amount|cost", re.I)
IGNORE_CODE = re.compile(r"moq|gst|ship|courier|deliver|shop|pin|less|set|qty|off\b", re.I)

# ---------- Professional name + description (sirf asli details se) ----------
FABRICS = ["Imported Pashmina", "Imported TikTok", "Imported CEY", "Satin Rayon", "Pure Satin", "TikTok", "CEY", "Pure Lawn", "Lawn Cotton", "Pure Cotton", "Cambric Cotton", "Jam Cotton", "Pure Muslin", "Pure Chiffon",
           "Pure Georgette", "Faux Georgette", "Chinon Silk", "Chanderi Silk", "Roman Silk", "Tussar Silk", "Russian Silk",
           "Art Silk", "Lawn", "Cambric", "Cotton", "Muslin", "Chinon", "Chanderi", "Chiffon", "Georgette", "Organza",
           "Rayon", "Viscose", "Crepe", "Nida", "Velvet", "Pashmina", "Linen", "Jacquard", "Satin", "Silk", "Net", "Khadi"]
WORKS = [("Diamond Work", r"diamond\s*work"), ("Laser Cutwork", r"laser\s*cut"), ("Chikankari", r"chikan\s*kari"), ("Embroidered", r"embro"), ("Sequence Work", r"sequ[ie]n"),
         ("Handwork", r"hand\s*work"), ("Mirror Work", r"mirror\s*work"), ("Zari Work", r"\bzari\b"),
         ("Stone Work", r"stone\s*work"), ("Lace Work", r"\blace\b"),
         ("Digital Print", r"digital"), ("Printed", r"\bprint")]
TYPES = [("Abaya", r"abaya|burqa|burkha|naqab"), ("Kaftan", r"kaftaa?n"), ("Co-ord Set", r"cord\s*set|co-?ord"),
         ("Sharara Suit", r"sharara"), ("Gharara Suit", r"gharara"), ("Lehenga", r"lehe?nga"), ("Saree", r"saree|sari\b"),
         ("Gown", r"\bgown"), ("Kurti", r"kurti")]


def find_fabric(line):
    for f in FABRICS:
        if re.search(r"\b" + f.replace(" ", r"\s*") + r"\b", line, re.I):
            return f
    return None


def product_parts(text):
    parts, label = {}, None
    for line in (text or "").splitlines():
        line = line.replace("*", "").replace("_", "")
        m = re.search(r"\b(top|kurta|kurti|bottom|salwar|pant|dupatta|duppata|inner|fabric)\b", line, re.I)
        if m:
            w = m.group(1).lower()
            label = {"kurta": "Top", "kurti": "Top", "salwar": "Bottom", "pant": "Bottom",
                     "duppata": "Dupatta", "fabric": "Fabric"}.get(w, w.title())
        f = find_fabric(line)
        if f and label:
            parts.setdefault(label, f)
            label = None
        elif f:
            parts.setdefault("Fabric", f)
    return parts


def design_no(p):
    src = f"{p.get('raw') or p.get('title') or ''}\n{p.get('text') or ''}"
    m = re.search(r"\b(?:d\.?\s*no|code)\b\.?\s*[:\-]*\s*([A-Za-z]{0,4}[\- ]?\d{1,6})", src, re.I)
    if m:
        return "D.No " + m.group(1).strip().upper()
    return "Design " + p["id"][-4:].upper()


def polish(p):
    """Store wala data waisa hi rehta hai; sirf site par saaf naam aur description jata hai."""
    original = p.get("raw") or p.get("title") or ""
    if PRICE_LINE.search(original) and not re.search(r"d\.?\s*no", original, re.I):
        original = ""
    detail = clean_description(p.get("text") or "")
    both = clean_description(original) + "\n" + detail
    parts = product_parts(both)
    works = [n for n, rx in WORKS if re.search(rx, both, re.I)]
    if "Digital Print" in works and "Printed" in works:
        works.remove("Printed")
    kind = next((n for n, rx in TYPES if re.search(rx, both, re.I)), None)
    if p.get("source") == "burkha" and kind not in ("Abaya", "Kaftan"):
        kind = "Abaya"
    kind = kind or "Salwar Suit"
    extras = [x for x in ("Belt", "Hijab") if re.search(r"\b" + x + r"\b", both, re.I)]
    if kind == "Abaya" and extras:
        kind_name = kind + " with " + " & ".join(extras)
    else:
        kind_name = kind
    main = parts.get("Top") or parts.get("Fabric") or ""
    name = " ".join(x for x in (main, works[0] if works else "", kind_name) if x)
    code = (p.get("variant") or "").strip()
    extra = f" ({code})" if code and not code.isdigit() else ""
    num = f"D.No {code}" if code.isdigit() else design_no(p)
    title = f"{name}{extra} - {num}"
    text = detail or f"Elegant {name.lower()}."
    cat = detect_category(f"{kind} {title}", detail, p.get("sizes"))
    if p.get("source") == "burkha":
        cat = "Abaya"
    q = dict(p)
    q.update({"title": title, "raw": title, "text": text, "category": cat,
              "options": [], "size_options": []})
    q.pop("variant", None)
    return q


def make_product(text, sender):
    """Return (list_of_products, error). Har variant (jaise 246 :- 1750/-) ek alag product banta hai."""
    raw_lines = [x.strip() for x in text.splitlines()]
    variants = []
    for l in raw_lines:
        mv = VARIANT_RE.match(l.replace("*", "").strip())
        if mv and not LABEL_BOLD.match(mv.group(1).strip()) and not IGNORE_CODE.search(mv.group(1)):
            variants.append((mv.group(1).strip(), int(mv.group(2))))
    price_text = EMOJI_RE.sub(" ", text)
    single = (PRICE_NOW.search(price_text) or PRICE_SGL.search(price_text)
              or RATE_RE.search(price_text) or PRICE_EXPLICIT.search(price_text)
              or PRICE_SIZE.search(price_text))
    generic = [p for c, p in variants if NOT_A_CODE.search(c)]
    variants = [(c, p) for c, p in variants if not NOT_A_CODE.search(c)]
    if not variants and single:
        variants = [(None, int(single.group(1).replace(",", "")))]
    if not variants and generic:
        variants = [(None, generic[0])]
    variants = [(c, p) for c, p in variants if 10 <= p <= 500000]
    is_inquiry = False
    if not variants:
        is_inquiry = True
        variants = [(None, 0)]
    name = None
    dno = re.search(r"d\.?\s*no\s*[:\-]*\s*\*?\s*([A-Za-z0-9\-\. ]{2,20})", text, re.I)
    for x in raw_lines:
        cx = clean_line(x)
        if x.strip().startswith("*") and cx and not cx.startswith("("):
            c = cx
            if c and not LABEL_BOLD.match(c) and not PROMO_TITLE.search(c) and not re.search(r"DELIVERY|RATE|READY TO|BOOK|LIMITED|STOCK|LIST", c, re.I) and ":" not in c and 4 <= len(c) <= 80 and not PRICE_SGL.search(c):
                if re.search(r"\d", c):
                    name = c
                    break
                name = name or c
    if not name:
        for l in lines_of(text):
            c = l.strip()
            if HDR_RE.match(c) or SIZE_LINE.match(c) or ":" in c or len(c) > 80 or len(c) < 4 or MARKETING.search(c):
                continue
            name = c
            break
    if not name:
        return None, "naam nahi"
    desc_txt = clean_description(STRIKE_RE.sub("", text))[:1500]
    sizes = [SIZE_ALIAS.get(z, z) for z in parse_size(text)]
    if dno and name and "D" not in name.upper().split():
        name = f"{name} D.NO {dno.group(1).strip()}"[:140]
    colour_opts = []
    size_opts = []
    ns_opts = []
    is_bulk = bool(BULK_ONLY.search(text))
    for l in raw_lines:
        clean = EMOJI_RE.sub("", l).replace("*", "").strip()
        if not clean:
            continue
        mv = COLOUR_VAR.match(clean)
        if mv and 10 <= int(mv.group(2).replace(",", "")) <= 500000:
            colour_opts.append({"label": mv.group(1).strip().title(), "price": int(mv.group(2).replace(",", ""))})
            continue
        ms = SIZE_VAR.match(clean)
        if ms and 10 <= int(ms.group(3).replace(",", "")) <= 500000:
            size_opts.append({"label": (ms.group(1) or ms.group(2)), "price": int(ms.group(3).replace(",", ""))})
            continue
        mn = NORMAL_SPECIAL.match(clean)
        if mn and 10 <= int(mn.group(2).replace(",", "")) <= 500000:
            ns_opts.append({"label": mn.group(1).strip().title(), "price": int(mn.group(2).replace(",", ""))})
            continue
    out = []
    extra = ([(o["label"], o["price"]) for o in ns_opts] if len(ns_opts) >= 2 else
             [(o["label"], o["price"]) for o in colour_opts] if len(colour_opts) >= 2 else
             [(f"Size {o['label'].upper()}", o["price"]) for o in size_opts] if len(size_opts) >= 2 else [])
    if extra and all(c is None for c, _ in variants):
        variants, is_inquiry = extra, False
    for code, price in variants:
        title = name if code is None else f"{name} - {code}"
        psizes = [code[5:]] if code and code.startswith("Size ") and code[5:] in SIZE_ORDER else sizes
        out.append({"name": title[:140], "price": price, "sizes": psizes,
                    "description": desc_txt, "code": code or "", "inquiry": is_inquiry,
                    "options": [], "size_options": [], "is_bulk": is_bulk})
    return out, None
def margin_for(w):
    for s in SLABS:
        if w <= s["upto"]:
            return s["add"]
    return SLABS[-1]["add"] if SLABS else None


def file_hash(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:12]


def save_media(names, index):
    images, videos = [], []
    for n in names:
        p = index.get(n)
        if p is None:
            continue
        ext = p.suffix.lower()
        try:
            if ext in (".jpg", ".jpeg", ".png", ".webp"):
                out = IMG_DIR / f"{file_hash(p)}.jpg"
                if not out.exists():
                    with Image.open(p) as im:
                        im = im.convert("RGB")
                        im.thumbnail((720, 720), Image.LANCZOS)
                        im.save(out, "JPEG", quality=70, optimize=True, progressive=True)
                rel = f"images/{out.name}"
                if R2_PUBLIC and r2_upload_file(out, rel):
                    rel = r2_url(rel)
                if rel not in images:
                    images.append(rel)
            elif ext == ".mp4" and p.stat().st_size <= MAX_VIDEO:
                out = VID_DIR / f"{file_hash(p)}.mp4"
                if not out.exists():
                    shutil.copyfile(p, out)
                rel = f"videos/{out.name}"
                if R2_PUBLIC and r2_upload_file(out, rel, "video/mp4"):
                    rel = r2_url(rel)
                if rel not in videos:
                    videos.append(rel)
        except Exception as e:
            print("media skip:", n, e, flush=True)
    return images, videos
def build(msgs, index, now, source=""):
    """Media ko product text se TIME se jodta hai: +-2 minute ke andar, sabse nazdeek wala product.
    Variants alag products banenge, sab ki photos same."""
    cutoff = now - dt.timedelta(days=DAYS)
    items, media, skipped = [], [], []
    for m in msgs:
        files, text = clean_text(m["text"])
        files = [f for f in files if not (f.upper().startswith("GIF") or f.upper().startswith("STK-") or f.upper().startswith("STK_"))]
        if not text.strip():
            if files:
                media.append((m["time"], files))
            continue
        if not PRODUCT_LIKE.search(text):
            continue
        if m["time"] < cutoff:
            continue
        prods, err = make_product(text, m["sender"])
        if not prods:
            skipped.append(f"{err} ({m['time']:%d-%m %H:%M}): " + text.strip().splitlines()[0][:50])
            continue
        for prod in prods:
            prod["description"] = clean_description(prod["description"])
            items.append({"time": m["time"], "prod": prod, "names": list(files)})
    for t, fl in media:
        near = [it for it in items if abs((it["time"] - t).total_seconds()) <= TIME_WINDOW]
        if not near:
            continue
        best = min(near, key=lambda it: (abs((it["time"] - t).total_seconds()),
                                         (it["time"] - t).total_seconds() < 0))
        best["names"] += fl
    best_map = {}
    for it in items:
        prod = it["prod"]
        if DEADLINE and time.time() > DEADLINE:
            raise OutOfTime()
        images, videos = save_media(it["names"], index)
        if not images:
            skipped.append(f"photo nahi ({it['time']:%d-%m %H:%M}): " + prod["name"][:60])
            continue
        is_inq = prod.get("inquiry", False) or prod["price"] == 0
        if is_inq:
            final_price = 0
        else:
            mg = margin_for(prod["price"])
            if mg is None:
                final_price = 0
                is_inq = True
            else:
                final_price = prod["price"] + mg
        key = (prod["name"].lower(), prod["description"].lower(), images[0])
        if key in best_map and best_map[key][0] >= it["time"]:
            continue
        pid = "p" + hashlib.sha1("|".join(key).encode("utf-8")).hexdigest()[:8]
        cat = detect_category(prod["name"], prod["description"], prod["sizes"])
        if source == "burkha":
            cat = "Abaya"
        cleaned_desc = clean_description(prod["description"])
        best_map[key] = (it["time"], {
            "id": pid, "title": prod["name"], "raw": prod["name"], "text": cleaned_desc,
            "price": final_price, "inquiry": is_inq, "date": it["time"].isoformat(), "category": cat, "crop": "",
            "images": images, "videos": videos, "sizes": prod["sizes"], "source": source,
            "variant": prod.get("code", ""), "options": prod.get("options", []), "size_options": prod.get("size_options", []),
            "is_bulk": prod.get("is_bulk", False), "_key": norm_key(prod)})
    return [v[1] for v in best_map.values()], skipped


def norm_key(prod):
    f = lambda x: re.sub(r"[^a-z0-9]", "", x.lower())
    return f(prod["name"]) + "|" + str(prod["price"]) + "|" + f(prod["description"])


def merge_groups(list_of_product_lists):
    seen, out = set(), []
    for plist in list_of_product_lists:
        for p in plist:
            k = p.pop("_key", None) or p["title"]
            if k in seen:
                continue
            seen.add(k)
            out.append(p)
    return out


def write_site(products, now):
    compact = [{"i": p["id"], "t": p["title"], "p": p["price"], "d": p["date"],
                "k": p["text"], "m": p["images"][0], "c": p.get("category", ""),
                "s": p.get("sizes", []), "src": p.get("source", ""), "inq": p.get("inquiry", False),
                "opts": p.get("options", []), "sopts": p.get("size_options", []),
                "bulk": p.get("is_bulk", False), "r": idx} for idx, p in enumerate(products)]
    (OUT / "first.json").write_text(json.dumps(compact[:40], ensure_ascii=False), encoding="utf-8")
    (OUT / "light.json").write_text(json.dumps(compact, ensure_ascii=False), encoding="utf-8")
    buckets = {c: [] for c in "0123456789abcdef"}
    for p in products:
        buckets[p["id"][1]].append(p)
    for c, arr in buckets.items():
        (OUT / "p" / f"{c}.json").write_text(json.dumps(arr, ensure_ascii=False), encoding="utf-8")
    cfg = {"shop_name": SETTINGS["shop_name"], "whatsapp": SETTINGS.get("whatsapp", ""),
           "order_url": SETTINGS.get("order_url", ""), "v": str(int(now.timestamp()))}
    (OUT / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
def group_key(name):
    n = name.lower()
    numeric_map = SETTINGS.get("numeric_group_map", {})
    for pattern, group in numeric_map.items():
        if pattern in n:
            return group
    for o in SETTINGS.get("group_order", []):
        if o.lower() in n:
            return o.lower()
    return re.sub(r"\(\d+\)|\.zip$", "", n).strip()


def process_zip(zip_path, now, tag):
    ex = WORK / tag
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(ex)
    txts = sorted(ex.rglob("*.txt"), key=lambda p: p.stat().st_size, reverse=True)
    if not txts:
        print("txt nahi mili:", tag, flush=True)
        return [], []
    index = {p.name: p for p in ex.rglob("*") if p.is_file()}
    text = txts[0].read_text(encoding="utf-8", errors="ignore")
    msgs = parse_chat(text)
    print(f"{tag} chat range:", msgs[0]["time"], "to", msgs[-1]["time"], "| messages:", len(msgs), flush=True)
    return build(msgs, index, now, source=tag)


def detect_category(title, text, sizes):
    t = (title + " " + (text or "")).lower()
    if re.search(r"abaya|burqa|burkha|kaftaa?n|naqab|hijab", t): return "Abaya"
    if re.search(r"\bkids?\b|\bboys?\b|\bgirls?\b|baby\s*(?:frock|wear|dress)", t): return "Kids Wear"
    if re.search(r"cord\s*set|co-?ord", t): return "Premium Cord Set"
    if re.search(r"sharara|gharara", t): return "Sharara & Gharara"
    if re.search(r"kurti", t): return "Kurtis"
    if re.search(r"un\s*-?\s*stitch", t): return "Unstitched"
    if re.search(r"party|wedding|bridal", t): return "Party Wear"
    return "Salwar Kameez"
def _libas_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "SAZ-Sync/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_libas_products():
    out = []
    for page in range(1, LIBAS_PAGES + 1):
        try:
            raw = _libas_get(f"{LIBAS_API}?per_page=100&page={page}")
            data = json.loads(raw.decode("utf-8"))
        except Exception as e:
            print(f"Libas fetch page {page} error: {e}", flush=True)
            break
        if not isinstance(data, list) or not data:
            break
        out.extend(data)
        if len(data) < 100:
            break
    return out


def download_libas_image(url):
    h = hashlib.sha1(url.encode()).hexdigest()[:12]
    out = IMG_DIR / f"lb{h}.jpg"
    if out.exists():
        return f"images/{out.name}"
    try:
        data = _libas_get(url)
        tmp = WORK / f"tmp_lb_{h}.jpg"
        tmp.write_bytes(data)
        with Image.open(tmp) as im:
            im = im.convert("RGB")
            im.thumbnail((720, 720), Image.LANCZOS)
            im.save(out, "JPEG", quality=70, optimize=True, progressive=True)
        tmp.unlink(missing_ok=True)
        rel = f"images/{out.name}"
        if R2_PUBLIC and r2_upload_file(out, rel):
            return r2_url(rel)
        return rel
    except Exception as e:
        print(f"Libas image skip: {e}", flush=True)
        return None


def _libas_price(prices):
    try:
        return int(prices.get("price") or 0) // 100
    except (ValueError, TypeError):
        return 0


def _libas_desc(raw):
    """Prefer short_description (real product details). HTML → newlines."""
    html_src = raw.get("short_description") or raw.get("description") or ""
    if not html_src:
        return ""
    s = re.sub(r"</(p|div|tr|li|h[1-6])>", "\n", html_src, flags=re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</t[dh]>", ": ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = _html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()[:1200]


def convert_libas_product(raw, now, start_time):
    try:
        name = (raw.get("name") or "").strip()
        if not name:
            return None
        base_price = _libas_price(raw.get("prices") or {})
        if base_price < 10 or base_price > 500000:
            return None
        mg = margin_for(base_price)
        if mg is None:
            print(f"Libas skip (slab out): {name[:40]} @ {base_price}", flush=True)
            return None
        final_price = base_price + mg
        images = []
        for img in (raw.get("images") or []):
            if time.time() - start_time > LIBAS_TIME_LIMIT:
                break
            src = img.get("src")
            if src:
                local = download_libas_image(src)
                if local:
                    images.append(local)
        if not images:
            return None
        sizes = []
        for attr in (raw.get("attributes") or []):
            if (attr.get("name") or "").lower() == "size":
                sizes = [t.get("name", "").strip() for t in (attr.get("terms") or []) if t.get("name")]
        desc = _libas_desc(raw)
        category = detect_category(name, desc, sizes)
        date_str = raw.get("date_created") or raw.get("date_modified") or now.isoformat()
        libas_id = raw.get("id", "")
        pid = "p" + hashlib.sha1(f"libas-{libas_id}".encode()).hexdigest()[:8]
        return {
            "id": pid, "title": name[:140], "raw": name, "text": desc,
            "price": final_price, "date": date_str, "category": category, "crop": "",
            "images": images, "videos": [], "sizes": sizes,
            "source": "libas",
        }
    except Exception as e:
        print(f"Libas convert error: {e}", flush=True)
        return None
def sync_libas(now):
    if not SETTINGS.get("libas_enabled", True):
        print("Libas sync disabled (libas_enabled=false)", flush=True)
        lf = PRODS / "libas.json"
        if lf.exists():
            lf.unlink()
            mark_changed()
        return
    start = time.time()
    print("Libas sync: starting", flush=True)
    try:
        raws = fetch_libas_products()
    except Exception as e:
        print(f"Libas fetch failed: {e}", flush=True)
        return
    print(f"Libas sync: fetched {len(raws)} raw products", flush=True)
    existing = {}
    lf = PRODS / "libas.json"
    if lf.exists():
        try:
            for p in json.loads(lf.read_text(encoding="utf-8")):
                existing[p["id"]] = p
        except Exception:
            pass
    converted = []
    processed = set()
    for raw in raws:
        if time.time() - start > LIBAS_TIME_LIMIT:
            print("Libas sync: time limit hit, keeping existing", flush=True)
            break
        if DEADLINE and time.time() > DEADLINE - 30:
            print("Libas sync: run deadline approaching, stopping", flush=True)
            break
        libas_id = raw.get("id", "")
        pid = "p" + hashlib.sha1(f"libas-{libas_id}".encode()).hexdigest()[:8]
        if pid in existing:
            converted.append(existing[pid])
            processed.add(pid)
            continue
        p = convert_libas_product(raw, now, start)
        if p:
            converted.append(p)
            processed.add(p["id"])
    for pid, p in existing.items():
        if pid not in processed:
            converted.append(p)
    print(f"Libas sync: {len(converted)} products ready", flush=True)
    PRODS.mkdir(parents=True, exist_ok=True)
    (PRODS / "libas.json").write_text(json.dumps(converted, ensure_ascii=False), encoding="utf-8")
    mark_changed()


def mark_changed():
    CHANGED.write_text("1")


def load_state():
    if STATE_F.exists():
        return json.loads(STATE_F.read_text(encoding="utf-8"))
    return {}


def save_state(st):
    STATE_F.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


async def list_latest(client, chat):
    got = {}
    async for msg in client.iter_messages(chat, limit=80):
        f = msg.file
        if f is None or not f.name or not f.name.lower().endswith(".zip"):
            continue
        k = group_key(f.name)
        if k not in got:
            got[k] = {"msg": msg, "msg_id": msg.id, "name": f.name, "size": f.size}
    # msg_id ascending = jo pehle upload hui wo pehle (today's first zip)
    return dict(sorted(got.items(), key=lambda x: x[1]["msg_id"]))


async def download_resume(client, msg, cur, k, st):
    ZIPS.mkdir(parents=True, exist_ok=True)
    path = ZIPS / f"{k}.zip"
    off = cur["offset"]
    print(f"download {k}: {off // 1048576} MB se shuru", flush=True)
    mode = "r+b" if path.exists() else "wb"
    with open(path, mode) as f:
        f.seek(off)
        f.truncate()
        async for chunk in client.iter_download(msg.media, offset=off, request_size=CHUNK):
            f.write(chunk)
            off += len(chunk)
            cur["offset"] = off
            if (off // CHUNK) % 50 == 0:
                save_state(st)
                print(f"download {k}: {off // 1048576} / {cur['size'] // 1048576} MB", flush=True)
            if time.time() > DL_DEADLINE:
                break
    if off >= cur["size"]:
        cur["zip_done"] = True
        print("download poora:", k, flush=True)
    save_state(st)
    mark_changed()


async def sync_downloads(chat, st):
    async with TelegramClient(StringSession(os.environ["TG_SESSION"]),
                              int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"]) as client:
        latest = await list_latest(client, int(chat))
        for old in [k for k in st if k not in latest]:
            print("purana group hataya:", old, flush=True)
            (ZIPS / f"{old}.zip").unlink(missing_ok=True)
            (PRODS / f"{old}.json").unlink(missing_ok=True)
            st.pop(old, None)
            mark_changed()
        for k, info in latest.items():
            cur = st.get(k)
            if cur is None or cur["msg_id"] != info["msg_id"]:
                st[k] = {"msg_id": info["msg_id"], "name": info["name"], "size": info["size"],
                         "offset": 0, "zip_done": False, "json_done": False}
                (ZIPS / f"{k}.zip").unlink(missing_ok=True)
                mark_changed()
                print("naya zip mila:", k, info["name"], flush=True)
        save_state(st)
        # Sirf PEHLI incomplete zip download karo (ek time par ek)
        active = None
        for k in latest:
            cur = st.get(k)
            if cur and not cur["json_done"]:
                active = k
                break
        if active is None:
            print("All groups done", flush=True)
            return
        cur = st[active]
        if cur["zip_done"]:
            print(f"Active group: {active} (already downloaded, processing baad mein)", flush=True)
            return
        print(f"Active group: {active} (downloading)", flush=True)
        await download_resume(client, latest[active]["msg"], cur, active, st)


def process_pending(st, now):
    for k, cur in st.items():
        if not cur["zip_done"] or cur["json_done"]:
            continue
        if time.time() > DEADLINE:
            print("time khatam, processing agle run me:", k, flush=True)
            return
        try:
            prods, skipped = process_zip(ZIPS / f"{k}.zip", now, k)
        except OutOfTime:
            print("processing agle run me continue hoga:", k, flush=True)
            return
        except Exception as e:
            log_err(f"group {k} processing", e)
            continue
        PRODS.mkdir(parents=True, exist_ok=True)
        jf = PRODS / f"{k}.json"
        existing = []
        if jf.exists():
            try:
                existing = json.loads(jf.read_text(encoding="utf-8"))
            except Exception:
                existing = []
        merged = {}
        for p in existing:
            key = norm_key({"name": p.get("title", ""), "price": p.get("price", 0), "description": p.get("text", "")})
            merged[key] = p
        for p in prods:
            key = p.pop("_key", None) or norm_key({"name": p.get("title", ""), "price": p.get("price", 0), "description": p.get("text", "")})
            merged[key] = p
        all_prods = list(merged.values())
        jf.write_text(json.dumps(all_prods, ensure_ascii=False), encoding="utf-8")
        cur["json_done"] = True
        (ZIPS / f"{k}.zip").unlink(missing_ok=True)
        shutil.rmtree(WORK / k, ignore_errors=True)
        save_state(st)
        mark_changed()
        print(f"{k} ready | products: {len(prods)} | skipped: {len(skipped)}", flush=True)
        for x in skipped[:30]:
            print("  -", x, flush=True)
        return


def publish(st, now):
    order = [o.lower() for o in SETTINGS.get("group_order", [])]
    keys = [p.stem for p in PRODS.glob("*.json")]
    if not keys:
        print("koi group ready nahi, site purani hi rahegi", flush=True)
        return
    keys.sort(key=lambda k: next((i for i, o in enumerate(order) if o in k), 99))
    cutoff = now - dt.timedelta(days=DAYS)
    lists = []
    for k in keys:
        arr = json.loads((PRODS / f"{k}.json").read_text(encoding="utf-8"))
        for p in arr:
            if not p.get("source"):
                p["source"] = "libas" if k == "libas" else k
            if p.get("source") == "burkha":
                p["category"] = "Abaya"
        lists.append([p for p in arr if dt.datetime.fromisoformat(p["date"]) >= cutoff])
    products = merge_groups(lists)
    top_n = int(SETTINGS.get("libas_top_n", 12))
    libas = [p for p in products if p.get("source") == "libas"]
    other = [p for p in products if p.get("source") != "libas"]
    libas.sort(key=lambda p: p["date"], reverse=True)
    other.sort(key=lambda p: p["date"], reverse=True)
    products = libas[:top_n] + other + libas[top_n:]
    write_site([polish(p) for p in products], now)
    used = set()
    for p in products:
        used.update(p["images"])
        used.update(p["videos"])
    if not R2_PUBLIC:
        for rel in used:
            src, dst = STORE / rel, OUT / rel
            if src.exists() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
    if all(c["json_done"] for c in st.values()):
        for folder, sub in ((IMG_DIR, "images"), (VID_DIR, "videos")):
            for f in folder.glob("*"):
                key_local = f"{sub}/{f.name}"
                key_url = r2_url(key_local)
                if key_local not in used and key_url not in used:
                    f.unlink(missing_ok=True)
                    mark_changed()
    print(f"SITE: {len(products)} products (groups: {keys})", flush=True)


# ============================================================
# ERRORS / STATUS / MAIN
# ============================================================

ERRORS = []


def log_err(where, e):
    tb = traceback.extract_tb(e.__traceback__)
    loc = f"scrape.py line {tb[-1].lineno} (function {tb[-1].name})" if tb else "line unknown"
    msg = f"{where}: {type(e).__name__}: {e} | {loc}"
    print("ERROR", msg, flush=True)
    traceback.print_exc()
    ERRORS.append(msg)


def write_status(now):
    OUT.mkdir(parents=True, exist_ok=True)
    data = {"time": now.strftime("%d %b %Y %H:%M IST"), "ok": not ERRORS, "errors": ERRORS}
    (OUT / "status.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def main():
    global DEADLINE, DL_DEADLINE
    start = time.time()
    DEADLINE = start + BUDGET
    DL_DEADLINE = start + DL_BUDGET
    now = dt.datetime.now(IST)
    for d in (WORK, STORE, ZIPS, PRODS, IMG_DIR, VID_DIR, OUT / "p", OUT / "images", OUT / "videos"):
        d.mkdir(parents=True, exist_ok=True)
    CHANGED.unlink(missing_ok=True)
    st = load_state()

# Priority 0: R2 migration (sabse pehle, sabse zaroori)
    try:
        migrate_products_to_r2()
    except Exception as e:
        log_err("r2 migration", e)

    chat = os.environ.get("TG_ZIP_CHANNEL")
    if not chat:
        ERRORS.append("TG_ZIP_CHANNEL secret set nahi hai")
        print("ERROR TG_ZIP_CHANNEL secret set nahi hai", flush=True)
    else:
        # Priority 1: Telegram zips download (pehle)
        try:
            asyncio.run(sync_downloads(chat, st))
        except Exception as e:
            log_err("telegram download", e)
        save_state(st)

        # Priority 2: Jo download ho chuke process karo
        try:
            process_pending(st, now)
        except Exception as e:
            log_err("processing", e)
        save_state(st)

    # Priority 3: Libas (sirf agar time bacha hai)
    if time.time() < DEADLINE - 120:
        try:
            sync_libas(now)
        except Exception as e:
            log_err("libas sync", e)
    else:
        print("Skipping libas (no time left)", flush=True)
    try:
        publish(st, now)
    except Exception as e:
        log_err("publish", e)
    if not (OUT / "first.json").exists():
        try:
            write_site([], now)
        except Exception as e:
            log_err("khali site files", e)
    write_status(now)
    done = [k for k, c in st.items() if c["json_done"]]
    pending = [k for k, c in st.items() if not c["json_done"]]
    print("READY:", done, "| PENDING:", pending, "| ERRORS:", len(ERRORS), flush=True)
    shutil.rmtree(WORK, ignore_errors=True)


if __name__ == "__main__":
    main()
