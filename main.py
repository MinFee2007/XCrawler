import json, asyncio, os
from dotenv import load_dotenv
from datetime import datetime, timezone, timedelta
from urllib.parse import quote_plus
from pathlib import Path
from apify import Actor
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Playwright, async_playwright, Browser, BrowserContext, Page, Locator

KVS_NAME = "xcrawler-kvs"
# USER_AGENT = (
#     "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
#     "AppleWebKit/537.36 (KHTML, like Gecko) "
#     "Chrome/131.0.0.0 Safari/537.36"
# )
MAX_SEARCH_PER_CRAWL = 3
MAX_POSTS_PER_SEARCH = 5
HOME_URL = "https://x.com/home"
LOGIN_NOTIFICATION_XPATH = 'xpath=//input[contains(@type,"password")]'
PRIMARY_COLUMN_XPATH = 'xpath=//div[contains(@data-testid,"primaryColumn")]'
SIDEBAR_COLUMN_XPATH = 'xpath=//div[contains(@data-testid,"sidebarColumn")]'
SEARCH_BAR_XPATH = 'xpath=//input[contains(@data-testid,"SearchBox_Search_Input")]'
POSTS_XPATH = 'xpath=.//div[contains(@data-testid,"cellInnerDiv")]' # In PRIMARY_COLUMN_XPATH

POST_LINK = 'xpath=.//a[(@aria-label)]' # In POSTS_XPATH, get first tag, add "x.com" at the start of href's value -> post link
POST_SHOW_MORE_BUTTON = 'xpath=.//button[contains(@data-testid,"tweet-text-show-more-link")]' # In POSTS_XPATH
POST_TEXT = 'xpath=.//div[contains(@data-testid,"tweetText")]' # In POSTS_XPATH
POST_AUTHOR_PROFILE_LINK = 'xpath=.//div[contains(@data-testid,"User-Name")]/div[1]//a' # In POSTS_XPATH, add "x.com" at the start of href's value -> profile link
POST_AUTHOR_PROFILE_NAME = 'xpath=.//div[contains(@data-testid,"User-Name")]/div[2]//a//span' # In POSTS_XPATH
POST_TIME = 'xpath=.//time' # In POSTS_XPATH, may contain either video or img tag, there can be none or more than 1 in a post

class XCrawler:
    def __init__(self):
        self.state = None
        self.local_run = False
        self.storage_state_name = "XState"
        self.storage_state_path_local = f"data/{self.storage_state_name}.json"
        self.playwright: Playwright = None

    async def launch_engine(self) -> tuple[Browser, BrowserContext, Page] | None:
        if self.local_run:
            if (path:= Path(self.storage_state_path_local)).is_file():
                self.state = json.loads(path.read_text(encoding="utf-8"))
        else:
            store = await Actor.open_key_value_store(name=KVS_NAME)
            self.state = await store.get_value(key=self.storage_state_name, default_value=None)

        browser: Browser = await self.playwright.chromium.launch(
            headless = not self.local_run,
            channel = "chrome" if self.local_run else None,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-software-rasterizer",
                "--disable-extensions",
                "--mute-audio"
            ]
        )
        context: BrowserContext = await browser.new_context(
            locale="vi-VN",
            timezone_id="Asia/Ho_Chi_Minh",
            storage_state=self.state,
            # user_agent=USER_AGENT,
            viewport={"width": 1920, "height": 1080},
            
        )
        async def block_heavy_resources(route):
            if route.request.resource_type in ("image", "media", "font"):
                await route.abort()
            else:
                await route.continue_()
        if not self.local_run:
            await context.route("**/*", block_heavy_resources)
        page: Page = await context.new_page()

        return (browser, context, page)

    async def safe_goto(self, context: BrowserContext, page: Page, url: str, timeout: int = 60000, retries: int = 3):
        """Safer page access with retry mechanism and tab recovery on crash."""
        last_err = None
        current_page = page
        for attempt in range(1, retries + 1):
            try:
                if current_page.is_closed():
                    current_page = await context.new_page()
                response = await current_page.goto(url, wait_until="domcontentloaded", timeout=timeout)
                if response:
                    print(f"[DEBUG] Page {url} GET request's response status: {response.status}")
                return current_page
            except (PlaywrightError, Exception) as e:
                last_err = e
                print(f"[WARN] safe_goto failed on '{url}' (attempt {attempt}/{retries}): {e}")
                if "crashed" in str(e).lower():
                    try:
                        await current_page.close()
                    except Exception:
                        pass
                    current_page = await context.new_page()
                if attempt < retries:
                    await asyncio.sleep(2 * attempt)
        raise last_err

    async def authentication_handling(self, context:BrowserContext, page:Page):
        """X Authentication handling"""
        await page.wait_for_timeout(5000)
        login_required = True if ((await page.locator(LOGIN_NOTIFICATION_XPATH).count()) > 0) else False
        if login_required:
            print("MANUAL LOGIN REQUIRED")
            if self.local_run:
                # Login manually if the scraper is running locally
                try:
                    await page.wait_for_selector(PRIMARY_COLUMN_XPATH, state="visible", timeout=90000)
                    await context.storage_state(path=self.storage_state_path_local)
                except TimeoutError as e:
                    raise Exception("Timeout in manual login")
            else:
                raise Exception("The X account session is expired. Please run xcrawler.py locally and renew session")

    async def extract_post_info(self, post_locator:Locator):
        """Extract post information based on it's Playwright locator"""
        # try:
        #     await post_locator.evaluate("el => el.scrollIntoView({ block: 'center' })")
        # except Exception:
        #     pass
        post_info: dict = {
            "link": "N/A",
            "text": "N/A",
            "author_name": "N/A",
            "author_link": "N/A",
            "time_of_posting": "N/A",
            "post_time": "N/A"
        }
        try:
            # Extract post link and post author profile link
            post_href = await post_locator.locator(POST_LINK).nth(0).get_attribute("href", timeout=10000)
            author_href = await post_locator.locator(POST_AUTHOR_PROFILE_LINK).nth(0).get_attribute("href", timeout=10000)
            post_info["link"] = f"https://x.com{post_href}" if post_href else "N/A"
            post_info["author_link"] = f"https://x.com{author_href}" if author_href else "N/A"
        except Exception:
            raise Exception("No citation found")
        try:
            # Extract post text
            post_text_show_more_button = post_locator.locator(POST_SHOW_MORE_BUTTON)
            if await post_text_show_more_button.count() > 0:
                await post_text_show_more_button.nth(0).click(timeout=5000)
            post_text = await post_locator.locator(POST_TEXT).nth(0).inner_text(timeout=5000)
            post_info["text"] = post_text
        except Exception:
            pass
        try:
            # Extract post author profile name
            author_name = await post_locator.locator(POST_AUTHOR_PROFILE_NAME).nth(0).inner_text(timeout=5000)
            post_info["author_name"] = author_name
        except Exception:
            pass
        try:
            # Extract post time and time of posting
            time_el = post_locator.locator(POST_TIME).nth(0)
            datetime_attr = await time_el.get_attribute("datetime", timeout=5000)
            if datetime_attr:
                # Parse ISO UTC string (ex: 2026-11-29T18:10:12.000Z)
                utc_dt = datetime.fromisoformat(datetime_attr)
                # Change to Vietnam timezone (UTC+7)
                vn_dt = utc_dt.astimezone(timezone(timedelta(hours=7)))
                post_info["time_of_posting"] = vn_dt.strftime("%Y-%m-%d %H:%M:%S")
            post_info["post_time"] = await time_el.inner_text(timeout=5000)
        except Exception:
            pass
        return post_info

    async def browse_page(self, context:BrowserContext, page:Page, search_prompts:list[str]) -> dict[list[dict]]:
        """Browse X page"""
        # Access the home page
        page = await self.safe_goto(context ,page, HOME_URL, timeout=60000, retries=3)

        # Authentication handling
        await self.authentication_handling(context, page)

        # After authentication_handling
        print(f"[DEBUG] After auth -> url={page.url} | title={await page.title()!r}")

        # Wait for DOM content to load
        await page.wait_for_load_state("domcontentloaded")

        crawl_data: dict[list[dict]] = {} # {search_prompt: [{"link": str, "text": str, "author_name": str, "author_link": str, "media": list}]}

        for search_prompt in search_prompts:
            # Open a new page if the page is closed or crashed
            if not page.is_closed():
                await page.close()
            page = await context.new_page()
            # Access the search page
            search_data: list[dict] = []
            search_url = f"https://x.com/search?q={quote_plus(search_prompt)}&src=typed_query"
            page = await self.safe_goto(context, page, search_url, timeout=60000, retries=3)
            await page.wait_for_timeout(10000)
            print(f"[DEBUG] Search '{search_prompt}' -> url={page.url} | title={await page.title()!r}")

            try:
                primary_col: Locator = page.locator(PRIMARY_COLUMN_XPATH).nth(0)
                await primary_col.wait_for(timeout=30000)
            except Exception:
                print("[ERROR] Unable to find primary column, this might be because there is no result found or slow connection")

                if self.local_run:
                    await page.screenshot(path="data/debug_no_primary.png", full_page=True)
                else:
                    try:
                        safe_key = f"debug_search_page_{datetime.now(timezone(timedelta(hours=7))).strftime('%H%M%S')}"
                        img_bytes = await page.screenshot(path="debug.png")
                        await Actor.set_value(
                            key=safe_key,
                            value=img_bytes,
                            content_type="image/png"
                        )
                        html_content = await page.content()
                        await Actor.set_value(
                            key=f"{safe_key}_html",
                            value=html_content,
                            content_type="text/html"
                        )
                        print(f"[DEBUG] Saved screenshot and HTML to KVS with key: {safe_key}")
                    except Exception as save_err:
                        print(f"[WARN] Failed to save debug screenshot: {save_err}")

                continue # No result found or slow connection

            try:
                await page.wait_for_selector(POSTS_XPATH, timeout=45000)
                post_locators: list[Locator] = await primary_col.locator(POSTS_XPATH).all()
                post_locators = post_locators[:MAX_POSTS_PER_SEARCH]
            except Exception:
                print("[ERROR] Unable to find posts, this might be because there is no result found or slow connection")
                continue # No result found or slow connection

            if len(post_locators) == 0:
                print(f"No post found from search: {search_prompt}")
                continue

            post_crawled = 0
            for post_locator in post_locators:
                try:
                    post_info = await self.extract_post_info(post_locator)
                except Exception as e:
                    print(e)
                    continue
                search_data.append(post_info)
                post_crawled += 1
                print(f"Crawled post no.{post_crawled} from search: {search_prompt}")

            crawl_data[search_prompt] = search_data

        return crawl_data

    async def crawl(self, local_run=False, local_run_input:dict={}):
        async with Actor:
            # Check for local run and get input
            self.local_run = local_run
            actor_input: dict = await Actor.get_input() or local_run_input
            if not actor_input:
                raise Exception("Invalid Input")

            # Get search prompts from inputs
            search_prompts: list[str] = actor_input.get("search_prompts", [])
            if not search_prompts:
                raise Exception("Unable to get search prompts")
            search_prompts = search_prompts[:MAX_SEARCH_PER_CRAWL]

            # Start playwright
            self.playwright = await async_playwright().start()

            # Launch browser, context and page
            engine = await self.launch_engine()
            if not engine:
                raise Exception("Unable to launch browse engine")

            browser:Browser = engine[0]
            context:BrowserContext = engine[1]
            page:Page = engine[2]

            # Browse page and return crawl data
            crawl_data = await self.browse_page(context, page, search_prompts)

            if self.local_run:
                # If crawler is running locally then save crawl data to a file
                with open("data/crawl_data.json", "w", encoding="utf-8") as file:
                    file.write(json.dumps(crawl_data, ensure_ascii=False, indent=2))
            else:
                # Else then return through Apify
                await Actor.push_data(crawl_data)

            await browser.close()

            await self.playwright.stop()

if __name__ == "__main__":
    load_dotenv()
    crawler = XCrawler()
    is_apify = not (os.environ.get("LOCAL_RUN") == "T")
    if is_apify:
        asyncio.run(crawler.crawl(local_run=False))
    else:
        search_prompts = []
        n = input("Please input number of search (from 1 to 3): ")
        for i in range(int(n)):
            search_prompt = input(f"Please input search prompt no.{i+1}: ")
            search_prompts.append(search_prompt)
        asyncio.run(crawler.crawl(True, {"search_prompts": search_prompts}))