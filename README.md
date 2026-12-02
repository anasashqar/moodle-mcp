# moodle-mcp — مساعد ومراقب المودل

يربط حسابك في **Moodle** بـ **Claude** ويرسل لجوالك إشعاراً بالجديد. يدخل الموقع بجلسة ويب عادية، فلا يحتاج توكن ولا خدمات الويب.

> استخدمه على حسابك فقط، وراجع تعليمات جامعتك بخصوص الوصول الآلي.

## التشغيل على جهازك
1. ثبّت المكتبة: `uv tool install git+https://github.com/Ilya-Grigoryev/moodle-student-mcp` (أو `pip install -r requirements.txt`).
2. انسخ `.env.example` إلى `.env` وضع رابط المودل في `MOODLE_URL`.
3. شغّل `start.bat`، ثم أدخل حسابك في الصفحة التي تُفتح.

## التشغيل عن بعد (Render)
1. من Render: **New → Blueprint** واختر المستودع (`render.yaml` جاهز).
2. أدخل الأسرار: `MOODLE_URL`، `MOODLE_USERNAME`، `MOODLE_PASSWORD`، `MCP_SECRET` (16 حرفاً على الأقل)، `NTFY_TOPIC`.
3. الصفحة: `https://<host>/<MCP_SECRET>/ui` ورابط Claude: `https://<host>/<MCP_SECRET>/mcp`
4. الخطة المجانية تنام بعد 15 دقيقة بلا زيارات: أضف `https://<host>/health` في [cron-job.org](https://cron-job.org) كل 10 دقائق.

## ما يقدّمه
المساقات ومحتواها، المواعيد والتقويم، الملفات، العلامات، الواجبات، الإشعارات والرسائل، ومراقب يفحص كل ساعة (ويتوقف 12–6 ليلاً).
مراجعة أسئلة الاختبارات غير متاحة بهذه الطريقة. فتح ملف أو نشاط يُسجَّل في المودل كأنك فتحته.

## الإعدادات
| المتغير | الوظيفة |
|---|---|
| `MOODLE_URL` | رابط المودل |
| `MOODLE_USERNAME` / `MOODLE_PASSWORD` | حسابك (سر) |
| `MCP_SECRET` | مفتاح الرابط الخاص |
| `NTFY_TOPIC` | قناة الإشعارات السرية في `ntfy` |
| `WATCH_INTERVAL_MIN` | مدة الفحص (الحد الأدنى 60) |
| `MOODLE_QUIET_HOURS` | ساعات التوقف (الافتراضي `0-6`) |
| `WHATSAPP_PHONE` / `CALLMEBOT_APIKEY` | اختياري |

يعتمد على [moodle-student-mcp](https://github.com/Ilya-Grigoryev/moodle-student-mcp) (MIT).
