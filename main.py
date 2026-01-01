
# main.py
import time
import random
import re
from typing import List, Optional, Dict
from urllib.parse import urlparse, parse_qs

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, HttpUrl
from bs4 import BeautifulSoup

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC


# -----------------------------
# Models (request / response)
# -----------------------------
class ScrapeRequest(BaseModel):
    mobile_or_email: str = Field(..., description="Facebook mobile number or email")
    password: str = Field(..., description="Facebook password")
    page_url: HttpUrl = Field(..., description="Target public page URL, e.g. https://www.facebook.com/cnn")
    max_posts: int = Field(10, ge=1, le=200, description="How many posts to collect (1–200)")


class PostItem(BaseModel):
    post_id: Optional[str]
    post_text: Optional[str]
    likes: Optional[str]
    comments: Optional[str]
    shares: Optional[str]
    post_time: Optional[str]
    permalink: Optional[str]


# -----------------------------
# Scraper
# -----------------------------
class FacebookScraper:
    def __init__(self, username: str, password: str, headless: bool = False):
        self.username = username
        self.password = password
        self.driver = None
        self.headless = headless

    def initialize_driver(self):
        """Initialize Edge WebDriver with basic anti-detection tweaks."""
        options = webdriver.EdgeOptions()
        if self.headless:
            options.add_argument("--headless=new")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option("useAutomationExtension", False)
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--no-sandbox")

        self.driver = webdriver.Edge(options=options)
        # Reduce webdriver fingerprint
        self.driver.execute_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        self.driver.set_page_load_timeout(60)

    def close(self):
        """Close the browser."""
        if self.driver:
            try:
                self.driver.quit()
            except Exception:
                pass
            self.driver = None

    def simulate_human_typing(self, element, text: str):
        """Type like a human to reduce bot detection."""
        for ch in text:
            element.send_keys(ch)
            time.sleep(random.uniform(0.08, 0.25))
            if random.random() < 0.10:
                time.sleep(random.uniform(0.25, 0.6))

    def login(self):
        """Login to Facebook using provided credentials."""
        self.driver.get("https://www.facebook.com/login")
        wait = WebDriverWait(self.driver, 20)

        # Enter email/mobile
        email_input = wait.until(EC.presence_of_element_located((By.NAME, "email")))
        self.simulate_human_typing(email_input, self.username)

        # Enter password
        password_input = wait.until(EC.presence_of_element_located((By.NAME, "pass")))
        self.simulate_human_typing(password_input, self.password)

        # Click login
        login_button = self.driver.find_element(By.XPATH, "//button[@type='submit']")
        ActionChains(self.driver).move_to_element(login_button).pause(random.uniform(0.2, 0.5)).click().perform()

        # Wait for redirect / home
        time.sleep(5)
        # Optional: verify login success by checking for common elements
        # If checkpoint/2FA occurs, you may need to handle it here.

    def navigate_to_page(self, page_url: str):
        """Open the target page and wait for content to render."""
        self.driver.get(page_url)
        time.sleep(4)

    def slow_scroll(self, step: int = 600):
        """Scroll slowly to trigger lazy-loading of new posts."""
        self.driver.execute_script(f"window.scrollBy(0, {step});")
        time.sleep(random.uniform(1.5, 3.0))

    # -----------------------------
    # Extraction utilities (robust)
    # -----------------------------
    def _extract_post_id_and_permalink(self, post: BeautifulSoup) -> (Optional[str], Optional[str]):
        """
        Try to find a stable permalink and post id.
        - Many posts include an <a> with href like:
          /{page}/posts/{post_id}
          or contains story_fbid in query params.
        """
        # Look for any anchor tag that looks like a permalink
        link = post.select_one('a[href*="/posts/"], a[href*="story_fbid="], a[href*="/videos/"], a[href*="/photo.php"]')
        if not link:
            return None, None

        href = link.get("href", "")
        # If href is relative, prepend domain for return
        permalink = href
        if href.startswith("/"):
            permalink = f"https://www.facebook.com{href}"

        # Try extracting a numeric post id
        # Case: /pageName/posts/123456789012345
        m = re.search(r"/posts/(\d+)", href)
        if m:
            return m.group(1), permalink

        # Case: story_fbid=...&id=...
        parsed = urlparse(href)
        qs = parse_qs(parsed.query)
        if "story_fbid" in qs:
            return qs.get("story_fbid", [None])[0], permalink

        # Videos/photo often have video_id/photo_id, less ideal but usable
        for key in ("video_id", "photo_id", "fbid"):
            if key in qs:
                return qs.get(key, [None])[0], permalink

        return None, permalink

    def _extract_text(self, post: BeautifulSoup) -> Optional[str]:
        """
        Prefer nodes with data-ad-preview="message" (common for post main text).
        Fallback to visible text within the article role.
        """
        msg_nodes = post.select('div[data-ad-preview="message"]')
        if msg_nodes:
            return " ".join([n.get_text(separator=" ", strip=True) for n in msg_nodes]) or None

        # Fallback: get broader text, avoiding buttons/menus
        # This may over-capture; refine if needed.
        return post.get_text(separator=" ", strip=True) or None

    def _extract_counts(self, post: BeautifulSoup) -> (Optional[str], Optional[str], Optional[str]):
        """
        Extract likes/reactions, comments, shares.
        These can be rendered differently per locale/UI version.
        We'll look for aria-labels and nearby spans.
        """
        likes = None
        comments = None
        shares = None

        # Reactions container often has aria-label like "12 likes" or "1.2K people reacted"
        reaction_node = post.select_one('[aria-label*="like"], [aria-label*="react"]')
        if reaction_node and reaction_node.get("aria-label"):
            likes = reaction_node.get("aria-label").strip()

        # Text nodes for comments/shares vary; look for spans that contain "comments" or "shares"
        meta_spans = post.select('span')
        for sp in meta_spans:
            txt = sp.get_text(strip=True).lower()
            if not txt:
                continue
            if ("comment" in txt) and (comments is None):  # e.g., "24 comments"
                comments = sp.get_text(strip=True)
            if ("share" in txt) and (shares is None):      # e.g., "13 shares"
                shares = sp.get_text(strip=True)
            # Stop if we have all
            if likes and comments and shares:
                break

        return likes, comments, shares

    def _extract_timestamp(self, post: BeautifulSoup) -> Optional[str]:
        """
        Timestamp often resides in an <a> link tooltip (title) or aria-label.
        We'll search for anchors with 'ago' or role='link' and read title/aria-label/text.
        """
        candidate = post.select_one('a[aria-label*="ago"], a[role="link"][tabindex="0"]')
        if not candidate:
            candidate = post.select_one('a[href*="/posts/"], a[href*="story_fbid="]')
        if candidate:
            # Some anchors include human-readable time in text or title
            if candidate.get("title"):
                return candidate.get("title").strip()
            if candidate.get("aria-label"):
                return candidate.get("aria-label").strip()
            return candidate.get_text(strip=True) or None
        return None

    def extract_posts_with_bs(self) -> List[Dict]:
        """
        Parse the current page_source for posts. We prefer role='article' blocks.
        """
        html = self.driver.page_source
        soup = BeautifulSoup(html, "html.parser")

        posts_data = []
        # Facebook feed units often carry role="article"; pagelets can vary.
        post_nodes = soup.select('[role="article"]')
        for post in post_nodes:
            try:
                post_id, permalink = self._extract_post_id_and_permalink(post)
                text = self._extract_text(post)
                likes, comments, shares = self._extract_counts(post)
                ts = self._extract_timestamp(post)

                posts_data.append({
                    "post_id": post_id,
                    "post_text": text,
                    "likes": likes,
                    "comments": comments,
                    "shares": shares,
                    "post_time": ts,
                    "permalink": permalink
                })
            except Exception as e:
                # Keep scraping even if one post fails
                print("Post extraction error:", e)
        return posts_data

    def scrape_posts(self, page_url: str, max_posts: int) -> List[Dict]:
        """
        Main loop: login -> navigate -> scroll & parse -> dedup by post_id/permalink.
        """
        self.initialize_driver()
        try:
            self.login()
            self.navigate_to_page(page_url)

            seen_keys = set()
            results: List[Dict] = []

            while len(results) < max_posts:
                batch = self.extract_posts_with_bs()

                for p in batch:
                    # Dedup key: prefer post_id, fallback to permalink, else text hash
                    key = p.get("post_id") or p.get("permalink") or (p.get("post_text") or "")[:64]
                    if not key or key in seen_keys:
                        continue
                    seen_keys.add(key)
                    results.append(p)
                    if len(results) >= max_posts:
                        break

                # Scroll to trigger more content
                self.slow_scroll(step=random.randint(500, 800))

            return results[:max_posts]
        finally:
            self.close()


# -----------------------------
# FastAPI app & endpoint
# -----------------------------
app = FastAPI(title="Facebook Scraper API", version="1.0.0")


@app.post("/scrape", response_model=List[PostItem])
def scrape_endpoint(req: ScrapeRequest):
    """
    Accepts Facebook credentials and a page URL, returns JSON posts.
    SECURITY NOTES:
    - Do not persist credentials.
    - Consider using environment variables or secrets manager in production.
    - Ensure you are compliant with Terms of Service and law.
    """
    # Basic guardrails (avoid logging sensitive data!)
    if not req.mobile_or_email or not req.password:
        raise HTTPException(status_code=400, detail="Missing credentials.")

    scraper = FacebookScraper(username=req.mobile_or_email, password=req.password, headless=False)

    try:
        posts = scraper.scrape_posts(page_url=str(req.page_url), max_posts=req.max_posts)
        # Convert to pydantic response models
        return [PostItem(**p) for p in posts]
    except Exception as e:
        # Return a safe error message (do not leak internal details)
        raise HTTPException(status_code=500, detail=f"Scraping failed: {str(e)[:200]}")
