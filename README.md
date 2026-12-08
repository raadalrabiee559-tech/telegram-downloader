# Telegram Multi-Site Video Downloader Bot (v2.0)

بوت تلجرام سحابي آمن وسريع لتحميل الفيديو والصوت (MP3) من أكثر من **1000 موقع** (YouTube، TikTok، Instagram، Facebook، X، Reddit، Pinterest، Vimeo، SoundCloud وغيرها) باستخدام `yt-dlp` و`ffmpeg`.

## المميزات والتحسينات الأمنية (v2.0)
- **حماية SSRF صارمة:** فحص النطاقات وعناوين IP ومنع الروابط المحلية والداخلية.
- **تحكم دقيق بالجودات:** `1080p` الحقيقية (`height<=1080`) و`720p` و`480p` و`MP3 192kbps` مع سقف حجم `MAX_DOWNLOAD_MB`.
- **تقطيع ذكي بالحجم (VBR-Safe):** يقسم الفيديوهات وملفات الـ MP3 التي تتجاوز `48 MB` ويتحقق من حجم كل جزء قبل رفعه لتلجرام.
- **كاش SQLite WAL آمن لتعدد الخيوط** + **ذاكرة محدودة بـ TTL** (`TTLCache`) تمنع تسريب الذاكرة على Render.
- **دعم الكوكيز السحابية (`COOKIES_B64`)** + **`nodejs`** و**`curl_cffi`** داخل Docker للتوافق مع تحديثات يوتيوب والمواقع المحمية.
- **أوامر إدارة محمية:** `/stats` و`/update` محصورة على معرّفات `ADMIN_IDS` فقط.

## النشر على Render (Docker)
1. أضف المتغيرات التالية في **Environment Variables** على Render (راجع `.env.example`):
   - `BOT_TOKEN`: توكن البوت من `@BotFather`.
   - `ADMIN_IDS`: معرّف حسابك الرقمي في تلجرام.
   - `COOKIES_B64` *(اختياري)*: ملف `cookies.txt` مرمّز بـ `base64 -w0 cookies.txt`.
2. اختر نوع الخدمة **Web Service (Docker)**؛ سيستجيب خادم الفحص الصحي على منفذ `PORT` تلقائياً.

## تشغيل الاختبارات محلياً
```bash
python3 -m unittest discover -s tests -v
```
