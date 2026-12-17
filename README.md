# Darbo skelbimų paieška

Kas valandą ieško Lietuvos darbo portaluose (CVbankas.lt, CVonline.lt, CV.lt, Užimtumo tarnybos darbo bankas uzt.lt, pasirinktinai CVmarket.lt) skelbimų pagal jūsų reikalavimus ir rodo juos GitHub Pages puslapyje:

- **Šiandien** – šios dienos (Vilniaus laiku) skelbimai;
- **Archyvas** – ankstesnių dienų skelbimai, sugrupuoti pagal dieną. Nebeaktyvūs ar pašalinti skelbimai iš archyvo dingsta automatiškai.

Prie kiekvieno skelbimo rodoma: pozicija, įmonė, įmonės veikla, atlyginimo rėžiai, vieta, darbo forma, pagrindiniai reikalavimai ir (jei įjungtas AI) trumpa santrauka.

## Įdiegimas (~5 min.)

1. GitHub'e sukurkite naują **viešą** repozitoriją ir įkelkite visus šio aplanko failus (įskaitant `.github/`).
2. **Settings → Pages → Build and deployment → Source:** pasirinkite **GitHub Actions**.
3. **Settings → Actions → General → Workflow permissions:** pažymėkite **Read and write permissions**.
4. *(Nebūtina, bet rekomenduojama)* **Settings → Secrets and variables → Actions → New repository secret:**
   `ANTHROPIC_API_KEY` = jūsų Anthropic API raktas. Tada įmonės veikla, atlyginimas ir reikalavimai išgaunami tiksliau, o kiekvienas skelbimas gauna santrauką. Santrauka kuriama tik naujiems skelbimams.
5. **Actions → Darbo skelbimų paieška → Run workflow** – pirmas paleidimas. Toliau paieška vyks kas valandą.
6. Puslapio adresas: `https://<jūsų-vartotojas>.github.io/<repozitorija>/`

## Reikalavimų keitimas

Viskas nustatoma faile `config.yaml`:

| Nustatymas | Ką daro |
|---|---|
| `queries` | paieškos frazės portaluose |
| `filters.title_include_any` | bent vienas žodis turi būti pavadinime |
| `filters.include_any` / `include_all` | žodžiai, kurių turi būti skelbimo tekste |
| `filters.exclude_any` | skelbimai su šiais žodžiais atmetami |
| `filters.cities` | tinkami miestai (pvz. `nuotol` – nuotolinis darbas) |
| `filters.title_exclude_any` | skelbimai su šiais žodžiais pavadinime atmetami |
| `filters.min_net_salary` | minimalus atlyginimas **į rankas**, EUR/mėn. (valandinis × 168) |
| `priority_flags` | žymės, pagal kurias skelbimai keliami į viršų (pvz. vokiečių kalba, nuotolinis darbas) |

Žodžiai lyginami be raidžių dydžio ir be lietuviškų raidžių skirtumų, ieškoma ir žodžio dalies (`vadov` ras „vadovas“, „vadovė“, „vadovo“).

Pakeitus `config.yaml`, paieška paleidžiama iš karto. Anksčiau atmesti skelbimai iš naujo tikrinami po 45 d.; jei norite, kad pagal naujus filtrus būtų tikrinami iškart, ištrinkite `state/rejected.json` turinį (palikite `{}`).

## Atlyginimas „į rankas“

Dauguma skelbimų nurodo sumą neatskaičius mokesčių. Ji perskaičiuojama į sumą „į rankas“ pagal 2026 m. tarifus: darbuotojo „Sodros“ įmokos 19,5 %, GPM 20 %, NPD = 747 − 0,49 × (alga − 1153). Pensijų kaupimo 3 % neskaičiuojami. Kai skelbime nenurodyta, ar suma bruto ar neto, laikoma, kad bruto. Skelbimas tinka, jei viršutinė atlyginimo riba į rankas ≥ `min_net_salary`. Pasikeitus mokesčiams, atnaujinkite konstantas `scraper.py` pradžioje (`SODRA_EMPLOYEE`, `GPM_RATE`, `NPD_MAX`, `MMA`).

## Kaip veikia

- `scraper.py` atidaro portalų paieškos puslapius, randa skelbimų nuorodas, atidaro naujus skelbimus ir išgauna duomenis iš struktūrizuotų `JobPosting` (schema.org) duomenų, o jei jų nėra – iš puslapio teksto.
- CV.lt ir uzt.lt peržiūrimi kitaip: skriptas atidaro kelis naujausių skelbimų sąrašo puslapius (`list_url`) ir pasilieka tik tuos, kurių pavadinime yra visi paieškos frazės žodžiai (galūnės nesvarbu). Todėl paieškos frazes rašykite tokias, kokios būna pavadinimuose (pvz. „pirkimų specialistas“, o ne „viešieji pirkimai“).
- Skelbimai, kurių nebėra paieškos rezultatuose, kas `recheck_after_hours` valandų tikrinami atskirai. Jei puslapis grąžina 404, nukreipia kitur, praėjusi galiojimo data arba parašyta, kad skelbimas nebegalioja, skelbimas pašalinamas. Jei portalas laikinai blokuoja, skelbimas **nepašalinamas**.
- Rezultatas saugomas `docs/data/jobs.json` (įrašomas į repozitoriją), puslapis – `docs/index.html`.

## Galimos problemos

- **GitHub cron vėluoja.** Suplanuoti paleidimai kartais vyksta 5–20 min. vėliau, o neaktyviose repozitorijose po 60 d. išjungiami (užtenka paspausti „Enable“).
- **Blokavimas.** CVbankas.lt naudoja Cloudflare. Skriptas naudoja `curl_cffi` (apsimeta Chrome naršykle), bet GitHub serverių IP adresai kartais vis tiek blokuojami. Tai matysite Actions žurnale („blokuota“) ir puslapio viršuje esančiame šaltinių sąraše.
- **Pasikeitė portalo struktūra.** Jei portale nerandama nuorodų, `config.yaml` pataisykite `search_url` arba `link_pattern`.
- Naudokite protingai: neviršykite valandinio dažnio ir nedidinkite puslapių skaičiaus be reikalo – laikykitės portalų naudojimo taisyklių.

## Vietinis paleidimas

```bash
pip install -r requirements.txt
python scraper.py
cd docs && python -m http.server 8000   # atidarykite http://localhost:8000
```
