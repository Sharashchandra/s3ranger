# Download directory constant
DEFAULT_DOWNLOAD_DIRECTORY = "~/Downloads/"

# Pagination constants
BUCKET_LIST_PAGE_SIZE = 1000  # S3 max buckets per single request
OBJECT_LIST_PAGE_SIZE = 1000  # S3 max objects per single request

# Filter constants
BUCKET_FILTER_DEBOUNCE_MS = 200  # Debounce time for server-side filter requests in milliseconds

# Infinite scroll constants
SCROLL_THRESHOLD_ITEMS = 20  # Load more when this many items from the bottom

# Cache and transfer concurrency constants
LISTING_CACHE_TTL_SECONDS = 120.0
LISTING_CACHE_MAX_ENTRIES = 256
MAX_TRANSFER_WORKERS = 16
