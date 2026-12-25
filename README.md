<div align="center">

# AC-Downloader Pro 🎓

**دانلودر و بازسازنده هوشمند کلاس‌های ضبط‌شده Adobe Connect**  
طراحی‌شده برای **سامانه LMS دانشگاه تبریز (`lms.tabrizu.ac.ir` / `online1`–`online4`)** و سازگار با تمام سرورهای Adobe Connect (نسخه‌های ۹ تا ۱۱.۲+)

[![Release](https://img.shields.io/github/v/release/arian13es/AC-Downloader-Pro?style=flat-square&color=1F7A50)](https://github.com/arian13es/AC-Downloader-Pro/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20Linux%20%7C%20macOS-blue?style=flat-square)](#نصب-و-راهاندازی)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](#اجرا-از-سورسکد-لینوکس--مک--توسعهدهندگان)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow?style=flat-square)](LICENSE)

</div>

---

## معرفی

**AC-Downloader Pro** به‌جای ضبط سنگین و زمان‌بر صفحه‌نمایش (Screen Recording)، استریم‌های خام کلاس را مستقیماً از سرور دریافت کرده و با تحلیل دقیق رویدادهای جلسه، **صدای استاد، اشتراک صفحه‌نمایش، وب‌کم و تک‌تک اسلایدهای PDF و پاورپوینت را با دقت میلی‌ثانیه همگام‌سازی** می‌کند و یک فایل **MP4** یا **MP3** به همراه فایل‌های اصلی ارائه (`PDF` / `PPTX`) به شما تحویل می‌دهد.

> **تغییرات کلیدی نسخه `v1.1.0`:**
> - پشتیبانی کامل از **سامانه جدید LMS دانشگاه تبریز (`lms.tabrizu.ac.ir` و سرورهای `online1` تا `online4` با Adobe Connect 11.2.0)**.
> - موتور بومی و پرسرعت **RTMPS (`flvplayeras3app`)** بدون نیاز به مرورگر یا اکستنشن برای سرورهایی که دانلود مستقیم HTTP را برای دانشجویان بسته‌اند.
> - پشتیبانی کامل از اسلایدهای پاورپوینت **`producer-hybrid`** (`Project.js` + `setPptLoaderSo`) و استخراج خودکار فایل اصلی `.pptx`.
> - اصلاح کامل همگام‌سازی صدا/تصویر (`setpts` + فریم خالی ابتدایی + FFmpeg `concat` demuxer)، لغو فوری FFmpeg و دانلود موازی استریم‌ها.

---

## ویژگی‌های کلیدی

| ویژگی | توضیح |
| :--- | :--- |
| **پشتیبانی از Adobe Connect 9 تا 11.2+** | تشخیص خودکار نوع سرور: مسیر پرسرعت **RTMPS (`flvplayeras3app`)** برای LMS جدید و مسیر **HTTP ZIP / Component** برای سرورهای قدیمی‌تر |
| **همگام‌سازی صفحه‌به‌صفحه اسلایدها** | استخراج دقیق زمان ورق‌زدن اسلایدها در هر دو فرمت **PDF** (`setPdfContentSo`) و **PowerPoint** (`setPptLoaderSo`) |
| **استخراج فایل‌های ارائه** | ذخیره خودکار فایل‌های اصلی **PDF** و **PPTX** آپلودشده توسط استاد در پوشه پیوست‌ها (`<id>_assets`) |
| **پردازش ۱۰۰٪ محلی و مستقل** | پس از دانلود، کل رندر ویدیو روی سیستم شما انجام می‌شود؛ در نسخه نصبی ویندوز `FFmpeg`، `FFprobe`، `swfrender` و `PyMuPDF` به‌صورت داخلی باندل شده‌اند |
| **رابط دسکتاپ + خط فرمان (CLI)** | رابط کاربری مدرن (WebView2 با fallback مرورگر) به‌همراه حالت حرفه‌ای `--cli` برای دانلود دسته‌ای (`--batch`) |
| **لغو فوری و پاک‌سازی خودکار** | توقف آنی دانلود و پروسه `ffmpeg.exe` در لحظه لغو و پاک‌سازی خودکار فایل‌های موقت پس از اتمام |

---

## راهنمای سریع استفاده

> راهنمای مصور و کامل فارسی را می‌توانید در [GUIDE_FA.md](GUIDE_FA.md) نیز مطالعه کنید.

### گام ۱ — کپی کردن لینک جلسه از سامانه LMS
1. وارد سامانه **LMS دانشگاه تبریز** (`lms.tabrizu.ac.ir`) شوید و روی لینک کلاس ضبط‌شده کلیک کنید.
2. پس از باز شدن صفحه ادوبی کانکت (روی سرورهایی مانند `online4.tabrizu.ac.ir`)، **آدرس کامل را از نوار آدرس مرورگر (Address Bar) کپی کنید**.

> ⚠️ **لینک باید شامل پارامتر `session=` باشد:**
> ```text
> https://online4.tabrizu.ac.ir/pXXXXXXXXXXX/?page=m&session=breezxxxxxxxxxxxxxxxx
> ```

![راهنمای کپی لینک](docs/url_guide_redacted.png)

### گام ۲ — استخراج در برنامه
1. برنامه **AC-Downloader Pro** را اجرا کنید.
2. لینک را در کادر **«لینک کلاس ضبط‌شده»** قرار دهید (`Ctrl+V` یا دکمه `PASTE` یا Drag & Drop).
3. فرمت خروجی (**MP4** یا **MP3**) و کیفیت (**1080p** یا **720p**) را انتخاب کنید.
4. روی **«شروع عملیات استخراج»** کلیک کنید (میانبرها: `Ctrl+Enter` برای شروع، `Esc` برای لغو).
5. پس از اتمام، فایل ویدیویی/صوتی و اسلایدهای استخراج‌شده در تب **«بایگانی»** و پوشه خروجی در دسترس هستند.

### محل ذخیره فایل‌های خروجی
- **نسخه نصبی ویندوز:** `Documents\AC-Downloader\`
- **اجرا از سورس‌کد:** پوشه `downloads/` در مسیر پروژه
- فایل‌های PDF / PPTX هر کلاس در پوشه `<meeting_id>_assets/` کنار ویدیو ذخیره می‌شوند.

---

## نصب و راه‌اندازی

### ویندوز (پیشنهادی — بدون نیاز به پیش‌نیاز)
آخرین نسخه نصبی ۶۴ بیتی را از صفحه [Releases](https://github.com/arian13es/AC-Downloader-Pro/releases/latest) دانلود و اجرا کنید:
- **`AC-Downloader-Setup-1.1.0-win64.exe`**
- نیازی به دسترسی Administrator ندارد و تمام ابزارهای لازم (`FFmpeg`، `FFprobe`، `swfrender`) داخل آن قرار دارند.

### اجرا از سورس‌کد (لینوکس / مک / توسعه‌دهندگان)

#### اوبونتو / دبیان (Linux)
```bash
# 1. نصب پیش‌نیازهای سیستمی
sudo apt update
sudo apt install -y python3-venv ffmpeg libgirepository1.0-dev gir1.2-gtk-3.0 gir1.2-webkit2-4.0

# 2. کلون پروژه و ساخت محیط مجازی
git clone https://github.com/arian13es/AC-Downloader-Pro.git
cd AC-Downloader-Pro
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. اجرا (رابط کاربری محلی)
python main.py
```

#### macOS
```bash
brew install ffmpeg python@3.11
git clone https://github.com/arian13es/AC-Downloader-Pro.git
cd AC-Downloader-Pro
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python main.py
```

---

## استفاده از حالت خط فرمان (CLI)

برای دانلود سریع، اسکریپت‌نویسی یا دانلود دسته‌ای چند جلسه پشت سر هم:

```bash
# دانلود تکی MP4 با کیفیت 1080p
python main.py --cli "https://online4.tabrizu.ac.ir/pXXXXXXXXXXX/?page=m&session=breez..."

# استخراج فقط صدا (MP3)
python main.py --cli "https://online4.tabrizu.ac.ir/pXXXXXXXXXXX/?page=m&session=breez..." -f mp3

# دانلود دسته‌ای از فایل متنی (هر خط یک لینک)
python main.py --cli -b urls.txt -r 1280x720 -l smart_pip -o ./my_classes

# مشاهده تمام گزینه‌ها
python main.py --cli --help
```

چیدمان‌های پشتیبانی‌شده (`-l` / `--layout`): `smart_pip`، `side_by_side`، `screenshare_only`، `camera_only`، `audio_only`.

---

## عیب‌یابی سریع

| خطا / وضعیت | علت و راه‌حل |
| :--- | :--- |
| **`Not Authorized` یا انقضای سشن** | توکن `session=` در لینک منقضی شده است. دوباره از داخل `lms.tabrizu.ac.ir` روی کلاس کلیک کنید و لینک تازه را کپی کنید. |
| **خطای اتصال TLS/Timeout روی پورت `2443`** | در سامانه جدید LMS، استریم‌ها از طریق پورت `2443` (RTMPS) ارسال می‌شوند. VPN یا فایروالی که پورت‌های غیر-۴۴۳ را مسدود کرده موقتاً غیرفعال کنید یا اینترنت دیگری را تست کنید. |
| **خروجی بدون تصویر (زمینه تیره)** | در کلاس‌هایی که نه اسلایدی بارگذاری شده و نه اشتراک صفحه‌ای انجام شده، برنامه صریحاً پیام اطلاع‌رسانی نمایش می‌دهد و صدای کلاس را روی زمینه تیره ذخیره می‌کند. |
| **محل لاگ خطاها** | نسخه نصبی ویندوز: `%LOCALAPPDATA%\AC-Downloader\temp\acdownloader.log` — اجرای سورس: `temp/acdownloader.log`. |

---

## معماری پروژه و تست‌ها

```text
AC-Downloader-Pro/
├── main.py                  # نقطه ورود (Web UI پیش‌فرض، --cli، --gui)
├── core/
│   ├── url_parser.py        # پارس و پاک‌سازی لینک‌های Adobe Connect / LMS
│   ├── session.py           # نشست HTTP/HTTPS استاندارد (با تنظیم ALPN)
│   ├── auth.py              # احراز هویت با Cookie / Session Token / POST API
│   ├── probe.py             # تشخیص خودکار ZIP / Component / RTMPS (AC 11.2+)
│   ├── rtmp_downloader.py   # کلاینت Pure-Python RTMPS/AMF0 (flvplayeras3app)
│   ├── downloader.py        # دانلود موازی HTTP + بازسازی PPTX producer-hybrid
│   ├── timeline_parser.py   # تحلیل تایم‌لاین و آفست‌های میلی‌ثانیه‌ای
│   ├── slide_timeline.py    # بازسازی زمان‌بندی اسلایدهای PDF و PowerPoint
│   ├── composer.py          # ترکیب FFmpeg (setpts، concat demuxer، چیدمان‌ها)
│   └── engine.py            # هماهنگ‌کننده کل پایپ‌لاین و لغو عملیات
├── ui/                      # رابط وب محلی (web_ui.py)، CLI (cli.py)، Tk GUI
├── utils/                   # FLV probe بومی، ابزارهای FFmpeg، پاک‌سازی و لاگر
├── installer/               # اسکریپت Inno Setup 6، آیکون، مانیفست و نسخه
└── tests/                   # مجموعه تست‌های واحد و رگرسیون (unittest)
```

اجرای مجموعه تست‌ها:
```bash
python -m unittest discover -s tests -v
```

---

## مجوز و سازنده

تحت مجوز **MIT** منتشر شده است — جزئیات در فایل [LICENSE](LICENSE).  
توسعه‌یافته توسط **آرین** ([GitHub @arian13es](https://github.com/arian13es) · [Telegram @arian13es](https://t.me/arian13es)) برای دانشجویان دانشگاه تبریز.
