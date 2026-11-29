# XasanChat

XasanChat — hisoblari boshqaruvchi tomonidan ochiladigan yopiq messenjer. Brauzerda o‘zbekcha interfeys, shaxsiy suhbatlar, jonli xabar almashish hamda rasm, video, ovoz va dumaloq video yuborish mavjud.

## Mahalliy ishga tushirish

Python 3.11 yoki undan keyingi versiya kerak. Quyidagi buyruqlarni loyiha ildizida PowerShell orqali bajaring.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48)); print(secrets.token_urlsafe(24))"
```

`Copy-Item` buyrug‘i yangi o‘rnatish uchun. Mavjud `.env` fayli bo‘lsa, uni saqlang. Yangi sozlashda birinchi hosil qilingan qiymatni `.env` faylidagi `SECRET_KEY` ga, ikkinchisini `ADMIN_PASSWORD` ga yozing. Boshqaruvchining foydalanuvchi nomi `ADMIN_USERNAME` orqali belgilanadi.

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --ws websockets-sansio --ws-max-size 4096 --no-access-log
```

Brauzerda [XasanChat](http://127.0.0.1:8000/) sahifasini oching. Boshqaruvchi hisobi orqali foydalanuvchilarni yarating. Ular o‘z hisobiga kirib, suhbatdoshining `@foydalanuvchi_nomi` orqali suhbat ochishi mumkin.

Ichki `xasanchat` papkasida mahalliy sozlamalar va ma’lumotlar mavjud bo‘lsa, o‘sha papkadan ham xuddi shu `app.main:app` buyrug‘ini ishga tushirish mumkin. Ichki papka ildizdagi dastur kodini yuklaydi va o‘zining nisbiy sozlamalaridan foydalanadi. Media shifrlash kalitini saqlang. `MEDIA_MASTER_KEY` berilmagan eski o‘rnatishlarda kalit `SECRET_KEY` dan SHA-256 yordamida olinadi. `SECRET_KEY` ni yangilashdan oldin shu 32 baytli kalitning Base64 qiymatini `MEDIA_MASTER_KEY` ga yozish avvalgi medialarni ochish imkonini saqlaydi. Avvalgi seanslarda foydalanuvchilar qayta kiradi.

## Serverga joylash

`Dockerfile` va `Procfile` ilovani bitta jarayonda ishga tushiradi. Jonli ulanishlar va faollik holati shu jarayonda boshqariladi. `PUBLIC_ORIGIN` qiymatini, masalan, `https://chat.example.com` shaklida HTTPS manzilga moslang. `DATABASE_URL` PostgreSQL manzilini yoki SQLite faylini qabul qiladi. Ma’lumotlar bazasi va `MEDIA_DIR` uchun doimiy saqlash joyidan foydalaning. HTTPS kamera va mikrofonni ishlatish uchun kerak. Mahalliy `127.0.0.1` orqali ham yozib olish ishlaydi.

Proksi ishlatilganda WebSocket ulanishini uzating va faylni o‘rab turuvchi so‘rov uchun 52 494 336 baytgacha joy ajrating. Ilova faylning o‘zini 52 428 800 bayt bilan cheklaydi.

## Kod joylashuvi

| Fayl | Vazifasi |
| --- | --- |
| `app/static/index.html`, `app/static/styles.css`, `app/static/app.js` | Kirish, suhbatlar, media yozish va boshqaruvchi interfeysi |
| `app/main.py`, `app/auth.py`, `app/http_security.py` | Kirish, seansni tugatish, WebSocket va o‘zbekcha xato javoblari |
| `app/routes_chat.py`, `app/routes_admin.py` | Suhbat a’zoligi, xabarlar, 50 MB chegara va boshqaruvchi amallari |
| `app/ws_manager.py` | Jonli yuborish, faollik, yozish va yetkazilganlik belgisi |
| `app/crypto_utils.py` | Mediani diskda AES-GCM yordamida shifrlash |
| `app/models.py`, `app/database.py`, `app/config.py` | Ma’lumotlar bazasi va sozlamalar |

Oddiy a’zoga media suhbat ichida namoyish etiladi. Boshqaruvchi istalgan suhbat raqami bo‘yicha rasm va videolarni ko‘radi hamda yuklab oladi. Media olgan ruxsatli qurilma ekranni tasvirga olishi yoki brauzerga kelgan baytlarni saqlashi mumkin.
