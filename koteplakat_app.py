"""
Koteplakat - Shopify -> Gelato webhook-tjeneste
================================================
Samme arkitektur/mønster som Måneplakat sin app.py (FastAPI, HMAC,
S3-kompatibel lagring, Gelato v4) - men:
  - leser "Bakgrunnsfarge (hex)" og "Kartstil" fra line item properties,
    IKKE Dato/Sted/Tekst
  - komponerer en flat bakgrunnsfarge BAK en allerede eksisterende,
    transparent master-PDF (koteplakat_render.py), IKKE tegner et bilde
    fra bunnen
  - kilde-PDF-ene (Mørkt/Lyst per motiv) hentes fra R2 sin "kilder/"-mappe
    (SAMME bucket som Måneplakat, egen prefix) - se
    last_opp_kildefiler.py for opplasting dit

GJETTER ALDRI (endret 28. nov 2026 etter Lillesand/Trysil-hendelsene):
  En linje som tilhører koteplakat-serien, men mangler Kartstil eller
  Bakgrunnsfarge, eller der kilde-PDF-en ikke finnes, sendes IKKE til
  Gelato. Hele ordren HOLDES TILBAKE, logges med prefikset
  "TRYKKFIL-MANGLER" og merkes med Shopify-taggen `trykkfil-mangler`.
  Gelato-avvisning gir `gelato-feil`, krasj gir `koteplakat-feil`.
  VARSLING PÅ E-POST: Shopify Flow ("Order tags added" -> "Send internal
  email") sender e-post når ordren får en av taggene. Taggingen krever
  SHOPIFY_SHOP + SHOPIFY_CLIENT_ID/SHOPIFY_CLIENT_SECRET (eller fast
  SHOPIFY_ADMIN_TOKEN). Slack er valgfritt (VARSEL_SLACK_WEBHOOK_URL).

Kjør: uvicorn koteplakat_app:app  (Render/Railway/Fly/VPS - alltid på)
Alle hemmeligheter settes som miljøvariabler.

Miljøvariabler (nye er valgfrie, tjenesten virker uten dem, men da uten
tagging/varsling og med svakere gjenkjenning av koteplakat-linjer):
  SHOPIFY_WEBHOOK_SECRET, GELATO_API_KEY, GELATO_SHIPMENT_METHOD,
  GELATO_PRODUCT_UID_50X70, DRY_RUN, S3_BUCKET, S3_REGION, S3_ENDPOINT,
  PUBLIC_BASE_URL, KILDER_PREFIX, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY
  NYE: SHOPIFY_SHOP (f.eks. xxx.myshopify.com), SHOPIFY_CLIENT_ID +
       SHOPIFY_CLIENT_SECRET (eller SHOPIFY_ADMIN_TOKEN)
       (scopes read_products, write_orders), SHOPIFY_API_VERSION,
       VARSEL_SLACK_WEBHOOK_URL, KOTEPLAKAT_TEMPLATE_SUFFIX,
       KOTEPLAKAT_PRODUKTTYPE

VIKTIG: Skru AV Gelatos innebygde Shopify-kobling for disse produktene,
ellers opprettes ordrene to ganger.
"""
import base64, hashlib, hmac, json, logging, os, threading, time, unicodedata

import boto3
import requests
from fastapi import FastAPI, Request, Response, BackgroundTasks

import koteplakat_render

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("koteplakat")

# --- Konfig (miljøvariabler) - samme navnekonvensjon som Måneplakat der det er delt ---
SHOPIFY_SECRET = os.environ.get("SHOPIFY_WEBHOOK_SECRET", "")
GELATO_API_KEY = os.environ.get("GELATO_API_KEY", "")
GELATO_URL     = "https://order.gelatoapis.com/v4/orders"
SHIPMENT       = os.environ.get("GELATO_SHIPMENT_METHOD", "normal")
DRY_RUN        = os.environ.get("DRY_RUN", "0") == "1"

# Gelato-produkt-UID for koteplakat sitt 50x70-format - MERK: dette er IKKE
# nødvendigvis samme UID som Måneplakat bruker for sin egen 50x70, selv om
# størrelsen er lik - papirvalg/finish kan avvike. Sett riktig verdi selv
# fra Gelato Dashboard før DRY_RUN settes til 0.
GELATO_PRODUCT_UID_50X70 = os.environ.get(
    "GELATO_PRODUCT_UID_50X70",
    "flat_500x700-mm-20x28-inch_170-gsm-65lb-uncoated_4-0_ver",  # PLASSHOLDER - bekreft i Gelato Dashboard
)

# S3-kompatibel lagring (SAMME bucket som Måneplakat, egen prefix for kildefiler)
S3_BUCKET   = os.environ.get("S3_BUCKET", "")
S3_REGION   = os.environ.get("S3_REGION", "auto")
S3_ENDPOINT = os.environ.get("S3_ENDPOINT") or None
PUBLIC_BASE = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
KILDER_PREFIX = os.environ.get("KILDER_PREFIX", "kilder")   # der transparente master-PDF-er ligger

# Shopify Admin API (valgfritt): sikker gjenkjenning av koteplakat-produkter + tagging av ordre
SHOPIFY_SHOP        = os.environ.get("SHOPIFY_SHOP", "").strip().removeprefix("https://").rstrip("/")
SHOPIFY_ADMIN_TOKEN = os.environ.get("SHOPIFY_ADMIN_TOKEN", "")      # fast token (eldre apper)
SHOPIFY_CLIENT_ID     = os.environ.get("SHOPIFY_CLIENT_ID", "")       # Dev Dashboard-app: token hentes
SHOPIFY_CLIENT_SECRET = os.environ.get("SHOPIFY_CLIENT_SECRET", "")   # selv og fornyes (utløper etter 24 t)
SHOPIFY_API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-10")
TEMPLATE_SUFFIX     = os.environ.get("KOTEPLAKAT_TEMPLATE_SUFFIX", "koteplakater")
PRODUKTTYPE         = os.environ.get("KOTEPLAKAT_PRODUKTTYPE", "Koteplakater")
SLACK_URL           = os.environ.get("VARSEL_SLACK_WEBHOOK_URL", "")

# Shopify-tagger. Shopify Flow sender e-post når en ordre får en av disse.
MANGLER_TAG = "trykkfil-mangler"     # holdt tilbake: manglende valg/kilde, ikke sendt til Gelato
GELATO_FEIL_TAG = "gelato-feil"      # Gelato avviste ordren
UVENTET_FEIL_TAG = "koteplakat-feil" # krasj i behandlingen

# Motivnavn som deler filnavn på R2 (to kommuner, ett kart) - må ALDRI trykkes
# automatisk før filnavnene har fått kommunenummer.
KOLLIDERENDE_MOTIV = {"Herøy", "Våler"}

# En "pågår"-markør eldre enn dette regnes som etterlatt av en krasjet/
# restartet instans, og en ny levering får ta over.
PAAGAR_UTLOP_S = 15 * 60

app = FastAPI()


def verify_hmac(raw: bytes, header: str) -> bool:
    if not SHOPIFY_SECRET or not header:
        return False
    digest = hmac.new(SHOPIFY_SECRET.encode(), raw, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), header)


def props_to_dict(line_item) -> dict:
    """Egenskapsnavn i små bokstaver, uten ledende '_' (Shopify sin konvensjon
    for skjulte egenskaper), slik at både 'Kartstil' og '_Kartstil' treffer."""
    return {(p.get("name") or "").strip().lstrip("_").lower(): str(p.get("value") or "").strip()
            for p in (line_item.get("properties") or [])}


def normaliser_kartstil(kartstil: str):
    """Shopify sender 'Mørkt'/'Lyst' (med ø, fra koteplakat-fargevelger.liquid),
    men selve filnavnene på R2/disk bruker 'Morkt' UTEN ø (ASCII).
    Returnerer 'Lyst', 'Morkt' eller None. INGEN standardverdi: en ukjent
    eller manglende kartstil er en feil, ikke 'Mørkt'."""
    k = unicodedata.normalize("NFC", kartstil or "").strip().lower()
    if k == "lyst":
        return "Lyst"
    if k in ("mørkt", "morkt", "moerkt"):
        return "Morkt"
    return None


def gyldig_hex(s: str) -> bool:
    s = (s or "").lstrip("#")
    if len(s) != 6:
        return False
    try:
        int(s, 16)
        return True
    except ValueError:
        return False


def _s3_klient():
    return boto3.client("s3", region_name=S3_REGION, endpoint_url=S3_ENDPOINT)


def _kilde_key(motiv: str, kartstil: str) -> str:
    return f"{KILDER_PREFIX}/{motiv}_{kartstil}_transparent.pdf"


def motiv_kandidater(tittel: str) -> list:
    """Filnavn-varianter for et motiv: NFC, som det står, og med understrek
    for mellomrom (Midtre Gauldal -> Midtre_Gauldal)."""
    t = unicodedata.normalize("NFC", (tittel or "").strip())
    ut = [t]
    if " " in t:
        ut.append(t.replace(" ", "_"))
    return [k for k in ut if k]


def finn_kilde_key(tittel: str, kartstil: str):
    """Returnerer R2-nøkkelen til kilde-PDF-en, eller None hvis den ikke finnes."""
    s3 = _s3_klient()
    for motiv in motiv_kandidater(tittel):
        key = _kilde_key(motiv, kartstil)
        try:
            s3.head_object(Bucket=S3_BUCKET, Key=key)
            return key
        except Exception:
            continue
    return None


def hent_pdf(key: str) -> bytes:
    return _s3_klient().get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()


def upload_pdf(data: bytes, key: str) -> str:
    s3 = _s3_klient()
    extra = {"ContentType": "application/pdf"}
    if not S3_ENDPOINT:
        extra["ACL"] = "public-read"
    s3.put_object(Bucket=S3_BUCKET, Key=key, Body=data, **extra)
    return f"{PUBLIC_BASE}/{key}"


# --------------------------------------------------------------------------
# Shopify Admin API (valgfritt)
# --------------------------------------------------------------------------
_produkt_cache: dict = {}


_token_cache = {"token": "", "utloper": 0.0}
_TOKEN_LAAS = threading.Lock()


def _admin_tilgjengelig() -> bool:
    return bool(SHOPIFY_SHOP and (SHOPIFY_ADMIN_TOKEN or (SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET)))


def _shopify_token() -> str:
    """Fast token hvis satt, ellers client credentials-token som caches og
    fornyes 10 minutter før den utløper (Dev Dashboard-apper, 24 t levetid)."""
    if SHOPIFY_ADMIN_TOKEN:
        return SHOPIFY_ADMIN_TOKEN
    with _TOKEN_LAAS:
        if _token_cache["token"] and time.time() < _token_cache["utloper"] - 600:
            return _token_cache["token"]
        r = requests.post(f"https://{SHOPIFY_SHOP}/admin/oauth/access_token",
                          data={"grant_type": "client_credentials", "client_id": SHOPIFY_CLIENT_ID,
                                "client_secret": SHOPIFY_CLIENT_SECRET}, timeout=15)
        r.raise_for_status()
        d = r.json()
        _token_cache.update(token=d["access_token"], utloper=time.time() + int(d.get("expires_in", 86399)))
        log.info("Hentet ny Shopify-token (scope=%s)", d.get("scope"))
        return _token_cache["token"]


def hent_produktinfo(product_id):
    """{'template_suffix': .., 'product_type': ..} eller None (ingen tilgang/feil)."""
    if not product_id or not _admin_tilgjengelig():
        return None
    if product_id in _produkt_cache:
        return _produkt_cache[product_id]
    try:
        r = requests.get(
            f"https://{SHOPIFY_SHOP}/admin/api/{SHOPIFY_API_VERSION}/products/{product_id}.json",
            params={"fields": "id,template_suffix,product_type"},
            headers={"X-Shopify-Access-Token": _shopify_token()}, timeout=15)
        if r.status_code != 200:
            log.warning("Shopify produktoppslag %s ga %s", product_id, r.status_code)
            return None
        info = r.json().get("product") or {}
        _produkt_cache[product_id] = info
        return info
    except Exception as e:
        log.warning("Shopify produktoppslag %s feilet: %s", product_id, e)
        return None


def tag_ordre(order_id, tag: str = MANGLER_TAG) -> bool:
    if not _admin_tilgjengelig():
        log.warning("Ordre %s: kan ikke tagge '%s' (Shopify-tilgang mangler på Render)", order_id, tag)
        return False
    q = ("mutation tagsAdd($id: ID!, $tags: [String!]!) "
         "{ tagsAdd(id: $id, tags: $tags) { userErrors { field message } } }")
    try:
        r = requests.post(
            f"https://{SHOPIFY_SHOP}/admin/api/{SHOPIFY_API_VERSION}/graphql.json",
            headers={"X-Shopify-Access-Token": _shopify_token(), "Content-Type": "application/json"},
            json={"query": q, "variables": {"id": f"gid://shopify/Order/{order_id}", "tags": [tag]}},
            timeout=15)
        feil = (r.json().get("data") or {}).get("tagsAdd", {}).get("userErrors") if r.ok else r.text
        if not r.ok or feil:
            log.error("Ordre %s: tagging feilet: %s", order_id, feil)
            return False
        return True
    except Exception as e:
        log.error("Ordre %s: tagging feilet: %s", order_id, e)
        return False


def varsle(order_id, tag: str, tekst: str) -> bool:
    """Varsler ved å tagge ordren i Shopify (Shopify Flow sender e-post på taggen),
    logger alltid, og poster til Slack hvis satt opp. Returnerer om taggingen lyktes."""
    log.error("VARSEL [%s] %s", tag, tekst)
    tagget = tag_ordre(order_id, tag)
    if not tagget:
        log.error("VARSEL IKKE LEVERT: ordre %s fikk ikke taggen '%s' - ingen e-post sendes. "
                  "Sjekk SHOPIFY_SHOP/SHOPIFY_CLIENT_ID/SHOPIFY_CLIENT_SECRET på Render.", order_id, tag)
    if not SLACK_URL:
        return tagget
    try:
        requests.post(SLACK_URL, json={"text": tekst}, timeout=10)
    except Exception as e:
        log.error("Slack-varsel feilet: %s", e)
    return tagget


# --------------------------------------------------------------------------
# Idempotens: markør i R2 med status
#   pagar  - en instans behandler ordren nå (utløper etter PAAGAR_UTLOP_S)
#   sendt  - Gelato har godtatt ordren
#   holdt  - ordren er holdt tilbake og varslet; følges opp manuelt
# Ingen markør = ikke behandlet (eller frigitt etter feil, så 'Resend webhook' virker).
# --------------------------------------------------------------------------
# Serialiserer sjekk+merk innen samme instans. Viktig når Render våkner fra dvale:
# da leveres originalen og Shopifys retry(er) nesten samtidig.
_KLAIM_LAAS = threading.Lock()


def _behandlet_key(order_id) -> str:
    return f"{KILDER_PREFIX}/_behandlede_ordre/{order_id}.json"


def les_markor(order_id):
    try:
        body = _s3_klient().get_object(Bucket=S3_BUCKET, Key=_behandlet_key(order_id))["Body"].read()
    except Exception:
        return None
    try:
        d = json.loads(body or b"{}")
    except ValueError:
        d = {}
    # Gamle markører fra før 28. nov er tomme '{}' og betyr "sendt".
    d.setdefault("status", "sendt")
    return d


def skriv_markor(order_id, status: str, **ekstra):
    d = {"status": status, "tid": time.time(), **ekstra}
    _s3_klient().put_object(Bucket=S3_BUCKET, Key=_behandlet_key(order_id),
                            Body=json.dumps(d, ensure_ascii=False).encode(),
                            ContentType="application/json")


def fjern_markor(order_id):
    try:
        _s3_klient().delete_object(Bucket=S3_BUCKET, Key=_behandlet_key(order_id))
    except Exception as e:
        log.error("Klarte ikke fjerne markør for ordre %s: %s", order_id, e)


def _skal_hoppe_over(markor) -> bool:
    if not markor:
        return False
    if markor["status"] in ("sendt", "holdt"):
        return True
    if markor["status"] == "pagar":
        return time.time() - float(markor.get("tid") or 0) < PAAGAR_UTLOP_S
    return False


# --------------------------------------------------------------------------
# Linjeanalyse
# --------------------------------------------------------------------------
def er_koteplakat_linje(li, pr: dict):
    """(True/False, begrunnelse). Gjenkjenning i prioritert rekkefølge:
    1. linjen har en av koteplakat-egenskapene
    2. Shopify-produktet har templateSuffix/produkttype for koteplakater (krever Admin-token)
    3. uten Admin-token: produkt uten varianter, og det finnes en kilde-PDF for tittelen på R2
    """
    if "kartstil" in pr or "bakgrunnsfarge (hex)" in pr or "bakgrunnsfarge" in pr:
        return True, "har koteplakat-egenskap"
    info = hent_produktinfo(li.get("product_id"))
    if info is not None:
        if (info.get("template_suffix") or "") == TEMPLATE_SUFFIX or (info.get("product_type") or "") == PRODUKTTYPE:
            return True, f"produkt {li.get('product_id')} er koteplakat (template/type)"
        return False, "produktet er ikke en koteplakat"
    uten_variant = (li.get("variant_title") or "Default Title") == "Default Title"
    if uten_variant and finn_kilde_key(li.get("title") or "", "Morkt"):
        return True, "ingen variant + kilde-PDF finnes (heuristikk, Admin-token mangler)"
    return False, "ingen koteplakat-egenskaper, ikke gjenkjent som koteplakat"


def analyser_linjer(order) -> tuple:
    """Returnerer (klare_linjer, problemer). klare_linjer: liste av dict med
    li, motiv, kartstil, hex, kilde_key. problemer: liste av tekst."""
    klare, problemer = [], []
    for li in order.get("line_items", []):
        pr = props_to_dict(li)
        tittel = li.get("title") or li.get("name") or ""
        # Logg ALLTID mottatte egenskaper per linje (ingen adresse/hemmeligheter her).
        log.info("Ordre %s linje %s: tittel=%r variant=%r product_id=%s egenskaper=%s",
                 order.get("id"), li.get("id"), tittel, li.get("variant_title"),
                 li.get("product_id"), json.dumps(pr, ensure_ascii=False))

        er_kote, grunn = er_koteplakat_linje(li, pr)
        if not er_kote:
            log.info("Ordre %s linje %s: ikke koteplakat (%s)", order.get("id"), li.get("id"), grunn)
            continue

        hex_farge = pr.get("bakgrunnsfarge (hex)") or pr.get("bakgrunnsfarge") or ""
        kartstil_raa = pr.get("kartstil", "")
        kartstil = normaliser_kartstil(kartstil_raa)
        feil = []
        if not gyldig_hex(hex_farge):
            feil.append(f"Bakgrunnsfarge mangler/ugyldig ({hex_farge!r})")
        if kartstil is None:
            feil.append(f"Kartstil mangler/ukjent ({kartstil_raa!r})")
        if unicodedata.normalize("NFC", tittel.strip()) in KOLLIDERENDE_MOTIV:
            feil.append(f"motivet '{tittel}' har navnekollisjon på R2 (to kommuner, ett filnavn)")
        kilde_key = None
        if kartstil and not feil:
            kilde_key = finn_kilde_key(tittel, kartstil)
            if not kilde_key:
                feil.append(f"fant ikke kilde-PDF for '{tittel}' ({kartstil})")

        if feil:
            problemer.append(f"linje {li.get('id')} '{tittel}': " + "; ".join(feil)
                             + f" [gjenkjent: {grunn}]")
            continue
        klare.append({"li": li, "motiv": tittel, "kartstil": kartstil,
                      "hex": "#" + hex_farge.lstrip("#").upper(), "kilde_key": kilde_key})
    return klare, problemer


def build_gelato_items(order, klare) -> list:
    items = []
    for k in klare:
        li = k["li"]
        ferdig_pdf = koteplakat_render.komponer_bakgrunnsfarge_bytes(hent_pdf(k["kilde_key"]), k["hex"])
        key = f"koteplakater/{order['id']}/{li['id']}.pdf"
        url = upload_pdf(ferdig_pdf, key)
        log.info("Komponerte %s (%s, %s) fra %s -> %s", k["motiv"], k["kartstil"], k["hex"], k["kilde_key"], url)
        items.append({
            "itemReferenceId": str(li["id"]),
            "productUid": GELATO_PRODUCT_UID_50X70,
            "files": [{"type": "default", "url": url}],
            "quantity": int(li.get("quantity", 1)),
        })
    return items


def gelato_address(order) -> dict:
    a = order.get("shipping_address") or order.get("billing_address") or {}
    return {
        "firstName":   a.get("first_name", ""),
        "lastName":    a.get("last_name", ""),
        "companyName": a.get("company") or "",
        "addressLine1": a.get("address1", ""),
        "addressLine2": a.get("address2") or "",
        "city":        a.get("city", ""),
        "state":       a.get("province_code") or "",
        "postCode":    a.get("zip", ""),
        "country":     a.get("country_code", ""),
        "email":       order.get("email", ""),
        "phone":       a.get("phone") or order.get("phone") or "",
    }


def _ordrenavn(order) -> str:
    return f"{order.get('name') or ''} (id {order.get('id')})".strip()


# --------------------------------------------------------------------------
# Hovedflyt
# --------------------------------------------------------------------------
def process_order(order: dict):
    order_id = order.get("id")
    with _KLAIM_LAAS:
        markor = les_markor(order_id)
        if _skal_hoppe_over(markor):
            log.info("Ordre %s har markør status=%s - hopper over (duplikat levering). "
                     "Ingen ny Gelato-ordre opprettet.", order_id, markor["status"])
            return
        if markor and markor["status"] == "pagar":
            log.warning("Ordre %s: gammel 'pågår'-markør (krasjet instans?) - tar over.", order_id)
        skriv_markor(order_id, "pagar")

    resultat = "frigi"
    try:
        resultat = _behandle(order)
    except Exception as e:
        log.exception("Ordre %s: uventet feil under behandling", order_id)
        varsle(order_id, UVENTET_FEIL_TAG,
               f"Koteplakat-ordre {_ordrenavn(order)}: uventet feil ({e}). "
               "Ingenting sendt til Gelato. Sjekk Render-loggen.")
    finally:
        if resultat == "frigi":
            # Ingen linjer, DRY_RUN, Gelato-feil eller krasj -> frigi markøren,
            # ellers kan ordren aldri sendes på nytt ('Resend webhook').
            fjern_markor(order_id)


def _behandle(order: dict) -> str:
    """Returnerer 'sendt', 'holdt' eller 'frigi'. Skriver markør for sendt/holdt."""
    order_id = order.get("id")
    klare, problemer = analyser_linjer(order)

    if problemer:
        # Hold HELE ordren tilbake: ikke send halve ordrer, ikke gjett.
        for p in problemer:
            log.error("TRYKKFIL-MANGLER ordre %s: %s", order_id, p)
        varsle(order_id, MANGLER_TAG,
               f"Koteplakat-ordre {_ordrenavn(order)} er HOLDT TILBAKE, ingenting sendt til Gelato.\n"
               + "\n".join(f"• {p}" for p in problemer))
        skriv_markor(order_id, "holdt", problemer=problemer)
        return "holdt"

    if not klare:
        log.info("Ordre %s: ingen koteplakat-linjer, hopper over.", order_id)
        return "frigi"

    items = build_gelato_items(order, klare)
    payload = {
        "orderType": "order",
        "orderReferenceId": f"shopify-{order['id']}",
        "customerReferenceId": str((order.get("customer") or {}).get("id") or order.get("email", "")),
        "currency": order.get("currency", "NOK"),
        "items": items,
        "shipmentMethodUid": SHIPMENT,
        "shippingAddress": gelato_address(order),
    }
    if DRY_RUN:
        logg_payload = {**payload, "shippingAddress": "<utelatt i logg>"}
        log.info("DRY_RUN - ville sendt til Gelato:\n%s", json.dumps(logg_payload, indent=2, ensure_ascii=False))
        return "frigi"  # ingenting sendt -> ikke la markøren stå
    r = requests.post(GELATO_URL, headers={"Content-Type": "application/json",
                                           "X-API-KEY": GELATO_API_KEY},
                      data=json.dumps(payload), timeout=60)
    if r.status_code >= 300:
        log.error("Gelato-feil %s: %s", r.status_code, r.text)
        varsle(order_id, GELATO_FEIL_TAG,
               f"Gelato avviste koteplakat-ordre {_ordrenavn(order)} "
               f"(HTTP {r.status_code}). Ingenting trykkes. Sjekk Render-loggen.")
        return "frigi"
    gelato_id = r.json().get("id")
    log.info("Gelato-ordre opprettet: %s", gelato_id)
    skriv_markor(order_id, "sendt", gelato_id=gelato_id)
    return "sendt"


@app.post("/webhooks/orders-paid")
async def orders_paid(request: Request, bg: BackgroundTasks):
    raw = await request.body()
    if not verify_hmac(raw, request.headers.get("X-Shopify-Hmac-Sha256", "")):
        return Response(status_code=401, content="invalid hmac")
    order = json.loads(raw)
    h = request.headers
    # DIAGNOSE: viser hvilken tjeneste/instans og hvilken webhook som mottok ordren.
    # Samme Event-Id to ganger = Shopify leverte samme hendelse flere ganger (retry/abonnement).
    # Ulik Webhook-Id/Host/Render-tjeneste = flere abonnement eller flere tjenester.
    log.info("WEBHOOK mottatt: ordre=%s navn=%s topic=%s event_id=%s webhook_id=%s triggered_at=%s "
             "host=%s render_tjeneste=%s render_instans=%s",
             order.get("id"), order.get("name"), h.get("X-Shopify-Topic"), h.get("X-Shopify-Event-Id"),
             h.get("X-Shopify-Webhook-Id"), h.get("X-Shopify-Triggered-At"), h.get("host"),
             os.environ.get("RENDER_SERVICE_NAME"), os.environ.get("RENDER_INSTANCE_ID"))
    bg.add_task(process_order, order)
    return {"ok": True}


def _sjekk_shopify_tilgang():
    """Ved oppstart: hent token og skriv i loggen om Shopify-tilgangen virker,
    så feil i SHOPIFY_*-variablene oppdages før en ordre trenger varsling."""
    if not _admin_tilgjengelig():
        log.warning("OPPSTART: Shopify-tilgang ikke satt opp - ordrer kan ikke tagges, ingen e-postvarsler.")
        return
    try:
        r = requests.get(f"https://{SHOPIFY_SHOP}/admin/api/{SHOPIFY_API_VERSION}/shop.json",
                         params={"fields": "name"}, headers={"X-Shopify-Access-Token": _shopify_token()}, timeout=15)
        if r.ok:
            log.info("OPPSTART: Shopify-tilgang OK (%s)", r.json().get("shop", {}).get("name"))
        else:
            log.error("OPPSTART: Shopify svarte %s - varsler vil IKKE komme fram: %s", r.status_code, r.text[:200])
    except Exception as e:
        log.error("OPPSTART: Shopify-tilgang feilet - varsler vil IKKE komme fram: %s", e)


@app.on_event("startup")
def _oppstart():
    # I egen tråd, så kaldstart (og svaret til Shopify) ikke forsinkes.
    threading.Thread(target=_sjekk_shopify_tilgang, daemon=True).start()


# GET + HEAD: eksterne oppetidstjenester (UptimeRobot o.l.) bruker ofte HEAD.
@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"status": "ok", "produkt_uid": GELATO_PRODUCT_UID_50X70, "dry_run": DRY_RUN,
            "shopify_tilgang": _admin_tilgjengelig(), "slack": bool(SLACK_URL)}
