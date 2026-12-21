# S3Ranger

A terminal-based user interface for browsing and managing AWS S3 buckets and objects. Built with Python and [Textual](https://textual.textualize.io/), s3ranger provides an intuitive way to interact with S3 storage directly from your terminal.

![s3ranger Screenshot](pics/main_screen.png)
![s3ranger Screenshot](pics/rename.png)
![s3ranger Screenshot](pics/upload.png)
![s3ranger Screenshot](pics/download.png)
![s3ranger Screenshot](pics/multi_download.png)
![s3ranger Screenshot](pics/delete.png)
![s3ranger Screenshot](pics/multi_delete.png)

## Features

- **Browse S3 buckets and objects** with an intuitive, virtualized file manager interface built for large buckets
- **Navigate folder structures** seamlessly with pagination-aware object filtering (`*`, `?`, `^prefix` S3 pushdown, bounded streaming scans) and direct prefix/`s3://` jumping (`Ctrl+f`)
- **Upload and download files and directories** with parallel/pipelined transfers, determinate progress bars (speed & ETA), and `Esc` cancellation
- **Multi-select batch operations** (`Space` / `Ctrl+a`) for downloading and deleting multiple files at once
- **Preview selected text files smaller than 10 MB** with scrolling and fast case-insensitive search
- **Copy and move files and folders** within the same bucket or across different S3 buckets
- **Copy S3 URIs, HTTPS URLs, and presigned URLs** (`y`)
- **Inspect and edit object metadata, properties, and tags** (`i`)
- **Contextual footer and actions popup menu** (`a`) adapting to browse and selection modes
- **Delete objects and folders** with confirmation prompts
- **Rename files and folders** with conflict detection
- **Filter and search** through buckets and object prefixes
- **Sort objects** by name, type, modification date, or size
- **Lazy loading with pagination & prefetching** - buckets and objects load progressively (1,000 per page) with in-memory TTL caching and next-page prefetch
- **Live profile, region, endpoint, and theme switching** (`Ctrl+g` and `Ctrl+p` command palette) without restarting
- **Multiple themes** (GitHub Dark, Dracula, Solarized, Sepia)
- **Flexible configuration** via CLI arguments or config files
- **Multiple authentication methods** (AWS profiles, CLI access keys, boto3 credential chain)
- **S3-compatible services** support (LocalStack, MinIO, etc.)

## Installation

### Using pip

```bash
pip install s3ranger
```

### Using uv

```bash
# Install s3ranger globally
uv tool install s3ranger@latest

# Update to latest version
uv tool upgrade s3ranger
```

### From source

```bash
git clone https://github.com/Sharashchandra/s3ranger.git
cd s3ranger
pip install -e .
```

## Quick Start

### 1. Configure AWS Credentials

The recommended way to configure AWS credentials is using the AWS CLI:

```bash
aws configure
```

This sets up your default profile in `~/.aws/credentials` and `~/.aws/config`.

### 2. Launch s3ranger

```bash
s3ranger
```

That's it! s3ranger will use your default AWS profile automatically.

### Using Multiple AWS Profiles

If you work with multiple AWS accounts, you can set up named profiles and switch between them easily.

#### Setting up profiles with AWS CLI

```bash
# Configure your default profile
aws configure

# Configure additional named profiles
aws configure --profile work
aws configure --profile personal
```

#### AWS credentials file (`~/.aws/credentials`)

```ini
[default]
aws_access_key_id = AKIAIOSFODNN7EXAMPLE
aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY

[work]
aws_access_key_id = AKIAI44QH8DHBEXAMPLE
aws_secret_access_key = je7MtGbClwBF/2Zp9Utk/h3yCo8nvbEXAMPLEKEY

[personal]
aws_access_key_id = AKIAIOSFODNN7EXAMPLE2
aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLE2
```

#### AWS config file (`~/.aws/config`)

```ini
[default]
region = us-east-1
output = json

[profile work]
region = us-west-2
output = json

[profile personal]
region = eu-west-1
output = json
# Optional: for S3-compatible services
# endpoint_url = https://s3.custom-endpoint.com
```

#### Using profiles with s3ranger

```bash
# Use a specific profile via CLI
s3ranger --profile-name work

# Or set a default profile in s3ranger config file (~/.s3ranger.config)
# profile_name = "work"
```

### One-off Usage with Direct Credentials

For quick, one-time access, you can pass credentials directly via CLI:

```bash
s3ranger --aws-access-key-id AKIAIOSFODNN7EXAMPLE \
         --aws-secret-access-key wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY
```

For temporary credentials (e.g., from AWS STS), include the session token:

```bash
s3ranger --aws-access-key-id AKIAIOSFODNN7EXAMPLE \
         --aws-secret-access-key wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY \
         --aws-session-token your-session-token
```

> **Note:** Direct credentials via CLI are useful for one-off usage but not recommended for regular use. Use AWS profiles for better security and convenience.

## Credential Priority

s3ranger resolves credentials in the following order (highest to lowest priority):

1. **CLI credentials** (`--aws-access-key-id` + `--aws-secret-access-key`)
2. **CLI profile** (`--profile-name`)
3. **Config file profile** (`profile_name` in `~/.s3ranger.config`)
4. **boto3 default resolution** - If none of the above are provided, s3ranger lets boto3 resolve credentials using its [standard credential chain](https://boto3.amazonaws.com/v1/documentation/api/latest/guide/credentials.html), which includes environment variables, AWS config files, IAM roles, etc.

CLI arguments always override config file settings.

## Usage

### Basic Commands

```bash
# Launch the TUI
s3ranger

# Launch with specific AWS profile
s3ranger --profile-name myprofile

# Launch with custom endpoint (for S3-compatible services)
s3ranger --endpoint-url https://s3.amazonaws.com --region-name us-west-2

# Launch with specific theme
s3ranger --theme dracula

# Show help
s3ranger --help

# Interactive configuration
s3ranger configure
```

### Command Line Options

| Option                    | Description                            | Example                                                            |
| ------------------------- | -------------------------------------- | ------------------------------------------------------------------ |
| `--endpoint-url`          | Custom S3 endpoint URL                 | `--endpoint-url https://minio.example.com`                         |
| `--region-name`           | AWS region name                        | `--region-name us-west-2`                                          |
| `--profile-name`          | AWS profile name                       | `--profile-name production`                                        |
| `--aws-access-key-id`     | AWS access key ID (CLI only)           | `--aws-access-key-id AKIAIOSFODNN7EXAMPLE`                         |
| `--aws-secret-access-key` | AWS secret access key (CLI only)       | `--aws-secret-access-key wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY` |
| `--aws-session-token`     | AWS session token (CLI only, optional) | `--aws-session-token token123`                                     |
| `--theme`                 | UI theme                               | `--theme "github dark"`                                            |
| `--config`                | Configuration file path                | `--config ~/.s3ranger.config`                                      |
| `--download-directory`    | Default download directory             | `--download-directory "/tmp"`                                        |
| `--enable-pagination`     | Enable pagination (default)            | `--enable-pagination`                                              |
| `--disable-pagination`    | Disable pagination                     | `--disable-pagination`                                             |

### Keyboard Shortcuts

| Key      | Action                                         |
| -------- | ---------------------------------------------- |
| `Tab`    | Switch between panels                          |
| `Enter`  | Enter bucket/folder or download file           |
| `Space`  | Toggle selection of file/folder                |
| `Ctrl+a` | Select all files/folders in the current prefix |
| `Esc`    | Deselect all selections                        |
| `Ctrl+r` | Refresh current view                           |
| `Ctrl+f` | Filter buckets or filter/scan/jump objects (`*`, `?`, `^prefix`) |
| `Ctrl+n` | Scan next batch of matches in a paginated object filter |
| `Ctrl+s` | Sort objects (by name, type, date, size)       |
| `Ctrl+g` | Switch AWS profile, region, endpoint, or theme |
| `Ctrl+h` | Show help modal                                |
| `Ctrl+q` | Quit application                               |
| `Ctrl+p` | Open command palette                           |
| `a`      | Open contextual actions menu (when item(s) selected) |
| `u`      | Upload file/folder                             |
| `d`      | Download selected item(s)                      |
| `p`      | Preview one selected text file smaller than 10 MB |
| `c`      | Copy selected item(s)                          |
| `m`      | Move selected item(s)                          |
| `y`      | Copy S3 URI, HTTPS URL, or presigned URL       |
| `i`      | Inspect/edit metadata and tags of one selected file |
| `Delete` | Delete selected item(s)                        |
| `Ctrl+k` | Rename selected item                           |
| `F1`     | Help                                           |

Press `Ctrl+f` in the object list to filter objects without disabling pagination.
Typing filters already-loaded objects immediately with zero S3 API calls,
supporting case-insensitive substrings (`invoice`), glob wildcards (`*.parquet`,
`2026-*.csv`, `report_??.json`), explicit S3 prefixes (`^logs` or `logs*`), and
direct jumps (`dir/`, `/prefix`, `s3://bucket/prefix`). On paginated prefixes
with unloaded pages, pressing `Enter` runs a native paginated S3 `Prefix` query
for prefix patterns, or a bounded, cancellable streaming scan (with automatic
S3 prefix pushdown for leading literals like `2026-`) that discards non-matches
per page and pauses after 10 pages (10,000 keys) or 200 matches. Press `Ctrl+n`,
`Enter`, click the bottom banner, or scroll past 80% to scan the next batch;
press `Esc` to stop an active scan or close the filter and restore the base
listing instantly.

Select exactly one file with `Space`, then press `p` to preview it.
In the preview popup, use arrow keys or Page Up/Down to scroll. `Ctrl+f`
focuses a literal, case-insensitive search; with a search query, `Enter` or `F3`
jumps to the next match and `Shift+F3` jumps to the previous match, wrapping at
the ends. These keys do nothing when the query is empty and keep the current focus.
`Esc` returns from search to the preview, then closes the popup and restores
the list position and file selection. Preview supports UTF-8 and BOM-marked
UTF-16 text with these extensions (case-insensitive): `.txt`, `.md`, `.markdown`,
`.log`, `.csv`, `.tsv`, `.json`, `.jsonl`, `.yaml`, `.yml`, `.toml`, `.ini`, `.cfg`,
`.conf`, `.xml`, `.py`, `.js`, `.jsx`, `.ts`, `.tsx`, `.html`, `.css`, `.sh`, `.sql`,
`.go`, `.rs`, `.c`, `.h`, `.cpp`, `.hpp`, `.java`, `.kt`, `.dart`, and `.swift`.
Other extensions, extensionless files, and binary content are rejected.
Previews are read-only, loaded in memory, and limited to strictly fewer than
10,000,000 bytes.

### Working with S3-Compatible Services

s3ranger works with any S3-compatible service. You can configure these services either via CLI arguments or through AWS config files.

#### LocalStack

LocalStack is a fully functional local AWS cloud stack for testing and development.

**Quick start (CLI):**

```bash
s3ranger --endpoint-url http://localhost:4566 --region-name us-east-1
```

**Using AWS config files:**

Add a LocalStack profile to your `~/.aws/credentials`:

```ini
[localstack]
aws_access_key_id = test
aws_secret_access_key = test
```

Add the endpoint configuration to your `~/.aws/config`:

```ini
[profile localstack]
region = us-east-1
output = json
endpoint_url = http://localhost:4566
```

Then launch s3ranger with the profile:

```bash
s3ranger --profile-name localstack
```

---

#### MinIO

MinIO is a high-performance object storage server compatible with Amazon S3.

> **Note:** For MinIO, the `--aws-access-key-id` corresponds to your MinIO **username** and `--aws-secret-access-key` corresponds to your MinIO **password**. The default credentials for MinIO are `minioadmin` / `minioadmin`.

**Quick start (CLI):**

```bash
s3ranger --endpoint-url http://localhost:9000 --region-name us-east-1 \
         --aws-access-key-id minioadmin \
         --aws-secret-access-key minioadmin
```

**Using AWS config files:**

Add a MinIO profile to your `~/.aws/credentials`:

```ini
[minio]
aws_access_key_id = minioadmin
aws_secret_access_key = minioadmin
```

Add the endpoint configuration to your `~/.aws/config`:

```ini
[profile minio]
region = us-east-1
output = json
endpoint_url = http://localhost:9000
```

Then launch s3ranger with the profile:

```bash
s3ranger --profile-name minio
```

Or set it as default in your s3ranger config (`~/.s3ranger.config`):

```toml
profile_name = "minio"
```

## Configuration

### Configuration File

s3ranger can be configured using a TOML configuration file located at `~/.s3ranger.config`:

```toml
# AWS Configuration
profile_name = "default"

# UI Configuration
theme = "Github Dark"

# Download Configuration
# Default directory for downloads (defaults to ~/Downloads/)
download_directory = "~/Documents/"

# Performance
# Set to false to load all items at once instead of using pagination
enable_pagination = true
```

**Supported config file options:**

- `profile_name` - AWS profile to use (can be overridden with `--profile-name`)
- `theme` - UI theme (Github Dark, Dracula, Solarized, Sepia)
- `download_directory` - Default directory for downloads (defaults to `~/Downloads/`)
- `enable_pagination` - Enable or disable pagination

> **Tip:** Set `download_directory = "."` in your config file to always use the current working directory as the default download location. This is useful when you want downloads to go to your project directory.

> **Note:** AWS credentials (`aws_access_key_id`, `aws_secret_access_key`, `aws_session_token`) are only supported via CLI arguments.

### Interactive Configuration

Run the configuration wizard to set up your config file:

```bash
s3ranger configure
```

## Pagination

s3ranger uses lazy loading with pagination to handle large numbers of buckets and objects efficiently:

- **Bucket list**: Loads 1,000 buckets at a time
- **Object list**: Loads 1,000 objects at a time with background next-page prefetching and in-memory TTL caching

As you scroll down using the mouse or arrow keys, more items are automatically loaded. This ensures fast initial load times even when you have hundreds of buckets or thousands of objects.

## Themes

s3ranger comes with several built-in themes:

- **GitHub Dark** (default) - Dark theme inspired by GitHub's interface
- **Dracula** - Popular dark theme with purple accents
- **Solarized** - The classic Solarized color scheme
- **Sepia** - Warm, vintage-inspired theme

Change themes using:

```bash
s3ranger --theme dracula
```

Or through the configuration file:

```toml
theme = "Dracula"
```

## Development

### Prerequisites

- Python 3.11 or higher
- uv (recommended) or pip

### Setup

```bash
git clone https://github.com/Sharashchandra/s3ranger.git
cd s3ranger

# Using uv
uv sync
uv run s3ranger

# Using pip
pip install -e ".[dev]"
python -m s3ranger.main
```

### Publishing

Publishing is manual. Pushes, tags, and GitHub releases do not publish packages.
Every run builds a wheel from the latest `main`, regardless of the branch
selected in the Run workflow dialog.

Add these **repository secrets** under Settings → Secrets and variables → Actions:

| Registry | Username secret | Token secret |
| --- | --- | --- |
| TestPyPI | `TEST_PYPI_USERNAME` | `TEST_PYPI_API_TOKEN` |
| PyPI | `PYPI_USERNAME` | `PYPI_API_TOKEN` |

Set both username secrets to `__token__`. Use a separate API token from each
registry, including its `pypi-` prefix; account passwords are not supported.
Only the selected registry's secrets are required for a run.

1. Merge the code to publish into `main`. Before publishing a changed release,
   bump the version in `pyproject.toml` and `src/s3ranger/__init__.py`, update the
   `uv.lock` with `uv lock`, and commit these changes to `main`.
2. Open Actions → **Publish package** → **Run workflow**.
3. Choose **TestPyPI** (the default) or **PyPI**, then click **Run workflow**.

The workflow checks wheel metadata and tests the installed CLI before uploading.
It publishes the committed package version without automatically bumping it;
registries reject changed files for an already published version. Runs targeting
the same registry are serialized without cancelling an active upload.

The workflow file must be present on the repository's default branch (currently
`develop`) for the Run workflow button to appear. It still checks out and builds
`main`.

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request. For major changes, please open an issue first to discuss what you would like to change.

1. Fork the repository
2. Create your feature branch (`git checkout -b feature/amazing-feature`)
3. Commit your changes (`git commit -m 'Add some amazing feature'`)
4. Push to the branch (`git push origin feature/amazing-feature`)
5. Open a Pull Request

## License

This project is licensed under the Apache License 2.0 - see the [LICENSE](LICENSE) file for details.

## Acknowledgments

- Built with [Textual](https://textual.textualize.io/) by Textualize
- Uses [boto3](https://boto3.amazonaws.com/v1/documentation/api/latest/index.html) for AWS S3 integration
- CLI powered by [Click](https://click.palletsprojects.com/)
- File picker functionality provided by [textual-fspicker](https://github.com/davep/textual-fspicker)

## Support

If you encounter any issues or have questions:

- [Report bugs](https://github.com/Sharashchandra/s3ranger/issues)
- [Request features](https://github.com/Sharashchandra/s3ranger/issues)
- [Discussions](https://github.com/Sharashchandra/s3ranger/discussions)

### Regression tests

Install the locked development environment with `uv sync --locked`, then start
Docker Desktop (or a Docker daemon with Compose v2). Run the full suite:

```bash
uv run pytest
```

The default run requires Docker and the AWS CLI supplied by the project. It
starts a dedicated RustFS container pinned by image digest, binds its S3 port
only to localhost on a dynamically assigned port, waits for authenticated
readiness, and removes the container and its temporary storage afterward.
Test buckets, files, credentials, and AWS configuration are isolated from your
accounts. Unit/request-contract tests remain offline; RustFS tests exercise
actual boto3 and recursive AWS CLI transfers plus a UI upload/download flow.
AWS bucket-pagination request contracts are stubbed; RustFS object pagination
is verified against the server. This suite does not claim to validate every AWS
service behavior against RustFS.

Both **line coverage and branch coverage must independently reach 90%** across
`src/s3ranger`. Results are in `htmlcov/index.html` and `coverage.json`. A failed
coverage gate makes the command fail even when individual tests pass. Run a
focused diagnostic test with `uv run pytest --offline --no-cov tests/test_ui.py`;
`--offline` explicitly omits integration tests and is not full acceptance.

Visual tests compare 49 saved SVGs covering screens and dialogs at 80×24,
120×40, and 160×50, all four themes at 120×40, and empty, selected, progress,
validation, error, and maximum-length preview key states. Dates, paths, colors,
focus and animation positions are deterministic. Compact dialogs scroll to keep
focused controls reachable; the compact object view omits modification dates to
leave room for names and sizes.

If a visual test fails, open `snapshot_report.html` and inspect the difference.
Only after confirming that every changed render is intentional, update its
baseline:

```bash
uv run pytest --offline --no-cov tests/test_snapshots.py --snapshot-update
uv run pytest
```

Commit the reviewed SVG changes under `tests/__snapshots__` with the change.
Ordinary tests never rewrite these files. Dependency upgrades may legitimately
change renders; use the lockfile and review the visual differences.

If RustFS startup fails, the test output includes container logs. Check that
Docker is running and `docker compose version` and `uv run aws --version` work.
The first run requires network access to download the pinned image. Startup has
a bounded readiness timeout and fails rather than skipping integration tests.
After forcibly terminating pytest, remove only the abandoned test project shown
by `docker compose ls`: `docker compose -f tests/compose.yaml -p PROJECT down
--volumes --remove-orphans` (replace `PROJECT` with its `s3ranger-tests-…` name).
