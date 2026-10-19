from fake_useragent import UserAgent

# Every UserAgent() instance loads its own copy of the full browser list (~17MB),
# so the whole scraper shares this one
user_agent = UserAgent()
