# moodle-mcp — مساعد ومراقب المودل

سيرفر **MCP (Streamable HTTP)** يربط حسابك في **Moodle** بأي عميل ذكاء اصطناعي يدعم MCP (مثل Claude أو Cursor أو Antigravity أو n8n)، مع مراقب خلفي يرسل لك تنبيهات فورية بالجديد (تليجرام / ntfy / واتساب).

يدخل السيرفر إلى المودل **بجلسة ويب عادية (Cookie)**، فلا يحتاج إلى توكن أو تفعيل Web Services من الجامعة.

> استخدمه على حسابك الشخصي فقط، ولا تشارك ملف `.env` أو مفاتيحك مع أي شخص.

---

## التشغيل على جهازك (محلياً)

### 1. استنساخ المشروع وتثبيت المتطلبات
تحتاج **Python 3.12+** و **Git**:

```bash
git clone https://github.com/anasashqar/moodle-mcp.git
cd moodle-mcp
python -m venv .venv
```

تفعيل البيئة وتثبيت المكتبات:
- **على Windows (PowerShell):**
  ```powershell
  .\.venv\Scripts\Activate.ps1
  pip install -r requirements.txt
  ```
- **على macOS / Linux:**
  ```bash
  source .venv/bin/activate
  pip install -r requirements.txt
  ```

### 2. إعداد ملف البيئة (`.env`)
انسخ `.env.example` إلى `.env`:
```bash
cp .env.example .env
```
- رابط مودل جامعة الأزهر مضبوط افتراضياً (`MOODLE_URL=https://moodle.alazhar.edu.ps`)، ويمكن تغييره لأي جامعة أخرى.
- يمكنك ترك `MOODLE_USERNAME` و `MOODLE_PASSWORD` فارغين وإدخالهما بأمان من صفحة التحكم بعد التشغيل.

### 3. التشغيل وتسجيل الدخول
- **على Windows:** اضغط مرتين على `start.bat` (يفتح صفحة التحكم تلقائياً على `http://127.0.0.1:8765/ui`).
- **أو من الطرفية (أي نظام):**
  ```bash
  HOST=127.0.0.1 PORT=8765 python server.py
  ```
- افتح `http://127.0.0.1:8765/ui` وأدخل اسم المستخدم وكلمة المرور لحسابك في المودل. تُحفظ بياناتك محلياً في `.env` (مُتجاهَل في Git).

---

## الربط مع عميل MCP

يعمل السيرفر ببروتوكول **MCP Streamable HTTP**:

- **التشغيل المحلي:**
  `http://127.0.0.1:8765/mcp`
- **التشغيل السحابي (مع `MCP_SECRET`):**
  `https://<your-host>/<MCP_SECRET>/mcp`

يمكنك أيضاً فحص السيرفر أو استدعاء الأدوات عبر HTTP:
- `GET /health` — فحص حالة السيرفر والقنوات المفعّلة.
- `GET /ui` (أو `/<MCP_SECRET>/ui`) — صفحة التحكم والربط.
- `POST /tool/<tool_name>` (أو `/<MCP_SECRET>/tool/<tool_name>`) — استدعاء أي أداة عبر JSON.
- `POST /watch/check` و `POST /watch/test` — فحص فوري أو إرسال إشعار تجريبي.

---

## التشغيل السحابي (Render / Docker)

### عبر Render (Blueprint)
1. من Render: اختر **New → Blueprint** واختر المستودع (`render.yaml` جاهز).
2. أدخل المتغيرات السرية في Render:
   - `MOODLE_URL`، `MOODLE_USERNAME`، `MOODLE_PASSWORD`
   - `MCP_SECRET` (مفتاح عشوائي بطول 16 حرفاً على الأقل)
   - اختياري للإشعارات: `TELEGRAM_BOT_TOKEN` و `TELEGRAM_CHAT_ID` (أو `NTFY_TOPIC`).
3. رابط لوحة التحكم: `https://<host>/<MCP_SECRET>/ui`
   رابط MCP للربط: `https://<host>/<MCP_SECRET>/mcp`
4. الخطة المجانية تنام بعد 15 دقيقة بلا طلبات: أضف `https://<host>/health` في [cron-job.org](https://cron-job.org) كل 10 دقائق.

### عبر Docker
```bash
docker build -t moodle-mcp .
docker run --rm -p 7860:7860 --env-file .env moodle-mcp
```

---

## ما يقدّمه المشروع

- المساقات ومحتواها، المواعيد والتقويم، الملفات وقراءتها، العلامات، الواجبات، المنتديات، الإشعارات والرسائل.
- مراقب خلفي يفحص كل ساعة (يتوقف تلقائياً في ساعات الهدوء `0-6` ليلاً) ويرسل تنبيهات عند أي نشاط أو علامة أو إعلان أو موعد قريب (قبل 24 ساعة وقبل ساعتين).
- **ملاحظات مهمة:**
  - مراجعة أسئلة الاختبارات غير متاحة عبر جلسة الويب.
  - فتح ملف أو نشاط عبر الأداة يُسجَّل في المودل كمشاهدة طبيعية.
  - إذا أردت صورة مخصّصة في لوحة التحكم، ضع ملفاً باسم `avatar.webp` بجانب `server.py` (مُتجاهَل في Git).

---

## متغيرات البيئة

| المتغير | الوظيفة |
|---|---|
| `MOODLE_URL` | رابط موقع المودل (الافتراضي `https://moodle.alazhar.edu.ps`) |
| `MOODLE_USERNAME` / `MOODLE_PASSWORD` | بيانات حسابك في المودل (سري) |
| `MOODLE_SESSION` | *(اختياري)* قيمة كوكي `MoodleSession` للبدء بها مباشرة |
| `MOODLE_TIMEZONE` | المنطقة الزمنية (الافتراضي `Asia/Gaza`) |
| `MCP_SECRET` | مفتاح سري (16+ حرفاً) لحماية الرابط عند النشر السحابي |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | *(اختياري)* إشعارات بوت تليجرام |
| `NTFY_TOPIC` | *(اختياري)* اسم قناة الإشعارات السرية في `ntfy` |
| `WHATSAPP_PHONE` / `CALLMEBOT_APIKEY` | *(اختياري)* إشعارات واتساب عبر CallMeBot |
| `WATCH_INTERVAL_MIN` | مدة الفحص بالدقائق (الحد الأدنى 60) |
| `MOODLE_QUIET_HOURS` | ساعات إيقاف المراقب ليلاً (الافتراضي `0-6`) |
| `HOST` / `PORT` | عنوان ومنفذ التشغيل (محلياً `127.0.0.1:8765` عبر `start.bat`) |

يعتمد على [moodle-student-mcp](https://github.com/Ilya-Grigoryev/moodle-student-mcp) (MIT).
