# Nieuw op Netflix Nederland

Statische site met films, series en documentaires die de afgelopen 7 dagen op Netflix Nederland zijn verschenen. Een GitHub Actions-workflow haalt elke dag de data op, commit die en publiceert de site.

## Installatie

1. **Zet de bestanden in een GitHub-repo**, met deze mappenstructuur en op de standaardbranch (`main` of `master`):

   ```
   index.html
   README.md
   scripts/fetch_netflix_nl.py
   .github/workflows/update-data.yml
   ```

   Met een gratis GitHub-account moet de repo openbaar zijn om Pages te kunnen gebruiken. De eerste workflow-run na het pushen kan mislukken omdat Pages nog uit staat; dat lost stap 3 op.

2. **Voeg de TMDB-sleutel toe.** Maak een gratis sleutel aan op [themoviedb.org/settings/api](https://www.themoviedb.org/settings/api). Ga in je repo naar **Settings > Secrets and variables > Actions > New repository secret**. Naam: `TMDB_API_KEY`, waarde: je API key of je Read Access Token.

3. **Activeer GitHub Pages.** Ga naar **Settings > Pages** en kies bij **Source** voor **GitHub Actions**. Kies niet "Deploy from a branch": commits van de workflow starten dan geen nieuwe publicatie.

4. **Start de eerste update.** Ga naar **Actions > Data bijwerken en publiceren > Run workflow**. Daarna staat de site op `https://<gebruiker>.github.io/<repo>/`.

## Wat je de eerste week ziet

TMDB geeft niet door wanneer een titel op Netflix kwam. Het script bewaart daarom elke dag een snapshot in `data/seen-titles.json`; wat nieuw in de catalogus staat, krijgt de datum van die dag.

De eerste run is een nulmeting. Je ziet dan alleen titels die in de afgelopen 7 dagen zijn uitgebracht. Oudere titels die net vóór de nulmeting op Netflix kwamen, zijn niet te herkennen. **Na 7 dagen is de lijst volledig.**

- Verwijder `data/seen-titles.json` niet, anders begint de nulmeting opnieuw. Dat gebeurt ook als de workflow langer dan 7 dagen stilstaat.
- Een nieuw seizoen van een bestaande serie telt niet als nieuwe titel.
- Een titel die binnen 30 dagen verdwijnt en terugkomt, telt niet als nieuw.

## Scores

| Volgorde | Bron | In de data |
|---|---|---|
| 1 | Openbare IMDb-dataset, dagelijks ververst, geen sleutel nodig | `imdb` |
| 2 | OMDb, alleen als het secret `OMDB_API_KEY` bestaat | `imdb` |
| 3 | TMDB-score, bij minstens 20 stemmen | `tmdb_fallback` |

De TMDB-score wordt alleen gebruikt als er geen IMDb-score is, en staat op de kaart als "TMDB". Wil je uitsluitend IMDb-scores, maak dan onder **Settings > Secrets and variables > Actions > Variables** de variabele `SCORE_FALLBACK` aan met waarde `none`.

## Filters aanpassen

De regels staan bovenin `scripts/fetch_netflix_nl.py` en, als extra controle, in `RULES` in `index.html`. Wijzig ze op beide plekken. Goed om te weten:

- **Azië:** Zuid-, Oost- en Zuidoost-Aziatische talen en landen zijn uitgesloten. Eén Aziatisch productieland is genoeg, dus ook een Amerikaanse film met een Japanse of Chinese coproducent valt af.
- **Series:** TMDB heeft voor series geen genre Horror of Thriller. Het script leidt die af uit trefwoorden, dus een serie zonder die trefwoorden kan ontbreken.
- **Nederlands:** geldt voor Nederlands- en Friestalige films uit Nederland, ongeacht het genre. Ook een drama of komedie telt dus mee; de regels voor datum, jaar en score blijven gelden. Series, documentaires en Vlaamse films krijgen dit label niet.
- **Films:** alleen het TMDB-genre Adventure telt als Avontuur, niet Action op zichzelf.

## Lokaal draaien

```bash
python3 scripts/fetch_netflix_nl.py --self-check   # filterlogica testen
TMDB_API_KEY=... python3 scripts/fetch_netflix_nl.py
python3 -m http.server                             # open http://localhost:8000
```

Zonder `data/netflix-nl.json` toont de site verzonnen demo-titels, duidelijk als zodanig gemarkeerd.

## Bronnen en voorwaarden

Beschikbaarheid komt van JustWatch via TMDB; scores komen van IMDb. De IMDb-dataset is alleen voor persoonlijk, niet-commercieel gebruik. Laat de bronvermelding onderaan de site staan.
