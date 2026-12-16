# Effektvakt

Egendefinert Home Assistant-integrasjon som styrer forbruket mot et
effekttrinn i nettleia. Den måler, regner ut hvor grensen faktisk ligger, og
kutter laster i prioritert rekkefølge når taket nærmer seg.

Logikken er fri for Home Assistant-importer og når omverdenen gjennom et lite
adapter-objekt. Derfor kjører testsuiten uten en kjørende HA:

```bash
python -m pytest
```

## Installasjon

HACS → tre prikker → **Custom repositories** → lim inn
`https://github.com/arneolafp/ha-effektvakt`, kategori **Integration** →
installer → restart Home Assistant.

Deretter settes den opp fra grensesnittet. Integrasjonen ligger inert til den
legges til — uten en config entry laster HA ingenting.

### Forutsetninger

- **En effektsensor fra måleren.** Vakten styrer etter denne. HAN-port via
  `amshan` er det vanlige.
- **En energisensor med `state_class: total_increasing`** for `import_history`.
  Enhver slik sensor har timesstatistikk i HA.

## Oppsett

**Oppsett:** Innstillinger → Enheter og tjenester → Legg til integrasjon →
Effektvakt. Velg effektsensoren fra måleren og hvilket effekttrinn du styrer
mot. Legg deretter til én last per forbruker med **Legg til last**: prioritet
(1 kuttes først), av/på, og valgfritt effektsensor og settpunkt-hjelper.
Laster som deler prioritet kuttes sammen.

**`switch.effektvakt` defaulter til av.** Vakten måler og varsler, men rører
ingen last før du armerer den.

### Hvordan den er satt sammen

`peak_guard.py` kjenner ikke Home Assistant. Den når omverdenen gjennom fem
metoder — `get_state`, `turn_on`, `turn_off`, `call_service`, `set_state` — som
`ha_adapter.py` implementerer mot HA-kjernen. Det er hele porteringen fra
AppDaemon, og det er grunnen til at testene i `tests/` fortsatt gjelder uten
en kjørende HA.

`metering.py` erstatter den gamle målekjeden i YAML: glatting av effekt,
integrasjon til energi, og nullstilling hver hele time. Også den er fri for
HA-importer og dermed testbar.

`coordinator.py` binder det sammen: måler, regner ut grensen, lar vakten
bestemme.

### Grensen

Vakten styrer mot den strengeste av fire ting, og grensesensoren sier i
attributtet `bestemt_av` hvilken som gjelder:

| `bestemt_av` | Hva som binder |
|---|---|
| `trinn` | nettleias tak, minus sikkerhetsmargin og reaksjonspåslag |
| `effektledd` | hvor høyt dagen kan gå før snittet av de tre høyeste passerer trinnet |
| `gratissone` | tredje tellende døgn — under den endrer dagen ingenting |
| `dagens topp` | dagen er allerede bokført; resten av døgnet er gratis opp dit |

**Sikkerhetsmargin** (`number.effektvakt_sikkerhetsmargin`) er din preferanse:
hvor mye komfort du gir avkall på for å være trygg. Man kan ikke styre mot
5,00 blank.

**Reaksjonspåslaget** er noe annet, og du skal ikke stille på det. Vakten
glatter effekt over to minutter, kutter ett trinn av gangen med pause imellom,
og alt som brukes i mellomtiden er allerede bokført. Hvor mye det utgjør måler
den selv, og legger på i tillegg.

Den lærer bare av timer der den faktisk ble prøvet. De fleste timer kommer
aldri nær grensen, og null overskytelse der betyr ikke at vakten er god — bare
at den ikke ble testet. Påslaget er rullende maks over de siste ti prøvede
timene: det hopper opp med én gang ved en overraskelse, og faller først når
den gamle toppen faller ut av vinduet. For mye påslag koster litt komfort. For
lite koster et helt effekttrinn i tretti dager.

De målte overskytelsene ligger i attributtet `maalte_overskytelser`.

### Effektleddet

`sensor.effektvakt_effektledd` viser snittet av de tre høyeste timene på **tre
ulike døgn** i måneden. Det er dette nettleias effektledd prises ut fra — ikke
den enkelte høyeste timen. Døgnregelen betyr at tre dyre timer samme kveld
teller som én topp. Attributtene navngir de tellende døgnene med dato, time og
kWh, så tallet kan kontrolleres mot fakturaen.

Sensoren begynner tom. Tjenesten `effektvakt.import_history` fyller den fra
HA sin egen langtidsstatistikk:

```yaml
action: effektvakt.import_history
data:
  energy_entity: sensor.cumulative_hourly_active_import_energy_q1_q4
```

Enhver energisensor med `state_class: total_increasing` har timesstatistikk,
og den slettes ikke slik vanlig historikk gjør. Importen tar bare døgn som er
høyere enn det som allerede står — den kan ikke senke et grunnlag som er målt
live, og kan trygt kjøres flere ganger.

**`hour_offset` står på −1** fordi HAN-port-måleren publiserer registeret like
etter hvert timeskille. Forbruket for 03–04 dukker opp i HA først kl. 04 og
bokføres på feil time. Verifisert mot Elhub: åtte timer på rad stemte til
tredje desimal med den forskyvningen.

### Nettselskapets tall som kilde

HAN-porten mister av og til en avlesning. Det spiller liten rolle for
styringen — vakten integrerer effekt løpende og måler selv — men det ødelegger
grunnlaget, som krever presisjon framfor fart.

**Elvia-integrasjonen ligger i HA-kjernen.** Token lages under «Opprett token
for målerverdier i API» på Min side. Første kjøring importerer tre år tilbake,
og den oppdaterer hver time.

Da blir arbeidsdelingen ren: HAN-porten driver sanntidsstyringen, nettselskapet
leverer grunnlaget. Bytt kilde slik:

```yaml
action: effektvakt.import_history
data:
  energy_entity: sensor.<elvia-forbrukssensor>
  hour_offset: 0      # Elvia bokfører på riktig time
  replace: true       # deres tall er fasit, også når de er lavere
```

`replace` er nødvendig her. Importen nekter ellers å senke en verdi, og en
tapt avlesning gjør vårt tall for *høyt* — det er nettopp de lavere tallene
som er de riktige.

**Elvia publiserer først dagen etter.** Derfor er dette et samarbeid, ikke et
bytte: nettselskapet eier de avsluttede døgnene, HAN-porten eier det som skjer
nå. Importen rører bare døgn kilden faktisk har, så dagens topp — den vakten
regner grensen ut fra — fortsetter å komme fra egen måling.

Overskriving gjelder dessuten bare døgn med minst 23 timer. Et halvferdig døgn
ser ut som et lavt døgn, og skal ikke få overskrive en topp som er målt
riktig. Delvise døgn tas inn forsiktig og kan bare heve.

Kjør derfor importen **daglig**, ikke én gang:

```yaml
alias: Effektvakt - hent gårsdagen fra Elvia
triggers:
  - trigger: time
    at: "06:00:00"
actions:
  - action: effektvakt.import_history
    data:
      energy_entity: sensor.<elvia-forbrukssensor>
      hour_offset: 0
      replace: true
```

### Når historikken er gal

Mister HA en avlesning, blir den timen null og den neste dobbelt så stor. To
timer slås sammen, og resultatet ser ut som en topp det aldri var. Slike døgn
merkes `mistenkelig`, og listes under `mistenkelige_dogn` på effektledd-sensoren.

HAs egen statistikk kan ikke skrives om. Men grunnlaget kan rettes med
nettselskapets tall, som er fasit:

```yaml
action: effektvakt.set_day_peak
data:
  date: "2026-09-11"
  kwh: 3.588
  hour: 3
```

I motsetning til importen kan denne **senke** en verdi. Arbeidsflyten er:
sensoren flagger døgnet, du slår opp timen i Elhub, og legger inn fasit.

### Resolveren

`resolver.py` er første steg mot **én skriver per klimaentitet**. I stedet for
at hvert system skriver rett til termostaten, melder de inn *ønsker*, og
resolveren regner ut ett svar som `writer.py` setter. Effektvakta er foreløpig
eneste lag; prisstyring kan meldes inn senere uten at lagene trenger å kjenne
hverandre.

To slags ønsker:

- **Vanlige** legges sammen.
- **Bindende** er et tak, og summerer ikke. Effektvakta bruker dette: den ber
  ikke om «to grader ned», den krever «ikke over base minus to». To tak gir
  det laveste, ikke summen, og et lag som vil ha varmere kan ikke oppheve det.

Hvert rom kan gjøre rede for tallet sitt. Det ligger i attributtet `settpunkt`
på `sensor.effektvakt_status`:

```
21 grunnlinje −3 (effektvakt, bindende) = 18
```

`writer.py` holder rede på hvilke rom den har rørt, fordi overgangen tilbake
krever en skriving: når siste lag slipper et rom, må grunnlinja settes én
gang. Uten det ville rommet blitt stående nedkjølt — nøyaktig feilen
scene-snapshotet i `norgespris.yaml` gjorde.

**Varmestyrings-blueprinten er urørt** og skriver fortsatt selv. Resolveren
overstyrer den mens et lag holder rommet, og gir det tilbake etterpå. Skal
blueprinten en gang bli et lag i stedet for en skriver, er det her det kobles
inn.

### Migrering fra YAML-versjonen

`packages/solutions/effektvakt.yaml` finnes fortsatt og har sin egen bryter
(`input_boolean.effektvakt_aktiv`) og sitt eget nødkutt. **Ikke ha begge på
samtidig** — de vil kjempe om de samme lastene.

Integrasjonens entiteter melder inn sin faktiske entitets-ID, så de to
oppsettene kan ligge side om side uten navnekollisjon mens du bytter over.
Når integrasjonen er verifisert, kan YAML-pakka slettes.

