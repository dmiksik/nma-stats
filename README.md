# NMA stats

Malý pomocný repozitář pro denní sklizeň metadat z [NMA](https://nma.eosc.cz) a
vizualizaci počtu nových záznamů (pole `created`) v kalendářní mřížce.

Výstup (GitHub Pages): <https://dmiksik.github.io/nma-stats/>

---

## Co to dělá

1× denně (v 03:00 UTC) GitHub Actions:

- stáhne všechna metadata z `https://nma.eosc.cz/api/records` do JSONL souboru
  `records/nma_records.jsonl.gz`,
- spočítá denní počty nově vytvořených záznamů podle pole `created`,
- vytvoří dvě větve statistik:
  - **všechny záznamy**,
  - **jen záznamy s `metadata.publication_date`** v rozsahu
    `--pub-year-min` … aktuální rok (default 2016 … letošní rok),
- vygeneruje:
  - CSV a JSON souhrny ve složce `stats/`,
  - dva PNG kalendáře ve složce `docs/`,
  - HTML stránku `docs/index.html` pro GitHub Pages.

## Adaptivní sklizeň (proč ne jen `links.next`)

InvenioRDM omezuje hluboké stránkování (`default_max_results`, default **10 000**).
NMA má víc záznamů, takže na stránce za limitem vrací **HTTP 400** — dřívější verze
skriptu se na tom zacyklila v nekonečném retry a job spadl na timeout.

`nma-harvest.py` proto dotaz **dělí podle `created`**:

1. zjistí `hits.total` pro zadané okno (`--since` … `--until`),
2. pokud se vejde pod `--max-window` (default 9 000), stránkuje ho celé,
3. jinak okno rozpůlí a rekurzuje; jediný příliš velký den dělí na hodiny.

Výstup se zapisuje do `<out>.tmp` a přejmenuje se teprve po úspěšném dokončení,
takže neúspěšný běh nikdy nepřepíše poslední dobrý snapshot. Deduplikace podle `id`
je pojistka proti překryvům mezi okny.

Chybové stavy: `400/401/403/404/410/422` jsou fatální hned, `429` respektuje
`Retry-After`, `5xx` a timeouty se opakují nejvýš `--max-retries`-krát.

## Legacy snapshot

Migrace NMA na `deployment/2.6.x` (říjen 2026) **přepsala pole `created` u všech
záznamů** na `2026-10-27T11:04:33Z`. Původní historii (2026-01-16 … 2026-03-02)
API už nevrátí.

Proto je v repu `records/nma_records_legacy.jsonl.gz` — snapshot z doby před
migrací. Statistiky ho čtou jako **první** (`--legacy-in`), takže záznamy v něm
si ponechají původní `created`; novější harvest doplní zbytek. Dedup je podle `id`.

Mezera 2026-03-02 … 2026-10-27 zůstává prázdná — data v té době nebyla sklizena.
HTML ji vypisuje v sekci „Poznámky k datům“, aby nevypadala jako výpadek.

## Použití

```bash
# plná sklizeň
python3 nma-harvest.py --out records/nma_records.jsonl.gz

# rychlý test (3 stránky)
python3 nma-harvest.py --out /tmp/test.jsonl.gz --max-pages 3

# statistiky + kalendář
python3 stats/created_calendar.py \
  --legacy-in records/nma_records_legacy.jsonl.gz \
  --in records/nma_records.jsonl.gz \
  --ignore-for-scale 2026-01-16 2026-10-27 \
  --html-out docs/index.html
```

`--start-date`, `--end-date` a `--summary-from` jsou volitelné; bez nich se
kalendář roztáhne od nejstaršího `created` v datech do dneška.

## Soubory

| Cesta | Význam |
|---|---|
| `nma-harvest.py` | sklizeň s adaptivním dělením podle `created` |
| `stats/created_calendar.py` | CSV/JSON souhrny, PNG kalendáře, HTML |
| `records/nma_records.jsonl.gz` | aktuální sklizeň |
| `records/nma_records_legacy.jsonl.gz` | snapshot před migrací NMA (2026-10-27) |
| `docs/index.html` | GitHub Pages |
| `archiv/` | staré jednorázové skripty a CSV, neslouží k produkci |

