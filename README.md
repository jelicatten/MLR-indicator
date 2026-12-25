# MLR-indikatorn – din egen gratis hemsida

Den här mappen är en komplett, fristående version av MLR-indikatorn. Den kan ligga gratis på nätet med **GitHub Pages**, och **GitHub Actions** hämtar nya kurser från StockCharts varje vardagsmorgon och uppdaterar sidan automatiskt. Det kostar 0 kr i månaden och fungerar helt utan Grok Bot.

Sidan ser ut som den du redan använder: MLR med MA10 överst, Nasdaq Composite (eller SPY/QQQ) med MA10, MA20 och MA50 under, gröna köpsignalpilar, zoom, och tabellen med de 9 komponenterna. Med knappen **Skriv ut / Spara PDF** kan du spara vilken dag som helst som PDF.

## Innehåll

| Fil | Vad den gör |
|---|---|
| `index.html` | Själva sidan (graf, tabell, regler). Inget behöver installeras eller byggas. |
| `data/mlr_dashboard_data.json` | Datan som sidan visar. Uppdateras automatiskt. |
| `scripts/update_mlr.py` | Hämtar de 9 breddsymbolerna + `$COMPQ`, `SPY`, `QQQ` från StockCharts och räknar om MLR och medelvärdena. |
| `requirements.txt` | Det enda Python-paket som behövs (`curl_cffi`). |
| `.github/workflows/daily-mlr.yml` | Schemat som kör uppdateringen varje vardag kl. 07:30 svensk vintertid (08:30 sommartid). |

## Kom igång steg för steg

### 1. Skapa ett gratis GitHub-konto
Gå till [github.com](https://github.com) och klicka på **Sign up**. Följ stegen (e-post, lösenord, användarnamn). Användarnamnet blir en del av din webbadress, så välj något du gillar, till exempel `angelica-mlr`.

### 2. Skapa ett nytt repository
1. Klicka på **+** uppe till höger och välj **New repository**.
2. Skriv namnet `mlr-indikator` i rutan **Repository name**.
3. Välj **Public**. Det krävs för att GitHub Pages ska vara gratis.
4. Låt övriga rutor vara som de är och klicka på **Create repository**.

### 3. Ladda upp filerna
1. Packa upp zip-filen `mlr-gratis-hemsida.zip` på din dator först.
2. På repositoryts sida, klicka på **uploading an existing file** (eller **Add file → Upload files**).
3. Dra in **innehållet** i den uppackade mappen: `index.html`, `README.md`, `requirements.txt`, mappen `data`, mappen `scripts` och mappen `.github`.
   - Viktigt: ladda upp filerna och mapparna, inte zip-filen och inte den yttre mappen.
   - Mappen `.github` börjar med en punkt och kan vara dold på din dator. På Mac trycker du **Cmd + Shift + .** i Finder för att visa dolda filer. I Windows: **Visa → Visa → Dolda objekt**.
   - Om det är krångligt att få med `.github`: ladda upp resten, och skapa sedan filen manuellt med **Add file → Create new file**. Skriv `.github/workflows/daily-mlr.yml` som namn och klistra in innehållet från samma fil i paketet.
4. Klicka på **Commit changes**.

(Om du hellre vill kan du koppla GitHub till din assistent, så kan filerna läggas upp åt dig.)

### 4. Slå på GitHub Pages
1. Gå till fliken **Settings** i ditt repository.
2. Klicka på **Pages** i menyn till vänster.
3. Under **Build and deployment → Source**, välj **Deploy from a branch**.
4. Välj branch **main** och mapp **/ (root)**. Klicka på **Save**.
5. Vänta en minut eller två och ladda om sidan. Där står nu din adress.

### 5. Tillåt att den dagliga uppdateringen sparar ny data
1. Gå till **Settings → Actions → General**.
2. Scrolla ner till **Workflow permissions**.
3. Välj **Read and write permissions** och klicka på **Save**.

Utan detta kan den automatiska uppdateringen hämta nya kurser men inte spara dem.

### 6. Klart!
Din egen adress blir:

`https://<ditt-användarnamn>.github.io/mlr-indikator/`

Sidan uppdateras automatiskt varje vardagsmorgon, helt gratis.

## Köra uppdateringen manuellt
1. Gå till fliken **Actions**.
2. Om GitHub frågar, klicka på knappen för att aktivera workflows.
3. Klicka på **Uppdatera MLR** i listan till vänster.
4. Klicka på **Run workflow → Run workflow**.

Efter någon minut finns den nya datan på sidan. Ladda om sidan i webbläsaren.

## Bra att veta
- GitHub kan ibland starta schemalagda körningar några minuter sent. Det är normalt.
- Om ett repository inte har haft någon aktivitet på 60 dagar kan GitHub pausa schemalagda körningar. Då får du ett mejl från GitHub och kan slå på dem igen under **Actions** med ett klick.
- Om StockCharts någon gång ändrar sin publika data kan `scripts/update_mlr.py` behöva en liten justering. Om hämtningen misslyckas skrivs den gamla datan **inte** över, så sidan visar då senaste fungerande dag i stället för fel siffror.
- Amerikanska börsen är stängd på helger och vissa helgdagar. Då visar sidan senaste handelsdagens stängning.
