"""Tester for webhook-logikken. Ingen nettverk: R2, Shopify, Slack og Gelato er falske.
Kjør: python3 -m pytest -q
"""
import io, json, os, sys, time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("S3_BUCKET", "test")
os.environ.setdefault("PUBLIC_BASE_URL", "https://cdn.example")

import koteplakat_app as app  # noqa: E402
from reportlab.pdfgen import canvas  # noqa: E402


def _tom_pdf() -> bytes:
    b = io.BytesIO(); c = canvas.Canvas(b, pagesize=(100, 140)); c.drawString(10, 10, "x"); c.save()
    return b.getvalue()


class FalskS3:
    def __init__(self, objekter):
        self.o = dict(objekter)

    def head_object(self, Bucket, Key):
        if Key not in self.o:
            raise KeyError(Key)
        return {}

    def get_object(self, Bucket, Key):
        if Key not in self.o:
            raise KeyError(Key)
        return {"Body": io.BytesIO(self.o[Key])}

    def put_object(self, Bucket, Key, Body, **kw):
        self.o[Key] = Body

    def delete_object(self, Bucket, Key):
        self.o.pop(Key, None)


class Svar:
    def __init__(self, status=200, data=None):
        self.status_code = status; self._d = data or {}; self.text = json.dumps(self._d)
        self.ok = status < 300

    def json(self):
        return self._d

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture
def miljo(monkeypatch):
    pdf = _tom_pdf()
    s3 = FalskS3({
        "kilder/Lillesand_Morkt_transparent.pdf": pdf,
        "kilder/Lillesand_Lyst_transparent.pdf": pdf,
        "kilder/Trysil_Morkt_transparent.pdf": pdf,
        "kilder/Trysil_Lyst_transparent.pdf": pdf,
        "kilder/Midtre_Gauldal_Lyst_transparent.pdf": pdf,
    })
    gelato, slack = [], []

    def post(url, **kw):
        if "gelatoapis" in url:
            gelato.append(json.loads(kw["data"]))
            return Svar(200, {"id": "gel-1"})
        slack.append(kw.get("json"))
        return Svar(200)

    monkeypatch.setattr(app, "_s3_klient", lambda: s3)
    monkeypatch.setattr(app.requests, "post", post)
    monkeypatch.setattr(app.requests, "get", lambda *a, **k: pytest.fail("uventet GET"))
    monkeypatch.setattr(app, "DRY_RUN", False)
    monkeypatch.setattr(app, "SHOPIFY_ADMIN_TOKEN", "")
    monkeypatch.setattr(app, "SLACK_URL", "https://hooks.slack.test/x")
    return s3, gelato, slack


def ordre(*linjer, oid=1001):
    return {"id": oid, "name": "#KASA1001NO", "currency": "NOK", "email": "k@example.com",
            "shipping_address": {"first_name": "A", "country_code": "NO"},
            "line_items": list(linjer)}


def linje(lid, tittel, props=None, variant=None, pid=55):
    return {"id": lid, "title": tittel, "variant_title": variant, "product_id": pid, "quantity": 1,
            "properties": [{"name": k, "value": v} for k, v in (props or {}).items()]}


def test_lyst_bruker_lyst_kilde(miljo):
    s3, gelato, _ = miljo
    app.process_order(ordre(linje(1, "Lillesand", {"Kartstil": "Lyst", "Bakgrunnsfarge (hex)": "#3A3A3C"})))
    assert len(gelato) == 1
    assert json.loads(s3.o["kilder/_behandlede_ordre/1001.json"])["status"] == "sendt"


def test_lyst_velger_riktig_fil(miljo, monkeypatch):
    brukt = []
    orig = app.hent_pdf
    monkeypatch.setattr(app, "hent_pdf", lambda k: brukt.append(k) or orig(k))
    app.process_order(ordre(linje(1, "Lillesand", {"Kartstil": "Lyst", "Bakgrunnsfarge (hex)": "3a3a3c"})))
    assert brukt == ["kilder/Lillesand_Lyst_transparent.pdf"]


def test_skjult_egenskap_med_understrek(miljo):
    _, gelato, _ = miljo
    app.process_order(ordre(linje(1, "Lillesand", {"_Kartstil": "Mørkt", "_Bakgrunnsfarge (hex)": "#5D8C34"})))
    assert len(gelato) == 1


def test_mangler_kartstil_holdes_ikke_morkt(miljo):
    """Hendelse A: hex finnes, Kartstil mangler -> IKKE gjett Mørkt."""
    s3, gelato, slack = miljo
    app.process_order(ordre(linje(1, "Lillesand", {"Bakgrunnsfarge (hex)": "#3A3A3C"})))
    assert gelato == []
    assert json.loads(s3.o["kilder/_behandlede_ordre/1001.json"])["status"] == "holdt"
    assert "Kartstil mangler" in slack[0]["text"]


def test_trysil_uten_egenskaper_holdes_og_varsles(miljo):
    """Hendelse B: ny Trysil uten egenskaper + gammel Jordtoner-variant."""
    s3, gelato, slack = miljo
    app.process_order(ordre(linje(1, "Trysil", {}, variant=None),
                            linje(2, "Trysil", {}, variant="Jordtoner")))
    assert gelato == []
    assert len(slack) == 1 and "linje 1 'Trysil'" in slack[0]["text"] and "linje 2" not in slack[0]["text"]


def test_vanlig_produkt_ignoreres_stille(miljo):
    s3, gelato, slack = miljo
    app.process_order(ordre(linje(1, "Månekart", {"Dato": "1.1.2020"}, variant="50x70")))
    assert gelato == [] and slack == []
    assert "kilder/_behandlede_ordre/1001.json" not in s3.o


def test_delvis_ordre_holdes_helt(miljo):
    _, gelato, slack = miljo
    app.process_order(ordre(linje(1, "Lillesand", {"Kartstil": "Lyst", "Bakgrunnsfarge (hex)": "#3A3A3C"}),
                            linje(2, "Trysil", {"Bakgrunnsfarge (hex)": "#3A3A3C"})))
    assert gelato == [] and len(slack) == 1


def test_manglende_kilde_holdes(miljo):
    _, gelato, slack = miljo
    app.process_order(ordre(linje(1, "Berlevåg", {"Kartstil": "Mørkt", "Bakgrunnsfarge (hex)": "#5D8C34"})))
    assert gelato == [] and "fant ikke kilde-PDF" in slack[0]["text"]


def test_kollisjon_holdes(miljo):
    s3, gelato, slack = miljo
    s3.o["kilder/Herøy_Morkt_transparent.pdf"] = _tom_pdf()
    app.process_order(ordre(linje(1, "Herøy", {"Kartstil": "Mørkt", "Bakgrunnsfarge (hex)": "#5D8C34"})))
    assert gelato == [] and "navnekollisjon" in slack[0]["text"]


def test_mellomrom_blir_understrek(miljo):
    _, gelato, _ = miljo
    app.process_order(ordre(linje(1, "Midtre Gauldal", {"Kartstil": "Lyst", "Bakgrunnsfarge (hex)": "#F2EDE4"})))
    assert len(gelato) == 1


def test_duplikat_levering_sender_en_gang(miljo):
    _, gelato, slack = miljo
    o = ordre(linje(1, "Lillesand", {"Kartstil": "Lyst", "Bakgrunnsfarge (hex)": "#3A3A3C"}))
    for _ in range(3):
        app.process_order(o)
    assert len(gelato) == 1


def test_holdt_varsles_bare_en_gang(miljo):
    _, _, slack = miljo
    o = ordre(linje(1, "Trysil", {}))
    for _ in range(3):
        app.process_order(o)
    assert len(slack) == 1


def test_gammel_tom_markor_regnes_som_sendt(miljo):
    s3, gelato, _ = miljo
    s3.o["kilder/_behandlede_ordre/1001.json"] = b"{}"
    app.process_order(ordre(linje(1, "Lillesand", {"Kartstil": "Lyst", "Bakgrunnsfarge (hex)": "#3A3A3C"})))
    assert gelato == []


def test_foreldet_pagar_markor_tas_over(miljo):
    s3, gelato, _ = miljo
    s3.o["kilder/_behandlede_ordre/1001.json"] = json.dumps({"status": "pagar", "tid": time.time() - 3600}).encode()
    app.process_order(ordre(linje(1, "Lillesand", {"Kartstil": "Lyst", "Bakgrunnsfarge (hex)": "#3A3A3C"})))
    assert len(gelato) == 1


def test_dry_run_sender_ikke_og_frigir(miljo, monkeypatch):
    s3, gelato, _ = miljo
    monkeypatch.setattr(app, "DRY_RUN", True)
    app.process_order(ordre(linje(1, "Lillesand", {"Kartstil": "Lyst", "Bakgrunnsfarge (hex)": "#3A3A3C"})))
    assert gelato == [] and "kilder/_behandlede_ordre/1001.json" not in s3.o


def test_gelato_feil_frigir_og_varsler(miljo, monkeypatch):
    s3, _, _ = miljo
    slack = []
    monkeypatch.setattr(app.requests, "post",
                        lambda url, **kw: Svar(500, {"err": 1}) if "gelato" in url else slack.append(kw["json"]) or Svar())
    app.process_order(ordre(linje(1, "Lillesand", {"Kartstil": "Lyst", "Bakgrunnsfarge (hex)": "#3A3A3C"})))
    assert "kilder/_behandlede_ordre/1001.json" not in s3.o and "Gelato avviste" in slack[0]["text"]


def test_admin_api_gjenkjenner_template(miljo, monkeypatch):
    _, gelato, slack = miljo
    app._produkt_cache.clear()
    monkeypatch.setattr(app, "SHOPIFY_SHOP", "kasa.myshopify.com")
    monkeypatch.setattr(app, "SHOPIFY_ADMIN_TOKEN", "t")
    monkeypatch.setattr(app.requests, "get", lambda *a, **k: Svar(200, {"product": {"template_suffix": "koteplakater"}}))
    tagger = []
    orig_post = app.requests.post
    monkeypatch.setattr(app.requests, "post", lambda url, **kw: (tagger.append(kw["json"]) or Svar(200, {"data": {"tagsAdd": {"userErrors": []}}}))
                        if "graphql" in url else orig_post(url, **kw))
    app.process_order(ordre(linje(1, "Nytt motiv uten kilde", {})))
    assert gelato == [] and tagger[0]["variables"]["tags"] == ["trykkfil-mangler"]


@pytest.mark.parametrize("inn,ut", [("Lyst", "Lyst"), ("lyst", "Lyst"), ("Mørkt", "Morkt"),
                                    ("Morkt", "Morkt"), ("", None), ("Lysere", None), ("Mörkt", None)])
def test_normaliser_kartstil(inn, ut):
    assert app.normaliser_kartstil(inn) == ut


@pytest.fixture
def shopify_cc(miljo, monkeypatch):
    """Shopify via client credentials (Dev Dashboard-app). Registrerer token-henting og tagger."""
    monkeypatch.setattr(app, "SHOPIFY_SHOP", "kasa.myshopify.com")
    monkeypatch.setattr(app, "SHOPIFY_ADMIN_TOKEN", "")
    monkeypatch.setattr(app, "SHOPIFY_CLIENT_ID", "cid")
    monkeypatch.setattr(app, "SHOPIFY_CLIENT_SECRET", "hemmelig")
    monkeypatch.setattr(app, "SLACK_URL", "")
    app._token_cache.update(token="", utloper=0)
    app._produkt_cache.clear()
    hendelser = {"token": 0, "tagger": [], "headere": []}
    gelato = miljo[1]

    def post(url, **kw):
        if url.endswith("/admin/oauth/access_token"):
            hendelser["token"] += 1
            assert kw["data"]["grant_type"] == "client_credentials"
            return Svar(200, {"access_token": f"tok{hendelser['token']}", "expires_in": 86399})
        if url.endswith("/graphql.json"):
            hendelser["headere"].append(kw["headers"]["X-Shopify-Access-Token"])
            hendelser["tagger"].append(kw["json"]["variables"]["tags"][0])
            return Svar(200, {"data": {"tagsAdd": {"userErrors": []}}})
        if "gelatoapis" in url:
            gelato.append(json.loads(kw["data"]))
            return Svar(500, {"err": "nei"})
        pytest.fail("uventet POST " + url)

    monkeypatch.setattr(app.requests, "post", post)
    monkeypatch.setattr(app.requests, "get", lambda *a, **k: Svar(200, {"product": {"template_suffix": "koteplakater"}}))
    return hendelser


def test_holdt_ordre_tagges_med_token_fra_client_credentials(shopify_cc):
    app.process_order(ordre(linje(1, "Trysil", {}), oid=1))
    app.process_order(ordre(linje(1, "Trysil", {}), oid=2))
    assert shopify_cc["tagger"] == ["trykkfil-mangler", "trykkfil-mangler"]
    assert shopify_cc["token"] == 1, "token skal caches, ikke hentes per ordre"
    assert set(shopify_cc["headere"]) == {"tok1"}


def test_token_fornyes_naar_den_snart_utloper(shopify_cc):
    app.process_order(ordre(linje(1, "Trysil", {}), oid=1))
    app._token_cache["utloper"] = time.time() + 60   # under 10 min igjen
    app.process_order(ordre(linje(1, "Trysil", {}), oid=2))
    assert shopify_cc["token"] == 2 and shopify_cc["headere"][-1] == "tok2"


def test_gelato_avvisning_tagges_gelato_feil(shopify_cc):
    app.process_order(ordre(linje(1, "Lillesand", {"Kartstil": "Lyst", "Bakgrunnsfarge (hex)": "#3A3A3C"})))
    assert shopify_cc["tagger"] == ["gelato-feil"]


def test_krasj_tagges_koteplakat_feil(shopify_cc, monkeypatch):
    monkeypatch.setattr(app, "build_gelato_items", lambda *a: 1 / 0)
    app.process_order(ordre(linje(1, "Lillesand", {"Kartstil": "Lyst", "Bakgrunnsfarge (hex)": "#3A3A3C"})))
    assert shopify_cc["tagger"] == ["koteplakat-feil"]


def test_fast_token_brukes_uten_tokenhenting(shopify_cc, monkeypatch):
    monkeypatch.setattr(app, "SHOPIFY_ADMIN_TOKEN", "fast")
    app.process_order(ordre(linje(1, "Trysil", {})))
    assert shopify_cc["token"] == 0 and shopify_cc["headere"] == ["fast"]
