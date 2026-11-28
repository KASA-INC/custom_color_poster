# Fix: `koteplakat-fargevelger.liquid` sends no Kartstil (live as of 28 Nov 2026)

**Findings, from the source of the live pages `/products/lillesand-1` and `/products/trysil-1` (theme Be Yours 7.1.1):**

- `properties[Bakgrunnsfarge (hex)]` is added as a hidden field to every `form[action*="/cart/add"]`.
- `properties[Kartstil]` **does not appear anywhere**. `velgKartstil()` only sets `S.kartstil` and calls
  `triggVariantValg('Kartstil', verdi)`. That tries to click a "Kartstil" variant, but the products
  have no variants anymore (Default Title). The choice therefore never reaches the order.
- The old webhook then fell back to "Mørkt". **Every order where the customer chose Lyst has been printed as Mørkt.**
- The page has dynamic checkout ("Kjøp nå", `shopify-payment-button`). This buy path is not tested.
- The hidden field is only added to forms that exist at load time and at `refresh()`. Forms that appear
  later (quick-add, drawer) get no fields.

## Change to the JS in the snippet (Dropbox is the source of truth, edit there, then upload)

Replace `synkBakgrunnsfargeEgenskap` and `wireEgendefinertForms` with:

```js
  // Both choices follow the line as hidden line item properties. Kartstil is NOT a variant.
  var EGENSKAPER = ['Kartstil', 'Bakgrunnsfarge (hex)'];
  function gjeldendeVerdier(){
    return {
      'Kartstil': S.kartstil,
      'Bakgrunnsfarge (hex)': S.egendefinertAktiv ? S.egendefinertHex : (fargeTilHex(S.farge) || S.egendefinertHex)
    };
  }
  function synkBakgrunnsfargeEgenskap(){   // name kept, it is called from many places
    var v = gjeldendeVerdier();
    Array.prototype.forEach.call(document.querySelectorAll('form[action*="/cart/add"]'), function(form){
      EGENSKAPER.forEach(function(navn){
        var sel = 'input[name="properties[' + navn + ']"]';
        var i = form.querySelector(sel);
        if(!i){ i = document.createElement('input'); i.type='hidden'; i.name='properties['+navn+']'; form.appendChild(i); }
        i.value = v[navn] || '';
      });
    });
  }
  function wireEgendefinertForms(){ synkBakgrunnsfargeEgenskap(); }

  // Safety net: fill in right before EVERY submit/click in a cart form (capture phase runs
  // before the theme's own submit handler that builds FormData), including forms that came later.
  ['submit','click'].forEach(function(ev){
    document.addEventListener(ev, function(e){
      if(e.target && e.target.closest && e.target.closest('form[action*="/cart/add"]')) synkBakgrunnsfargeEgenskap();
    }, true);
  });
```

And in `velgKartstil(verdi)`: remove `triggVariantValg('Kartstil', verdi);` and add `synkBakgrunnsfargeEgenskap();`.

## Theme settings
- Turn **off** "Show dynamic checkout buttons" in the product section of the `product.koteplakater` template
  until "Kjøp nå" has been tested to carry the properties into the order.
- Check that the snippet is not loaded on the old variant products (`/products/trysil`).

## Test before calling it fixed (all should give BOTH properties on the order line in Shopify)
1. Product page, Lyst + preset color → Add to cart → checkout
2. Product page, Mørkt + custom hex
3. Kjøp nå (if it is turned back on)
4. Quick-add from collection page (if the theme shows it for these products)
5. Mobile (iOS Safari)
