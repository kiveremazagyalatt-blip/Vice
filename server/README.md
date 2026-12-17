# Vice klipszerver

Ide tölti fel a Vice a klipjeidet. Minden klip kap egy rövid linket
(`https://clip.realblackhu.hu/AbC123xyz0`), ami Discordon lejátszható embedként
jelenik meg, és akkor is működik, amikor a géped ki van kapcsolva.

## Telepítés a VPS-re

Docker, nginx és certbot kell hozzá.

1. **DNS:** a domain kezelőjében vegyél fel egy `A` rekordot: név `clip`, érték a VPS IP-címe.

2. **Szerver indítása:**

   ```bash
   sudo -i
   git clone https://github.com/kiveremazagyalatt-blip/Vice.git /opt/vice
   cd /opt/vice/server
   cp .env.example .env
   sed -i "s/^UPLOAD_TOKEN=.*/UPLOAD_TOKEN=$(openssl rand -hex 32)/" .env
   docker compose up -d --build
   curl http://127.0.0.1:8790/healthz
   ```

   Az utolsó parancsnak `ok`-ot kell kiírnia. Ha nem, a hibát a `docker compose logs` mutatja.

3. **nginx és HTTPS:**

   ```bash
   cp nginx.conf /etc/nginx/sites-available/clip.realblackhu.hu
   ln -s /etc/nginx/sites-available/clip.realblackhu.hu /etc/nginx/sites-enabled/
   nginx -t && systemctl reload nginx
   certbot --nginx -d clip.realblackhu.hu
   ```

4. **Token kiírása**, ezt kéri majd a Vice:

   ```bash
   grep UPLOAD_TOKEN .env
   ```

   A token olyan, mint egy jelszó: akinél megvan, az feltölthet és törölhet.

## Beállítás a Vice-ban

**Settings → Sharing → Your own server:** kapcsold be, írd be a címet és a tokent,
nyomj a **Test** gombra, aztán **Save settings**. A **Public link** kapcsolóra
(Cloudflare tunnel) ezután nincs szükség.

## Beállítások (`.env`)

| Név | Mit csinál |
|---|---|
| `PUBLIC_URL` | A szerver címe, perjel nélkül a végén |
| `UPLOAD_TOKEN` | A feltöltés jelszava |
| `SITE_NAME` | Ez látszik a Discord embed tetején |
| `MAX_UPLOAD_MB` | Egy klip legnagyobb mérete. Ha emeled, az nginx `client_max_body_size` értékét is emeld |
| `MAX_STORAGE_GB` | Ennyi helyet foglalhatnak összesen a klipek |
| `KEEP_DAYS` | Ennyi nap után törli a klipeket. `0` = soha |
| `LISTEN_PORT` | A VPS-en belüli port. Ha átírod, az nginx fájlban is írd át |

Módosítás után: `docker compose up -d`

## Kezelés

```bash
docker compose exec clipserver python /app/clipserver.py list
docker compose exec clipserver python /app/clipserver.py delete AbC123xyz0
```

Frissítés: `cd /opt/vice && git pull && cd server && docker compose up -d --build`

## Ha valami nem megy

| Hiba | Megoldás |
|---|---|
| `does not accept this token` | A Vice-ban és az `.env`-ben nem ugyanaz a token van |
| `answered 502` | A konténer nem fut: `docker compose ps`, `docker compose logs` |
| `port is already allocated` | A 8790-es port foglalt. Írd át a `LISTEN_PORT`-ot és az nginx fájlt is |
| A link működik, de Discordon nincs embed | Küldd el `?v=2` végződéssel. A Discord körülbelül fél óráig megjegyzi a korábbi előnézetet |
