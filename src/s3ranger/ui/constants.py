# Download directory constant
DEFAULT_DOWNLOAD_DIRECTORY = "~/Downloads/"

# Pagination constants
BUCKET_LIST_PAGE_SIZE = 250  # Number of buckets to load per page
OBJECT_LIST_PAGE_SIZE = 200  # Number of objects to load per page

# Filter constants
BUCKET_FILTER_DEBOUNCE_MS = 200  # Debounce time for server-side filter requests in milliseconds

# Infinite scroll constants
SCROLL_THRESHOLD_ITEMS = 20  # Load more when this many items from the bottom

# Cache and transfer concurrency constants
LISTING_CACHE_TTL_SECONDS = 60.0
LISTING_CACHE_MAX_ENTRIES = 64
MAX_TRANSFER_WORKERS = 10
