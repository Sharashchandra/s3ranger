# Download directory constant
DEFAULT_DOWNLOAD_DIRECTORY = "~/Downloads/"

# Pagination constants
BUCKET_LIST_PAGE_SIZE = 1000  # S3 max buckets per single request
OBJECT_LIST_PAGE_SIZE = 1000  # S3 max objects per single request

# Filter constants
BUCKET_FILTER_DEBOUNCE_MS = 200  # Debounce time for server-side filter requests in milliseconds
OBJECT_FILTER_SCAN_MAX_PAGES = 10  # Max S3 pages (up to 10,000 keys) scanned per step
OBJECT_FILTER_SCAN_MATCH_BATCH = 200  # Pause scan step once this many new matches are found
OBJECT_FILTER_MAX_MATCHES = 10_000  # Hard cap on retained matches in a single filter session

# Infinite scroll constants
SCROLL_THRESHOLD_ITEMS = 20  # Load more when this many items from the bottom

# Cache and transfer concurrency constants
LISTING_CACHE_TTL_SECONDS = 120.0
LISTING_CACHE_MAX_ENTRIES = 256
FILTER_CACHE_MAX_ENTRIES = 128
OBJECT_INFO_CACHE_MAX_ENTRIES = 128
PREVIEW_CACHE_MAX_ENTRIES = 16
PREVIEW_CACHE_MAX_BYTES = 32 * 1024 * 1024  # 32 MiB total decoded preview cache cap
MAX_TRANSFER_WORKERS = 16
