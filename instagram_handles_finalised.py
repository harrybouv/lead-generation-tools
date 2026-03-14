import pandas as pd
import time
import tldextract
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import re
import html
from urllib.parse import urljoin, urlparse, unquote, quote_plus
from difflib import SequenceMatcher


# =========================================================
# CONFIG
# =========================================================

INPUT_CSV = "input_leads.csv"
OUTPUT_CSV = "instagram_matches_output.csv"

TEST_MODE = False
SKIPROWS = 1
NROWS = 20

MAX_WORKERS = 5
REQUEST_TIMEOUT = 12
VERBOSE = True

GOOGLE_SEARCH_ENABLED = True
MAX_INTERNAL_PAGES_TO_TRY = 6

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0.0.0 Safari/537.36"
)

HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "en-GB,en;q=0.9,en-US;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept": "*/*",
    "Connection": "keep-alive",
}

PERSONAL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com",
    "live.com", "aol.com", "icloud.com", "protonmail.com", "me.com", "mac.com",
    "btinternet.com", "btopenworld.com", "sky.com", "virginmedia.com", "talktalk.net",
    "hotmail.co.uk", "yahoo.co.uk", "outlook.co.uk", "live.co.uk"
}

RESERVED_INSTAGRAM_PATHS = {
    "p", "reel", "reels", "stories", "story", "explore", "accounts",
    "about", "developer", "developers", "directory", "challenge", "tv",
    "web", "api", "legal", "press", "privacy", "terms", "download",
    "emails", "sms", "push", "login", "oauth", "graphql"
}

COMMON_INTERNAL_PATHS = [
    "/",
    "/about",
    "/about-us",
    "/contact",
    "/contact-us",
    "/pages/contact",
]


# =========================================================
# UTIL
# =========================================================

def log(*args):
    if VERBOSE:
        print(*args)


def normalize_text(s):
    if s is None:
        return ""
    s = str(s).lower().strip()
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s


def tokenize_text(s):
    if s is None:
        return []
    s = str(s).lower()
    tokens = re.split(r"[^a-z0-9]+", s)
    return [t for t in tokens if t]


def similarity(a, b):
    a = normalize_text(a)
    b = normalize_text(b)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def safe_get(session, url, params=None, timeout=REQUEST_TIMEOUT):
    try:
        return session.get(url, params=params, headers=HEADERS, timeout=timeout, allow_redirects=True)
    except requests.RequestException:
        return None


def strip_www(domain):
    domain = (domain or "").strip().lower()
    if domain.startswith("www."):
        return domain[4:]
    return domain


def root_slug_from_root_domain(root_domain):
    if not root_domain:
        return ""
    return root_domain.split(".")[0].lower().strip()


def unique_preserve_order(items):
    seen = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


# =========================================================
# INPUT
# =========================================================

def find_email_column(df):
    candidates = ["Email Address", "email", "Email", "email_address", "EmailAddress"]
    for col in candidates:
        if col in df.columns:
            return col
    raise ValueError(f"No email column found. Columns available: {list(df.columns)}")


def load_input(path):
    if TEST_MODE and NROWS is not None:
        df = pd.read_csv(path, skiprows=SKIPROWS, nrows=NROWS)
    else:
        df = pd.read_csv(path, skiprows=SKIPROWS)

    email_col = find_email_column(df)
    if email_col != "email":
        df = df.rename(columns={email_col: "email"})

    df = df.dropna(subset=["email"]).copy()
    df = df[df["email"].apply(lambda x: isinstance(x, str))].copy()
    df["email"] = df["email"].str.lower().str.strip()
    df = df[df["email"] != ""].copy()
    df = df[df["email"].str.count("@") == 1].copy()
    df = df.drop_duplicates(subset=["email"]).copy()

    return df


def extract_company_fields(df):
    full_domains = []
    root_domains = []
    company_guesses = []

    for email in df["email"]:
        domain = email.split("@", 1)[1].strip().lower()
        ext = tldextract.extract(domain, include_psl_private_domains=True)

        full_domain = domain
        root_domain = ext.top_domain_under_public_suffix or domain
        company_guess = ext.domain or domain.split(".")[0]

        full_domains.append(full_domain)
        root_domains.append(root_domain)
        company_guesses.append(company_guess)

    df["full_domain"] = full_domains
    df["root_domain"] = root_domains
    df["company_guess"] = company_guesses
    df["type"] = df["root_domain"].apply(lambda d: "personal" if d in PERSONAL_DOMAINS else "business")


# =========================================================
# WEBSITE DISCOVERY
# =========================================================

def candidate_homepage_urls(root_domain):
    d = strip_www(root_domain)
    if not d:
        return []

    urls = [
        f"https://{d}",
        f"https://www.{d}",
        f"http://{d}",
        f"http://www.{d}",
    ]
    return unique_preserve_order(urls)


def extract_links(html_text):
    if not html_text:
        return []
    pattern = r'href=["\']([^"\']+)["\']'
    return re.findall(pattern, html_text, flags=re.I)


def extract_instagram_urls_from_text(text):
    if not text:
        return []

    text = html.unescape(text)
    decoded = unquote(text)
    combined = text + "\n" + decoded

    found = []

    patterns = [
        r'https?://(?:www\.)?instagram\.com/[A-Za-z0-9._/%?-]+',
        r'(?:www\.)?instagram\.com/[A-Za-z0-9._/%?-]+',
        r'instagram\.com/([A-Za-z0-9._]+)',
    ]

    for pattern in patterns:
        matches = re.findall(pattern, combined, flags=re.I)
        for match in matches:
            if isinstance(match, tuple):
                match = match[0]

            if pattern == r'instagram\.com/([A-Za-z0-9._]+)':
                url = f"https://www.instagram.com/{match}/"
            else:
                url = match
                if not url.lower().startswith("http"):
                    url = "https://" + url

            found.append(url)

    return unique_preserve_order(found)


def normalize_instagram_profile_url(url):
    if not url:
        return None

    url = html.unescape(url).strip().strip('\'"')
    url = url.replace("\\/", "/")

    if url.startswith("//"):
        url = "https:" + url

    if not re.match(r"^https?://", url, flags=re.I):
        url = "https://" + url

    m = re.match(
        r"^https?://(?:www\.)?instagram\.com/([A-Za-z0-9._]+)/?(?:[?#].*)?$",
        url,
        flags=re.I
    )
    if not m:
        return None

    handle = m.group(1)
    if not handle:
        return None

    if handle.lower() in RESERVED_INSTAGRAM_PATHS:
        return None

    return f"https://www.instagram.com/{handle}/"


def handle_from_url(url):
    if not url:
        return None
    m = re.match(
        r"^https?://(?:www\.)?instagram\.com/([A-Za-z0-9._]+)/?$",
        url,
        flags=re.I
    )
    return m.group(1) if m else None


def choose_best_homepage(session, root_domain):
    for url in candidate_homepage_urls(root_domain):
        r = safe_get(session, url)
        if r is not None and r.status_code < 400 and r.text:
            return r
    return None


def collect_internal_page_urls(base_response):
    if base_response is None:
        return []

    base_url = base_response.url
    html_text = base_response.text or ""

    urls = []
    for link in extract_links(html_text):
        abs_url = urljoin(base_url, link)
        parsed = urlparse(abs_url)

        if parsed.scheme not in {"http", "https"}:
            continue

        if strip_www(parsed.netloc.lower()) != strip_www(urlparse(base_url).netloc.lower()):
            continue

        path = (parsed.path or "/").lower()
        if any(k in path for k in ["about", "contact", "social", "follow", "team"]):
            urls.append(abs_url)

    for p in COMMON_INTERNAL_PATHS:
        urls.append(urljoin(base_url, p))

    urls = unique_preserve_order(urls)
    return urls[:MAX_INTERNAL_PAGES_TO_TRY]


def discover_instagram_from_website(session, root_domain):
    """
    Strongest source. Direct site links beat search engines.
    """
    base = choose_best_homepage(session, root_domain)
    if base is None:
        return {
            "candidates": [],
            "homepage_url": None,
            "evidence": "website_unreachable"
        }

    homepage_url = base.url
    homepage_text = base.text or ""

    candidates = []

    # 1) direct scan on homepage
    homepage_instagrams = extract_instagram_urls_from_text(homepage_text)
    candidates.extend(homepage_instagrams)

    # 2) scan obvious internal pages if homepage had nothing
    if not candidates:
        internal_urls = collect_internal_page_urls(base)
        for page_url in internal_urls:
            r = safe_get(session, page_url)
            if r is None or r.status_code >= 400:
                continue
            candidates.extend(extract_instagram_urls_from_text(r.text or ""))

    candidates = [normalize_instagram_profile_url(u) for u in candidates]
    candidates = [u for u in candidates if u]
    candidates = unique_preserve_order(candidates)

    return {
        "candidates": candidates,
        "homepage_url": homepage_url,
        "evidence": "website_direct_link" if candidates else "website_no_instagram_found"
    }


# =========================================================
# GOOGLE FALLBACK
# =========================================================

def generate_google_queries(company_guess, root_domain):
    queries = []

    company_guess = (company_guess or "").strip()
    root_domain = (root_domain or "").strip()
    root_slug = root_slug_from_root_domain(root_domain)

    if company_guess:
        queries.append(f'site:instagram.com "{company_guess}"')
        queries.append(f'{company_guess} instagram')
        queries.append(f'site:instagram.com {company_guess}')

    if root_domain:
        queries.append(f'site:instagram.com "{root_domain}"')
        queries.append(f'{root_domain} instagram')

    if root_slug and root_slug != company_guess.lower():
        queries.append(f'site:instagram.com "{root_slug}"')
        queries.append(f'{root_slug} instagram')
        queries.append(f'site:instagram.com {root_slug}')

    return unique_preserve_order([q for q in queries if q])


def google_search_instagram_candidates(session, query):
    """
    Still brittle. But okay as fallback.
    """
    url = "https://www.google.com/search"
    params = {"q": query, "num": 10, "hl": "en"}

    r = safe_get(session, url, params=params)
    if r is None:
        log("  google request failed")
        return []

    text = r.text or ""
    lower = text.lower()

    log("  google status:", r.status_code)
    log("  google response length:", len(text))
    log("  contains instagram.com:", "instagram.com" in lower)
    log("  contains sorry/challenge:", any(x in lower for x in ["unusual traffic", "/sorry/", "captcha"]))

    raw_urls = extract_instagram_urls_from_text(text)
    candidates = []

    for raw in raw_urls:
        canon = normalize_instagram_profile_url(raw)
        if canon:
            candidates.append(canon)

    return unique_preserve_order(candidates)


# =========================================================
# INSTAGRAM VALIDATION
# =========================================================

def extract_meta_content(html_text, prop):
    patterns = [
        rf'<meta[^>]+property=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)["\']',
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']{re.escape(prop)}["\']',
        rf'<meta[^>]+name=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)["\']',
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']{re.escape(prop)}["\']',
    ]
    for pattern in patterns:
        m = re.search(pattern, html_text, flags=re.I)
        if m:
            return html.unescape(m.group(1)).strip()
    return ""


def validate_instagram_profile(session, profile_url):
    r = safe_get(session, profile_url)
    if r is None:
        return {
            "valid": False,
            "reason": "request_failed",
            "handle": handle_from_url(profile_url),
            "title": "",
            "description": "",
            "final_url": None,
            "status_code": None,
        }

    html_text = r.text or ""
    lower = html_text.lower()
    final_url = r.url

    handle = handle_from_url(profile_url)
    final_canon = normalize_instagram_profile_url(final_url) if final_url else None
    if final_canon:
        handle = handle_from_url(final_canon)

    unavailable_markers = [
        "sorry, this page isn't available",
        "page isn't available",
        "the link you followed may be broken",
        "user not found",
        "content unavailable",
    ]

    if r.status_code >= 400:
        return {
            "valid": False,
            "reason": f"http_{r.status_code}",
            "handle": handle,
            "title": "",
            "description": "",
            "final_url": final_url,
            "status_code": r.status_code,
        }

    if any(m in lower for m in unavailable_markers):
        return {
            "valid": False,
            "reason": "page_unavailable",
            "handle": handle,
            "title": "",
            "description": "",
            "final_url": final_url,
            "status_code": r.status_code,
        }

    title = extract_meta_content(html_text, "og:title")
    description = extract_meta_content(html_text, "og:description")
    og_url = extract_meta_content(html_text, "og:url")

    has_profile_signals = any([
        bool(title),
        bool(description),
        bool(og_url),
        '"alternate_name"' in lower,
        '"username"' in lower,
        "instagram photos and videos" in lower,
    ])

    if not has_profile_signals:
        return {
            "valid": False,
            "reason": "generic_or_empty_page",
            "handle": handle,
            "title": title,
            "description": description,
            "final_url": final_url,
            "status_code": r.status_code,
        }

    canon = normalize_instagram_profile_url(og_url) if og_url else None
    if canon:
        handle = handle_from_url(canon)

    return {
        "valid": True,
        "reason": "validated",
        "handle": handle,
        "title": title,
        "description": description,
        "final_url": final_url,
        "status_code": r.status_code,
    }


# =========================================================
# SCORING
# =========================================================

def score_candidate(company_guess, root_domain, candidate_url, validation, source):
    if not validation.get("valid"):
        return 0, [f"invalid:{validation.get('reason', 'unknown')}"]

    handle = validation.get("handle") or handle_from_url(candidate_url) or ""
    title = validation.get("title", "")
    description = validation.get("description", "")

    company_norm = normalize_text(company_guess)
    root_slug = root_slug_from_root_domain(root_domain)
    root_norm = normalize_text(root_slug)
    handle_norm = normalize_text(handle)
    title_norm = normalize_text(title)
    desc_lower = description.lower()

    score = 0
    reasons = []

    # Source weighting
    if source == "website":
        score += 55
        reasons.append("website_direct_link_source")
    elif source == "google":
        score += 15
        reasons.append("google_search_source")

    # Strongest verification signal
    if root_domain and root_domain.lower() in desc_lower:
        score += 55
        reasons.append("root_domain_in_description")

    if company_guess and company_guess.lower() in desc_lower:
        score += 20
        reasons.append("company_in_description")

    if company_norm and handle_norm == company_norm:
        score += 35
        reasons.append("exact_handle_match_company")

    if root_norm and handle_norm == root_norm:
        score += 35
        reasons.append("exact_handle_match_root_slug")

    if company_norm and company_norm in handle_norm:
        score += 18
        reasons.append("company_contained_in_handle")

    if root_norm and root_norm in handle_norm:
        score += 18
        reasons.append("root_slug_contained_in_handle")

    if company_norm and company_norm in title_norm:
        score += 14
        reasons.append("company_in_title")

    if root_norm and root_norm in title_norm:
        score += 14
        reasons.append("root_slug_in_title")

    sim_company_handle = similarity(company_guess, handle)
    sim_company_title = similarity(company_guess, title)
    sim_root_handle = similarity(root_slug, handle)

    if sim_company_handle >= 0.90:
        score += 18
        reasons.append("very_high_company_handle_similarity")
    elif sim_company_handle >= 0.75:
        score += 10
        reasons.append("high_company_handle_similarity")

    if sim_company_title >= 0.85:
        score += 12
        reasons.append("very_high_company_title_similarity")
    elif sim_company_title >= 0.70:
        score += 7
        reasons.append("high_company_title_similarity")

    if sim_root_handle >= 0.85:
        score += 10
        reasons.append("high_root_handle_similarity")

    return score, reasons


def classify_best_result(best):
    if best is None:
        return "not_found"

    if not best["validated"]:
        return "not_found"

    score = best["score"]
    reasons = set(best["reasons"])

    if "website_direct_link_source" in reasons:
        return "matched"

    strong_reasons = {
        "root_domain_in_description",
        "exact_handle_match_company",
        "exact_handle_match_root_slug",
    }

    if score >= 75 or (strong_reasons & reasons):
        return "matched"

    return "review"


# =========================================================
# RESOLUTION
# =========================================================

def resolve_company(company_guess, root_domain):
    session = requests.Session()

    all_candidates = []

    # 1) Website-first
    website_result = discover_instagram_from_website(session, root_domain)
    homepage_url = website_result["homepage_url"]
    for url in website_result["candidates"]:
        all_candidates.append({
            "url": url,
            "source": "website",
            "source_detail": homepage_url or ""
        })

    # 2) Google fallback
    google_queries_used = []
    if GOOGLE_SEARCH_ENABLED and not all_candidates:
        queries = generate_google_queries(company_guess, root_domain)
        for query in queries:
            google_queries_used.append(query)
            log(f"\nGOOGLE QUERY: {query}")
            urls = google_search_instagram_candidates(session, query)
            log("  candidates found:", len(urls))
            for url in urls:
                all_candidates.append({
                    "url": url,
                    "source": "google",
                    "source_detail": query
                })

    # dedupe candidate URLs while preserving first source
    deduped = []
    seen = set()
    for item in all_candidates:
        if item["url"] not in seen:
            seen.add(item["url"])
            deduped.append(item)

    if not deduped:
        return {
            "best_url": None,
            "best_handle": None,
            "score": 0,
            "reasons": [],
            "validated": False,
            "validation_reason": "no_candidates",
            "profile_title": "",
            "profile_description": "",
            "source": "",
            "source_detail": "",
            "homepage_url": homepage_url,
            "google_queries": " | ".join(google_queries_used),
        }

    scored = []

    for item in deduped:
        validation = validate_instagram_profile(session, item["url"])
        score, reasons = score_candidate(
            company_guess=company_guess,
            root_domain=root_domain,
            candidate_url=item["url"],
            validation=validation,
            source=item["source"]
        )

        scored.append({
            "url": item["url"],
            "handle": validation.get("handle") or handle_from_url(item["url"]),
            "score": score,
            "reasons": reasons,
            "validated": validation.get("valid", False),
            "validation_reason": validation.get("reason", ""),
            "profile_title": validation.get("title", ""),
            "profile_description": validation.get("description", ""),
            "source": item["source"],
            "source_detail": item["source_detail"],
        })

    scored.sort(key=lambda x: (x["validated"], x["score"]), reverse=True)
    best = scored[0]

    return {
        "best_url": best["url"],
        "best_handle": best["handle"],
        "score": best["score"],
        "reasons": best["reasons"],
        "validated": best["validated"],
        "validation_reason": best["validation_reason"],
        "profile_title": best["profile_title"],
        "profile_description": best["profile_description"],
        "source": best["source"],
        "source_detail": best["source_detail"],
        "homepage_url": homepage_url,
        "google_queries": " | ".join(google_queries_used),
    }


# =========================================================
# MAIN
# =========================================================

def main():
    start = time.perf_counter()

    df = load_input(INPUT_CSV)
    extract_company_fields(df)

    result_df = df.copy()
    business_df = result_df[result_df["type"] == "business"].copy()

    unique_targets = (
        business_df[["company_guess", "root_domain"]]
        .drop_duplicates()
        .to_dict("records")
    )

    results = {}
    lock = threading.Lock()

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_map = {
            executor.submit(resolve_company, item["company_guess"], item["root_domain"]): (
                item["company_guess"], item["root_domain"]
            )
            for item in unique_targets
        }

        for future in as_completed(future_map):
            company_guess, root_domain = future_map[future]
            key = (company_guess, root_domain)

            try:
                result = future.result()
            except Exception as e:
                result = {
                    "best_url": None,
                    "best_handle": None,
                    "score": 0,
                    "reasons": [f"exception:{type(e).__name__}"],
                    "validated": False,
                    "validation_reason": "exception",
                    "profile_title": "",
                    "profile_description": "",
                    "source": "",
                    "source_detail": "",
                    "homepage_url": "",
                    "google_queries": "",
                }

            with lock:
                results[key] = result

    def lookup(row):
        if row["type"] != "business":
            return None
        return results.get((row["company_guess"], row["root_domain"]))

    result_df["handle"] = result_df.apply(lambda r: (lookup(r) or {}).get("best_handle"), axis=1)
    result_df["url"] = result_df.apply(lambda r: (lookup(r) or {}).get("best_url"), axis=1)
    result_df["score"] = result_df.apply(lambda r: (lookup(r) or {}).get("score"), axis=1)
    result_df["validated"] = result_df.apply(lambda r: (lookup(r) or {}).get("validated"), axis=1)
    result_df["validation_reason"] = result_df.apply(lambda r: (lookup(r) or {}).get("validation_reason"), axis=1)
    result_df["profile_title"] = result_df.apply(lambda r: (lookup(r) or {}).get("profile_title"), axis=1)
    result_df["profile_description"] = result_df.apply(lambda r: (lookup(r) or {}).get("profile_description"), axis=1)
    result_df["source"] = result_df.apply(lambda r: (lookup(r) or {}).get("source"), axis=1)
    result_df["source_detail"] = result_df.apply(lambda r: (lookup(r) or {}).get("source_detail"), axis=1)
    result_df["homepage_url"] = result_df.apply(lambda r: (lookup(r) or {}).get("homepage_url"), axis=1)
    result_df["google_queries"] = result_df.apply(lambda r: (lookup(r) or {}).get("google_queries"), axis=1)
    result_df["match_reasons"] = result_df.apply(
        lambda r: " | ".join((lookup(r) or {}).get("reasons", [])),
        axis=1
    )

    def classify_row(row):
        if row["type"] == "personal":
            return "skipped_personal"

        best = {
            "validated": bool(row["validated"]),
            "score": row["score"] if pd.notna(row["score"]) else 0,
            "reasons": set(str(row["match_reasons"]).split(" | ")) if pd.notna(row["match_reasons"]) and row["match_reasons"] else set()
        }
        return classify_best_result(best)

    result_df["match_status"] = result_df.apply(classify_row, axis=1)

    status_order = {
        "matched": 0,
        "review": 1,
        "not_found": 2,
        "skipped_personal": 3
    }
    result_df["status_rank"] = result_df["match_status"].map(status_order).fillna(99)
    result_df = result_df.sort_values(["status_rank", "score"], ascending=[True, False]).drop(columns=["status_rank"])

    result_df.to_csv(OUTPUT_CSV, index=False)

    end = time.perf_counter()

    print("\nRuntime:", round(end - start, 1), "seconds")
    print("\nRun Summary")
    print("-----------")
    print("Total emails:", len(result_df))
    print("Business emails:", int((result_df["type"] == "business").sum()))
    print("Personal emails:", int((result_df["type"] == "personal").sum()))
    print("Unique business companies:", len(unique_targets))
    print("Matched:", int((result_df["match_status"] == "matched").sum()))
    print("Review required:", int((result_df["match_status"] == "review").sum()))
    print("Not found:", int((result_df["match_status"] == "not_found").sum()))
    print("Output file:", OUTPUT_CSV)


if __name__ == "__main__":
    main()
