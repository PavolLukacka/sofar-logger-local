# Lokálne čítanie meniča SOFAR cez jeho Wi-Fi logger

Hybridné meniče SOFAR majú Wi-Fi logger (LSW-3, Solarman/IGEN). Okrem odosielania do cloudu prijíma logger
požiadavky Modbus aj v **lokálnej sieti**. Živé hodnoty sú tak k dispozícii každých pár sekúnd namiesto
niekoľkominútového oneskorenia cloudu a čítanie funguje aj vtedy, keď nejde internet alebo cloud.

Tento repozitár popisuje protokol a obsahuje dva malé ukážkové klienty bez závislostí:

| Súbor | Prostredie |
|---|---|
| `solarman_read.py` | Python 3.8+ (len štandardná knižnica) |
| `solarman_read.mjs` | Node.js 18+ (bez balíkov) |

```sh
python solarman_read.py --discover                    # zoznam loggerov v tejto sieti
python solarman_read.py 192.168.1.50                   # jedno čítanie (SN sa zistí samo)
python solarman_read.py 192.168.1.50 --sn 1234567890 --loop 5
python solarman_read.py 192.168.1.50 --restart         # reštart zaseknutého loggera
```

**Len čítanie.** Všetko používa Modbus funkciu 03. Do meniča sa nič nezapisuje.

---

## 1. Vyhľadanie loggera – UDP 48899

Pošli ASCII reťazec `WIFIKIT-214028-READ` na UDP port **48899** (broadcast, alebo priamo na známu IP).
Každý logger odpovie jedným datagramom:

```
192.168.1.50,AABBCCDDEEFF,1234567890
   IP        MAC          sériové číslo loggera (10-miestne číslo z nálepky)
```

Odpovede zbieraj asi 2 s, v jednej sieti môže byť viac loggerov. Niektoré loggery na broadcast neodpovedajú,
ale na priamu požiadavku áno – keď poznáš IP, pýtaj sa priamo. **Sériové číslo je potrebné** pri každej
požiadavke (je súčasťou rámca), preto si ho pamätaj spolu s MAC. IP sa môže cez DHCP zmeniť.

## 2. Čítanie registrov – Solarman V5 na TCP 8899

Pripoj sa na TCP port **8899**. Každá požiadavka je rámec Modbus RTU zabalený do rámca Solarman V5.
Logger ho pošle meniču cez RS485 a odpoveď zabalí rovnakým spôsobom.

### Požiadavka (36 bajtov)

| Posun | Veľkosť | Hodnota |
|---|---|---|
| 0 | 1 | `A5` začiatok |
| 1 | 2 | dĺžka dát, little-endian = `17 00` (23) |
| 3 | 2 | riadiaci kód `10 45` (požiadavka) |
| 5 | 1 | poradové číslo (vráti sa v odpovedi) |
| 6 | 1 | `00` |
| 7 | 4 | **sériové číslo loggera**, uint32 little-endian |
| 11 | 1 | `02` typ rámca |
| 12 | 14 | nuly (typ senzora, časy) |
| 26 | 8 | Modbus RTU: `01 03 AAAA NNNN CRC` – slave 1, FC03, počiatočná adresa (BE), počet (BE), CRC-16/Modbus (LE) |
| 34 | 1 | kontrolný súčet: súčet bajtov 1…33, mod 256 |
| 35 | 1 | `15` koniec |

Príklad – čítanie 1 registra na `0x0488` z loggera SN 1234567890 (`0x499602D2`), poradové číslo 1:

```
A5 17 00 10 45 01 00 D2 02 96 49 02 00 00 00 00 00 00 00 00 00 00 00 00 00 00 01 03 04 88 00 01 05 10 C8 15
```

### Odpoveď

| Posun | Veľkosť | Hodnota |
|---|---|---|
| 0 | 1 | `A5` |
| 1 | 2 | dĺžka dát L (LE) |
| 3 | 2 | riadiaci kód **`10 15`** (odpoveď) |
| 5 | 1 | rovnaké poradové číslo ako v požiadavke |
| 6 | 1 | – |
| 7 | 4 | sériové číslo loggera |
| 11 | 1 | `02` typ rámca |
| 12 | 1 | stav: **`01` = menič odpovedal** |
| 13 | 12 | časy / počítadlá (ignorovať) |
| 25 | L−14 | odpoveď Modbus RTU: `01 03 <počet bajtov> <dáta…> CRC` (alebo `01 83 <kód> CRC` = výnimka Modbus) |
| 11+L | 1 | kontrolný súčet (súčet bajtov 1 … 10+L) |
| 12+L | 1 | `15` |

Kontroluj: súčet, koncový bajt, riadiaci kód `10 15`, poradové číslo, sériové číslo, CRC Modbus. Rámce s iným
poradovým číslom alebo kódom môžu prísť aj nevyžiadané (heartbeat) – preskoč ich, nie je to chyba.

Ak je časť Modbus prázdna (napr. len `05 00`), logger je v poriadku, ale **menič neodpovedal**:
zlé číslo slave, iný model alebo problém na RS485.

### Praktické pravidlá

- **Jedna požiadavka naraz**, medzi nimi pauza asi 100–150 ms. TCP spojenie nechaj otvorené a používaj ho znova.
- Časový limit asi 2,5 s na požiadavku. Pri vypršaní alebo nezmyselnej odpovedi: zavrieť, pripojiť znova,
  skúsiť ešte raz.
- **V podstate len jeden klient naraz.** Ak je pripojená iná aplikácia (Home Assistant, skript na PC,
  nástroje Solarman), logger môže TCP spojenie prijať a hneď ho zavrieť. Prejaví sa to zatvorením spojenia
  hneď po pripojení / pred odpoveďou.
- Výnimka Modbus (`0x83`) znamená, že tento model rozsah registrov nepodporuje – už sa naň nepýtaj.
- Čítanie každých 5 s neruší odosielanie loggera do cloudu.

## 3. Mapa registrov – SOFAR G3 hybrid (HYD-3PH, HYD-ES)

Overené na **HYD 5KTL-3PH**. Adresy sú tak, ako idú v rámci (holding registre, FC03, slave 1).

| Adresa | Počet | Význam | Typ / mierka |
|---|---|---|---|
| `0x0488` | 1 | činný výkon do siete | I16 × 10 W, **kladné = dodávka**, záporné = odber |
| `0x04AF` | 1 | spotreba domu | U16 × 10 W |
| `0x0586` | 4 | výkon FV1 na `+0`, výkon FV2 na `+3` | U16 × 10 W |
| `0x05C4` | 1 | výkon FV spolu | U16 × 100 W |
| `0x0667` | 1 | výkon batérie | I16 × 100 W, **kladné = nabíjanie** |
| `0x0668` | 1 | SOC batérie | % |
| `0x0684` | 24 | počítadlá energie, 6 × (dnes, celkom) | U32, **vyššie slovo prvé**; dnes × 0,01 kWh, celkom × 0,1 kWh |

Poradie počítadiel od `0x0684`: FV, spotreba, nákup zo siete, dodávka do siete, nabíjanie batérie, vybíjanie
batérie. Každé má 4 registre: `dnes_hi dnes_lo celkom_hi celkom_lo`.

Ukážkové klienty otáčajú znamienka na bežnú konvenciu: **sieť + = odber, batéria + = vybíjanie**.

Celý cyklus (6 požiadaviek) trvá asi 1–2 s. Výkony každých 5 s a počítadlá energie raz za minútu úplne stačia.

Iné rady SOFAR (staršie G2 / KTL-X) majú inú mapu. Nepodporované rozsahy jednoducho vrátia výnimku Modbus.

## 4. Reštart zaseknutého loggera – AT cez UDP 48899

Keď logger prestane odpovedať na 8899 (alebo stále zatvára spojenie), zvyčajne pomôže reštart. Heslo netreba:

1. pošli `WIFIKIT-214028-READ` na `<ip>:48899` a počkaj na odpoveď `IP,MAC,SN`,
2. pošli `+ok`,
3. pošli `AT+Z\r`.

Logger sa reštartuje a je späť asi o 30–60 s, odosielanie do cloudu sa medzitým preruší. Po reštarte sa pripoj
rýchlo, ak chceš byť klient, ktorého obsluhuje. Nereštartuj dookola – najviac raz za ~30 min.

Alternatíva: web loggera (`http://<ip>/`, používateľ `admin`, predvolené heslo `admin`) má tlačidlo reštartu
(`POST /success.html` s `HF_PROCESS_CMD=RESTART`). Na firmvéri `LSW3_15_MQTT_270A_1.10` to vráti HTTP 200,
ale logger sa **nereštartuje**, preto je lepší AT+Z.

## 5. Známe problémy

- Niektoré loggery (videné na firmvéri `LSW3_15_MQTT_270A_1.10`) po reštarte asi minútu odpovedajú a potom
  začnú zatvárať každé TCP spojenie do ~10 ms, od akéhokoľvek klienta. Príčina zatiaľ nie je známa.
- Logger v hosťovskej / izolovanej Wi-Fi nie je dostupný – klient musí byť v tej istej sieti alebo mať smerovanie
  na IP loggera (broadcast na vyhľadanie neprejde do inej podsiete; použi priamo IP a sériové číslo).

## Odkazy

- Protokol Solarman V5, ako ho implementuje [pysolarmanv5](https://github.com/jmccrohan/pysolarmanv5)
  (plnohodnotná knižnica pre Python, ak treba viac ako tento minimálny klient).
