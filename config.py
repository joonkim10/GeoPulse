import os

from dotenv import load_dotenv

load_dotenv()

FREE_NEWS_API_KEY = os.getenv("FREE_NEWS_API_KEY")

# 웹 검색 결과의 출처 및 인용문 검증 여부
LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED = False
