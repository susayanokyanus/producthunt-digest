import json
import os
import re
from datetime import datetime, timedelta
from typing import Optional, Tuple
from html import escape as html_escape

import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv


PH_FEED_URL = "https://www.producthunt.com/feed"
PH_API_URL = "https://api.producthunt.com/v2/api/graphql"
# Opsiyonel: Product Hunt developer token. Varsa oy sayıları ve kategoriler resmi API'den gelir.
PH_TOKEN = (os.getenv("PRODUCTHUNT_TOKEN") or "").strip()
PH_LOOKBACK_DAYS = int(os.getenv("PH_LOOKBACK_DAYS", "5") or 5)  # API'de son kaç günün ürünlerine bakılır
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
AI_ENRICH_LIMIT = 5
GEMINI_DEBUG = os.getenv("GEMINI_DEBUG", "").strip() in {"1", "true", "True", "yes", "YES"}
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-latest").strip() or "gemini-flash-latest"
# 404 durumunda sırayla denenecek modeller (eski 1.5 modelleri kapatıldı)
GEMINI_FALLBACK_MODELS = ["gemini-flash-latest", "gemini-2.5-flash", "gemini-2.5-flash-lite"]
GEMINI_TIMEOUT_S = int(os.getenv("GEMINI_TIMEOUT_S", "60") or 60)  # tek istek için bekleme süresi
GEMINI_BUDGET_S = int(os.getenv("GEMINI_BUDGET_S", "360") or 360)  # bir çalıştırmada Gemini'ye ayrılan toplam süre
GEMINI_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
DIGEST_SIZE = 5  # Telegram'a gönderilecek ürün sayısı
CANDIDATE_LIMIT = 30  # Product Hunt'tan değerlendirilecek aday sayısı
SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen_products.json")
SEEN_TTL_DAYS = int(os.getenv("SEEN_TTL_DAYS", "90") or 90)  # bu süre içinde gönderilen ürün tekrar gelmez
PROFILE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "profile.txt")
DRY_RUN = os.getenv("DRY_RUN", "").strip() in {"1", "true", "True", "yes", "YES"}

# Çalışma sırasında oluşan uyarılar; sonda Telegram'a tek mesaj olarak gider.
WARNINGS: list[str] = []


def _warn(msg: str) -> None:
    print(f"[UYARI] {msg}")
    if msg not in WARNINGS:
        WARNINGS.append(msg)
TELEGRAM_MESSAGE_LIMIT = 3900  # Telegram 4096; biraz pay bırakalım
AI_TEXT_MAX_CHARS_PER_REPO = 3000  # tek ürün mesajı çok uzamasın


def _truncate_nicely(text: str, max_chars: int) -> str:
    """
    Metni mümkünse cümle sonundan kırpar; yoksa satır sonu/boşlukla keser.
    """
    text = (text or "").strip()
    if len(text) <= max_chars:
        return text

    head = text[:max_chars].rstrip()
    # Önce cümle sonunu ara
    last_sentence = max(head.rfind(". "), head.rfind("! "), head.rfind("? "))
    if last_sentence > int(max_chars * 0.55):
        return head[: last_sentence + 1].rstrip() + "\n• (Devamı için repoya göz at.)"

    # Sonra çift newline/tek newline/boşluk
    for sep in ["\n\n", "\n", " "]:
        cut = head.rfind(sep)
        if cut > int(max_chars * 0.6):
            return head[:cut].rstrip() + "\n• (Devamı için repoya göz at.)"

    return head.rstrip() + "\n• (Devamı için repoya göz at.)"


def _escape(text: str) -> str:
    """
    Telegram HTML parse_mode için güvenli hale getir.
    """
    return html_escape(text or "", quote=False)


def load_config() -> Tuple[str, str, Optional[str]]:
    """
    Ortam değişkenlerinden Telegram yapılandırmasını yükler.
    Gerekli: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
    Opsiyonel: GEMINI_API_KEY
    """
    load_dotenv()

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    gemini_api_key = os.getenv("GEMINI_API_KEY")

    if not bot_token or not chat_id:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID ortam değişkenlerini ayarlayın."
        )

    # Yaygın kurulum hatası: .env içinde placeholder bırakmak veya shell'de eski değerler
    if "BURAYA_BOT_TOKEN" in bot_token or bot_token.strip() == "":
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN placeholder görünüyor. `.env` içine BotFather'dan aldığınız gerçek token'ı yazın."
        )
    if "BURAYA_CHAT_ID" in chat_id or chat_id.strip() == "":
        raise RuntimeError(
            "TELEGRAM_CHAT_ID placeholder görünüyor. `getUpdates` içindeki chat.id değerini yazın."
        )

    return bot_token, chat_id, gemini_api_key


_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0 Safari/537.36"
    )
}


def _html_to_text(html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html or "")
    text = (
        text.replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")
        .replace("&lt;", "<").replace("&gt;", ">").replace("&nbsp;", " ")
    )
    return re.sub(r"\s+", " ", text).strip()


def fetch_products_api(token: str, limit: int = CANDIDATE_LIMIT) -> list[dict]:
    """
    Resmi Product Hunt GraphQL API'si: son PH_LOOKBACK_DAYS gündeki ürünleri oy sayısına göre getirir.
    Token: https://www.producthunt.com/v2/oauth/applications -> "Create Token" (developer token).
    """
    since = (datetime.utcnow() - timedelta(days=PH_LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = """
    query($first: Int!, $after: DateTime!) {
      posts(first: $first, order: VOTES, postedAfter: $after) {
        edges { node {
          name tagline description url website votesCount commentsCount createdAt
          topics(first: 3) { edges { node { name } } }
        } }
      }
    }"""
    resp = requests.post(
        PH_API_URL,
        json={"query": query, "variables": {"first": limit, "after": since}},
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", **_HTTP_HEADERS},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("errors"):
        raise ValueError(f"Product Hunt API hatası: {str(data['errors'])[:200]}")

    products: list[dict] = []
    for edge in data["data"]["posts"]["edges"]:
        n = edge["node"]
        topics = [t["node"]["name"] for t in (n.get("topics") or {}).get("edges", [])]
        products.append(
            {
                "full_name": (n.get("name") or "").strip(),
                "url": n.get("url") or "",
                "website": n.get("website") or "",
                "description": (n.get("tagline") or "").strip(),
                "long_description": (n.get("description") or "").strip(),
                "language": ", ".join(topics),
                "stars_today": int(n.get("votesCount") or 0),
                "comments": int(n.get("commentsCount") or 0),
            }
        )
    return [p for p in products if p["full_name"]]


def fetch_products_feed(limit: int = CANDIDATE_LIMIT) -> list[dict]:
    """
    Token gerektirmeyen yedek kaynak: Product Hunt'ın resmi Atom beslemesi (öne çıkan ürünler).
    Oy sayısı ve kategori içermez.
    """
    resp = requests.get(PH_FEED_URL, headers=_HTTP_HEADERS, timeout=20)
    resp.raise_for_status()
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(resp.content)

    products: list[dict] = []
    for entry in root.findall("a:entry", ns)[:limit]:
        name = (entry.findtext("a:title", default="", namespaces=ns) or "").strip()
        link_el = entry.find("a:link[@rel='alternate']", ns)
        url = (link_el.get("href") if link_el is not None else "") or ""
        content_html = entry.findtext("a:content", default="", namespaces=ns) or ""
        # İlk <p> ürünün kısa sloganı; sonraki paragraf yalnızca Discussion | Link bağlantıları
        first_p = re.search(r"<p>([\s\S]*?)</p>", content_html)
        tagline = _html_to_text(first_p.group(1) if first_p else content_html)
        if not name:
            continue
        products.append(
            {
                "full_name": name,
                "url": url,
                "website": "",
                "description": tagline,
                "long_description": "",
                "language": "",
                "stars_today": 0,
                "comments": 0,
            }
        )
    return products


def fetch_products(limit: int = CANDIDATE_LIMIT) -> list[dict]:
    """Token varsa API'yi, yoksa (veya API hata verirse) Atom beslemesini kullanır."""
    if PH_TOKEN:
        try:
            products = fetch_products_api(PH_TOKEN, limit)
            if products:
                print(f"[BILGI] Kaynak: Product Hunt API ({len(products)} ürün)")
                return products
            _warn("Product Hunt API boş liste döndürdü; Atom beslemesi kullanıldı.")
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            _warn(f"Product Hunt API kullanılamadı, Atom beslemesine geçildi: {_short_error(e)}")
    products = fetch_products_feed(limit)
    print(f"[BILGI] Kaynak: Product Hunt Atom beslemesi ({len(products)} ürün)")
    return products


def _clean_llm_text(text: str) -> str:
    text = (text or "").strip()
    # Gemini bazen kod bloğu veya başlık döndürebiliyor; Telegram mesajına uygun sadeleştirelim.
    text = re.sub(r"```[\s\S]*?```", "", text).strip()
    # Basit markdown vurgularını temizle
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)
    text = re.sub(r"\*(.*?)\*", r"\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def _split_sentences(text: str) -> list[str]:
    """
    Basit cümle bölücü: . ! ? sonrası böl.
    """
    t = (text or "").strip()
    if not t:
        return []
    parts = re.split(r"(?<=[.!?])\s+", t)
    return [p.strip() for p in parts if p.strip()]


def _parse_gemini_output(text: str) -> tuple[Optional[str], list[str]]:
    """
    Gemini çıktısından 'Özet' ve 'Fikirler' kısmını ayrıştırır.
    """
    t = (text or "").strip()
    if not t:
        return None, []

    # Özet kısmı: "Özet:" sonrası, "Fikirler:" öncesi
    summary = None
    if "Özet:" in t:
        after = t.split("Özet:", 1)[1]
        if "Fikirler:" in after:
            summary = after.split("Fikirler:", 1)[0].strip()
        else:
            summary = after.strip()

    # Fikirler: • ile başlayan satırlar
    bullets: list[str] = []
    for ln in t.splitlines():
        ln = ln.strip()
        if ln.startswith("•"):
            bullets.append(re.sub(r"^•\s*", "", ln).strip())

    return summary, bullets


def _normalize_summary(summary: str) -> Optional[str]:
    """
    Özet 3-4 cümle olacak şekilde normalize eder.
    """
    sentences = _split_sentences(summary)
    if len(sentences) < 3:
        return None
    sentences = sentences[:4]
    merged = " ".join(sentences).strip()
    return merged if merged else None


def _normalize_bullets(bullets: list[str], target: int = 4, max_chars: int = 180) -> list[str]:
    """
    Her fikri tek cümleye indirger, yarım kalmayı engeller ve tam target kadar döndürür.
    """
    cleaned: list[str] = []
    for b in bullets:
        sents = _split_sentences(b)
        one = sents[0] if sents else b.strip()
        one = one.strip()
        if not one:
            continue
        if len(one) > max_chars:
            one = one[:max_chars].rsplit(" ", 1)[0].rstrip()
        if one and one[-1] not in ".!?":
            one += "."
        cleaned.append(one)
        if len(cleaned) >= target:
            break

    return cleaned


def _gemini_generate_content(
    api_key: str,
    model: str,
    prompt: str,
    timeout_s: int,
    max_tokens: int = 1400,
    json_mode: bool = False,
) -> str:
    """
    Gemini REST çağrısı. API key query param yerine header ile gönderilir.
    """
    url = f"{GEMINI_API_BASE}/{model}:generateContent"
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": max_tokens,
        },
    }
    if json_mode:
        payload["generationConfig"]["responseMimeType"] = "application/json"
    resp = requests.post(url, json=payload, headers=headers, timeout=timeout_s)
    resp.raise_for_status()
    data = resp.json()
    return (
        data.get("candidates", [{}])[0]
        .get("content", {})
        .get("parts", [{}])[0]
        .get("text", "")
    )


class GeminiUnavailable(requests.RequestException):
    """Gemini bu çalıştırmada devre dışı bırakıldı (süre bütçesi doldu veya art arda başarısız)."""


_GEMINI_STATE = {"started": None, "fails": 0, "disabled": False, "good_model": None}


def _disable_gemini(reason: str) -> None:
    if not _GEMINI_STATE["disabled"]:
        _GEMINI_STATE["disabled"] = True
        _warn(f"Gemini bu çalıştırmada kapatıldı ({reason}); kalan ürünler AI özeti olmadan gönderildi.")


def _gemini_call(api_key: str, prompt: str, max_tokens: int = 1400, json_mode: bool = False) -> str:
    """
    Gemini'yi model yedekleriyle çağırır.
    - 404 (model yok), 429/5xx (yoğunluk) ve zaman aşımında sıradaki modele geçer.
    - Toplam süre bütçesi aşılırsa ya da art arda 2 çağrı tamamen başarısız olursa
      Gemini'yi bu çalıştırma için kapatır; böylece workflow uzayıp zaman aşımına düşmez.
    """
    import time

    if _GEMINI_STATE["disabled"]:
        raise GeminiUnavailable("Gemini devre dışı")
    if _GEMINI_STATE["started"] is None:
        _GEMINI_STATE["started"] = time.monotonic()

    models: list[str] = []
    for m in [_GEMINI_STATE["good_model"], GEMINI_MODEL, *GEMINI_FALLBACK_MODELS]:
        if m and m not in models:
            models.append(m)

    last_err: Optional[Exception] = None
    for model in models:
        remaining = GEMINI_BUDGET_S - (time.monotonic() - _GEMINI_STATE["started"])
        if remaining < 10:
            _disable_gemini("süre bütçesi doldu")
            raise GeminiUnavailable("Gemini süre bütçesi doldu")
        try:
            text = _gemini_generate_content(
                api_key, model, prompt, int(min(GEMINI_TIMEOUT_S, remaining)),
                max_tokens=max_tokens, json_mode=json_mode,
            )
            _GEMINI_STATE["fails"] = 0
            if model != _GEMINI_STATE["good_model"]:
                print(f"[BILGI] Gemini modeli: {model}")
            _GEMINI_STATE["good_model"] = model
            return text
        except requests.HTTPError as e:
            status = getattr(e.response, "status_code", None)
            print(f"[BILGI] Gemini {model} HTTP {status}, sıradaki model deneniyor")
            last_err = e
            if status == 404 or status in GEMINI_RETRYABLE_STATUS:
                time.sleep(2)
                continue
            # 400/401/403: anahtar veya istek hatası, diğer modeller de çözmez
            _disable_gemini(f"HTTP {status}; GEMINI_API_KEY'i kontrol et")
            raise GeminiUnavailable(f"Gemini HTTP {status}") from e
        except (requests.Timeout, requests.ConnectionError) as e:
            print(f"[BILGI] Gemini {model} {type(e).__name__}, sıradaki model deneniyor")
            last_err = e
            continue

    _GEMINI_STATE["fails"] += 1
    if _GEMINI_STATE["fails"] >= 2:
        _disable_gemini("art arda yanıt alınamadı")
    raise last_err or GeminiUnavailable("Gemini yanıt vermedi")


def gemini_use_cases(
    api_key: str,
    repo: dict,
    readme_excerpt: str,
    timeout_s: int = 35,
    profile: str = "",
) -> str:
    """
    Ürün sloganı + açıklamasını Gemini'ye gönderip
    'bu benim ne işime yarar?' odaklı kullanım alanları üretir.
    """
    name = repo.get("full_name", "")
    desc = repo.get("description", "")
    lang = repo.get("language", "")
    profile_block = (
        "Kullanıcı profili (fikirleri ve özeti bu kişinin ilgi alanlarına göre kişiselleştir):\n"
        f"{profile}\n\n"
        if profile
        else ""
    )

    def is_good(text: str) -> bool:
        summary_raw, bullets_raw = _parse_gemini_output(text)
        if not summary_raw:
            return False
        summary_norm = _normalize_summary(summary_raw)
        bullets_norm = _normalize_bullets(bullets_raw, target=4)
        return bool(summary_norm) and len(bullets_norm) == 4

    def fallback_ideas() -> str:
        """
        Gemini hiç istenen formatta dönmezse, mesajın 'Fikirler' kısmı boş kalmasın diye
        kural-tabanlı tahminlerden 4 kısa fikir üret.
        """
        base = guess_use_cases(repo)
        # 4'e tamamla (aynı olmasın diye basit çeşitlilik)
        expanded: list[str] = []
        for uc in base:
            expanded.append(f"• {uc} için küçük bir PoC/prototip çıkarıp kendi ihtiyacına uyarlayabilirsin.")
            if len(expanded) >= 4:
                break
        while len(expanded) < 4:
            expanded.append("• Ürünü ücretsiz planıyla deneyip kendi iş akışına nasıl oturduğunu test edebilirsin.")

        return (
            "Özet: Bu ürün için yapay zeka çıktısı beklenen formatta üretilemedi; aşağıda hızlı kullanım fikirleri var.\n"
            "Fikirler:\n" + "\n".join(expanded[:4])
        )

    prompt = (
        "Aşağıdaki Product Hunt ürününü değerlendir.\n"
        "Amacım: 'Bu benim ne işime yarar?' sorusuna düşünülmüş ve yaratıcı cevaplar.\n\n"
        "Kurallar:\n"
        "- Türkçe yaz.\n"
        "- Pazarlama dili kullanma; somut kullanım senaryosu yaz.\n"
        "- Belirsizsen varsayımını açıkça belirt.\n"
        "- Markdown kullanma.\n\n"
        "Çıktı formatı (aynen uygula):\n"
        "1) 'Özet:' ile başlayan TEK bir paragraf yaz (3-4 cümle).\n"
        "2) 'Fikirler:' satırından sonra EN FAZLA 4 maddelik liste ver; her satır '• ' ile başlasın ve 1 cümle olsun.\n"
        "3) 'Fikirler' bölümünü ASLA atlama.\n\n"
        f"{profile_block}"
        f"Ürün adı: {name}\n"
        f"Kategoriler: {lang or '-'}\n"
        f"Slogan: {desc}\n\n"
        "Ürün açıklaması (boş olabilir):\n"
        f"{readme_excerpt}\n"
    )

    try:
        text = _clean_llm_text(_gemini_call(api_key, prompt))
    except GeminiUnavailable:
        return ""  # zaten tek bir uyarıyla bildirildi
    except (requests.RequestException, ValueError, KeyError, IndexError) as e:
        _warn(f"Gemini çağrısı başarısız ({name}): {_short_error(e)}")
        return ""

    if not text:
        return ""

    text = text.strip()
    if is_good(text):
        summary_raw, bullets_raw = _parse_gemini_output(text)
        summary_norm = _normalize_summary(summary_raw or "")
        bullets_norm = _normalize_bullets(bullets_raw, target=4)
        if summary_norm and len(bullets_norm) == 4:
            return "Özet: " + summary_norm + "\nFikirler:\n" + "\n".join(f"• {b}" for b in bullets_norm)

    # Çıktı eksik geldiyse 2 kez daha, daha sıkı formatla yeniden dene.
    retry_prompt = (
        "Önceki yanıt eksik/format dışı geldi. Lütfen TAM ve belirtilen formatta tekrar yaz.\n"
        "Sadece aşağıdaki formatı kullan:\n"
        "Özet: <tek paragraf, 3-4 cümle>\n"
        "Fikirler:\n"
        "• <madde 1>\n"
        "• <madde 2>\n"
        "• <madde 3>\n"
        "• <madde 4>\n"
        "(En fazla 4 madde. 'Fikirler' olmadan bitirme.)\n\n"
        f"{profile_block}"
        f"Ürün adı: {name}\n"
        f"Kategoriler: {lang or '-'}\n"
        f"Slogan: {desc}\n\n"
        "Ürün açıklaması (boş olabilir):\n"
        f"{readme_excerpt}\n"
    )

    try:
        for _ in range(2):
            text2 = _clean_llm_text(_gemini_call(api_key, retry_prompt)).strip()
            if is_good(text2):
                summary_raw, bullets_raw = _parse_gemini_output(text2)
                summary_norm = _normalize_summary(summary_raw or "")
                bullets_norm = _normalize_bullets(bullets_raw, target=4)
                if summary_norm and len(bullets_norm) == 4:
                    return "Özet: " + summary_norm + "\nFikirler:\n" + "\n".join(
                        f"• {b}" for b in bullets_norm
                    )
    except GeminiUnavailable:
        return ""
    except (requests.RequestException, ValueError, KeyError, IndexError) as e:
        _warn(f"Gemini tekrar denemesi başarısız ({name}): {_short_error(e)}")

    # Yine kötü geldiyse: Fikirler olmadan asla bitirme => fallback üret
    _warn(f"Gemini beklenen formatta yanıt vermedi, yedek fikirler kullanıldı: {name}")
    return fallback_ideas()


def _short_error(e: Exception) -> str:
    """Hata mesajını kısa ve sırsız hale getirir (URL/anahtar sızmasın)."""
    status = getattr(getattr(e, "response", None), "status_code", None)
    text = f"{type(e).__name__}" + (f" (HTTP {status})" if status else "")
    return text


def load_profile() -> str:
    """
    İlgi profili: önce INTEREST_PROFILE ortam değişkeni, yoksa profile.txt.
    '#' ile başlayan satırlar yorum sayılır.
    """
    env_profile = (os.getenv("INTEREST_PROFILE") or "").strip()
    if env_profile:
        return env_profile
    try:
        with open(PROFILE_FILE, encoding="utf-8") as f:
            lines = [ln.rstrip() for ln in f if not ln.lstrip().startswith("#")]
        return "\n".join(lines).strip()
    except FileNotFoundError:
        return ""


def load_seen() -> dict[str, str]:
    """Daha önce gönderilen repoları {full_name: 'YYYY-MM-DD'} olarak yükler."""
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as e:
        _warn(f"seen_repos.json okunamadı, sıfırdan başlanıyor: {_short_error(e)}")
        return {}


def save_seen(seen: dict[str, str], sent: list[dict]) -> None:
    """Gönderilenleri ekler, SEEN_TTL_DAYS'ten eski kayıtları temizler ve dosyaya yazar."""
    today = datetime.now().date()
    for repo in sent:
        seen[repo["full_name"].lower()] = today.isoformat()
    cutoff = today - timedelta(days=SEEN_TTL_DAYS)
    pruned = {}
    for name, day in seen.items():
        try:
            if datetime.fromisoformat(day).date() >= cutoff:
                pruned[name] = day
        except ValueError:
            continue
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(pruned.items())), f, ensure_ascii=False, indent=2)
        f.write("\n")


def filter_unseen(repos: list[dict], seen: dict[str, str]) -> list[dict]:
    return [r for r in repos if r["full_name"].lower() not in seen]


def _extract_json(text: str):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\[[\s\S]*\]", text)
        if m:
            return json.loads(m.group(0))
        raise


def rank_by_profile(api_key: str, repos: list[dict], profile: str, limit: int = DIGEST_SIZE) -> list[dict]:
    """
    Adayları tek bir Gemini çağrısıyla profile göre 1-10 puanlar ve en uygun `limit` tanesini döndürür.
    Başarısız olursa Product Hunt sırasını korur.
    """
    if len(repos) <= 0:
        return []
    lines = []
    for i, r in enumerate(repos, start=1):
        lines.append(
            f"{i}. {r['full_name']} | kategori: {r.get('language') or '-'} | "
            f"{r.get('stars_today') or 0} oy | {r.get('description') or '-'}"
        )
    prompt = (
        "Aşağıdaki kullanıcı profiline göre Product Hunt ürünlerini puanla.\n\n"
        f"Kullanıcı profili:\n{profile}\n\n"
        "Ürünler:\n" + "\n".join(lines) + "\n\n"
        "Her proje için 1-10 arası 'score' ver (10 = bu kişi için çok faydalı) ve Türkçe, tek cümlelik, "
        "en fazla 120 karakterlik 'reason' yaz.\n"
        "Sadece JSON dizi döndür, başka metin yazma. Biçim:\n"
        '[{"repo": "<ürün adı, listedeki gibi>", "score": 8, "reason": "..."}]'
    )
    try:
        data = _extract_json(_gemini_call(api_key, prompt, max_tokens=4000, json_mode=True))
        scores: dict[str, tuple[int, str]] = {}
        for item in data:
            name = str(item.get("repo", "")).strip().lower()
            try:
                score = int(round(float(item.get("score", 0))))
            except (TypeError, ValueError):
                score = 0
            scores[name] = (max(0, min(10, score)), str(item.get("reason", "")).strip())
        if not scores:
            raise ValueError("boş puan listesi")
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as e:
        _warn(f"Profil puanlaması başarısız, Product Hunt sırası kullanıldı: {_short_error(e)}")
        return repos[:limit]

    ranked = []
    for idx, r in enumerate(repos):
        score, reason = scores.get(r["full_name"].lower(), (0, ""))
        ranked.append((-score, idx, {**r, "score": score, "reason": reason}))
    ranked.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in ranked[:limit]]


def translate_descriptions(api_key: str, repos: list[dict]) -> None:
    """
    Seçilen ürünlerin İngilizce sloganlarını tek bir Gemini çağrısıyla Türkçeye çevirir.
    Sonuç repo["description_tr"] alanına yazılır; başarısız olursa orijinal açıklama kalır.
    """
    items = [r for r in repos if (r.get("description") or "").strip()]
    if not items:
        return
    lines = [f'{i}. {r["description"]}' for i, r in enumerate(items, start=1)]
    prompt = (
        "Aşağıdaki Product Hunt ürün sloganlarını doğal ve akıcı Türkçeye çevir.\n"
        "- Proje, ürün ve teknoloji adlarını (ör. LLM, API, Docker) çevirme.\n"
        "- Emojileri koru, anlam ekleme veya çıkarma.\n"
        "- Zaten Türkçe olanı aynen bırak.\n"
        "Sadece JSON dizi döndür, sırayı koru. Biçim: "
        '[{"i": 1, "tr": "..."}]\n\n' + "\n".join(lines)
    )
    try:
        data = _extract_json(_gemini_call(api_key, prompt, max_tokens=2000, json_mode=True))
        by_index = {int(d.get("i")): str(d.get("tr", "")).strip() for d in data}
    except GeminiUnavailable:
        return
    except (requests.RequestException, ValueError, TypeError, AttributeError) as e:
        _warn(f"Açıklamalar Türkçeye çevrilemedi, orijinalleri kullanıldı: {_short_error(e)}")
        return
    for i, repo in enumerate(items, start=1):
        if by_index.get(i):
            repo["description_tr"] = by_index[i]


def guess_use_cases(repo: dict) -> list[str]:
    """Gemini yoksa slogan ve kategorilere göre kaba kullanım alanı tahmini."""
    text = f"{repo.get('description') or ''} {repo.get('language') or ''}".lower()
    rules = [
        (["ai", "agent", "llm", "gpt", "chat"], "Yapay zeka ile işleri otomatikleştirme"),
        (["productivity", "notes", "calendar", "task", "workflow"], "Günlük verimlilik ve iş akışı"),
        (["developer", "api", "code", "github", "sdk"], "Yazılım geliştirme ve geliştirici araçları"),
        (["finance", "invest", "stock", "crypto", "money", "budget", "credit", "bank", "card"], "Finans, yatırım ve bütçe takibi"),
        (["marketing", "seo", "social", "growth", "email"], "Pazarlama ve büyüme"),
        (["design", "figma", "image", "video", "photo"], "Tasarım ve içerik üretimi"),
        (["data", "analytics", "dashboard", "sql"], "Veri analizi ve raporlama"),
        (["mac", "ios", "iphone", "android", "chrome extension"], "Kişisel cihaz ve tarayıcı araçları"),
    ]
    def has(k: str) -> bool:
        return re.search(rf"\b{re.escape(k)}", text) is not None

    use_cases = [label for keys, label in rules if any(has(k) for k in keys)]
    return use_cases or ["Genel amaçlı ürün (detay için ürün sayfasına bak)"]


def _build_repo_message(idx: int, repo: dict, gemini_api_key: Optional[str], profile: str = "") -> str:
    use_cases = guess_use_cases(repo)

    full_name = repo.get("full_name", "")
    language = repo.get("language") or ""
    description = repo.get("description_tr") or repo.get("description") or ""
    stars_today = repo.get("stars_today") or 0
    url = repo.get("url") or ""

    ai_text = ""
    if gemini_api_key and idx <= AI_ENRICH_LIMIT:
        ai_text = gemini_use_cases(gemini_api_key, repo, repo.get("long_description") or "", profile=profile)

    parts: list[str] = []
    title = f"<b>{idx}. {_escape(full_name)}</b>"
    if language:
        title += f"  <i>({_escape(language)})</i>"
    parts.append(title)

    if description:
        parts.append(f"<b>Slogan</b>\n{_escape(description)}")

    if stars_today:
        stats = f"{stars_today} oy"
        if repo.get("comments"):
            stats += f" · {repo['comments']} yorum"
        parts.append(f"<b>Product Hunt</b>\n{_escape(stats)}")

    if repo.get("score"):
        fit = f"{repo['score']}/10"
        if repo.get("reason"):
            fit += f" — {repo['reason']}"
        parts.append(f"<b>Sana uygunluk</b>\n{_escape(fit)}")

    if ai_text:
        ai_text = _truncate_nicely(ai_text, AI_TEXT_MAX_CHARS_PER_REPO)
        summary_raw, bullets_raw = _parse_gemini_output(ai_text)
        summary_norm = _normalize_summary(summary_raw or "") if summary_raw else None
        bullets_norm = _normalize_bullets(bullets_raw, target=4)

        if summary_norm:
            section_lines = [f"<b>Özet</b>\n{_escape(summary_norm)}"]
        else:
            # Özet parse edilemezse ham metni güvenli şekilde koy
            section_lines = [f"<b>Özet</b>\n{_escape(ai_text.splitlines()[0])}"]

        # Fikirler her koşulda gösterilsin
        section_lines.append("<b>Fikirler</b>")
        if bullets_norm:
            section_lines.extend([f"• {_escape(b)}" for b in bullets_norm])
        else:
            # En kötü ihtimalle kural-tabanlı fikirler üret
            for uc in (use_cases or ["Genel amaçlı kullanım"]):
                section_lines.append(f"• {_escape(uc)} için küçük bir PoC/prototip çıkarabilirsin.")
                if len(section_lines) >= 1 + 1 + 4:
                    break

        parts.append("\n".join(section_lines))
    else:
        # AI yoksa: kısa, düzenli alan tahminleri
        section_lines = ["<b>Bu benim ne işime yarar?</b>"]
        for uc in use_cases[:4]:
            section_lines.append(f"• {_escape(uc)}")
        parts.append("\n".join(section_lines))

    if url:
        parts.append(f"<b>Ürün sayfası</b>\n{_escape(url)}")
    website = repo.get("website") or ""
    if website and website != url:
        parts.append(f"<b>Web sitesi</b>\n{_escape(website)}")

    return "\n\n".join(parts).strip()


def build_messages(
    repos: list[dict],
    gemini_api_key: Optional[str],
    profile: str = "",
    personalized: bool = False,
) -> list[str]:
    today_str = datetime.now().strftime("%d.%m.%Y")
    scope = "Sana en uygun" if personalized else "Öne çıkanlardan"
    messages: list[str] = [
        f"<b>Product Hunt</b> — <i>{_escape(today_str)}</i>\n"
        f"{scope} <b>{len(repos)}</b> yeni ürün (daha önce gönderilenler hariç)."
    ]

    if not repos:
        messages.append("Bugün için daha önce gönderilmemiş ürün bulunamadı.")
        return messages

    for idx, repo in enumerate(repos, start=1):
        messages.append(_build_repo_message(idx, repo, gemini_api_key, profile))

    return messages


def _split_telegram_text(text: str, limit: int = TELEGRAM_MESSAGE_LIMIT) -> list[str]:
    """
    Telegram mesaj limiti için metni parçalar.
    Öncelik: boş satır, sonra satır sonu.
    """
    text = text.strip()
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining.strip())
            break

        candidate = remaining[:limit]
        cut = candidate.rfind("\n\n")
        if cut < 0:
            cut = candidate.rfind("\n")
        if cut < 0 or cut < int(limit * 0.6):
            cut = limit

        chunk = remaining[:cut].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut:].lstrip()

    return chunks


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> None:
    if DRY_RUN:
        print("----- [DRY_RUN] Telegram mesajı -----\n" + text + "\n")
        return
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    for part in _split_telegram_text(text):
        payload = {
            "chat_id": chat_id,
            "text": part,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        response = requests.post(url, data=payload, timeout=20)
        if not response.ok:
            # Telegram'ın açıklamasını göster (ör. "chat not found"); URL'de token olduğu için onu yazma.
            try:
                description = response.json().get("description", "")
            except ValueError:
                description = response.text[:200]
            raise RuntimeError(f"Telegram mesajı gönderilemedi (HTTP {response.status_code}): {description}")


def build_warning_message() -> Optional[str]:
    if not WARNINGS:
        return None
    items = WARNINGS[:10]
    extra = len(WARNINGS) - len(items)
    lines = ["<b>⚠️ Bot uyarıları</b>"] + [f"• {_escape(w)}" for w in items]
    if extra > 0:
        lines.append(f"• ... ve {extra} uyarı daha")
    return "\n".join(lines)


def run(bot_token: str, chat_id: str, gemini_api_key: Optional[str]) -> None:
    if not gemini_api_key:
        _warn("GEMINI_API_KEY tanımlı değil; özet, fikir ve kişiselleştirme kapalı.")

    candidates = fetch_products(CANDIDATE_LIMIT)
    if not candidates:
        _warn("Product Hunt'tan hiç ürün okunamadı; kaynak değişmiş olabilir.")

    seen = load_seen()
    fresh = filter_unseen(candidates, seen)
    print(f"[BILGI] {len(candidates)} aday, {len(fresh)} tanesi daha önce gönderilmemiş.")

    profile = load_profile()
    personalized = bool(gemini_api_key and profile and fresh)
    if personalized:
        selected = rank_by_profile(gemini_api_key, fresh, profile, limit=DIGEST_SIZE)
    else:
        selected = fresh[:DIGEST_SIZE]

    if gemini_api_key and selected:
        translate_descriptions(gemini_api_key, selected)

    for msg in build_messages(selected, gemini_api_key, profile, personalized):
        send_telegram_message(bot_token, chat_id, msg)

    if not DRY_RUN:
        save_seen(seen, selected)

    warning_msg = build_warning_message()
    if warning_msg:
        send_telegram_message(bot_token, chat_id, warning_msg)


def main() -> None:
    bot_token, chat_id, gemini_api_key = load_config()
    try:
        run(bot_token, chat_id, gemini_api_key)
    except Exception as e:
        # Beklenmeyen hata: Telegram'a haber ver, sonra workflow kırmızı görünsün diye tekrar fırlat.
        try:
            send_telegram_message(
                bot_token,
                chat_id,
                f"<b>❌ Product Hunt botu hata verdi</b>\n{_escape(_short_error(e))}: "
                f"{_escape(str(e).replace(bot_token, '***')[:300])}\nAyrıntı için GitHub Actions loguna bak.",
            )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()

