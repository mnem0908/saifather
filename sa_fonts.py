# -*- coding: utf-8 -*-
"""تحميل الخطوط المذكورة في الكود (Google Fonts) وتجهيزها للرندر في Remotion و HyperFrames.

التدفق:
  detect(code)         -> أسماء الخطوط المذكورة (fontFamily / font-family / رابط Google Fonts / ثابت FONT = "...")
  ensure(pub, names)   -> يحمّل كل خط مرة واحدة إلى public/gfonts/ (woff2 لكل مجموعة حروف) ويحفظ manifest.json
  inject_remotion()    -> يضيف أعلى كود Remotion محمّل FontFace (ملف محلي أولاً ثم رابط Google كاحتياط، فيعمل في الرندر السحابي أيضاً)
  inject_html()        -> يضيف @font-face إلى HTML الخاص بـ HyperFrames

الأمان: لا يُجلب إلا من fonts.googleapis.com / fonts.gstatic.com، والأسماء محصورة بأحرف وأرقام ومسافات.
"""
import os, re, json, time, hashlib, threading
from urllib.parse import quote_plus
import requests
from flask import request, jsonify

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
CSS_URL = "https://fonts.googleapis.com/css2?family={fam}{axis}&display=swap"
# محاولات متدرجة: خط متغيّر بكل الأوزان -> أوزان ثابتة -> وزنان -> الافتراضي
AXES = (":wght@100..900", ":wght@300;400;500;600;700;800;900", ":wght@400;700;900", ":wght@400;700", "")
GENERIC = {
    "bold", "bolder", "lighter", "normal", "italic", "oblique", "bold italic", "regular", "medium", "light", "thin", "black", "uppercase", "lowercase", "none", "auto", "block", "swap",
    "sans-serif", "serif", "monospace", "cursive", "fantasy", "system-ui", "ui-sans-serif", "ui-serif", "ui-monospace", "ui-rounded",
    "inherit", "initial", "unset", "revert", "emoji", "math", "fangsong", "-apple-system", "blinkmacsystemfont", "arial", "helvetica",
    "helvetica neue", "times", "times new roman", "courier", "courier new", "georgia", "verdana", "tahoma", "segoe ui", "impact",
    "trebuchet ms", "sadigits", "noto color emoji", "apple color emoji", "segoe ui emoji", "dejavu sans", "liberation sans", "consolas", "menlo", "monaco",
}
NAME_RX = re.compile(r"^[A-Za-z][A-Za-z0-9 ]{1,40}$")
MAX_FAMILIES = 8
MAX_FILE = 4 * 1024 * 1024
MAX_STORE = 400 * 1024 * 1024
NEG_TTL = 6 * 3600
_LOCK = threading.Lock()


def gdir(pub):
    return os.path.join(pub, "gfonts")


def _mf_path(pub):
    return os.path.join(gdir(pub), "manifest.json")


def load_manifest(pub):
    try:
        with open(_mf_path(pub), encoding="utf-8") as f:
            m = json.load(f)
        if isinstance(m, dict):
            m.setdefault("families", {}); m.setdefault("missing", {})
            return m
    except Exception:
        pass
    return {"families": {}, "missing": {}}


def _save_manifest(pub, m):
    os.makedirs(gdir(pub), exist_ok=True)
    tmp = _mf_path(pub) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False)
    os.replace(tmp, _mf_path(pub))


def _store_size(pub):
    n = 0
    try:
        for f in os.listdir(gdir(pub)):
            try: n += os.path.getsize(os.path.join(gdir(pub), f))
            except OSError: pass
    except OSError:
        pass
    return n


# ------------------------------------------------------------------ اكتشاف الأسماء
_FAM_PATTERNS = (
    re.compile(r"""font-?[fF]amily\s*[:=]\s*\{?\s*(["'`])((?:(?!\1)[^\n]){2,160})\1"""),            # fontFamily: "Cairo, sans-serif"
    re.compile(r"""font-family\s*:\s*([^;}\n"`]{2,160})"""),                                          # CSS: font-family: 'Cairo', sans-serif
    re.compile(r"""\b((?:FONT|font|FAMILY|family)\w*)\s*(?::\s*string\s*)?=\s*(["'`])((?:(?!\2)[^\n]){2,120})\2"""),  # const FONT = "Cairo, sans-serif"
)
_GURL = re.compile(r"fonts\.googleapis\.com/css2?\?([^\"'`\s)>]+)")


def _tokens(raw):
    out = []
    for t in re.split(r",", raw or ""):
        t = t.strip().strip("'\"` ").strip()
        if not t or t.lower() in GENERIC:
            continue
        if re.search(r"(px|em|rem|vh|vw|%|\$\{|\{|\}|\(|\)|;|:|/|\\|=|\.)", t):
            continue
        if not NAME_RX.match(t):
            continue
        if re.fullmatch(r"[A-Za-z]*\d+[A-Za-z]*", t) and " " not in t:
            continue
        out.append(re.sub(r"\s+", " ", t))
    return out


def detect(code):
    """أسماء الخطوط المرشّحة بترتيب ظهورها (بلا تكرار، حد أقصى MAX_FAMILIES)."""
    code = code or ""
    if len(code) > 3_000_000:   # ملف ضخم: نفحص الجزء الأول فقط لتبقى العملية سريعة
        code = code[:3_000_000]
    found = []
    for m in _GURL.finditer(code):
        for fam in re.findall(r"family=([^&:;]+)", m.group(1)):
            nm = re.sub(r"\s+", " ", fam.replace("+", " ")).strip()
            if NAME_RX.match(nm) and nm not in found:
                found.append(nm)
    for rx in _FAM_PATTERNS:
        for m in rx.finditer(code):
            raw = m.group(m.lastindex)
            if m.lastindex == 3 and re.search(r"size|weight|style|color|colour|stretch|variant|url|src|path|file|dir|spacing|height|width|feature", m.group(1), re.I):
                continue   # fontWeight = "bold" ... ليست أسماء خطوط
            for t in _tokens(raw):
                if t not in found:
                    found.append(t)
            if len(found) >= MAX_FAMILIES * 3:
                break
    return found[:MAX_FAMILIES]


# ------------------------------------------------------------------ التحميل
def _parse_css(css):
    faces = []
    for sub, body in re.findall(r"/\*\s*([\w-]+)\s*\*/\s*@font-face\s*\{(.*?)\}", css, re.S):
        faces.append((sub, body))
    if not faces:
        for body in re.findall(r"@font-face\s*\{(.*?)\}", css, re.S):
            faces.append(("all", body))
    out = []
    for sub, body in faces:
        if re.search(r"font-style\s*:\s*italic", body):
            continue
        u = re.search(r"url\((https://fonts\.gstatic\.com/[^)\s]+)\)", body)
        if not u:
            continue
        w = re.search(r"font-weight\s*:\s*([0-9 ]+);", body)
        r = re.search(r"unicode-range\s*:\s*([^;]+);", body)
        out.append({"sub": sub, "url": u.group(1), "w": (w.group(1).strip() if w else "400"), "r": (r.group(1).strip() if r else "")})
    return out


def _download(url, dest):
    with requests.get(url, headers={"User-Agent": UA}, timeout=20, stream=True) as r:
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        n = 0; tmp = dest + ".part"
        with open(tmp, "wb") as f:
            for ch in r.iter_content(65536):
                n += len(ch)
                if n > MAX_FILE:
                    raise RuntimeError("ملف خط كبير جداً")
                f.write(ch)
    os.replace(tmp, dest)


def fetch_family(pub, name):
    """يحمّل عائلة خط واحدة. يرجع {"family","status": ok|cached|missing|error,"files","msg"}"""
    if not NAME_RX.match(name or ""):
        return {"family": name, "status": "error", "files": 0, "msg": "اسم خط غير صالح"}
    now = time.time()
    with _LOCK:
        m = load_manifest(pub)
    if name in m["families"] and all(os.path.exists(os.path.join(gdir(pub), f["file"])) for f in m["families"][name]["faces"]):
        return {"family": name, "status": "cached", "files": len(m["families"][name]["faces"]), "msg": "محمّل مسبقاً"}
    if now - float(m["missing"].get(name, 0)) < NEG_TTL:
        return {"family": name, "status": "missing", "files": 0, "msg": "غير موجود في Google Fonts"}
    if _store_size(pub) > MAX_STORE:
        return {"family": name, "status": "error", "files": 0, "msg": "مجلد الخطوط ممتلئ"}
    css, last = None, ""
    for axis in AXES:
        try:
            r = requests.get(CSS_URL.format(fam=quote_plus(name), axis=axis), headers={"User-Agent": UA}, timeout=12)
        except requests.RequestException as e:
            return {"family": name, "status": "error", "files": 0, "msg": "تعذّر الاتصال بـ Google Fonts (" + str(e)[:60] + ")"}
        if r.status_code == 200 and "@font-face" in r.text:
            css = r.text; break
        last = f"HTTP {r.status_code}"
        if r.status_code == 404 and axis == "":
            break
    if not css:
        with _LOCK:
            m = load_manifest(pub); m["missing"][name] = now; _save_manifest(pub, m)
        return {"family": name, "status": "missing", "files": 0, "msg": "غير موجود في Google Fonts" + (f" ({last})" if last else "")}
    faces = _parse_css(css)
    if not faces:
        return {"family": name, "status": "error", "files": 0, "msg": "تعذّر قراءة تعريف الخط"}
    os.makedirs(gdir(pub), exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9]", "", name)
    saved, seen = [], {}
    try:
        for fc in faces[:40]:
            if fc["url"] in seen:
                fn = seen[fc["url"]]
            else:
                ext = os.path.splitext(fc["url"].split("?")[0])[1].lower()
                ext = ext if ext in (".woff2", ".woff", ".ttf", ".otf") else ".woff2"
                fn = f"{safe}_{re.sub(r'[^a-z0-9]', '', fc['sub'].lower()) or 'all'}_{hashlib.sha1(fc['url'].encode()).hexdigest()[:8]}{ext}"
                dest = os.path.join(gdir(pub), fn)
                if not os.path.exists(dest):
                    _download(fc["url"], dest)
                seen[fc["url"]] = fn
            saved.append({"file": fn, "url": fc["url"], "w": fc["w"], "r": fc["r"], "sub": fc["sub"]})
    except Exception as e:
        return {"family": name, "status": "error", "files": 0, "msg": "فشل تنزيل ملفات الخط: " + str(e)[:80]}
    with _LOCK:
        m = load_manifest(pub); m["families"][name] = {"faces": saved, "ts": now}; m["missing"].pop(name, None); _save_manifest(pub, m)
    return {"family": name, "status": "ok", "files": len(set(f["file"] for f in saved)), "msg": "تم التحميل"}


def ensure(pub, names, budget=25.0):
    """يحمّل الأسماء المطلوبة داخل ميزانية زمنية. يرجع قائمة تقارير."""
    t0 = time.time(); rep = []
    for n in names[:MAX_FAMILIES]:
        if time.time() - t0 > budget:
            rep.append({"family": n, "status": "error", "files": 0, "msg": "انتهت مهلة التحميل — أعد المحاولة"}); continue
        try:
            rep.append(fetch_family(pub, n))
        except Exception as e:
            rep.append({"family": n, "status": "error", "files": 0, "msg": str(e)[:80]})
    return rep


def prepare(text, pub, budget=25.0):
    """يحمّل ما ينقص من الخطوط المذكورة في النص. لا يرمي استثناءً أبداً (الرندر لا يتوقف بسبب خط)."""
    try:
        names = detect(text)
        return ensure(pub, names, budget) if names else []
    except Exception:
        return []


# ------------------------------------------------------------------ الحقن
def used_faces(text, pub):
    """الخطوط المحمّلة (في manifest) والمذكورة فعلاً في النص."""
    m = load_manifest(pub); out = []
    low = (text or "").lower()
    for fam, rec in m["families"].items():
        if re.search(r"(?<![a-z0-9])" + re.escape(fam.lower()) + r"(?![a-z0-9])", low):
            if all(os.path.exists(os.path.join(gdir(pub), f["file"])) for f in rec["faces"]):
                out.append((fam, rec["faces"]))
    return out


def inject_remotion(code, pub):
    try:
        if "SA_GFONTS_BEGIN" in code:
            return code
        used = used_faces(code, pub)
        if not used:
            return code
        arr = []
        for fam, faces in used:
            for f in faces:
                ext = os.path.splitext(f["file"])[1].lstrip(".").lower()
                arr.append({"f": fam, "w": f["w"], "r": f["r"], "l": "gfonts/" + f["file"], "u": f["url"], "t": "woff2" if ext == "woff2" else ("woff" if ext == "woff" else "truetype")})
        js = json.dumps(arr, ensure_ascii=False, separators=(",", ":"))
        snip = (
            "/* SA_GFONTS_BEGIN — يُضاف تلقائياً وقت الرندر لتحميل الخطوط المذكورة في الكود */\n"
            "import { delayRender as __saDR, continueRender as __saCR, staticFile as __saSF } from \"remotion\";\n"
            f"const __saF: any[] = {js};\n"
            "if (typeof document !== \"undefined\" && __saF.length) {\n"
            "  const __saH = __saDR(\"sa-fonts\");\n"
            "  Promise.all(__saF.map((f: any) => {\n"
            "    const src = [f.l ? `url(${__saSF(f.l)}) format(\"${f.t}\")` : \"\", f.u ? `url(${f.u}) format(\"${f.t}\")` : \"\"].filter(Boolean).join(\",\");\n"
            "    return new (window as any).FontFace(f.f, src, { weight: f.w, unicodeRange: f.r || undefined, display: \"block\" }).load()\n"
            "      .then((x: any) => { (document as any).fonts.add(x); }).catch(() => {});\n"
            "  })).then(() => (document as any).fonts.ready).catch(() => {}).then(() => __saCR(__saH));\n"
            "}\n/* SA_GFONTS_END */\n"
        )
        return snip + code
    except Exception:
        return code


def inject_html(html, pub, local=True):
    try:
        if not html or 'id="__sa_gf"' in html:
            return html
        used = used_faces(html, pub)
        if not used:
            return html
        css = []
        for fam, faces in used:
            for f in faces:
                ext = os.path.splitext(f["file"])[1].lstrip(".").lower()
                fmt = "woff2" if ext == "woff2" else ("woff" if ext == "woff" else "truetype")
                srcs = ("url('/gfonts/%s') format('%s')," % (f["file"], fmt) if local else "") + "url('%s') format('%s')" % (f["url"], fmt)
                css.append("@font-face{font-family:'%s';font-weight:%s;src:%s;%sfont-display:block}" % (
                    fam, f["w"], srcs, ("unicode-range:%s;" % f["r"]) if f["r"] else ""))
        tag = '<style id="__sa_gf">' + "".join(css) + "</style>"
        if re.search(r"<head[^>]*>", html, re.I):
            return re.sub(r"(<head[^>]*>)", lambda m: m.group(1) + tag, html, count=1, flags=re.I)
        return tag + html
    except Exception:
        return html


# ------------------------------------------------------------------ واجهة API
def register(app, host, P):
    @app.route("/api/fonts/detect", methods=["POST"])
    def fonts_detect():
        d = request.json or {}
        text = str(d.get("code") or "")
        pub = os.path.join(host.W, "public")
        m = load_manifest(pub)
        out = []
        for n in detect(text):
            st = "cached" if n in m["families"] else ("missing" if time.time() - float(m["missing"].get(n, 0)) < NEG_TTL else "new")
            out.append({"family": n, "status": st})
        return jsonify({"fonts": out})

    @app.route("/api/fonts/fetch", methods=["POST"])
    def fonts_fetch():
        d = request.json or {}
        try:
            uid = P.uid()
            if P.rate(f"fonts:{uid}", 12, 300):
                return jsonify({"error": "طلبات كثيرة — انتظر دقيقة"}), 429
        except Exception:
            pass
        pub = os.path.join(host.W, "public")
        names = []
        extra = d.get("families")
        if isinstance(extra, list):
            names += [re.sub(r"\s+", " ", str(x)).strip() for x in extra if NAME_RX.match(re.sub(r"\s+", " ", str(x)).strip())]
        names += detect(str(d.get("code") or ""))
        names = list(dict.fromkeys(names))[:MAX_FAMILIES]
        if not names:
            return jsonify({"fonts": [], "msg": "لا يوجد خط مذكور في الكود (fontFamily / font-family)."})
        rep = ensure(pub, names)
        ok = sum(1 for r in rep if r["status"] in ("ok", "cached"))
        return jsonify({"fonts": rep, "ok": ok, "msg": f"{ok} من {len(rep)} خط جاهز للرندر"})
