"""
ordre_manuelt.py - send én koteplakat-ordre til Gelato manuelt
===============================================================
Brukes når webhooken har holdt tilbake en ordre (TRYKKFIL-MANGLER) eller
trykket feil, og kundens valg er avklart manuelt.

Henter ordre og leveringsadresse fra Shopify, komponerer trykkfil(er) fra
kilde-PDF-en i R2 med gitt kartstil + bakgrunnsfarge, laster opp til R2 og
bygger Gelato-ordren. STANDARD ER TØRRKJØRING: ingenting lastes opp eller
sendes uten --send.

Eksempel (Lillesand på nytt, Lyst kart på Grafitt):
  python3 ordre_manuelt.py --ordre 19123663601766 \
      --linje 51349699068006=Lyst,#3A3A3C --lagre-pdf ./ut

Har filen allerede en offentlig URL (lastet opp manuelt), bruk
  --linje 51349699068006=Lyst,#3A3A3C,https://.../fil.pdf
så hoppes komponering og opplasting over for den linjen.

Miljøvariabler: SHOPIFY_SHOP, SHOPIFY_ADMIN_TOKEN, GELATO_API_KEY, og for
opplasting S3_BUCKET/S3_ENDPOINT/PUBLIC_BASE_URL/AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY.
Kildefiler leses fra PUBLIC_BASE_URL/kilder/... (offentlig) hvis R2-nøkler mangler.
"""
import argparse, json, os, sys, time
from pathlib import Path

import requests

import koteplakat_app as app
import koteplakat_render

SHOP = os.environ.get("SHOPIFY_SHOP", "minoplakater.myshopify.com")
TOKEN = os.environ.get("SHOPIFY_ADMIN_TOKEN", "")
API = os.environ.get("SHOPIFY_API_VERSION", "2026-10")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE_URL", "https://pub-62c8420462164c468b7731933d0d4977.r2.dev").rstrip("/")


def hent_ordre(ordre_id) -> dict:
    r = requests.get(f"https://{SHOP}/admin/api/{API}/orders/{ordre_id}.json",
                     headers={"X-Shopify-Access-Token": TOKEN}, timeout=30)
    r.raise_for_status()
    return r.json()["order"]


def hent_kilde(motiv: str, kartstil: str) -> bytes:
    """Kildefiler er offentlige på PUBLIC_BASE_URL - prøv der først, så R2-API-et."""
    for m in app.motiv_kandidater(motiv):
        r = requests.get(f"{PUBLIC_BASE}/kilder/{m}_{kartstil}_transparent.pdf", timeout=60)
        if r.status_code == 200:
            return r.content
    key = app.finn_kilde_key(motiv, kartstil)
    if not key:
        raise SystemExit(f"Fant ikke kilde-PDF for {motiv} ({kartstil})")
    return app.hent_pdf(key)


def parse_linje(s: str):
    lid, rest = s.split("=", 1)
    deler = [d.strip() for d in rest.split(",", 2)]
    kartstil = app.normaliser_kartstil(deler[0])
    if kartstil is None or len(deler) < 2 or not app.gyldig_hex(deler[1]):
        raise SystemExit(f"Ugyldig --linje {s!r}. Format: LINJE_ID=Lyst|Mørkt,#RRGGBB[,url]")
    return int(lid), kartstil, "#" + deler[1].lstrip("#").upper(), (deler[2] if len(deler) > 2 else None)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--ordre", required=True, help="Shopify ordre-ID (tall, ikke #KASA-nummer)")
    p.add_argument("--linje", action="append", required=True,
                   help="LINJE_ID=Kartstil,#hex[,offentlig-url]  (kan gjentas)")
    p.add_argument("--referanse-suffiks", default="manuell",
                   help="Legges på Gelato orderReferenceId, så den ikke kolliderer med webhookens")
    p.add_argument("--adresse-fra-ordre", help="Shopify ordre-ID å hente leveringsadresse fra (standard: --ordre)")
    p.add_argument("--lagre-pdf", help="Mappe å lagre komponerte PDF-er i (for kontroll)")
    p.add_argument("--send", action="store_true", help="Last opp og SEND til Gelato. Uten dette: tørrkjøring")
    a = p.parse_args()

    ordre = hent_ordre(a.ordre)
    linjer = {li["id"]: li for li in ordre["line_items"]}
    items = []
    for spec in a.linje:
        lid, kartstil, hex_farge, url = parse_linje(spec)
        li = linjer.get(lid)
        if not li:
            raise SystemExit(f"Linje {lid} finnes ikke i ordre {ordre['name']}: {list(linjer)}")
        motiv = li["title"]
        if not url:
            pdf = koteplakat_render.komponer_bakgrunnsfarge_bytes(hent_kilde(motiv, kartstil), hex_farge)
            if a.lagre_pdf:
                Path(a.lagre_pdf).mkdir(parents=True, exist_ok=True)
                f = Path(a.lagre_pdf) / f"{ordre['name'].strip('#')}_{lid}_{motiv}_{kartstil}_{hex_farge.lstrip('#')}.pdf"
                f.write_bytes(pdf)
                print(f"Lagret {f}")
            key = f"koteplakater/{ordre['id']}/{lid}-{a.referanse_suffiks}-{int(time.time())}.pdf"
            if a.send:
                url = app.upload_pdf(pdf, key)
            else:
                url = f"{PUBLIC_BASE}/{key}  (ikke lastet opp - tørrkjøring)"
        print(f"{ordre['name']} linje {lid}: {motiv}, {kartstil}, {hex_farge} -> {url}")
        items.append({"itemReferenceId": f"{lid}-{a.referanse_suffiks}",
                      "productUid": app.GELATO_PRODUCT_UID_50X70,
                      "files": [{"type": "default", "url": url}],
                      "quantity": int(li.get("quantity", 1))})

    payload = {
        "orderType": "order",
        "orderReferenceId": f"shopify-{ordre['id']}-{a.referanse_suffiks}",
        "customerReferenceId": str((ordre.get("customer") or {}).get("id") or ""),
        "currency": ordre.get("currency", "NOK"),
        "items": items,
        "shipmentMethodUid": app.SHIPMENT,
        "shippingAddress": app.gelato_address(hent_ordre(a.adresse_fra_ordre) if a.adresse_fra_ordre else ordre),
    }
    adr = payload["shippingAddress"]
    print(f"Leveres til: {adr['firstName']} {adr['lastName']}, {adr['postCode']} {adr['city']}, {adr['country']}"
          + (f" (adresse fra ordre {a.adresse_fra_ordre})" if a.adresse_fra_ordre else ""))
    if not a.send:
        vis = {**payload, "shippingAddress": "<se linjen over>"}
        print("TØRRKJØRING - ville sendt til Gelato:\n" + json.dumps(vis, indent=2, ensure_ascii=False))
        return
    r = requests.post(app.GELATO_URL, headers={"Content-Type": "application/json",
                                               "X-API-KEY": app.GELATO_API_KEY or "proxy-injected"},
                      data=json.dumps(payload), timeout=60)
    print(f"Gelato svarte {r.status_code}: {r.text[:500]}")
    sys.exit(0 if r.status_code < 300 else 1)


if __name__ == "__main__":
    main()
