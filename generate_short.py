"""Crea y sube un Short de curiosidades a YouTube, todo con herramientas gratuitas.

Flujo: tema (Gemini gratis o banco de datos propio) -> voz (edge-tts) ->
fondos (Pixabay) -> montaje con subtitulos (ffmpeg) -> subida (YouTube Data API).
"""
import asyncio
import datetime
import json
import os
import pathlib
import random
import re
import subprocess
import sys
import time
import unicodedata

import requests

ROOT = pathlib.Path(__file__).resolve().parent
WORK = ROOT / "work"
USED_FILE = ROOT / "used_topics.json"
BANK_FILE = ROOT / "facts_bank.json"

VOICE = os.getenv("TTS_VOICE", "es-ES-AlvaroNeural")
PRIVACY = os.getenv("PRIVACY_STATUS", "public")
# Se prueban en orden hasta que uno funcione (Google retira modelos con el tiempo).
GEMINI_MODELS = [m for m in [
    os.getenv("GEMINI_MODEL"),
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.6-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
] if m]
DRY_RUN = os.getenv("DRY_RUN", "0") == "1"


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- tema y guion
CATEGORIES = [
    "animales", "espacio y astronomia", "historia antigua", "cuerpo humano", "inventos y objetos cotidianos",
    "oceanos y naturaleza", "geografia y paises", "fisica y quimica", "historia moderna", "plantas y alimentos",
]
_STOP = {"que", "los", "las", "del", "con", "por", "para", "una", "uno", "unos", "unas", "como", "mas", "pero",
         "sus", "son", "fue", "han", "hay", "esta", "este", "esto", "ese", "esa", "muy", "tiene", "tienen"}


def _stems(text):
    t = unicodedata.normalize("NFD", text.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    words = re.findall(r"[a-z0-9]+", t)
    return {w[:5] for w in words if w not in _STOP and (len(w) > 2 or w.isdigit())}


_RISKY = re.compile(r"\b(m[aá]s|menos)\b[^.]{0,45}\bconocid[oa]s?\b|\b[uú]nic[oa]s?\b[^.]{0,30}\bconocid", re.IGNORECASE)


def is_risky_claim(data):
    """Descarta afirmaciones tipo 'el mas denso conocido' o 'el unico conocido', dificiles de comprobar."""
    return bool(_RISKY.search(data["topic"] + " " + data["narration"]))


def is_duplicate(topic, previous, threshold=0.5):
    """True si el tema se parece demasiado a alguno ya publicado (aunque este escrito con otras palabras)."""
    a = _stems(topic)
    for old in previous:
        b = _stems(old)
        if a and b and len(a & b) / min(len(a), len(b)) >= threshold:
            return True
    return False


def load_used():
    if USED_FILE.exists():
        return json.loads(USED_FILE.read_text(encoding="utf-8"))
    return []


def gemini_script(used, category=None):
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        return None
    categoria = f"La categoria de hoy es: {category}. " if category else ""
    usados = " | ".join(used[-80:]) or "ninguno"
    prompt = (
        "Eres guionista de un canal de YouTube Shorts en espanol de curiosidades. "
        "Elige UN dato curioso real, verificable y poco conocido. No inventes nada. "
        + categoria
        + "Evita mitos populares, leyendas y datos que los expertos discuten: solo hechos bien documentados "
        "por fuentes cientificas o historicas fiables. "
        "No uses superlativos ni afirmaciones absolutas (el mas, la unica, el primero, el mas conocido, nunca, siempre) "
        "salvo que sean un dato clasico fuera de toda duda, y no cites objetos o personas muy oscuros: "
        "prefiere hechos generales, muy contrastados y faciles de comprobar. "
        "No repitas estos temas ya publicados, ni el mismo dato con otras palabras: " + usados + ". "
        "Responde SOLO con JSON con estas claves: "
        '"topic" (el dato en una frase), '
        '"title" (maximo 70 caracteres, termina con #Shorts), '
        '"description" (2 o 3 frases y hashtags #Shorts #curiosidades), '
        '"tags" (lista de 5 a 8 palabras clave), '
        '"narration" (texto de voz en off en espanol, 75 a 100 palabras: gancho inicial, el dato, un giro sorprendente y cierre), '
        '"keywords" (lista de 4 busquedas en INGLES para encontrar videos de fondo, por ejemplo "ocean waves").'
    )
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            r = requests.post(
                url,
                params={"key": key},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": 0.9},
                },
                timeout=90,
            )
            if r.status_code != 200:
                log(f"Gemini {model}: error {r.status_code} {r.text[:150]!r}")
                continue
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            data = json.loads(text)
            for k in ("topic", "title", "description", "tags", "narration", "keywords"):
                if k not in data:
                    raise ValueError(f"falta la clave {k}")
            if data["topic"] in used:
                log(f"Gemini {model}: repitio un tema, se prueba otro modelo.")
                continue
            log(f"Guion creado con {model}.")
            return data
        except Exception as exc:
            log(f"Gemini {model}: fallo ({type(exc).__name__}: {exc})")
    log("Gemini no disponible con ningun modelo; se usa el banco de datos.")
    return None


def _parse_json_text(text):
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        raise ValueError("sin JSON en la respuesta")
    return json.loads(m.group(0))


_GROUNDING_OK = True  # pasa a False si la busqueda de Google no esta disponible en tu cuenta gratuita


def _verdict_call(model, prompt, grounded):
    """Devuelve (estado_http, veredicto o None)."""
    key = os.environ["GEMINI_API_KEY"]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.0}}
    if grounded:
        body["tools"] = [{"google_search": {}}]
    r = requests.post(url, params={"key": key}, json=body, timeout=120)
    if r.status_code != 200:
        log(f"Verificador {model} ({'con busqueda' if grounded else 'sin busqueda'}): error {r.status_code}")
        return r.status_code, None
    parts = r.json()["candidates"][0]["content"]["parts"]
    res = _parse_json_text("".join(p.get("text", "") for p in parts))
    verdict = str(res.get("veredicto", "")).strip().lower()
    log(f"Verificacion {model} ({'con busqueda' if grounded else 'sin busqueda'}): {verdict} - {res.get('motivo', '')}")
    return 200, verdict


def verify_script(data):
    """Comprueba el dato antes de publicarlo.
    1) Con busqueda en Google, si tu cuenta gratuita lo permite.
    2) Si no, con DOS modelos distintos que deben coincidir en 'verdadero'.
    Devuelve True (verificado), False (dudoso o falso) o None (no se pudo comprobar)."""
    global _GROUNDING_OK
    if not os.getenv("GEMINI_API_KEY"):
        return None
    base = (
        "Eres un verificador de datos riguroso para un canal de curiosidades.\n\n"
        f"TEMA: {data['topic']}\nTEXTO: {data['narration']}\n\n"
        "Revisa TODAS las afirmaciones, incluidos numeros, fechas, diferencias de tiempo y comparaciones: "
        "haz las cuentas tu mismo. "
        "Si hay superlativos o absolutos (el mas, la unica, el primero, el mas conocido, nunca, siempre), "
        "comprueba que sean ciertos y aceptados por los expertos; si no estas seguro, responde dudoso. "
        "Responde SOLO con un JSON: {\"veredicto\": \"verdadero\" | \"dudoso\" | \"falso\", \"motivo\": \"una frase\"}. "
        "Usa \"verdadero\" unicamente si estas seguro de que TODO es correcto y bien documentado, y no es un mito, "
        "una leyenda ni un dato discutido. Ante la minima duda, responde \"dudoso\"."
    )
    # 1) con busqueda en Google
    if _GROUNDING_OK:
        for model in GEMINI_MODELS:
            try:
                status, verdict = _verdict_call(model, base + " Busca antes en fuentes fiables de la web.", True)
            except Exception as exc:
                log(f"Verificador {model}: fallo ({type(exc).__name__}: {exc})")
                continue
            if status == 200:
                return verdict == "verdadero"
            if status == 429:
                _GROUNDING_OK = False
                log("La busqueda de Google no esta disponible hoy; se verifica sin busqueda con dos modelos.")
                break
    # 2) sin busqueda, con dos modelos distintos
    verdicts = []
    for model in GEMINI_MODELS:
        if len(verdicts) == 2:
            break
        try:
            time.sleep(3)
            status, verdict = _verdict_call(model, base, False)
        except Exception as exc:
            log(f"Verificador {model}: fallo ({type(exc).__name__}: {exc})")
            continue
        if status == 200:
            verdicts.append(verdict)
            if verdict != "verdadero":
                return False
    if len(verdicts) == 2:
        return all(v == "verdadero" for v in verdicts)
    return None


def bank_script(used):
    bank = json.loads(BANK_FILE.read_text(encoding="utf-8"))
    pending = [f for f in bank if f["topic"] not in used]
    return random.choice(pending) if pending else None


MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
         "septiembre", "octubre", "noviembre", "diciembre"]
# Se saltan sucesos violentos o delicados para no tener problemas con YouTube.
_SENSIBLE = ("asesin", "masacre", "atentado", "terroris", "genocid", "violaci", "suicid", "bombardeo",
             "ejecuta", "fusila", "tortur", "secuestr", "tiroteo", "matan", "mueren", "muertos", "holocausto")
_BG_KEYWORDS = ["old city street", "ancient ruins", "old books library", "vintage film", "historic architecture",
                "old map", "clock time", "stone castle"]


def _year_text(year):
    return f"{abs(year)} antes de Cristo" if year < 0 else str(year)


def wikipedia_script(used):
    """Reserva casi infinita: efemerides reales de Wikipedia (un dia como hoy)."""
    headers = {"User-Agent": "un-dato-curioso-bot/1.0 (https://github.com/sdoficialimportante-pixel/canal-curiosidades)"}
    today = datetime.date.today()
    for delta in range(0, 5):
        day = today + datetime.timedelta(days=delta)
        for kind in ("selected", "events"):
            try:
                r = requests.get(
                    f"https://es.wikipedia.org/api/rest_v1/feed/onthisday/{kind}/{day.month:02d}/{day.day:02d}",
                    headers=headers, timeout=30,
                )
                if r.status_code != 200:
                    log(f"Wikipedia {kind} {day}: error {r.status_code}")
                    continue
                items = r.json().get(kind, [])
            except Exception as exc:
                log(f"Wikipedia {kind} {day}: fallo ({type(exc).__name__}: {exc})")
                continue
            candidates = []
            for it in items:
                text = re.sub(r"\s+", " ", str(it.get("text", ""))).strip().rstrip(".")
                year = it.get("year")
                if not isinstance(year, int) or not (40 <= len(text) <= 320):
                    continue
                if any(w in text.lower() for w in _SENSIBLE):
                    continue
                topic = f"{_year_text(year)}: {text}"
                if topic in used:
                    continue
                pages = it.get("pages") or []
                page_title = (pages[0].get("normalizedtitle") or pages[0].get("title") or "") if pages else ""
                candidates.append((topic, text, year, page_title.replace("_", " ")))
            if not candidates:
                continue
            topic, text, year, page_title = random.choice(candidates)
            fecha = f"{day.day} de {MESES[day.month - 1]}"
            intro = (f"¿Sabes qué pasó un día como hoy, {fecha}? " if delta == 0
                     else f"¿Sabes qué pasó un {fecha}? ")
            narration = (f"{intro}En el año {_year_text(year)}: {text}. "
                         "La historia está llena de momentos como este. "
                         "Sígueme para descubrir un dato curioso cada día.")
            head = (page_title[:35] + ": ") if page_title else ""
            title = f"{head}{fecha} de {_year_text(year)} #Shorts"[:95]
            log(f"Reserva de Wikipedia: {topic}")
            return {
                "topic": topic,
                "title": title,
                "description": f"{text}.\n\nFuente: Wikipedia (CC BY-SA 4.0).\n#Shorts #historia #curiosidades",
                "tags": ["un día como hoy", "historia", "efemérides", "curiosidades", "datos curiosos"],
                "narration": narration,
                "keywords": random.sample(_BG_KEYWORDS, 4),
            }
    return None


def choose_script(used):
    """Gemini propone, Gemini verifica. Si no hay un dato verificado, se usa el banco
    (datos revisados a mano) y, si tampoco queda nada, no se publica."""
    rejected = []
    category = CATEGORIES[len(used) % len(CATEGORIES)]
    for attempt in range(1, 6):
        data = gemini_script(used + rejected, category)
        if not data:
            break
        if is_duplicate(data["topic"], used):
            log(f"Intento {attempt}: tema repetido o muy parecido a uno ya publicado: {data['topic']}")
            rejected.append(data["topic"])
            continue
        if is_risky_claim(data):
            log(f"Intento {attempt}: afirmacion con superlativo dificil de comprobar, descartada: {data['topic']}")
            rejected.append(data["topic"])
            continue
        ok = verify_script(data)
        if ok:
            return data
        log(f"Intento {attempt}: dato descartado ({'dudoso' if ok is False else 'sin verificar'}): {data['topic']}")
        rejected.append(data["topic"])
        time.sleep(5)
    data = bank_script(used)
    if data:
        log("Se usa el banco de datos revisados.")
        return data
    log("El banco esta agotado; se usa la reserva de efemerides de Wikipedia.")
    return wikipedia_script(used)


# ----------------------------------------------------------------------- voz
async def _tts(text, path):
    import edge_tts

    await edge_tts.Communicate(text, VOICE).save(str(path))


def make_voice(text, path):
    asyncio.run(_tts(text, path))


def media_duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


# ----------------------------------------------------------------- subtitulos
def fmt_time(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def make_srt(text, duration, words_per_chunk=4):
    words = text.split()
    chunks = [" ".join(words[i:i + words_per_chunk]) for i in range(0, len(words), words_per_chunk)]
    weights = [max(len(c), 1) for c in chunks]
    total = sum(weights)
    t = 0.0
    lines = []
    for i, (chunk, w) in enumerate(zip(chunks, weights), start=1):
        d = duration * w / total
        lines.append(f"{i}\n{fmt_time(t)} --> {fmt_time(t + d)}\n{chunk}\n")
        t += d
    return "\n".join(lines)


# --------------------------------------------------------------------- Pixabay
def video_api_key():
    # Se acepta PIXABAY_API_KEY, o PEXELS_API_KEY por si la clave se guardo con ese nombre.
    key = os.environ.get("PIXABAY_API_KEY") or os.environ.get("PEXELS_API_KEY")
    if not key:
        raise SystemExit("Falta la clave de Pixabay (secreto PIXABAY_API_KEY).")
    return key


def pixabay_search(term):
    r = requests.get(
        "https://pixabay.com/api/videos/",
        params={"key": video_api_key(), "q": term[:100], "per_page": 20, "safesearch": "true"},
        timeout=30,
    )
    r.raise_for_status()
    return r.json().get("hits", [])


def pick_url(hit):
    for size in ("large", "medium", "small"):
        v = hit.get("videos", {}).get(size) or {}
        if v.get("url"):
            return v["url"]
    return None


def fetch_clips(keywords, needed_seconds):
    clips, seen, total = [], set(), 0.0
    queries = list(keywords) + ["nature", "abstract light"]
    for kw in queries:
        hits = pixabay_search(kw)
        random.shuffle(hits)
        for h in hits:
            if h["id"] in seen or h.get("duration", 0) < 4:
                continue
            url = pick_url(h)
            if not url:
                continue
            seen.add(h["id"])
            clips.append(url)
            total += min(h["duration"], 9)
            break
        if total >= needed_seconds and len(clips) >= 3:
            break
    if len(clips) < 2:
        raise SystemExit("No se encontraron suficientes videos de fondo en Pixabay.")
    return clips


def download(url, path):
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(path, "wb") as fh:
            for chunk in r.iter_content(1 << 20):
                fh.write(chunk)


# --------------------------------------------------------------------- montaje
def run(cmd):
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def build_video(clip_paths, audio_path, srt_path, out_path, duration):
    seg = (duration + 0.6) / len(clip_paths)
    parts = []
    for i, cp in enumerate(clip_paths):
        part = WORK / f"part{i}.mp4"
        run([
            "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(cp), "-t", f"{seg:.3f}", "-an",
            "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,fps=30,setsar=1",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", str(part),
        ])
        parts.append(part)
    listfile = WORK / "list.txt"
    listfile.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
    joined = WORK / "joined.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile), "-c", "copy", str(joined)])
    style = (
        "FontName=DejaVu Sans,Bold=1,FontSize=15,PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,BorderStyle=1,Outline=3,Shadow=0,Alignment=2,MarginV=60"
    )
    run([
        "ffmpeg", "-y", "-i", str(joined), "-i", str(audio_path),
        "-vf", f"subtitles={srt_path}:force_style='{style}'",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart", str(out_path),
    ])


# --------------------------------------------------------------------- YouTube
def upload(video_path, data):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    creds = Credentials(
        None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    yt = build("youtube", "v3", credentials=creds)
    title = data["title"][:100]
    if "#shorts" not in title.lower():
        title = (title[:90] + " #Shorts").strip()
    description = data["description"].rstrip() + "\n\nVideos de fondo: Pixabay (pixabay.com)."
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": data["tags"] if isinstance(data["tags"], list) else [t.strip() for t in str(data["tags"]).split(",")],
            "categoryId": "27",
            "defaultLanguage": "es",
            "defaultAudioLanguage": "es",
        },
        "status": {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return resp["id"]


# ------------------------------------------------------------------- Instagram
def instagram_caption(data):
    base = data["description"].split("Fuente:")[0].strip()
    base = re.sub(r"#\w+", "", base).strip()
    title = re.sub(r"#\w+", "", data["title"]).strip()
    caption = f"{title}\n\n{base}\n\n#curiosidades #datoscuriosos #sabiasque #shorts"
    if "Fuente:" in data["description"]:
        caption += "\n\nFuente: Wikipedia (CC BY-SA 4.0)."
    return caption[:2100]


def post_instagram(video_path, data):
    """Publica el mismo video como Reel en Instagram (API oficial de Meta, gratuita).
    Se ejecuta solo si existen IG_ACCESS_TOKEN; un fallo aqui no afecta a YouTube."""
    token = os.getenv("IG_ACCESS_TOKEN")
    if not token:
        log("Instagram: sin IG_ACCESS_TOKEN, se omite.")
        return None
    # Las apps nuevas de Meta usan "Unified Login": host graph.facebook.com y el ID de la cuenta de Instagram.
    host = os.getenv("IG_GRAPH_HOST") or "graph.facebook.com"
    version = os.getenv("IG_API_VERSION") or "v26.0"
    base = f"https://{host}/{version}"
    headers = {"Authorization": f"Bearer {token}"}
    user = os.getenv("IG_USER_ID")
    if not user:
        acc = requests.get(f"{base}/me/assigned_instagram_accounts", headers=headers, timeout=30)
        if acc.status_code != 200 or not acc.json().get("data"):
            raise RuntimeError(f"no se pudo obtener la cuenta de Instagram: {acc.status_code} {acc.text[:200]}")
        user = acc.json()["data"][0]["id"]

    # 1) contenedor con subida directa del archivo (no hace falta alojarlo en ningun sitio)
    r = requests.post(
        f"{base}/{user}/media",
        headers=headers,
        data={"media_type": "REELS", "upload_type": "resumable",
              "caption": instagram_caption(data), "share_to_feed": "true"},
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError(f"crear contenedor: {r.status_code} {r.text[:200]}")
    info = r.json()
    container, upload_uri = info["id"], info["uri"]

    # 2) subir el video
    size = os.path.getsize(video_path)
    with open(video_path, "rb") as fh:
        up = requests.post(
            upload_uri,
            headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size)},
            data=fh,
            timeout=300,
        )
    if up.status_code != 200:
        raise RuntimeError(f"subir video: {up.status_code} {up.text[:200]}")

    # 3) esperar a que Instagram lo procese
    status = "IN_PROGRESS"
    for _ in range(30):
        st = requests.get(f"{base}/{container}", headers=headers, params={"fields": "status_code"}, timeout=30)
        status = st.json().get("status_code", "IN_PROGRESS") if st.status_code == 200 else "IN_PROGRESS"
        if status in ("FINISHED", "ERROR", "EXPIRED"):
            break
        time.sleep(10)
    if status != "FINISHED":
        raise RuntimeError(f"el video no llego a procesarse (estado {status})")

    # 4) publicar
    pub = requests.post(f"{base}/{user}/media_publish", headers=headers, data={"creation_id": container}, timeout=60)
    if pub.status_code != 200:
        raise RuntimeError(f"publicar: {pub.status_code} {pub.text[:200]}")
    return pub.json().get("id")


# ------------------------------------------------------------------------ main
def main():
    WORK.mkdir(exist_ok=True)
    used = load_used()
    data = choose_script(used)
    if not data:
        log("No hay ningun dato verificado disponible hoy: no se publica nada (mejor ningun video que uno dudoso).")
        return
    log(f"Tema: {data['topic']}")

    voice_path = WORK / "voz.mp3"
    make_voice(data["narration"], voice_path)
    duration = media_duration(voice_path)
    log(f"Duracion de la voz: {duration:.1f}s")

    srt_path = WORK / "subs.srt"
    srt_path.write_text(make_srt(data["narration"], duration), encoding="utf-8")

    urls = fetch_clips(data["keywords"], duration + 1)
    clip_paths = []
    for i, u in enumerate(urls):
        p = WORK / f"clip{i}.mp4"
        download(u, p)
        clip_paths.append(p)

    out_path = WORK / "short.mp4"
    build_video(clip_paths, voice_path, srt_path, out_path, duration)
    log(f"Video listo: {out_path}")

    if DRY_RUN:
        log("Modo prueba: no se sube a YouTube.")
        return
    video_id = upload(out_path, data)
    log(f"Subido: https://youtube.com/shorts/{video_id}")
    try:
        ig_id = post_instagram(out_path, data)
        if ig_id:
            log(f"Publicado tambien en Instagram (id {ig_id}).")
    except Exception as exc:  # Instagram nunca debe romper la subida a YouTube
        log(f"Instagram: no se pudo publicar ({exc})")
    used.append(data["topic"])
    USED_FILE.write_text(json.dumps(used, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
